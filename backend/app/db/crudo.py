"""SQL crudo sobre las conexiones de Django (ver `app.db.conexion` para el diseño del puente).

- `filas(sql, params)`: SQL literal sobre la conexión del ORM del hilo (alias `default`), como lista de
  diccionarios. Es para lo que el ORM no expresa igual (un `UPDATE … RETURNING`, un upsert con condición o
  un agregado): fuera de un `atomic()` corre en autocommit; dentro, en la misma transacción, igual que el
  resto del ORM. Sin filas que devolver (sin `RETURNING`), da `[]`. Los tipos llegan con los loaders de Django:
  `jsonb` como texto (no se piden columnas `jsonb` por aquí) y `timestamptz` en UTC. La conexión queda con el
  hilo: en una solicitud de Django la cierra `request_finished` y en el worker, `trabajar_uno`; fuera de esos
  ciclos (las rutas y el middleware de FastAPI, y `control.ip` y `control.registrar` en el ejecutor de `LimiteJSON`) quien llama la devuelve
  al pool con `con_orm` o `_soltando_orm`.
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

import psycopg

from app.db.conexion import ALIAS_CANDADOS, ALIAS_INDEPENDIENTE, prestar


def filas(sql, params=None) -> list[dict]:
    from django.db import connection
    with connection.cursor() as cur:
        cur.execute(sql, params)
        if cur.description is None:
            return []
        nombres = [columna[0] for columna in cur.description]
        return [dict(zip(nombres, fila)) for fila in cur.fetchall()]


def conexion_perdida(error: BaseException) -> bool:
    """¿El error es de una conexión que se cortó (o que no se pudo abrir) y no de la sentencia?

    Un error de sentencia trae el SQLSTATE del servidor (`23505`, `57014`, `55P03`…). Sin SQLSTATE, el error es
    del cliente: conexión cerrada o caída, o el pool sin cupo. La clase 08 y los `57P0x` son cierres del servidor.
    """
    from django.db import InterfaceError, OperationalError
    if isinstance(error, (InterfaceError, OperationalError)):
        error = error.__cause__
    if not isinstance(error, (psycopg.InterfaceError, psycopg.OperationalError)):
        return False
    estado = error.sqlstate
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
