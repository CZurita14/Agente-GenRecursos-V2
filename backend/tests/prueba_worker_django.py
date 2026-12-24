"""Worker, operación y sondas sobre Django (Tarea 11).

La cola sigue en PostgreSQL con su SQL de siempre: estas pruebas la usan de verdad (sin simular `_TOMAR`,
`renovar_lease` ni `terminar`). El worker usa la conexión del ORM de su hilo, que el fixture `conn` pone en el
esquema de la prueba (`connection_created`); la IA es `cliente_sano` (simulada).
"""
import json
import os
import signal
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from app.agentes.facultades import cargar_perfiles
from app.agentes.orquestador import crear_trabajos
from app.cola.trabajos import renovar_lease, terminar, tomar_siguiente
from app.config import Ajustes
from app.db.conexion import conectar
from tests.prueba_orquestador import asignatura, cliente_sano, solicitud
from tests.prueba_paridad_esquema import django_en  # noqa: F401 - fixture: alias de Django sobre un esquema

RAIZ = Path(__file__).resolve().parents[2]
DESARROLLO = dict(_env_file=None, database_url="postgresql://x", llm_base_url="http://h/v1", llm_model="m",
                  entorno="desarrollo")


@pytest.fixture
def perfiles():
    return cargar_perfiles(RAIZ / "agentes")


def _recursos(conn, trabajo_id) -> int:
    return conn.execute("select count(*) n from recurso where trabajo_id=%s", (trabajo_id,)).fetchone()["n"]


def _en_uso(alias: str = "default") -> int:
    """Conexiones del pool de Django prestadas y no devueltas."""
    from django.db import connections
    estadisticas = connections[alias].pool.get_stats()
    return estadisticas["pool_size"] - estadisticas["pool_available"]


# --- Worker ------------------------------------------------------------------------------------

def test_worker_retoma_trabajo_del_worker_anterior(conn, silabo, perfiles):
    """Un trabajo `generando` cuyo worker murió (lease vencido) termina una sola vez, con un solo recurso."""
    import worker
    from django.db import connections

    aid = asignatura(conn, silabo, perfiles)
    tid = crear_trabajos(solicitud(aid))[0]
    anterior = tomar_siguiente("worker-anterior", 360)  # Lo tomó y murió sin terminarlo.
    assert anterior.id == tid
    conn.execute("update trabajo set lease_hasta = now() - interval '1 s' where id = %s", (tid,))
    config = Ajustes(**DESARROLLO)

    # La conexión por hilo del ORM, abierta antes del trabajo: close_old_connections la devuelve al pool.
    connections["default"].ensure_connection()
    assert worker.trabajar_uno(config, cliente_sano([silabo]), perfiles, "worker-nuevo")
    assert connections["default"].connection is None
    # Ya no queda nada que tomar: el trabajo no se repite.
    assert not worker.trabajar_uno(config, cliente_sano([silabo]), perfiles, "worker-nuevo")

    fila = conn.execute("select estado, worker_id, intentos from trabajo where id=%s", (tid,)).fetchone()
    assert fila["estado"] == "listo" and fila["worker_id"] is None
    assert fila["intentos"] == anterior.intentos + 1
    assert _recursos(conn, tid) == 1
    # Si el worker anterior reviviera, su lease ya no vale: no renueva ni cierra el trabajo.
    assert not renovar_lease(tid, "worker-anterior", 360, lease_version=anterior.lease_version)
    assert not terminar(tid, "error", "tarde", worker_id="worker-anterior",
                        lease_version=anterior.lease_version)
    assert conn.execute("select estado from trabajo where id=%s", (tid,)).fetchone()["estado"] == "listo"


def test_worker_se_importa_en_un_proceso_sin_django_configurado():
    """`python worker.py` sin `DJANGO_SETTINGS_MODULE`: los imports no pueden leer los settings antes de tiempo."""
    entorno = {k: v for k, v in os.environ.items() if k != "DJANGO_SETTINGS_MODULE"}
    r = subprocess.run([sys.executable, "-c", "import worker"], cwd=RAIZ / "backend", capture_output=True, text=True,
                       timeout=120, env=entorno)
    assert r.returncode == 0, r.stderr


