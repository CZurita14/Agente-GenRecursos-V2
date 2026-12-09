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


def test_bitacora_sigue_con_dos_lotes_en_curso(bd_django, monkeypatch):
    """Hallazgo de seguridad: los candados de dos lotes en curso no dejan sin conexión a las bitácoras."""
    import threading
    import time

    from starlette.testclient import TestClient

    import worker
    from app.api.aplicacion import crear_app
    from app.db.crudo import independiente

    marca = f"prueba-{uuid.uuid4().hex[:8]}"
    config = Ajustes(_env_file=None, database_url="no-usar", llm_base_url="http://no-usar/v1", llm_model="m",
                     auth_secreto=SecretStr("s" * 32))
    app = crear_app(config)  # Sin fábrica inyectada: el cableado de producción.
    dentro, soltar = threading.Barrier(3, timeout=20), threading.Event()
    errores = []

    def lote_retenido(*_):
        dentro.wait()  # Los dos lotes tienen su candado tomado.
        soltar.wait(60)
        return {"herramientas": [], "costo_usd": 0}

    def preparar(aid):
        try:
            app.state.momentos.preparar_parcial(aid, "docente@uti.edu.ec", 1)
        except Exception as error:  # pragma: no cover - solo para reportar
            errores.append(error)

    monkeypatch.setattr("app.momentos.servicio.exigir_acceso", lambda *a, **k: ({}, "editor"))
    with TestClient(app):  # La vida de la app crea los servicios.
        monkeypatch.setattr(app.state.momentos, "lote_parcial", lote_retenido)
        hilos = [threading.Thread(target=preparar, args=(str(uuid.uuid4()),)) for _ in range(2)]
        try:
            for h in hilos:
                h.start()
            dentro.wait()
            inicio = time.monotonic()
            for _ in range(3):
                worker.registrar_llamada_aparte(dict(trabajo_id=None, asignatura_id=None, rol="worker",
                                                     tokens_entrada=1, tokens_salida=1, segundos=0, ok=True,
                                                     modelo=marca))
                app.state.control.registrar("10.0.0.2", None, marca, "GET", 200, 1)
            with independiente() as c:
                llamadas = c.execute("select count(*) n from llamada_llm where modelo=%s", (marca,)).fetchone()["n"]
                accesos = c.execute("select count(*) n from acceso_api where operacion=%s", (marca,)).fetchone()["n"]
            assert (llamadas, accesos) == (3, 3)
            assert time.monotonic() - inicio < 10  # Sin esperar a que terminen los lotes.
        finally:
            soltar.set()
            for h in hilos:
                h.join(60)
            with independiente() as c:
                c.execute("delete from llamada_llm where modelo=%s", (marca,))
                c.execute("delete from acceso_api where operacion=%s", (marca,))
    assert errores == []


def test_muchos_preparar_a_la_vez_no_se_bloquean(bd_django, monkeypatch):
    """Hallazgo de seguridad: más «Preparar» simultáneos que cupos de `default` terminan (o dan 409), sin colgarse."""
    import threading
    import time
    from concurrent.futures import ThreadPoolExecutor

    from starlette.testclient import TestClient

    from app.api.aplicacion import crear_app
    from app.errores import ErrorDominio

    n = connections["default"].settings_dict["OPTIONS"]["pool"]["max_size"] + 2
    config = Ajustes(_env_file=None, database_url="no-usar", llm_base_url="http://no-usar/v1", llm_model="m",
                     auth_secreto=SecretStr("s" * 32))
    app = crear_app(config)  # Cableado de producción: candado por el alias `candados`.
    salida = threading.Barrier(n, timeout=10)

    def lote_que_usa_la_base(*_):
        # Como el lote real: pide conexiones de `default` mientras el candado sigue tomado.
        with closing(app.state.conexion()) as c:
            c.autocommit = True
            c.execute("select pg_sleep(0.3)")
        return {"herramientas": [], "costo_usd": 0}

    def preparar(aid):
        try:
            salida.wait()
        except threading.BrokenBarrierError:
            pass
        try:
            return app.state.momentos.preparar_parcial(aid, "docente@uti.edu.ec", 1)
        except ErrorDominio as error:
            return error.codigo

    monkeypatch.setattr("app.momentos.servicio.exigir_acceso", lambda *a, **k: ({}, "editor"))
    with TestClient(app):
        monkeypatch.setattr(app.state.momentos, "lote_parcial", lote_que_usa_la_base)
        inicio = time.monotonic()
        with ThreadPoolExecutor(max_workers=n) as hilos:
            futuros = [hilos.submit(preparar, str(uuid.uuid4())) for _ in range(n)]
            resultados = [f.result(timeout=30) for f in futuros]
        assert time.monotonic() - inicio < 30
    completos = [r for r in resultados if isinstance(r, dict)]
    assert completos and all(r == {"trabajos": [], "costo_usd": 0} for r in completos)
    assert all(r == 409 for r in resultados if not isinstance(r, dict))


def test_lector_no_toma_el_candado_del_lote(conn, silabo):
    """Hallazgo de seguridad: un lector recibe 403 antes de ocupar una conexión de candados."""
    from psycopg.types.json import Jsonb

    from app.errores import ErrorDominio
    from app.momentos.servicio import ServicioMomentos
    from tests.acceso import dar_acceso

    aid = conn.execute("insert into asignatura (dueno, codigo_pf, version_silabo, agente, silabo) values "
                       "('docente@uti.edu.ec', 'PF-LECTOR', 'v1', 'general', %s) returning id",
                       (Jsonb(silabo.model_dump(mode="json")),)).fetchone()["id"]
    dar_acceso(conn, aid, "lector@uti.edu.ec", "lector")
    candados = []
    momentos = ServicioMomentos(lambda: _Compartida(conn), recursos=None,
                                candado=lambda: candados.append(1) or closing(_Compartida(conn)))
    with pytest.raises(ErrorDominio) as error:
        momentos.preparar_parcial(aid, "lector@uti.edu.ec", 1)
    assert error.value.codigo == 403
    assert candados == []
    assert conn.execute("select count(*) n from pg_locks where locktype='advisory'").fetchone()["n"] == 0
