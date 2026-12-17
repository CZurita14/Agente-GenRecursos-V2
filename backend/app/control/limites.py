"""Ventanas fijas persistentes sin almacenar identificadores personales."""
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import math

from django.db import OperationalError, transaction
from psycopg.errors import LockNotAvailable

from app.db.crudo import filas


_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
_MAX_CONTADOR = 2**31 - 1


class LimiteExcedido(Exception):
    reintentar: int

    def __init__(self, reintentar: int):
        super().__init__("Límite de solicitudes excedido")
        self.reintentar = reintentar


def seudonimo(secreto: bytes, clase: str, valor: str) -> str:
    """HMAC con namespace prefijado por longitud para evitar ambigüedades."""
    namespace = clase.encode("utf-8")
    mensaje = str(len(namespace)).encode("ascii") + b":" + namespace + valor.encode("utf-8")
    return hmac.new(secreto, mensaje, hashlib.sha256).hexdigest()


def _reloj_de_la_base() -> datetime:
    """`clock_timestamp()` de la base, en UTC, sin depender de la zona de la sesión.

    Se pide como segundos desde la época (`numeric`, exacto al microsegundo): el cargador de `timestamptz` de
    Django supone que la sesión está en la zona de la conexión (UTC) y solo cambia la etiqueta, así que una
    sesión con otra `TimeZone` daría la hora local marcada como UTC. Antes, psycopg leía el desfase del texto.
    """
    segundos = filas("select extract(epoch from clock_timestamp()) as ahora")[0]["ahora"]
    enteros = math.floor(segundos)  # Hacia abajo también antes de 1970 (`Decimal // 1` trunca hacia cero).
    return _EPOCH + timedelta(seconds=enteros, microseconds=int((segundos - enteros) * 1_000_000))


class ControlLimites:
    """Cuotas en `control_limite`, sobre la conexión del ORM del hilo.

    Cada cobro va en su propia transacción (`atomic(durable=True)`): se confirma al salir y sobrevive a lo que
    pase después, como cuando tomaba una conexión aparte. `durable` rechaza (`RuntimeError`) que alguien lo
    llame dentro de otro `atomic()`, donde un rollback de quien llama desharía el cobro.
    """

    def __init__(self, secreto: str, reglas: dict[str, tuple[int, int]], *, ahora=None):
        if not isinstance(secreto, str) or len(secreto) < 32:
            raise ValueError("El secreto necesita al menos 32 caracteres")
        if not isinstance(reglas, dict):
            raise ValueError("Las reglas deben ser un diccionario")
        for regla, parametros in reglas.items():
            if (not isinstance(regla, str) or not regla
                    or not isinstance(parametros, tuple) or len(parametros) != 2
                    or any(type(n) is not int or n <= 0 for n in parametros)
                    or parametros[0] > _MAX_CONTADOR):
                raise ValueError("Regla inválida: cupo y período deben ser enteros positivos; cupo <= INT_MAX")
        if ahora is not None and not callable(ahora):
            raise ValueError("El reloj inyectado debe ser invocable")
        self.secreto = secreto.encode("utf-8")
        self.reglas = dict(reglas)
        self.ahora = ahora

    def consumir(self, regla: str, valor: str) -> None:
        if not isinstance(regla, str) or regla not in self.reglas:
            raise ValueError("Regla no permitida")
        try:
            reintentar = self._cobrar(regla, valor)
        except OperationalError as error:
            # El ORM envuelve el error de psycopg. El `lock_timeout` de la cuota se entrega como antes
            # (`psycopg.errors.LockNotAvailable`), igual que el del permiso (`acceso_orm`); ambos dan 503.
            if isinstance(error.__cause__, LockNotAvailable):
                raise error.__cause__ from None
            raise
        if reintentar is not None:
            raise LimiteExcedido(reintentar)

    def _cobrar(self, regla: str, valor: str) -> int | None:
        cupo, periodo = self.reglas[regla]
        clave = seudonimo(self.secreto, regla, valor)
        with transaction.atomic(durable=True):
            filas("set local lock_timeout to '2s'")
            if self.ahora is not None:
                ahora = self.ahora()
            else:
                ahora = _reloj_de_la_base()
            # No usar timestamp() flotante: preservar el floor incluso antes de epoch.
            if not isinstance(ahora, type(_EPOCH)) or ahora.utcoffset() != timedelta(0):
                raise ValueError("El reloj debe devolver un datetime consciente en UTC")
            segundos = (ahora - _EPOCH) // timedelta(seconds=1)
            ventana = _EPOCH + timedelta(seconds=segundos // periodo * periodo)
            vence = ventana + timedelta(seconds=2 * periodo)
            # SQL literal: el ORM no expresa un upsert con `case` sobre la fila actual ni un `where` en el
            # `do update` (`bulk_create(update_conflicts=True)` solo copia `excluded`), y ese `where` es el que
            # deja la fila sin tocar (y sin `returning`) cuando la cuota está agotada.
            fila = filas(
                "insert into control_limite as actual (regla,clave,ventana,contador,vence) "
                "values (%s,%s,%s,1,%s) "
                "on conflict (regla,clave) do update set "
                "ventana=excluded.ventana, "
                "contador=case when actual.ventana < excluded.ventana then 1 "
                "else actual.contador+1 end, vence=excluded.vence "
                "where actual.ventana < excluded.ventana or "
                "(actual.ventana=excluded.ventana and actual.contador < %s) "
                "returning contador",
                (regla, clave, ventana, vence, cupo),
            )
            if fila:
                return None
            # El UPSERT conserva el lock hasta terminar esta transacción.
            from app.nucleo.models import ControlLimite
            existente = ControlLimite.objects.filter(regla=regla, clave=clave).values_list("ventana", flat=True).get()
            return max(1, math.ceil((existente + timedelta(seconds=periodo) - ahora).total_seconds()))
