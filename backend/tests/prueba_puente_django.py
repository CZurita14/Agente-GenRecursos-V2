"""Puente de conexión (Tarea 6): el SQL de siempre sobre las conexiones que administra Django."""
import uuid
from contextlib import closing

import psycopg
import pytest
from django.db import connections
from pydantic import SecretStr

from app.config import Ajustes
from app.control.servicio import ControlAcceso
from app.db.conexion import conectar


class _Compartida:
    """La misma conexión para todos (como una conexión de un pool compartido); `close()` no la cierra."""

    def __init__(self, conn):
        self._conn = conn

    def __getattr__(self, nombre):
        return getattr(self._conn, nombre)

    def __setattr__(self, nombre, valor):
        if nombre == "_conn":
            object.__setattr__(self, nombre, valor)
        else:
            setattr(self._conn, nombre, valor)

    def close(self):
        pass


def _timeout(c) -> str:
    return c.execute("show statement_timeout").fetchone()["statement_timeout"]


def test_timeout_no_se_filtra_a_la_siguiente_solicitud(conn):
    # La bitácora de accesos no deja su statement_timeout en la conexión que usó.
    config = Ajustes(_env_file=None, database_url="no-usar", llm_base_url="http://no-usar/v1", llm_model="m",
                     auth_secreto=SecretStr("s" * 32))
    ControlAcceso(lambda: _Compartida(conn), config).registrar("10.0.0.1", None, "salud", "GET", 200, 5)
    assert conn.execute("select count(*) n from acceso_api").fetchone()["n"] == 1
    assert _timeout(conn) == "0"

    # Y la conexión que vuelve al pool de Django no lleva el ajuste a la siguiente solicitud.
    pool = connections["default"].pool
    with closing(conectar()) as c:
        pid = c.info.backend_pid
        c.execute("set statement_timeout to '3s'")
    prestamos = [conectar() for _ in range(pool.get_stats().get("pool_available", 0))]
    try:
        assert pid in {p.info.backend_pid for p in prestamos}
        assert {_timeout(p) for p in prestamos} == {"0"}
    finally:
        for p in prestamos:
            p.close()


def test_llamada_llm_queda_registrada_si_el_trabajo_falla(conn):
    import worker
    from app.db.crudo import independiente

    marca = f"prueba-{uuid.uuid4().hex[:8]}"
    datos = dict(trabajo_id=None, asignatura_id=None, rol="worker", tokens_entrada=3, tokens_salida=2,
                 segundos=0.5, ok=False, modelo=marca)
    try:
        with pytest.raises(RuntimeError), conn.transaction():
            conn.execute("insert into llamada_llm (rol,tokens_entrada,tokens_salida,segundos,ok,modelo) "
                         "values ('worker',1,1,0,true,%s)", (marca,))
            worker.registrar_llamada_aparte(datos)
            raise RuntimeError("el trabajo falla")
        # Lo del trabajo se deshizo; la bitácora, escrita por la conexión independiente, sigue ahí.
        assert conn.execute("select count(*) n from llamada_llm where modelo=%s", (marca,)).fetchone()["n"] == 0
        with independiente() as c:
            fila = c.execute("select tokens_entrada, ok from llamada_llm where modelo=%s", (marca,)).fetchall()
        assert fila == [{"tokens_entrada": 3, "ok": False}]
    finally:
        with independiente() as c:
            c.execute("delete from llamada_llm where modelo=%s", (marca,))


def test_jsonb_llega_como_lista(bd_django):
    with closing(conectar()) as c:
        assert c.info.dbname == connections["default"].settings_dict["NAME"]
        assert c.execute("select '[1, 2]'::jsonb v").fetchone()["v"] == [1, 2]
        assert c.execute("""select '{"a": [1]}'::jsonb v""").fetchone()["v"] == {"a": [1]}
    # El ORM conserva sus loaders: JSONField espera el texto.
    try:
        with connections["default"].cursor() as cur:
            cur.execute("select '[1, 2]'::jsonb")
            assert cur.fetchone()[0] == "[1, 2]"
    finally:
        connections["default"].close()


def test_errores_de_base_conservan_psycopg(bd_django, conn):
    assert conn.info.dbname == connections["default"].settings_dict["NAME"]
    conn.execute("create table unico (x int primary key)")
    conn.execute("insert into unico values (1)")
    with pytest.raises(psycopg.errors.UniqueViolation) as error:
        conn.execute("insert into unico values (1)")
    assert isinstance(error.value, psycopg.Error)
    with pytest.raises(psycopg.errors.UniqueViolation), conn.transaction():
        conn.execute("insert into unico values (1)")
