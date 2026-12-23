"""Conexión a PostgreSQL: el SQL de siempre sobre las conexiones que administra Django.

`conectar()` conserva su firma y su comportamiento (una conexión psycopg como la de `psycopg.connect`: sin
autocommit hasta que el llamador lo fija, con `dict_row` y `jsonb` como listas y diccionarios), pero la conexión sale del pool de Django para el alias `default`:
la misma base, los mismos settings y el mismo pool que usa el ORM.

Desde la Tarea 12f ningún servicio de producción pide `conectar()`: el dominio va por el ORM (`app.db.crudo.filas` para
el SQL literal) y de aquí salen solo los préstamos de `crudo.independiente` y `crudo.candado`. Queda para las pruebas
(el fixture `conn`) y para `Contenedor.conexion`, que retira la Tarea 13.

Cómo funciona y por qué es seguro en hilos
------------------------------------------
- Cada llamada crea su propio `DatabaseWrapper` de Django (`connections.create_connection`), fuera del
  registro por hilo de `django.db.connections`, y le pide una conexión al pool de psycopg de Django
  (`ensure_connection` → `pool.getconn()`). El pool es seguro en hilos y nunca entrega la misma conexión
  dos veces: dos llamadas, del mismo hilo o de hilos distintos, reciben siempre conexiones distintas.
  Así FastAPI (que mueve una solicitud entre hilos del threadpool) y
  las pruebas de concurrencia (`nueva_conexion`) se comportan igual que con `psycopg.connect`.
- No se presta la conexión por hilo del ORM (`connections["default"]`): el código existente fija
  `autocommit = True` y abre `conn.transaction()` por su cuenta, algo incompatible con un `atomic()` de
  Django abierto en esa misma conexión. Por eso `conectar()` se niega a correr dentro de un `atomic()`
  del hilo: la conexión del puente sería otra y sus escrituras quedarían fuera de esa transacción (y
  podría esperar un candado que el propio `atomic()` retiene).
- El préstamo es una `ConexionDjango`: delega todo en la conexión psycopg y solo cambia `close()`, que
  la devuelve al pool de Django en vez de cerrarla, después del mismo `reset` que hacía
  `PoolConexiones` y algo más, porque ahora la conexión vuelve a un pool compartido con el ORM:
  `rollback` de cualquier transacción abierta, `autocommit = True` y `reset` de `statement_timeout`,
  `lock_timeout` y `search_path`, y la liberación de los candados de sesión (`pg_advisory_unlock_all`).
  Si el `reset` falla, la conexión se cierra y el pool la descarta. Entre dos préstamos no queda ninguna
  transacción abierta ni ningún ajuste de sesión.
- Los cursores del puente son `psycopg.Cursor` con `dict_row` y con los loaders de psycopg para `jsonb`,
  `inet`, `cidr` y `timestamptz`, registrados en el mapa de adaptadores del cursor (una copia): la
  conexión conserva los de Django (`jsonb` como texto para `JSONField`), así que el ORM no cambia.
- Los errores siguen siendo de psycopg (`psycopg.errors.UniqueViolation`, `psycopg.OperationalError`):
  el SQL corre directo sobre la conexión psycopg, sin el envoltorio de errores de Django.

Alias: `default` (este módulo; el mismo pool que el ORM), `independiente` (bitácoras, `crudo.independiente`)
y `candados` (candados de sesión retenidos mientras se usan otras conexiones, `crudo.candado`). Cada uno
tiene su pool: quien retiene un candado no deja sin conexión ni a `default` ni a las bitácoras.

`url` se acepta por compatibilidad y se ignora: la base es la de `DATABASES["default"]`, que lee la misma
variable `DATABASE_URL` que `app.config`.
"""
import logging
import os
import queue
import threading
import weakref

import psycopg
from psycopg.pq import Format, TransactionStatus
from psycopg.rows import dict_row

log = logging.getLogger(__name__)

ALIAS_DEFAULT = "default"
ALIAS_INDEPENDIENTE = "independiente"
ALIAS_CANDADOS = "candados"

# Tipos cuyos loaders cambia Django en sus conexiones y que el puente devuelve a los de psycopg.
_TIPOS_PSYCOPG = ("jsonb", "json", "inet", "cidr", "timestamptz")
# La zona se fija explícita y no con `reset timezone`: este volvería al valor del servidor, y con el pool
# Django solo pone la suya (TIME_ZONE="UTC") al crear la conexión física.
_RESET = ("reset statement_timeout; reset lock_timeout; reset search_path; set time zone 'UTC'; "
          "select pg_advisory_unlock_all()")

_candado_django = threading.Lock()


