"""Conexiones y sondas antes del corte a Django (Tarea 13a).

- Ninguna vista retiene un cupo de `default` mientras espera a un servicio externo (SGA, IA o SearchAPI).
- Con la base inalcanzable, `/salud/listo` responde en segundos, no en los 30 s que espera psycopg_pool por omisión.
- Tras un corte, los pools descartan las conexiones muertas al entregarlas: ninguna solicitud falla por ellas.
- El fallo de SearchAPI se recuerda un momento: con el proveedor caído, el panel no espera en cada visita.
"""
from contextlib import contextmanager
import copy
import functools
import socket
import time

from django.db import connection, connections, transaction
from fastapi.testclient import TestClient
import httpx
import pytest

from app.auth.servicio import ServicioAuth
from app.control import panel
from app.db.conexion import prestar
from app.sga.simulado import ProveedorSimulado
from tests.contrato.escenario import ADMIN, BASE_URL, MODELO, SECRETO, config_sga
from tests.prueba_worker_django import _en_uso


@contextmanager
def _cliente(impl, config, nueva_conexion, transporte=None):
    from app.api.aplicacion import crear_app
    from tests.contrato.apoyo import app_django
    app = (crear_app if impl == "fastapi" else app_django)(config, conexion=nueva_conexion, transporte=transporte)
    sesion = ServicioAuth(SECRETO, None).sesion_directa(ADMIN)
    connection.close()
    with TestClient(app, base_url=BASE_URL, headers={"Origin": config.api_origen}) as c:
        c.cookies.set("sesion", sesion)
        # El pool propio de la prueba (bitácoras inyectadas) guarda una conexión: se abre antes de medir.
        assert c.get("/auth/yo").status_code == 200
        yield c


# --- Conexión libre durante la E/S externa ---------------------------------------------------------------------------

def test_salud_no_retiene_conexion_mientras_consulta_la_ia(conn, nueva_conexion):
    durante = []

    def ia(_):
        durante.append(_en_uso())
        return httpx.Response(200, json={"data": [{"id": MODELO, "max_model_len": 8192}]})

    with _cliente("django", config_sga(), nueva_conexion, httpx.MockTransport(ia)) as c:
        base = _en_uso()
        assert c.get("/salud").status_code == 200
        assert durante == [base] and _en_uso() == base


@pytest.mark.parametrize("impl", ["fastapi", "django"])
def test_consumo_no_retiene_conexion_mientras_consulta_searchapi(conn, nueva_conexion, monkeypatch, impl):
    durante = []

    def get(url, **_):
        durante.append(_en_uso())
        return httpx.Response(200, json={"account": {"remaining_credits": 7}}, request=httpx.Request("GET", url))

    monkeypatch.setattr(panel, "_SALDO", {})
    with _cliente(impl, config_sga(searchapi_key="clave"), nueva_conexion) as c:
        monkeypatch.setattr(httpx, "get", get)
        base = _en_uso()
        r = c.get("/consumo")
        assert r.status_code == 200 and r.json()["busqueda_web"]["saldo"] == 7
        assert durante == [base] and _en_uso() == base


@pytest.mark.parametrize("impl", ["fastapi", "django"])
def test_ingresar_no_retiene_conexion_mientras_consulta_el_sga(conn, nueva_conexion, monkeypatch, impl):
    """Ni al autenticar, ni al pedir la lista de materias, ni en ningún sílabo."""
    durante = []

    def midiendo(nombre):
        original = getattr(ProveedorSimulado, nombre)

        def envoltura(self, *args, **kwargs):
            durante.append((nombre, _en_uso()))
            return original(self, *args, **kwargs)
        monkeypatch.setattr(ProveedorSimulado, nombre, envoltura)

    for nombre in ("autenticar", "listar_materias", "obtener_silabo"):
        midiendo(nombre)
    with _cliente(impl, config_sga(), nueva_conexion) as c:
        base = _en_uso()
        r = c.post("/auth/ingresar", json={"usuario": "docente.uno", "clave": "clave-prueba-uno"})
        assert r.status_code == 200 and r.json()["materias"]
        assert [n for n, _ in durante].count("obtener_silabo") >= 2  # La segunda ya viene de guardar la primera.
        assert {n for n, _ in durante} == {"autenticar", "listar_materias", "obtener_silabo"}
        assert {en_uso for _, en_uso in durante} == {base}, durante
        assert _en_uso() == base