def _esperar(condicion, plazo: float = 15.0) -> None:
    limite = time.monotonic() + plazo
    while time.monotonic() < limite:
        try:
            if condicion():
                return
        except (OSError, ValueError, KeyError):
            pass
        time.sleep(0.05)
    raise AssertionError("la condición no se cumplió a tiempo")


def test_sigterm_drena(conn, silabo, perfiles, monkeypatch, tmp_path):
    """SIGTERM a mitad de un trabajo: el trabajo termina, no se toma otro y no queda ninguna conexión prestada."""
    import worker
    from django.db import connections

    aid = asignatura(conn, silabo, perfiles)
    primero = crear_trabajos(solicitud(aid))[0]
    segundo = crear_trabajos(solicitud(aid))[0]  # Mismo carril, encolado después: espera al primero.
    salud = tmp_path / "worker-salud.json"
    monkeypatch.setenv("WORKER_SALUD_ARCHIVO", str(salud))
    monkeypatch.setenv("MIGRAR_AL_INICIO", "0")
    monkeypatch.setattr(worker, "ajustes", lambda: Ajustes(llm_max_concurrencia=1, **DESARROLLO))
    sano, enviada, durante = cliente_sano([silabo]), threading.Event(), []

    class ClientePrueba:
        """La IA simulada con la firma de `ClienteConLatido`; envía SIGTERM en su primera llamada."""
        def __init__(self, *args, pulsar, **kwargs):
            self._pulsar = pulsar

        def contar_tokens(self, mensajes):
            self._pulsar()
            return sano.contar_tokens(mensajes)

        def completar(self, *args, **kwargs):
            self._pulsar()
            if not enviada.is_set():
                enviada.set()
                # El trabajo usa el ORM en el hilo del consumidor, y es el único cupo de `default` que ocupa.
                assert connections["default"].connection is not None
                durante.append(_en_uso())
                signal.raise_signal(signal.SIGTERM)
                # El supervisor ya empezó a cerrar (latido «detenido»): el trabajo sigue hasta el final.
                _esperar(lambda: json.loads(salud.read_text(encoding="utf-8"))["detenido"] is True)
            return sano.completar(*args, **kwargs)

        def close(self):
            pass

    monkeypatch.setattr(worker, "ClienteConLatido", ClientePrueba)
    connections["default"].close()  # La del hilo de la prueba, que ya encoló: el consumidor usa la suya.
    en_uso, manejador = _en_uso(), signal.getsignal(signal.SIGTERM)

    worker.main()  # Vuelve sin error tras drenar.

    assert enviada.is_set() and durante == [en_uso + 1]
    estados = {f["id"]: f["estado"] for f in conn.execute("select id, estado from trabajo").fetchall()}
    assert estados == {primero: "listo", segundo: "en_cola"}
    assert _recursos(conn, primero) == 1 and _recursos(conn, segundo) == 0
    assert _en_uso() == en_uso  # La conexión del ORM del consumidor no queda fuera.
    assert signal.getsignal(signal.SIGTERM) is manejador
    assert json.loads(salud.read_text(encoding="utf-8"))["detenido"] is True


# --- Operación ---------------------------------------------------------------------------------

@pytest.fixture
def sin_ultima_migracion(bd_django):
    """Deja pendiente la 0002 de `nucleo` en la base de pruebas (la tabla `migracion` sigue completa) y la
    restituye al terminar."""
    c = conectar()
    c.autocommit = True
    try:
        fila = c.execute("delete from django_migrations where app='nucleo' and name='0002_sesiones_opacas' "
                         "returning app, name, applied").fetchone()
        assert fila is not None
        assert c.execute("select count(*) n from migracion").fetchone()["n"] == 23
        try:
            yield
        finally:
            c.execute("insert into django_migrations (app, name, applied) values (%(app)s, %(name)s, %(applied)s)",
                      fila)
    finally:
        c.close()


