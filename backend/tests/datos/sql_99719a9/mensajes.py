"""`guardar` y `leer` de `agentes/mensajes.py` en `99719a9`."""
from typing import Any
from uuid import UUID

import psycopg
from psycopg.types.json import Jsonb

from app.agentes.mensajes import _TIPOS, M, Mensaje


def guardar(conn: psycopg.Connection, m: Mensaje) -> None:
    conn.execute(
        "insert into mensaje (trabajo_id, asignatura_id, tipo, cuerpo) values (%s, %s, %s, %s)",
        (m.trabajo_id, m.asignatura_id, type(m).__name__, Jsonb(m.model_dump(mode="json"))),
    )


def leer(conn: psycopg.Connection, trabajo_id: UUID, tipo: type[M] | None = None) -> list[Mensaje]:
    """Mensajes del trabajo en orden de `id`, reconstruidos con su clase."""
    sql = "select tipo, cuerpo from mensaje where trabajo_id = %s"
    params: list[Any] = [trabajo_id]
    if tipo is not None:
        sql += " and tipo = %s"
        params.append(tipo.__name__)
    filas = conn.execute(sql + " order by id", params).fetchall()
    return [_TIPOS[f["tipo"]].model_validate(f["cuerpo"]) for f in filas]
