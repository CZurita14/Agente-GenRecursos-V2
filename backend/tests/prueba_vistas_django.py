"""Vistas DRF (auth, privacidad, salud, asignaturas, menú y materias): lo que el contrato no fija con un golden.

- El cuerpo se lee como en FastAPI: sin cuerpo, sin `Content-Type` JSON o con JSON que no es un objeto → 422.
- Cada vista responde 405 con `Allow` (sin OPTIONS) a los métodos que no declara, también a OPTIONS sin preflight.
- `rutas_de` lee el URLconf de Django en el formato de FastAPI, solo con los métodos implementados.
- El `{asig}` del menú se valida como el `UUID` de FastAPI (mismas grafías aceptadas, 422 sin eco), y el
  permiso sobre el Proyecto Formativo sigue en el servicio: se compara lado a lado con FastAPI.
- Recursos, imágenes y exportar: parámetros de query con los límites de FastAPI, cuerpos, permisos, encolado
  con deduplicación y descargas (cabeceras y bytes), lado a lado con FastAPI sobre el escenario del contrato.
"""
import pytest
from starlette.testclient import TestClient

from tests.contrato.apoyo import app_django
from tests.contrato.escenario import (BASE_URL, CLAVE_SGA, HASH_IMAGEN, USUARIO_SGA, FabricaConexiones, TransporteIA,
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
    assert {("GET", "/asignaturas/{asig}/herramientas"), ("POST", "/asignaturas/{asig}/generar"),
            ("GET", "/asignaturas/{asig}/trabajos"), ("GET", "/asignaturas/{asig}/recursos"),
            ("GET", "/asignaturas/{asig}/recursos/{rid}"), ("PUT", "/asignaturas/{asig}/recursos/{rid}"),
            ("GET", "/asignaturas/{asig}/recursos/{rid}/imagenes/{hash_}"),
            ("POST", "/asignaturas/{asig}/recursos/{rid}/validar"),
            ("GET", "/asignaturas/{asig}/recursos/{rid}/exportar")} <= set(rutas)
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


# --- recursos, imágenes y exportar (10c) --------------------------------------------------------------

@pytest.fixture
def par(conn):
    """`par(sesion)` → {impl: cliente} sobre el escenario completo del contrato (mismo esquema para ambas)."""
    from tests.contrato.escenario import escenario_completo
    e, abiertos = escenario_completo(conn), []

    def _par(sesion=DOCENTE, config=None):
        clientes = {}
        for impl in ("fastapi", "django"):
            cliente, fabrica = _impl(impl, conn, config or config_sga(), sesion)
            abiertos.append((cliente, fabrica))
            clientes[impl] = cliente
        return clientes

    _par.e = e
    yield _par
    for cliente, fabrica in abiertos:
        cliente.__exit__(None, None, None)
        fabrica.cerrar()


def _cabeceras(r):
    return sorted((k, v) for k, v in r.headers.items())


def _iguales(clientes, metodo, ruta, **kwargs):
    """La misma solicitud a las dos: estado, cabeceras y bytes idénticos. Devuelve la de Django."""
    f, d = (clientes[i].request(metodo, ruta, **kwargs) for i in ("fastapi", "django"))
    assert (d.status_code, _cabeceras(d), d.content) == (f.status_code, _cabeceras(f), f.content), ruta
    return d


@pytest.mark.parametrize("params", [
    {}, {"ambito": "clase"}, {"ambito": "clase", "id": "M2-S1"}, {"ambito": "momento"}, {"ambito": "asignatura"},
    {"ambito": "asignatura", "id": "asignatura"}, {"ambito": "clase", "id": "NO-EXISTE"},
    {"ambito": "otro"}, {"ambito": ""}, {"id": ""}, {"id": "x" * 101}, {"id": "x" * 100}, {"otro": "1"},
    [("ambito", "otro"), ("ambito", "momento")], [("ambito", "momento"), ("ambito", "otro")],
])
def test_herramientas_como_fastapi(par, params):
    d = _iguales(par(), "GET", f"/asignaturas/{par.e.aid}/herramientas", params=params)
    if d.status_code == 422:
        assert d.json() == {"detail": "Solicitud no válida"} and "otro" not in d.text


@pytest.mark.parametrize("params", [
    {}, {"limite": 1}, {"limite": 200}, {"desde": 1}, {"desde": 100000}, {"limite": "  5 "},
    {"limite": 0}, {"limite": 201}, {"limite": ""}, {"limite": "abc"}, {"limite": "1.5"}, {"desde": -1},
    {"desde": 100001}, [("limite", "abc"), ("limite", "2")], [("limite", "2"), ("limite", "abc")],
])
@pytest.mark.parametrize("ruta", ["recursos", "trabajos"])
def test_listados_con_limites_como_fastapi(par, ruta, params):
    _iguales(par(), "GET", f"/asignaturas/{par.e.aid}/{ruta}", params=params)


def test_trabajos_filtrados_por_ids_como_fastapi(par):
    from uuid import uuid4
    clientes, e = par(), par.e
    casos = [[("ids", e.trabajo_id)], [("ids", e.trabajo_id), ("ids", str(uuid4()))], [("ids", "")],
             [("ids", "no-uuid")], [("ids", str(uuid4()))] * 40, [("ids", str(uuid4()))] * 41,
             [("ids", e.trabajo_id.upper().replace("-", ""))]]
    for params in casos:
        d = _iguales(clientes, "GET", f"/asignaturas/{e.aid}/trabajos", params=params)
        if params == casos[0]:
            assert [t["id"] for t in d.json()] == [e.trabajo_id]


def test_recursos_con_el_usuario_de_la_sesion(par):
    """Otro docente: 403 en todas las rutas; un UUID ajeno: 404. El usuario de la sesión llega al servicio."""
    from uuid import uuid4
    e, clientes = par.e, par("otro.docente@uti.edu.ec")
    rutas = [("GET", f"/asignaturas/{e.aid}/herramientas", {}), ("GET", f"/asignaturas/{e.aid}/trabajos", {}),
             ("GET", f"/asignaturas/{e.aid}/recursos", {}), ("GET", f"/asignaturas/{e.aid}/recursos/{e.rid}", {}),
             ("PUT", f"/asignaturas/{e.aid}/recursos/{e.rid}", {"json": {"revision": 0, "contenido": []}}),
             ("POST", f"/asignaturas/{e.aid}/recursos/{e.rid_sin_validar}/validar", {"json": {"revision": 0}}),
             ("GET", f"/asignaturas/{e.aid}/recursos/{e.rid_presentacion}/imagenes/{HASH_IMAGEN}", {}),
             ("GET", f"/asignaturas/{e.aid}/recursos/{e.rid}/exportar", {}),
             ("GET", f"/asignaturas/{e.aid}/recursos/{e.rid}/exportar", {"params": {"formato": "docx", "version": "docente"}}),
             ("POST", f"/asignaturas/{e.aid}/generar", {"json": GENERAR})]
    for metodo, ruta, kwargs in rutas:
        d = _iguales(clientes, metodo, ruta, **kwargs)
        assert _estado(d) == (403, {"detail": "Sin permiso sobre el Proyecto Formativo"}), ruta
    propios = par()
    for metodo, ruta, kwargs in [("GET", f"/asignaturas/{uuid4()}/recursos", {}),
                                 ("GET", f"/asignaturas/{e.aid}/recursos/{uuid4()}", {}),
                                 ("GET", f"/asignaturas/{e.aid}/recursos/{uuid4()}/exportar", {}),
                                 ("GET", f"/asignaturas/{e.aid}/recursos/{e.rid}/imagenes/{HASH_IMAGEN}", {}),
                                 ("GET", f"/asignaturas/{e.aid}/recursos/{e.rid_presentacion}/imagenes/{'0' * 64}", {})]:
        assert _iguales(propios, metodo, ruta, **kwargs).status_code == 404, ruta


GENERAR = {"ambito": {"tipo": "clase", "id": "M2-S2"}, "herramientas": ["cuestionario"], "cantidad": 4}


def _trabajo(conn, tid):
    return conn.execute("select asignatura_id,agente,ambito_tipo,ambito_id,herramienta,parametros,estado,tipo "
                        "from trabajo where id=%s", (tid,)).fetchone()


def test_generar_encola_igual_y_respeta_la_deduplicacion(par, conn):
    """Mismo trabajo (parámetros e instantánea), 202 y la misma deduplicación que FastAPI."""
    clientes = par()
    ruta = f"/asignaturas/{par.e.aid}/generar"
    # Con instrucciones no hay deduplicación: cada una encola su trabajo.
    pedido = {**GENERAR, "instrucciones": "Casos de la región", "perfil_dificultad": "profesional"}
    f, d = (clientes[i].post(ruta, json=pedido) for i in ("fastapi", "django"))
    assert (f.status_code, d.status_code) == (202, 202) and _cabeceras(d) == _cabeceras(f)
    [tf], [td] = f.json()["trabajos"], d.json()["trabajos"]
    assert tf["id"] != td["id"] and _trabajo(conn, tf["id"]) == _trabajo(conn, td["id"])
    # Sin instrucciones, lo que ya está en curso no se vuelve a encolar.
    primero = clientes["fastapi"].post(ruta, json=GENERAR).json()
    assert clientes["django"].post(ruta, json=GENERAR).json() == primero
    assert clientes["fastapi"].post(ruta, json=GENERAR).json() == primero


@pytest.mark.parametrize("cuerpo", [
    {**GENERAR, "cantidad": 0}, {**GENERAR, "cantidad": 41}, {**GENERAR, "cantidad": 4.0}, {**GENERAR, "herramientas": []},
    {**GENERAR, "herramientas": ["cuestionario"] * 21}, {**GENERAR, "instrucciones": "x" * 4001},
    {**GENERAR, "perfil_dificultad": "otro"}, {**GENERAR, "ambito": {"tipo": "clase", "id": ""}},
    {**GENERAR, "ambito": {"tipo": "clase", "id": "M2-S2", "extra": 1}}, {**GENERAR, "herramientas": ["no-existe"]},
    {**GENERAR, "ambito": {"tipo": "momento", "id": "M2-S2"}},
])
def test_generar_valida_como_fastapi(par, cuerpo):
    d = _iguales(par(), "POST", f"/asignaturas/{par.e.aid}/generar", json=cuerpo)
    assert d.status_code == 422


def test_editar_y_validar_como_fastapi(par):
    e, clientes = par.e, par()
    ruta = f"/asignaturas/{e.aid}/recursos/{e.rid}"
    actual = clientes["fastapi"].get(ruta).json()
    for cuerpo in ({"revision": -1, "contenido": actual["contenido"]}, {"revision": "0", "contenido": []},
                   {"revision": 0, "contenido": "x"}, {"revision": 0, "contenido": actual["contenido"], "x": 1},
                   {"revision": 99, "contenido": actual["contenido"]}):
        _iguales(clientes, "PUT", ruta, json=cuerpo)
    for cuerpo in ({"revision": True}, {"revision": -1}, {}, {"revision": 99}):
        _iguales(clientes, "POST", f"/asignaturas/{e.aid}/recursos/{e.rid_sin_validar}/validar", json=cuerpo)


@pytest.mark.parametrize("hash_", [HASH_IMAGEN, HASH_IMAGEN.upper(), HASH_IMAGEN[:63], HASH_IMAGEN + "0", "g" * 64])
def test_imagen_bytes_y_cabeceras_como_fastapi(par, hash_):
    e = par.e
    d = _iguales(par(), "GET", f"/asignaturas/{e.aid}/recursos/{e.rid_presentacion}/imagenes/{hash_}")
    if hash_ == HASH_IMAGEN:
        assert d.status_code == 200 and d.headers["content-length"] == str(len(d.content))
    else:
        assert _estado(d) == (422, {"detail": "Solicitud no válida"})


@pytest.mark.parametrize("params,rid", [
    ({}, "rid"), ({"formato": "html", "version": "estudiante"}, "rid"), ({"version": "docente"}, "rid"),
    ({"formato": "pptx"}, "rid"), ({"formato": "odt"}, "rid"), ({"formato": ""}, "rid"), ({"version": "otra"}, "rid"),
    ({"formato": "pdf"}, "rid_sin_validar"), ({"formato": "html"}, "rid_presentacion"),
])
def test_exportar_html_y_errores_byte_a_byte(par, params, rid):
    e = par.e
    _iguales(par(), "GET", f"/asignaturas/{e.aid}/recursos/{getattr(e, rid)}/exportar", params=params)


@pytest.mark.parametrize("params,rid", [
    ({"formato": "pdf"}, "rid"), ({"formato": "docx"}, "rid"), ({"formato": "docx", "version": "docente"}, "rid"),
    ({"formato": "pdf", "version": "docente"}, "rid"), ({"formato": "pptx"}, "rid_presentacion"),
])
def test_exportar_binario_con_las_cabeceras_de_fastapi(par, params, rid):
    """Mismas cabeceras (tipo, nombre con `filename*`, largo, caché y `nosniff`) y el mismo contenido.

    Cada generación escribe su instante (también entre dos de FastAPI): el PDF se compara sin sus fechas y su
    `/ID`; el DOCX y el PPTX (ZIP), archivo por archivo, sin la hora de cada entrada ni las fechas de `core.xml`.
    """
    import io
    import re
    import zipfile

    def _zip(datos):
        fechas = re.compile(rb"<dcterms:(created|modified)[^>]*>[^<]*</dcterms:\1>")
        with zipfile.ZipFile(io.BytesIO(datos)) as z:
            return [(i.filename, i.compress_type, fechas.sub(b"", z.read(i))) for i in z.infolist()]

    e = par.e
    clientes = par()
    f, d = (clientes[i].get(f"/asignaturas/{e.aid}/recursos/{getattr(e, rid)}/exportar", params=params)
            for i in ("fastapi", "django"))
    assert (d.status_code, _cabeceras(d)) == (f.status_code, _cabeceras(f)) and d.status_code == 200
    assert d.headers["content-length"] == str(len(d.content)) and "filename*=UTF-8''" in d.headers["content-disposition"]
    if params["formato"] == "pdf":
        sellos = re.compile(rb"/(?:CreationDate|ModDate) \(D:[^)]*\)|/ID\s*\[\s*<[0-9a-fA-F]*>\s*<[0-9a-fA-F]*>\s*\]")
        assert sellos.sub(b"", d.content) == sellos.sub(b"", f.content)
    else:
        assert _zip(d.content) == _zip(f.content) and len(d.content) == len(f.content)


@pytest.mark.parametrize("metodo,ruta", [
    ("GET", "generar"), ("PUT", "herramientas"), ("DELETE", "trabajos"), ("POST", "recursos"),
    ("GET", "recursos/{rid}/validar"), ("POST", "recursos/{rid}/exportar"), ("HEAD", "recursos/{rid}/exportar"),
    ("HEAD", "recursos/{rid}/imagenes/" + HASH_IMAGEN), ("PUT", "recursos/no-uuid/validar"),
])
def test_recursos_405_con_allow_como_fastapi(par, metodo, ruta):
    e, clientes = par.e, par()
    ruta = f"/asignaturas/{e.aid}/" + ruta.format(rid=e.rid)
    f, d = (clientes[i].request(metodo, ruta) for i in ("fastapi", "django"))
    assert (d.status_code, d.headers["allow"], d.content) == (f.status_code, f.headers["allow"], f.content)
    assert f.status_code == 405


@pytest.mark.parametrize("metodo", ["DELETE", "POST", "HEAD"])
def test_recurso_405_lista_get_y_put(par, metodo):
    """`/recursos/{rid}` atiende GET y PUT en una sola vista: `Allow: GET, PUT`. Starlette responde con el
    `Allow` de la primera ruta que coincide (`GET`); es la única diferencia de `Allow`, y el contrato no la fija."""
    e, clientes = par.e, par()
    ruta = f"/asignaturas/{e.aid}/recursos/{e.rid}"
    f, d = (clientes[i].request(metodo, ruta) for i in ("fastapi", "django"))
    assert (d.status_code, d.content) == (f.status_code, f.content) and f.status_code == 405
    assert (f.headers["allow"], d.headers["allow"]) == ("GET", "GET, PUT")


@pytest.mark.parametrize("contenido,tipo", [
    (b"\x89PNG", "image/png"), ("<p>ñ</p>", "text/html"), ("a,b", "text/csv; charset=latin-1"),
    (b"datos", "application/pdf"), (b"", "text/plain"), (b"sin tipo", None),
])
def test_descarga_arma_las_cabeceras_de_starlette(contenido, tipo):
    """`descarga` da el mismo `Content-Type`, cuerpo y cabeceras que `fastapi.responses.Response`."""
    from django.middleware.common import CommonMiddleware
    from fastapi.responses import Response as RespuestaFastAPI

    from app.web.vistas.comun import descarga
    extra = {"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"}
    f = RespuestaFastAPI(contenido, media_type=tipo, headers=extra)
    d = CommonMiddleware(lambda r: descarga(contenido, tipo, extra)).process_response(None, descarga(contenido, tipo, extra))
    assert sorted((k.lower(), v) for k, v in d.items()) == sorted((k, v) for k, v in f.headers.items())
    assert d.content == f.body
