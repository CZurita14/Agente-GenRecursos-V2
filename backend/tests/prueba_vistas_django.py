"""Vistas DRF de auth, privacidad y salud: lo que el contrato no fija con un golden.

- El cuerpo se lee como en FastAPI: sin cuerpo, sin `Content-Type` JSON o con JSON que no es un objeto → 422.
- Cada vista responde 405 con `Allow` (sin OPTIONS) a los métodos que no declara, también a OPTIONS sin preflight.
- `rutas_de` lee el URLconf de Django en el formato de FastAPI.
"""
import pytest
from starlette.testclient import TestClient

from tests.contrato.apoyo import app_django
from tests.contrato.escenario import (BASE_URL, CLAVE_SGA, USUARIO_SGA, FabricaConexiones, TransporteIA,
                                      config_cuentas_locales, config_sga)

NO_VALIDA = (422, {"detail": "Solicitud no válida"})
NO_ENCONTRADO = (404, {"detail": "No encontrado"})


@pytest.fixture
def abrir(conn):
    fabrica, pila = FabricaConexiones(conn._esquema), []

    def _abrir(config, sesion=None):
        app = app_django(config, conexion=fabrica, transporte=TransporteIA())
        cliente = TestClient(app, base_url=BASE_URL, headers={"Origin": config.api_origen})
        pila.append(cliente.__enter__())
        if sesion:
            cliente.cookies.set("sesion", app.contenedor.auth.sesion_directa(sesion))
        return cliente

    yield _abrir
    for cliente in pila:
        cliente.__exit__(None, None, None)
    fabrica.cerrar()


def _estado(r):
    return r.status_code, r.json()


@pytest.mark.parametrize("cabeceras", [{}, {"Content-Type": ""}, {"Content-Type": "text/plain"}])
def test_ingreso_sin_content_type_json_422(abrir, cabeceras):
    cliente = abrir(config_sga())
    solicitud = cliente.build_request("POST", "/auth/ingresar", content=b'{"usuario":"u","clave":"c"}', headers=cabeceras)
    if not cabeceras:
        solicitud.headers.pop("content-type", None)
    assert _estado(cliente.send(solicitud)) == NO_VALIDA


def test_ingreso_con_tipo_json_derivado(abrir):
    r = abrir(config_sga()).post("/auth/ingresar", content=f'{{"usuario":"{USUARIO_SGA}","clave":"{CLAVE_SGA}"}}',
                                 headers={"Content-Type": "application/vnd.uti+json; charset=utf-8"})
    assert r.status_code == 200 and r.json()["correo"] == "docente.uno@uti.edu.ec"


@pytest.mark.parametrize("contenido,esperado", [
    (b"", NO_VALIDA), (b"null", NO_VALIDA), (b"[]", NO_VALIDA), (b'"x"', NO_VALIDA), (b"{roto", NO_VALIDA),
    (b'{"correo": 5}', NO_VALIDA), (b'{"correo": "' + b"a" * 255 + b'"}', NO_VALIDA),
    (b"{}", NO_ENCONTRADO), (b'{"correo": null}', NO_ENCONTRADO), (b'{"otro": 1}', NO_ENCONTRADO),
])
def test_acceso_de_prueba_valida_antes_del_404(abrir, contenido, esperado):
    """Como FastAPI: el cuerpo se valida primero (sin cuerpo es 422 aunque el modelo no exija campos)."""
    r = abrir(config_sga()).post("/auth/prueba", content=contenido, headers={"Content-Type": "application/json"})
    assert _estado(r) == esperado


@pytest.mark.parametrize("metodo,ruta,permitidos", [
    ("DELETE", "/auth/yo", "GET"), ("OPTIONS", "/auth/yo", "GET"), ("HEAD", "/auth/yo", "GET"),
    ("GET", "/auth/ingresar", "POST"), ("GET", "/auth/salir", "POST"), ("PUT", "/auth/modo", "GET"),
    ("POST", "/privacidad", "GET"), ("PUT", "/salud/vivo", "GET, HEAD"), ("POST", "/salud/listo", "GET, HEAD"),
])
def test_metodo_no_declarado_405_con_allow(abrir, metodo, ruta, permitidos):
    r = abrir(config_sga(), "docente.uno@uti.edu.ec").request(metodo, ruta)
    assert (r.status_code, r.headers["allow"]) == (405, permitidos)
    if metodo != "HEAD":
        assert r.json() == {"detail": "Method Not Allowed"}


def test_acceso_de_prueba_sin_correo_entra_como_invitado(abrir):
    cliente = abrir(config_cuentas_locales(acceso_prueba=True))
    assert cliente.post("/auth/prueba", json={"correo": None}).status_code == 200
    assert cliente.get("/auth/yo").json()["correo"] == "invitado@uti.edu.ec"


def test_rutas_de_lee_el_urlconf(monkeypatch):
    from tests.contrato.apoyo import rutas_de
    monkeypatch.setenv("API_IMPL", "django")
    rutas = rutas_de(None)
    assert ("GET,HEAD", "/salud/vivo") in rutas and ("GET", "/salud") in rutas and ("POST", "/auth/salir") in rutas
    assert not [r for r in rutas if "OPTIONS" in r[0] or "HEAD" in r[0] and r[0] != "GET,HEAD"]