def asegurar_django() -> None:
    """`django.setup()` una sola vez, también en el worker y en la API FastAPI (que no pasan por manage.py)."""
    from django.apps import apps
    if apps.ready:
        return
    with _candado_django:
        if not apps.ready:
            import django
            os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
            django.setup()


def _restaurar_loaders(cursor: psycopg.Cursor) -> None:
    globales = psycopg.adapters
    for nombre in _TIPOS_PSYCOPG:
        info = globales.types.get(nombre)
        if info is None:
            continue
        for formato in (Format.TEXT, Format.BINARY):
            loader = globales.get_loader(info.oid, formato)
            if loader is not None:
                cursor.adapters.register_loader(info.oid, loader)


class ConexionDjango:
    """Conexión psycopg prestada por el pool de Django; `close()` la devuelve limpia una sola vez."""

    __slots__ = ("_envoltura", "_conn", "_row_factory", "_extra", "_fin", "__weakref__")

    def __init__(self, envoltura, conn: psycopg.Connection):
        object.__setattr__(self, "_envoltura", envoltura)
        object.__setattr__(self, "_conn", conn)
        object.__setattr__(self, "_row_factory", dict_row)
        object.__setattr__(self, "_extra", {})
        # Una conexión olvidada sin `close()` vuelve igual al pool: si no, el pool perdería ese cupo para siempre.
        # El finalizador solo la encola (ver `_encolar_olvidada`).
        fin = weakref.finalize(self, _encolar_olvidada, envoltura, conn)
        fin.atexit = False
        object.__setattr__(self, "_fin", fin)

    # --- Delegación ---------------------------------------------------------------------------

    def _crudo(self) -> psycopg.Connection:
        conn = object.__getattribute__(self, "_conn")
        if conn is None:
            raise psycopg.InterfaceError("la conexión ya fue devuelta al pool")
        return conn

    def __getattr__(self, nombre):
        extra = object.__getattribute__(self, "_extra")
        if nombre in extra:
            return extra[nombre]
        return getattr(self._crudo(), nombre)

    def __setattr__(self, nombre, valor):
        if nombre == "row_factory":
            object.__setattr__(self, "_row_factory", valor)
        elif hasattr(psycopg.Connection, nombre):
            setattr(self._crudo(), nombre, valor)
        else:
            # Atributos propios del llamador (p. ej. `_esquema` en las pruebas): no viajan al pool.
            object.__getattribute__(self, "_extra")[nombre] = valor

    @property
    def row_factory(self):
        return object.__getattribute__(self, "_row_factory")

    @property
    def closed(self) -> bool:
        conn = object.__getattribute__(self, "_conn")
        return conn is None or conn.closed

    # --- Cursores con dict_row y los loaders de psycopg ------------------------------------------

    def cursor(self, name: str = "", *, binary: bool = False, row_factory=None, scrollable=None,
               withhold: bool = False):
        conn = self._crudo()
        fabrica = row_factory or self.row_factory
        if name:
            cur = psycopg.ServerCursor(conn, name, row_factory=fabrica, scrollable=scrollable,
                                       withhold=withhold)
        else:
            cur = psycopg.Cursor(conn, row_factory=fabrica)
        _restaurar_loaders(cur)
        if binary:
            cur.format = Format.BINARY
        return cur

    def execute(self, query, params=None, *, prepare: bool | None = None, binary: bool = False):
        return self.cursor(binary=binary).execute(query, params, prepare=prepare)

    # --- Ciclo de vida ------------------------------------------------------------------------

    def close(self) -> None:
        conn = object.__getattribute__(self, "_conn")
        if conn is None:
            return
        object.__setattr__(self, "_conn", None)
        fin = object.__getattribute__(self, "_fin")
        fin.detach()
        _devolver(object.__getattribute__(self, "_envoltura"), conn)

    def __enter__(self):
        return self

    def __exit__(self, tipo, valor, traza):
        # Igual que `psycopg.Connection.__exit__`: confirma o deshace y después cierra (aquí, devuelve). Aunque
        # la conexión psycopg esté rota o cerrada, `close()` corre igual: libera el cupo del pool.
        conn = object.__getattribute__(self, "_conn")
        try:
            if conn is not None and not conn.closed:
                if tipo is None:
                    conn.commit()
                else:
                    try:
                        conn.rollback()
                    except Exception as error:  # noqa: BLE001 - no tapar la excepción original
                        log.warning("rollback fallido al salir del bloque (%s)", type(error).__name__)
        finally:
            self.close()  # Idempotente.

    def __repr__(self) -> str:
        conn = object.__getattribute__(self, "_conn")
        return f"<ConexionDjango {object.__getattribute__(self, '_envoltura').alias} {conn!r}>"


