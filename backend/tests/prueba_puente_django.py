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
    ControlAcceso(config, bitacora=lambda: closing(_Compartida(conn))).registrar("10.0.0.1", None, "salud", "GET", 200, 5)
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


def test_zona_horaria_no_se_filtra_a_la_siguiente_solicitud(conn):
    # Con el pool de Django la zona solo se fija al crear la conexión física: el puente la repone al devolverla.
    pool = connections["default"].pool
    with closing(conectar()) as c:
        pid = c.info.backend_pid
        c.autocommit = True  # Fuera de una transacción: el rollback al devolverla no la desharía.
        c.execute("set time zone 'America/Guayaquil'")
    prestamos = [conectar() for _ in range(pool.get_stats().get("pool_available", 0))]
    try:
        assert pid in {p.info.backend_pid for p in prestamos}
        assert {p.execute("show timezone").fetchone()["TimeZone"] for p in prestamos} == {"UTC"}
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


def test_errores_de_base_conservan_psycopg(bd_django, conn, monkeypatch):
    assert conn.info.dbname == connections["default"].settings_dict["NAME"]
    conn.execute("create table unico (x int primary key)")
    conn.execute("insert into unico values (1)")
    with pytest.raises(psycopg.errors.UniqueViolation) as error:
        conn.execute("insert into unico values (1)")
    assert isinstance(error.value, psycopg.Error)
    with pytest.raises(psycopg.errors.UniqueViolation), conn.transaction():
        conn.execute("insert into unico values (1)")

    # Si el pool de Django no entrega conexión, Django envuelve el error (django.db.OperationalError); el
    # puente lo desenvuelve y la API responde su 503 de base caída, no un 500.
    from psycopg_pool import PoolTimeout
    from starlette.testclient import TestClient

    from app.api.aplicacion import crear_app

    def sin_conexion(*_, **__):
        raise PoolTimeout("pool agotado (prueba)")

    with closing(conectar()) as c:
        c.autocommit = True
        ultimo = c.execute("select coalesce(max(id), 0) m from acceso_api").fetchone()["m"]
    config = Ajustes(_env_file=None, database_url="no-usar", llm_base_url="http://no-usar/v1", llm_model="m",
                     auth_secreto=SecretStr("s" * 32))
    try:
        with TestClient(crear_app(config)) as cliente:
            monkeypatch.setattr(connections["default"].pool, "getconn", sin_conexion)
            with pytest.raises(PoolTimeout):
                conectar()
            r = cliente.get("/asignaturas")
            monkeypatch.undo()
        assert r.status_code == 503
        assert r.json() == {"detail": "Servicio temporalmente no disponible"}
    finally:
        with closing(conectar()) as c:  # La bitácora del 503 (por `independiente`) no queda en la base.
            c.autocommit = True
            c.execute("delete from acceso_api where id > %s", (ultimo,))


def test_el_puente_no_corre_dentro_de_un_atomic(bd_django):
    from django.db import transaction
    try:
        with transaction.atomic(), pytest.raises(RuntimeError, match="atomic"):
            conectar()
    finally:
        connections["default"].close()


def _en_uso(alias="default") -> int:
    estadisticas = connections[alias].pool.get_stats()
    return estadisticas["pool_size"] - estadisticas["pool_available"]


def test_conexion_rota_dentro_de_un_with_libera_su_cupo(bd_django):
    import time

    with closing(conectar()):
        pass  # Abre el pool.
    antes, malas = _en_uso(), connections["default"].pool.get_stats().get("returns_bad", 0)
    with pytest.raises(psycopg.OperationalError):
        with conectar() as c:
            c.autocommit = True
            assert _en_uso() == antes + 1
            c.execute("select pg_terminate_backend(pg_backend_pid())")
    # El pool recibió la conexión rota (la descarta y repone otra en segundo plano).
    assert connections["default"].pool.get_stats().get("returns_bad", 0) == malas + 1
    limite = time.monotonic() + 5
    while _en_uso() != antes and time.monotonic() < limite:
        time.sleep(0.05)
    assert _en_uso() == antes


def test_conexion_olvidada_vuelve_al_pool_fuera_del_hilo_del_recolector(bd_django, monkeypatch, caplog):
    import gc
    import logging
    import threading
    import time

    from psycopg_pool import ConnectionPool

    hilos = []
    original = ConnectionPool.putconn

    def anotar(pool, conn):
        hilos.append(threading.current_thread())
        return original(pool, conn)

    monkeypatch.setattr(ConnectionPool, "putconn", anotar)
    with closing(conectar()):
        pass
    hilos.clear()
    antes = _en_uso()
    c = conectar()
    c.autocommit = True
    c.execute("set statement_timeout to '3s'")
    with caplog.at_level(logging.WARNING, logger="app.db.conexion"):
        del c
        gc.collect()
        limite = time.monotonic() + 5
        while _en_uso() != antes and time.monotonic() < limite:
            time.sleep(0.05)
    assert _en_uso() == antes
    assert hilos and threading.main_thread() not in hilos  # Nunca en el hilo que disparó el recolector.
    assert "sin close()" in caplog.text


