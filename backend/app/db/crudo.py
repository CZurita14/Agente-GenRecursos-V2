"""SQL crudo sobre las conexiones de Django (ver `app.db.conexion` para el diseño del puente).

- `filas(sql, params)`: SQL literal sobre la conexión del ORM del hilo (alias `default`), como lista de
  diccionarios. Es para lo que el ORM no expresa igual (un `UPDATE … RETURNING`, un upsert con condición o
  un agregado): fuera de un `atomic()` corre en autocommit; dentro, en la misma transacción, igual que el
  resto del ORM. Sin filas que devolver (sin `RETURNING`), da `[]`. Los tipos llegan con los loaders de Django:
  `jsonb` como texto (quien pide una columna `jsonb` la decodifica) y `timestamptz` en UTC. La conexión queda con el
  hilo: en una solicitud de Django la cierra `request_finished` y en el worker, `trabajar_uno`; fuera de esos
  ciclos (las rutas y el middleware de FastAPI, y `control.ip` y `control.registrar` en el ejecutor de `LimiteJSON`) quien llama la devuelve
  al pool con `con_orm` o `_soltando_orm`.
- `lectura()`: `atomic()` con 3 s por consulta, para los agregados del panel y del monitor.
- `soltar_orm()`: devuelve al pool la conexión del ORM del hilo, antes de esperar a un servicio externo o un candado.
- `ERRORES_BASE`: los errores de la base que puede ver quien llama, para no importar psycopg fuera de `app/db`. El
  ORM lanza los de Django; las conexiones de `independiente` y `candado`, los de psycopg.
- `independiente()`: conexión psycopg del alias `independiente` (otro pool, autocommit, `dict_row`). Lo que
  se escribe ahí se confirma al instante y sobrevive aunque falle la transacción de quien llama: las
  bitácoras (`llamada_llm`, `auth_registro`, `acceso_api`), que antes tomaban una conexión aparte. Es seguro en hilos por la misma razón que
  `conectar()`: cada llamada recibe su propia conexión del pool. En pruebas, el alias es un espejo
  (`TEST: MIRROR`) de la base de pruebas.
- `candado()`: conexión del alias `candados` (su propio pool, pequeño y con espera corta) para los
  candados de sesión que se retienen mientras se usan otras conexiones (el lote de «Preparar el parcial»).
  Si el pool está lleno, lanza `psycopg_pool.PoolTimeout` en ~1 s: quien llama responde «ocupado».
"""
from collections.abc import Iterator
from contextlib import contextmanager

import django.db
import psycopg
from django.db import transaction

from app.db.conexion import ALIAS_CANDADOS, ALIAS_INDEPENDIENTE, prestar

ERRORES_BASE = (psycopg.Error, django.db.Error)
# Cierres del servidor que psycopg clasifica como `InternalError`: `idle_in_transaction_session_timeout` y
# `transaction_timeout`.
_CIERRES_25 = frozenset({"25P03", "25P04"})


def filas(sql, params=None) -> list[dict]:
    from django.db import connection
    with connection.cursor() as cur:
        cur.execute(sql, params)
        if cur.description is None:
            return []
        nombres = [columna[0] for columna in cur.description]
        return [dict(zip(nombres, fila)) for fila in cur.fetchall()]


@contextmanager
def lectura() -> Iterator[None]:
    """Transacción del ORM con 3 s por consulta. `set local`: el límite muere con ella y no sigue en la conexión."""
    with transaction.atomic():
        filas("set local statement_timeout to '3s'")
        yield


def soltar_orm() -> None:
    """Devuelve al pool la conexión del ORM de este hilo. Solo fuera de un `atomic()`.

    La conexión del ORM queda con el hilo hasta el fin de la solicitud. Quien va a esperar a un servicio externo
    (SGA, IA, SearchAPI) o a tomar otra conexión la suelta antes: si no, unas pocas esperas lentas a la vez agotarían
    `default` y dejarían sin base al resto de la API. Con `CONN_MAX_AGE = 0`, `close()` la devuelve al pool; el ORM
    toma otra al volver a usarse.

    Dentro de un `atomic()` no se puede soltar (cerrarla descartaría lo escrito) y retenerla en silencio
    devolvería el agotamiento del pool: se rechaza.
    """
    from django.db import connection
    if connection.in_atomic_block:
        raise RuntimeError("soltar_orm dentro de atomic(): la conexión del ORM no se puede devolver al pool")
    connection.close()


def conexion_perdida(error: BaseException) -> bool:
    """¿El error es de una conexión que se cortó (o que no se pudo abrir) y no de la sentencia?

    Un error de sentencia trae el SQLSTATE del servidor (`23505`, `57014`, `55P03`…). Sin SQLSTATE, el error es
    del cliente: conexión cerrada o caída, o el pool sin cupo. La clase 08, los `57P0x`, `25P03` y `25P04` son cierres
    del servidor.
    """
    if isinstance(error, django.db.Error):
        error = error.__cause__
    if not isinstance(error, psycopg.Error):
        return False
    estado = error.sqlstate
    if estado in _CIERRES_25:
        return True
    if not isinstance(error, (psycopg.InterfaceError, psycopg.OperationalError)):
        return False
    return estado is None or estado.startswith(("08", "57P0"))


@contextmanager
def independiente() -> Iterator[psycopg.Connection]:
    conn = prestar(ALIAS_INDEPENDIENTE, autocommit=True)
    try:
        yield conn
    finally:
        conn.close()


@contextmanager
def candado() -> Iterator[psycopg.Connection]:
    conn = prestar(ALIAS_CANDADOS, autocommit=True)
    try:
        yield conn
    finally:
        conn.close()
