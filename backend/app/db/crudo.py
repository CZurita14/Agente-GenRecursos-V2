"""SQL crudo sobre las conexiones de Django (ver `app.db.conexion` para el diseño del puente).

- `filas(sql, params)`: una consulta en autocommit sobre el alias `default`, como lista de diccionarios.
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
from contextlib import closing, contextmanager

import psycopg

from app.db.conexion import ALIAS_CANDADOS, ALIAS_INDEPENDIENTE, conectar, prestar


def filas(sql, params=None) -> list[dict]:
    with closing(conectar()) as conn:
        conn.autocommit = True
        return conn.execute(sql, params).fetchall()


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