def _devolver(envoltura, conn: psycopg.Connection) -> None:
    """Deja la conexión como la entregó el pool (sin transacción ni ajustes de sesión) y se la devuelve."""
    try:
        if not conn.closed and not conn.broken:
            estado = conn.info.transaction_status
            if estado in (TransactionStatus.INTRANS, TransactionStatus.INERROR):
                conn.rollback()
            elif estado != TransactionStatus.IDLE:
                raise psycopg.InterfaceError("conexión ocupada al devolverla")
            conn.autocommit = True
            with psycopg.Cursor(conn) as cur:
                cur.execute(_RESET)
    except Exception as error:  # noqa: BLE001 - una conexión que no se pudo limpiar no vuelve a usarse
        log.warning("conexión descartada al devolverla (%s)", type(error).__name__)
        conn.close()
    try:
        # `_close()` y no `close()`: la devolución puede ocurrir en otro hilo o desde el recolector, y el
        # envoltorio es solo de este préstamo (nunca tuvo un atomic ni está en el registro por hilo).
        envoltura._close()
    except Exception as error:  # noqa: BLE001
        log.warning("no se pudo devolver la conexión al pool (%s)", type(error).__name__)
    finally:
        envoltura.connection = None


# --- Conexiones olvidadas sin close() ----------------------------------------------------------------
# El finalizador corre en el hilo que dispara el recolector, que puede estar dentro de psycopg_pool con su
# `_lock` (no reentrante) tomado: devolver ahí la conexión (`putconn`) podría bloquear ese hilo para siempre.
# Por eso el finalizador solo encola en una `SimpleQueue` (su `put` es reentrante, apta para finalizadores)
# y un hilo daemon propio hace el reset y el `putconn` sin ningún candado tomado. Se eligió el hilo y no
# vaciar la cola en el próximo `prestar()`: si el pool se agotó por conexiones olvidadas, los que ya
# esperan dentro de `getconn` nunca llegarían a vaciarla y esperarían hasta el timeout.
_OLVIDADAS: queue.SimpleQueue = queue.SimpleQueue()
_hilo_olvidadas: threading.Thread | None = None
_candado_hilo = threading.Lock()


def _encolar_olvidada(envoltura, conn) -> None:
    _OLVIDADAS.put((envoltura, conn))


def _devolver_olvidadas() -> None:
    while True:
        envoltura, conn = _OLVIDADAS.get()
        log.warning("conexión del puente sin close(); se devuelve al pool")
        try:
            _devolver(envoltura, conn)
        except Exception as error:  # noqa: BLE001 - el hilo no debe morir
            log.warning("no se pudo devolver una conexión olvidada (%s)", type(error).__name__)


def _asegurar_hilo_olvidadas() -> None:
    global _hilo_olvidadas
    if _hilo_olvidadas is not None:
        return
    with _candado_hilo:
        if _hilo_olvidadas is None:
            hilo = threading.Thread(target=_devolver_olvidadas, name="puente-olvidadas", daemon=True)
            hilo.start()
            _hilo_olvidadas = hilo


def _sin_atomic_abierto() -> None:
    from django.db import connections
    if connections[ALIAS_DEFAULT].in_atomic_block:
        raise RuntimeError("El SQL del puente no puede correr dentro de transaction.atomic(): usaría otra "
                           "conexión y quedaría fuera de esa transacción.")


def prestar(alias: str = ALIAS_DEFAULT, *, autocommit: bool = False) -> ConexionDjango:
    """Conexión exclusiva del pool de Django para `alias`, con `dict_row`.

    Sin `autocommit`, como `psycopg.connect`: el código existente lo fija él mismo (`conn.autocommit =
    True`) y una transacción que no se confirma se deshace al devolverla, igual que al cerrar antes.
    """
    asegurar_django()
    _asegurar_hilo_olvidadas()
    from django.db import Error as ErrorDjango
    from django.db import connections

    if alias == ALIAS_DEFAULT:
        # `independiente` existe justamente para escribir fuera de la transacción de quien llama.
        _sin_atomic_abierto()
    envoltura = connections.create_connection(alias)
    try:
        envoltura.ensure_connection()
    except ErrorDjango as error:
        # Los llamadores esperan errores de psycopg (p. ej. 503 ante `psycopg.Error`), no los de Django.
        if isinstance(error.__cause__, psycopg.Error):
            raise error.__cause__ from None
        raise
    conn = envoltura.connection
    conn.autocommit = autocommit
    return ConexionDjango(envoltura, conn)


def conectar(url: str | None = None) -> ConexionDjango:
    return prestar(ALIAS_DEFAULT)


__all__ = ["ConexionDjango", "asegurar_django", "conectar", "prestar"]
