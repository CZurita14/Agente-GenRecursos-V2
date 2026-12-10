"""Vistas DRF (auth, privacidad, salud, asignaturas, menú y materias): lo que el contrato no fija con un golden.

- El cuerpo se lee como en FastAPI: sin cuerpo, sin `Content-Type` JSON o con JSON que no es un objeto → 422.
- Cada vista responde 405 con `Allow` (sin OPTIONS) a los métodos que no declara, también a OPTIONS sin preflight.
- `rutas_de` lee el URLconf de Django en el formato de FastAPI, solo con los métodos implementados.
- El `{asig}` del menú se valida como el `UUID` de FastAPI (mismas grafías aceptadas, 422 sin eco), y el
  permiso sobre el Proyecto Formativo sigue en el servicio: se compara lado a lado con FastAPI.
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
    assert {("GET", "/materias"), ("GET", "/asignaturas"), ("GET", "/asignaturas/{asig}/menu")} <= set(rutas)
    assert not [r for r in rutas if "OPTIONS" in r[0] or "HEAD" in r[0] and r[0] != "GET,HEAD"]


def test_rutas_de_cuenta_solo_metodos_implementados(monkeypatch):
    """Un método en `http_method_names` sin su función no es una ruta; HEAD sí lo es si hay GET."""
    from django.urls import URLResolver, path
    from django.urls.resolvers import RegexPattern
    from rest_framework.views import APIView

    from tests.contrato import apoyo

    class SoloGet(APIView):
        http_method_names = ["get", "post", "delete"]  # post y delete declarados, no implementados

        def get(self, request):
            pass

    class Sonda(APIView):
        http_method_names = ["get", "head"]

        def get(self, request):
            pass

    class Urls:
        urlpatterns = [path("x/<str:y>", SoloGet.as_view()), path("s", Sonda.as_view())]

    monkeypatch.setattr("django.urls.get_resolver", lambda *a: URLResolver(RegexPattern(r"^/"), Urls))
    assert sorted(apoyo._rutas_django()) == [("GET", "/x/{y}"), ("GET,HEAD", "/s")]


# --- asignaturas, menú y materias (10b) --------------------------------------------------------------

def _impl(impl, conn, config, sesion=None):
    """Cliente de la implementación pedida sobre el mismo esquema; lo cierra quien lo pide."""
    from app.api.aplicacion import crear_app
    fabrica = FabricaConexiones(conn._esquema)
    app = (crear_app(config, transporte=TransporteIA(), conexion=fabrica) if impl == "fastapi"
           else app_django(config, conexion=fabrica, transporte=TransporteIA()))
    cliente = TestClient(app, base_url=BASE_URL, headers={"Origin": config.api_origen}).__enter__()
    auth = app.state.auth if impl == "fastapi" else app.contenedor.auth
    if sesion:
        cliente.cookies.set("sesion", auth.sesion_directa(sesion))
    return cliente, fabrica


@pytest.fixture
def ambos(conn):
    """`ambos(config, sesion)` → {impl: cliente}; el docente del SGA ya ingresó (su Proyecto Formativo existe)."""
    abiertos = []

    def _ambos(config, sesion=None):
        clientes = {}
        for impl in ("fastapi", "django"):
            cliente, fabrica = _impl(impl, conn, config, sesion)
            abiertos.append((cliente, fabrica))
            clientes[impl] = cliente
        return clientes

    # El ingreso importa del SGA simulado el Proyecto Formativo del docente.
    previo, _ = _impl("django", conn, config_sga())
    assert previo.post("/auth/ingresar", json={"usuario": USUARIO_SGA, "clave": CLAVE_SGA}).status_code == 200
    abiertos.append((previo, _))
    yield _ambos
    for cliente, fabrica in abiertos:
        cliente.__exit__(None, None, None)
        fabrica.cerrar()


def _aid(cliente):
    return next(m["asignatura_id"] for m in cliente.get("/materias").json() if m["asignatura_id"])


def _grafias(aid):
    from uuid import UUID
    u = UUID(aid)
    return [aid, aid.upper(), u.hex, "{" + aid + "}", "urn:uuid:" + aid]


DOCENTE = "docente.uno@uti.edu.ec"


def test_menu_acepta_las_grafias_de_uuid_que_acepta_fastapi(ambos):
    clientes = ambos(config_sga(), DOCENTE)
    aid = _aid(clientes["django"])
    for grafia in _grafias(aid):
        f, d = (clientes[i].get(f"/asignaturas/{grafia}/menu") for i in ("fastapi", "django"))
        assert (d.status_code, d.json()) == (f.status_code, f.json()), grafia
        if f.status_code == 200:
            assert d.json()["id"] == aid


@pytest.mark.parametrize("asig", ["no-uuid", "123", "0" * 31, "g" * 32, "%20", "a" * 40])
def test_menu_parametro_invalido_422_sin_eco(ambos, asig):
    clientes = ambos(config_sga(), DOCENTE)
    for impl, c in clientes.items():
        r = c.get(f"/asignaturas/{asig}/menu")
        assert (r.status_code, r.json()) == NO_VALIDA, impl
        assert asig not in r.text


def test_menu_respeta_el_permiso_del_servicio(ambos):
    """El usuario de la sesión llega al servicio: 403 sin acceso, 404 si el Proyecto Formativo no existe."""
    from uuid import uuid4
    clientes = ambos(config_sga(), "otro.docente@uti.edu.ec")
    aid = _aid(ambos(config_sga(), DOCENTE)["django"])
    for impl, c in clientes.items():
        assert _estado(c.get(f"/asignaturas/{aid}/menu")) == (403, {"detail": "Sin permiso sobre el Proyecto Formativo"}), impl
        assert _estado(c.get(f"/asignaturas/{uuid4()}/menu")) == (404, {"detail": "Proyecto Formativo inexistente"}), impl
        assert _estado(c.get("/asignaturas")) == (200, []), impl
        assert _estado(c.get("/materias")) == (200, []), impl


def test_listados_son_los_del_usuario_de_la_sesion(ambos):
    clientes = ambos(config_sga(), DOCENTE)
    for ruta in ("/materias", "/asignaturas"):
        f, d = (clientes[i].get(ruta) for i in ("fastapi", "django"))
        assert (d.status_code, d.content, d.headers["content-type"]) == (f.status_code, f.content, f.headers["content-type"])
        assert d.json(), ruta


@pytest.mark.parametrize("metodo,ruta", [("PUT", "/materias"), ("POST", "/asignaturas"), ("DELETE", "/asignaturas/{aid}/menu"),
                                         ("POST", "/asignaturas/no-uuid/menu"), ("HEAD", "/materias")])
def test_asignaturas_405_con_allow_como_fastapi(ambos, metodo, ruta):
    clientes = ambos(config_sga(), DOCENTE)
    ruta = ruta.format(aid=_aid(clientes["django"]))
    f, d = (clientes[i].request(metodo, ruta) for i in ("fastapi", "django"))
    assert (d.status_code, d.headers["allow"], d.content) == (f.status_code, f.headers["allow"], f.content) and f.status_code == 405


def test_contexto_tls_se_arma_una_vez(monkeypatch):
    """`/salud` abre un `httpx.Client` por solicitud, pero el `SSLContext` es uno por contenedor."""
    from app.web import contenedor as modulo
    armados = []
    monkeypatch.setattr(modulo, "contexto_tls", lambda estricto: armados.append(estricto) or object())
    servicios = modulo.Contenedor(config_sga(), None, transporte=None, del_lote=None, control=None, auth=None,
                                  cuentas=None)
    assert servicios._opciones_ia()["verify"] is servicios._opciones_ia()["verify"]
    assert len(armados) == 1