def test_acceso_previo_al_candado_no_espera_para_siempre(conn, silabo):
    """La comprobación de permiso de «Preparar» tiene lock_timeout: no queda colgada tras un bloqueo de fila."""
    import threading

    from psycopg.types.json import Jsonb

    from app.momentos.servicio import ServicioMomentos

    aid = conn.execute("insert into asignatura (dueno, codigo_pf, version_silabo, agente, silabo) values "
                       "('docente@uti.edu.ec', 'PF-BLOQUEO', 'v1', 'general', %s) returning id",
                       (Jsonb(silabo.model_dump(mode="json")),)).fetchone()["id"]
    momentos = ServicioMomentos(recursos=None, candado=lambda: pytest.fail("no debe tomarlo"))
    resultado = []

    def preparar():
        try:
            momentos.preparar_parcial(aid, "docente@uti.edu.ec", 1)
        except Exception as error:  # noqa: BLE001 - se examina abajo
            resultado.append(error)

    with conn.transaction():
        conn.execute("select id from asignatura where id=%s for update", (aid,))
        hilo = threading.Thread(target=preparar, daemon=True)
        hilo.start()
        hilo.join(8)
        colgado = hilo.is_alive()
    hilo.join(8)
    assert not colgado
    assert len(resultado) == 1 and isinstance(resultado[0], psycopg.errors.LockNotAvailable)


def _sin_permiso(*_, **__):
    """Sustituto de `exigir_acceso_orm`: el permiso siempre alcanza, pero ocupa la conexión del ORM.

    Corre dentro del `acceso_orm` real (su `atomic()` y su `lock_timeout`) y hace una consulta, así que el hilo
    toma un cupo de `default` como el permiso de verdad. Si `preparar_parcial` o `plan_evaluacion` no lo
    devolvieran (`_soltar_orm`) antes del candado o del puente, cada hilo retendría dos cupos.
    """
    from django.db import connection

    from app.nucleo.models import Asignatura

    with connection.cursor() as cur:
        cur.execute("select 1")
    return Asignatura(), "editor"


_PERMISO = "app.asignaturas.servicio.exigir_acceso_orm"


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

    monkeypatch.setattr(_PERMISO, _sin_permiso)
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

    monkeypatch.setattr(_PERMISO, _sin_permiso)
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
    momentos = ServicioMomentos(recursos=None,
                                candado=lambda: candados.append(1) or closing(_Compartida(conn)))
    with pytest.raises(ErrorDominio) as error:
        momentos.preparar_parcial(aid, "lector@uti.edu.ec", 1)
    assert error.value.codigo == 403
    assert candados == []
    assert conn.execute("select count(*) n from pg_locks where locktype='advisory'").fetchone()["n"] == 0


def test_plan_evaluacion_no_pide_el_puente(conn, datos, monkeypatch):
    """Tras la 12c, el plan (permiso, clasificación encolada y pesos) va entero por la conexión del ORM del hilo:
    nunca pide una segunda conexión de `default` al puente, así que un hilo ocupa un solo cupo (Tarea 6)."""
    from django.db import connection
    from psycopg.types.json import Jsonb

    from app.momentos.servicio import ServicioMomentos
    from app.silabo.modelo import SilaboUTI

    sesion = datos["momentos"][0]["sesiones"][0]  # Una columna sin rótulo: el plan encola la clasificación.
    sesion["docente"]["texto"] = "Mesa redonda con invitados del sector productivo."
    silabo = SilaboUTI.model_validate(datos)
    aid = conn.execute("insert into asignatura (dueno, codigo_pf, version_silabo, agente, silabo) values "
                       "('docente@uti.edu.ec', 'PF-PLAN', 'v1', 'general', %s) returning id",
                       (Jsonb(silabo.model_dump(mode="json")),)).fetchone()["id"]
    monkeypatch.setattr("app.db.conexion.conectar", lambda *a, **k: pytest.fail("no debe pedir el puente"))
    try:
        plan = ServicioMomentos(recursos=None).plan_evaluacion(aid, "docente@uti.edu.ec")
    finally:
        connection.close()
    assert plan["rol"] == "dueno"
    assert plan["clasificacion_ia"] == "en_curso"
    assert conn.execute("select count(*) n from trabajo where asignatura_id=%s and tipo='clasificacion'",
                        (aid,)).fetchone()["n"] == 1


def test_soltar_orm_dentro_de_un_atomic_falla(bd_django):
    """Dentro de un `atomic()` no puede devolver la conexión: lo dice en vez de retenerla en silencio."""
    from django.db import connection, transaction

    from app.momentos.servicio import _soltar_orm

    try:
        with transaction.atomic():
            with connection.cursor() as cur:
                cur.execute("select 1")
            with pytest.raises(RuntimeError, match="atomic"):
                _soltar_orm()
            assert connection.connection is not None
        _soltar_orm()
        assert connection.connection is None
    finally:
        connection.close()
