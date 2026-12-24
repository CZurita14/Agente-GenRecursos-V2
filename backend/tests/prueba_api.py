"""Contrato HTTP de A1 sin llamadas al servidor real."""
import httpx
import pytest
from starlette.testclient import TestClient

from app.config import Ajustes
from tests.contrato.apoyo import app_django
from tests.contrato.escenario import BASE_URL


def cliente(respuesta=None, error=False):
    def modelos(request):
        assert request.url.path == "/v1/models"
        if error:
            raise httpx.ConnectError("detalle privado", request=request)
        return httpx.Response(200, json=respuesta or {
            "data": [{"id": "modelo-prueba", "max_model_len": 8192}]})

    config = Ajustes(_env_file=None, database_url="postgresql://no-usar",
                     llm_base_url="http://modelo/v1", llm_model="modelo-prueba",
                     api_origen="https://materiales.example")
    return TestClient(app_django(config, transporte=httpx.MockTransport(modelos)), base_url=BASE_URL)


def test_salud_modelo_y_agentes():
    with cliente() as c:
        r = c.get("/salud")
    assert r.status_code == 200
    assert r.json()["estado"] == "ok"
    assert r.json()["ia"] is True
    assert "general" in r.json()["agentes"]


@pytest.mark.parametrize("datos", [
    {"data": [{"id": "otro", "max_model_len": 8192}]},
    {"data": [{"id": "modelo-prueba", "max_model_len": 4096}]},
    {"data": "invalido"}, {"error": "detalle privado"},
])
def test_salud_no_da_ok_con_modelo_incompatible(datos):
    with cliente(datos) as c:
        assert c.get("/salud").status_code == 503


def test_salud_no_filtra_error_de_red():
    with cliente(error=True) as c:
        r = c.get("/salud")
    assert r.status_code == 503
    assert "detalle privado" not in r.text
    assert "http://" not in r.text


@pytest.mark.parametrize("ruta", ["/asignaturas", "/auth/yo", "/docs", "/openapi.json"])
def test_rutas_cerradas_sin_sesion(ruta):
    with cliente() as c:
        assert c.get(ruta).status_code == 401


@pytest.mark.parametrize("origen", [None, "null", "https://intruso.example",
                                     "https://materiales.example.intruso"])
def test_post_exige_origen_exacto(origen):
    headers = {"Origin": origen} if origen else {}
    with cliente() as c:
        assert c.post("/auth/ingresar", headers=headers).status_code == 403


def test_preflight_solo_admite_origen_configurado():
    with cliente() as c:
        headers = {"Origin": "https://materiales.example",
                   "Access-Control-Request-Method": "POST"}
        r = c.options("/auth/ingresar", headers=headers)
        assert r.status_code == 200
        assert r.headers["access-control-allow-origin"] == headers["Origin"]
        assert r.headers["access-control-allow-credentials"] == "true"
        headers["Origin"] = "https://intruso.example"
        r = c.options("/auth/ingresar", headers=headers)
        assert "access-control-allow-origin" not in r.headers


def test_origen_configurado_no_tiene_comodines():
    with pytest.raises(ValueError):
        Ajustes(_env_file=None, database_url="x", llm_base_url="http://modelo/v1",
                llm_model="m", api_origen="*")