@contextmanager
def _cliente(impl, monkeypatch):
    """Cliente de la API elegida sobre la base de pruebas (su pool real del puente), con la IA prohibida."""
    from tests.contrato.apoyo import construir_app
    from tests.contrato.escenario import config_sga
    monkeypatch.setenv("API_IMPL", impl)
    ia = httpx.MockTransport(lambda _: pytest.fail("las sondas no consultan la IA"))
    app = construir_app(config_sga(), conexion=None, transporte=ia)
    try:
        with TestClient(app, base_url="https://api.test") as c:
            yield c
    finally:
        if impl == "django":
            app.contenedor.cerrar()  # FastAPI cierra su pool al apagarse; el contenedor de Django, aquí.


@pytest.mark.parametrize("impl", ["fastapi", "django"])
def test_salud_listo_503_con_migraciones_pendientes(impl, sin_ultima_migracion, monkeypatch):
    """La tabla `migracion` heredada está completa, pero a Django le falta una migración: no está listo."""
    with _cliente(impl, monkeypatch) as c:
        r = c.get("/salud/listo")
        assert (r.status_code, r.json()) == (503, {"estado": "no-listo"})
        assert r.headers["cache-control"] == "no-store"
        assert c.head("/salud/listo").status_code == 503
        assert c.get("/salud/vivo").status_code == 200


@pytest.mark.parametrize("impl", ["fastapi", "django"])
def test_salud_listo_200_sin_migraciones_pendientes(impl, bd_django, monkeypatch):
    en_uso = _en_uso()
    with _cliente(impl, monkeypatch) as c:
        for _ in range(3):
            r = c.get("/salud/listo")
            assert (r.status_code, r.json()) == (200, {"estado": "ok"})
    assert _en_uso() == en_uso  # La sonda devuelve al pool la conexión que usó.


def test_migrar_adopta_base_existente(conn, django_en, monkeypatch, capsys):
    """`migrar` adopta con Django una base creada por los 23 SQL, con datos, sin tocarlos; el worker con
    MIGRAR_AL_INICIO=0 la rechaza antes y la acepta después."""
    import worker
    from app import operacion
    from tests.contrato.escenario import escenario_completo

    escenario_completo(conn)
    tablas = ("asignatura", "trabajo", "recurso", "llamada_llm")
    antes = {t: conn.execute(f"select count(*) n from {t}").fetchone()["n"] for t in tablas}
    assert antes["asignatura"] and antes["trabajo"] and antes["recurso"]
    alias = django_en(conn._esquema)
    config = Ajustes(**DESARROLLO)

    assert not operacion.sin_migraciones_pendientes(alias)  # Base heredada: Django no la conoce aún.
    monkeypatch.setenv("MIGRAR_AL_INICIO", "0")
    with pytest.raises(RuntimeError, match="Esquema no preparado"):
        worker.preparar_esquema(config, database=alias)

    operacion.migrar(database=alias)

    assert {t: conn.execute(f"select count(*) n from {t}").fetchone()["n"] for t in tablas} == antes
    assert conn.execute("select count(*) n from django_migrations where app='nucleo' and name='0001_initial'"
                        ).fetchone()["n"] == 1
    assert operacion.sin_migraciones_pendientes(alias)
    worker.preparar_esquema(config, database=alias)  # MIGRAR_AL_INICIO=0: ya está preparado.
    monkeypatch.setenv("MIGRAR_AL_INICIO", "1")
    worker.preparar_esquema(config, database=alias)  # Adoptar otra vez no cambia nada.
    assert {t: conn.execute(f"select count(*) n from {t}").fetchone()["n"] for t in tablas} == antes

    # La CLI (`python -m app.operacion migrar`) pasa por el mismo camino y su salida sigue siendo solo el JSON.
    monkeypatch.setattr(operacion, "ajustes", lambda: config)
    capsys.readouterr()
    assert operacion.main(["migrar"]) == 0
    assert capsys.readouterr().out.strip() == '{"estado": "ok"}'
