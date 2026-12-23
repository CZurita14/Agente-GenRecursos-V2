"""Cola durable de trabajos en PostgreSQL: lease por worker y carril por asignatura.

Cada función abre su propia transacción (`transaction.atomic()`) sobre la conexión del ORM del hilo; dentro
de la transacción de quien llama, es un savepoint. Las comparaciones del lease usan `clock_timestamp()` (la
hora real, también tras esperar un bloqueo) y las marcas de tiempo, `now()` (la de la transacción).
"""
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal
from uuid import UUID

from django.db import IntegrityError, transaction
from django.db.models import Case, F, Value, When
from psycopg.errors import UniqueViolation

from app.db.crudo import filas
from app.nucleo.expresiones import Ahora, RelojActual

ACTIVOS = ("generando", "verificando", "revisando")

# Candidatos: pendientes ya disponibles, o activos con lease vencido (worker caído).
# El OR va entre paréntesis antes del NOT EXISTS. El NOT EXISTS descarta la
# asignatura si OTRO trabajo ocupa el carril, con lease vigente o no: un pendiente
# de un carril cuyo activo venció chocaría siempre con trabajo_carril y taparía la
# recuperación de ese activo.
#
# Va literal (`crudo.filas`) y no con el ORM: el ORM no expresa igual el `coalesce(…, '-infinity')` ni garantiza
# este texto, y de él dependen el plan (índice parcial `trabajo_pendiente`), el paréntesis del OR y que
# `for update of t skip locked` bloquee solo la fila elegida: es lo que evita tomar dos veces un trabajo.
_TOMAR = """
select t.id from trabajo t
where (
    (t.estado in ('en_cola', 'en_espera') and t.disponible_desde <= now())
    or (t.estado in ('generando', 'verificando', 'revisando')
        and coalesce(t.lease_hasta, '-infinity') < now())
  )
  and not exists (
    select 1 from trabajo o
    where o.asignatura_id = t.asignatura_id and o.id <> t.id
      and o.estado in ('generando', 'verificando', 'revisando')
  )
order by t.creado, t.id
limit 1
for update of t skip locked
"""


@dataclass(frozen=True)
class Ambito:
    tipo: Literal["clase", "momento", "asignatura"]
    id: str


@dataclass(frozen=True)
class Trabajo:
    id: UUID
    asignatura_id: UUID
    agente: str
    ambito: Ambito
    herramienta: str
    parametros: dict
    estado: str
    lotes_total: int
    lotes_hechos: int
    rondas_revision: int
    intentos: int
    worker_id: str | None
    lease_hasta: datetime | None
    disponible_desde: datetime
    tokens_entrada: int
    tokens_salida: int
    error: str | None
    creado: datetime
    actualizado: datetime
    lease_version: int
    tipo: str = 'generacion'


def _trabajo(f: dict) -> Trabajo:
    f = dict(f)
    ambito = Ambito(f.pop("ambito_tipo"), f.pop("ambito_id"))
    return Trabajo(ambito=ambito, **f)


def encolar(*, asignatura_id: UUID, agente: str, ambito: Ambito, herramienta: str, parametros: dict,
            tipo: str = 'generacion') -> UUID:
    from app.nucleo.models import Trabajo as Fila
    with transaction.atomic():
        # insert into trabajo (asignatura_id,agente,ambito_tipo,ambito_id,herramienta,parametros,tipo) values (…)
        # returning id: las demás columnas toman su DEFAULT.
        return Fila.objects.create(asignatura_id=asignatura_id, agente=agente, ambito_tipo=ambito.tipo,
                                   ambito_id=ambito.id, herramienta=herramienta, parametros=parametros,
                                   tipo=tipo).pk


def tomar_siguiente(worker_id: str, lease_s: int) -> Trabajo | None:
    """Toma el trabajo más antiguo disponible y lo pasa a generando con lease nuevo.

    Devuelve None si no hay candidato o si otro worker ganó el carril a la vez
    (UniqueViolation en trabajo_carril). Un trabajo retomado (lease vencido) suma 1
    a `intentos`, reinicia en 'generando' y conserva lotes_hechos, tokens y
    rondas_revision; la política de reanudación es de la Tarea 13.
    """
    from app.nucleo.models import Trabajo as Fila
    try:
        with transaction.atomic():
            candidato = filas(_TOMAR)
            if not candidato:
                return None
            # La fila está bloqueada hasta el final del atomic(): el UPDATE y la relectura (antes, un solo
            # `update … returning *`) ven lo mismo.
            fila = Fila.objects.filter(id=candidato[0]["id"])
            fila.update(intentos=F("intentos") + Case(When(estado__in=ACTIVOS, then=Value(1)), default=Value(0)),
                        lease_version=F("lease_version") + 1, estado="generando", worker_id=worker_id,
                        lease_hasta=Ahora() + timedelta(seconds=lease_s), actualizado=Ahora())
            return _trabajo(fila.values().get())
    except IntegrityError as error:
        if isinstance(error.__cause__, UniqueViolation):
            return None
        raise