def test_la_llamada_externa_dentro_de_una_transaccion_se_rechaza(conn, monkeypatch):
    """Soltar la conexión partiría la transacción de quien llama: se dice, y no se llama al proveedor."""
    monkeypatch.setattr(panel, "_SALDO", {})
    monkeypatch.setattr(httpx, "get", lambda *a, **k: pytest.fail("no debe llamar con una transacción abierta"))
    with transaction.atomic(), pytest.raises(RuntimeError, match="atomic"):
        panel.saldo_searchapi(config_sga(searchapi_key="clave"))


# --- Fallo de SearchAPI en memoria -----------------------------------------------------------------------------------

def test_el_fallo_de_searchapi_se_recuerda_un_minuto(monkeypatch):
    llamadas, ahora, config = [], [1000.0], config_sga(searchapi_key="clave")
    respuestas = [httpx.ConnectTimeout("caído"), httpx.Response(200, json={"remaining_credits": 9})]

    def get(url, **_):
        llamadas.append(url)
        r = respuestas.pop(0)
        if isinstance(r, Exception):
            raise r
        r.request = httpx.Request("GET", url)
        return r

    monkeypatch.setattr(panel, "_SALDO", {})
    monkeypatch.setattr(time, "monotonic", lambda: ahora[0])
    monkeypatch.setattr(httpx, "get", get)
    assert panel.saldo_searchapi(config) is None
    ahora[0] += 59
    assert panel.saldo_searchapi(config) is None and len(llamadas) == 1  # Sin volver a esperar al proveedor.
    ahora[0] += 2
    assert panel.saldo_searchapi(config) == 9 and len(llamadas) == 2
    ahora[0] += 299
    assert panel.saldo_searchapi(config) == 9 and len(llamadas) == 2  # El acierto sigue durando 5 minutos.


# --- Base inalcanzable y cortes --------------------------------------------------------------------------------------

@pytest.fixture
def base_inalcanzable(bd_django):
    """Alias con los settings de `default` (su pool incluido) hacia un puerto cerrado."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        puerto = s.getsockname()[1]
    alias, cfg = "inalcanzable", copy.deepcopy(connections.settings["default"])
    cfg.update(HOST="127.0.0.1", PORT=puerto)
    connections.settings[alias] = cfg
    yield alias
    connections[alias].close()
    connections[alias].close_pool()
    del connections[alias]
    del connections.settings[alias]


def test_salud_listo_responde_pronto_con_la_base_inalcanzable(conn, nueva_conexion, monkeypatch, base_inalcanzable):
    from app.web.vistas import salud
    monkeypatch.setattr(salud, "preparado", functools.partial(salud.preparado, database=base_inalcanzable))
    with _cliente("django", config_sga(), nueva_conexion) as c:
        inicio = time.monotonic()
        r = c.get("/salud/listo")
        segundos = time.monotonic() - inicio
    assert (r.status_code, r.json()) == (503, {"estado": "no-listo"})
    assert segundos < 8, segundos


def _cortar_en_reposo(conn, alias: str, n: int) -> None:
    """Deja `n` conexiones en reposo en el pool de `alias` y termina sus backends, como un reinicio de la base."""
    prestadas = [prestar(alias, autocommit=True) for _ in range(n)]
    pids = [c.info.backend_pid for c in prestadas]
    for c in prestadas:
        c.close()
    assert all(conn.execute("select pg_terminate_backend(%s, 5000) ok", (pid,)).fetchone()["ok"] for pid in pids)


@pytest.mark.parametrize("alias", ["default", "independiente", "candados"])
def test_el_pool_no_entrega_conexiones_muertas(conn, alias):
    """Ni las reparte ni hace esperar: sin vaciar las demás, psycopg_pool dormiría 1, 2, 4… s entre una y otra."""
    try:
        _cortar_en_reposo(conn, alias, 4)
        inicio = time.monotonic()
        for _ in range(4):
            c = prestar(alias, autocommit=True)
            try:
                assert c.execute("select 1 as uno").fetchone()["uno"] == 1
            finally:
                c.close()
        assert time.monotonic() - inicio < 0.9
    finally:
        connections[alias].pool.check()


def test_las_solicitudes_siguen_tras_un_corte_de_la_base(conn, nueva_conexion):
    try:
        with _cliente("django", config_sga(), nueva_conexion) as c:
            _cortar_en_reposo(conn, "default", 3)
            assert [c.get("/asignaturas").status_code for _ in range(3)] == [200] * 3
    finally:
        connections["default"].pool.check()