def _cerco(trabajo_id: UUID, worker_id: str | None, lease_version: int | None = None):
    """El trabajo por id; con worker_id, además exige que siga siendo suyo, activo y con el lease vigente.

    Una sola sentencia (`filter(...).update(...)`): si espera el bloqueo de otro worker, PostgreSQL vuelve a
    evaluar el WHERE sobre la fila ya confirmada, con la hora real de `clock_timestamp()`.
    """
    from app.nucleo.models import Trabajo as Fila
    fila = Fila.objects.filter(id=trabajo_id)
    if worker_id is None:
        return fila
    fila = fila.filter(worker_id=worker_id, estado__in=ACTIVOS, lease_hasta__gt=RelojActual())
    return fila if lease_version is None else fila.filter(lease_version=lease_version)


def renovar_lease(trabajo_id: UUID, worker_id: str, lease_s: int, *, lease_version: int | None = None) -> bool:
    """Extiende el lease; False si el trabajo ya no es de este worker o no está activo."""
    with transaction.atomic():
        return _cerco(trabajo_id, worker_id, lease_version).update(
            lease_hasta=Ahora() + timedelta(seconds=lease_s), actualizado=Ahora()) == 1


def registrar_avance(trabajo_id: UUID, *, estado: str | None = None,
                     lotes_total: int | None = None, lotes_hechos: int | None = None,
                     rondas_revision: int | None = None, tokens: tuple[int, int] = (0, 0),
                     worker_id: str | None = None, lease_version: int | None = None) -> bool:
    """Actualiza los campos dados (None = sin cambio) y suma los tokens.

    `estado` solo admite estados activos; los finales se fijan con terminar().
    Devuelve True si actualizó el trabajo.
    """
    if estado is not None and estado not in ACTIVOS:
        raise ValueError(f"estado no activo: {estado}")
    dados = dict(estado=estado, lotes_total=lotes_total, lotes_hechos=lotes_hechos, rondas_revision=rondas_revision)
    with transaction.atomic():
        return _cerco(trabajo_id, worker_id, lease_version).update(
            **{campo: valor for campo, valor in dados.items() if valor is not None},
            tokens_entrada=F("tokens_entrada") + tokens[0], tokens_salida=F("tokens_salida") + tokens[1],
            actualizado=Ahora()) == 1


def terminar(trabajo_id: UUID, estado: Literal["listo", "requiere_revision", "error"],
             error: str | None = None, *, worker_id: str | None = None,
             lease_version: int | None = None) -> bool:
    """Fija el estado final y libera el lease (y con él el carril).

    Con worker_id no toca un trabajo que otro worker ya retomó. True si actualizó.
    """
    with transaction.atomic():
        return _cerco(trabajo_id, worker_id, lease_version).update(
            estado=estado, error=error, worker_id=None, lease_hasta=None, actualizado=Ahora()) == 1


def poner_en_espera(trabajo_id: UUID, *, worker_id: str | None = None,
                    lease_version: int | None = None) -> datetime | None:
    """Suma un intento, libera el carril y devuelve cuándo vuelve a estar disponible.

    Espera = min(30·2^(intentos−1), 600) s con los intentos ya sumados; en el SET,
    `intentos` es el valor anterior, de ahí 2^intentos. None si no actualizó nada
    (id desconocido o, con worker_id, trabajo que ya no es suyo).
    """
    propio, args = "", ()
    if worker_id is not None:  # El mismo cerco que `_cerco`.
        propio = " and worker_id = %s and estado = any(%s) and lease_hasta > clock_timestamp()"
        args = (worker_id, list(ACTIVOS))
        if lease_version is not None:
            propio, args = propio + " and lease_version = %s", (*args, lease_version)
    with transaction.atomic():
        # Literal: el ORM no trae `make_interval` ni `update … returning`, que da la hora sin releer la fila.
        f = filas("update trabajo set estado = 'en_espera', intentos = intentos + 1,"
                  " disponible_desde = now()"
                  " + make_interval(secs => least(30 * power(2, intentos), 600)),"
                  " worker_id = null, lease_hasta = null, actualizado = now()"
                  " where id = %s" + propio + " returning disponible_desde", (trabajo_id, *args))
    return f[0]["disponible_desde"] if f else None


def listar(asignatura_id: UUID) -> list[Trabajo]:
    from app.nucleo.models import Trabajo as Fila
    return [_trabajo(f) for f in Fila.objects.filter(asignatura_id=asignatura_id).order_by("creado", "id").values()]
