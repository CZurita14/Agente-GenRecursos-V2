"""Contrato de seguridad: origen, sesión, cuotas, límites de cuerpo, errores, CORS y cookies.

Aserciones exactas (código, cuerpo y cabeceras). Lo que el plan acepta cambiar con Django lleva
el comentario `# Django: cambio aceptado — …`; aquí se fija lo que hace FastAPI hoy.
"""
import re
from uuid import uuid4

import anyio
import pytest

from app.llm.cliente import ServidorNoDisponible
from app.recursos.servicio import ServicioRecursos
from tests.contrato.apoyo import api_impl, esperar_minuto_holgado, tumbar_base
from tests.contrato.escenario import (CLAVE_SGA, CUENTA_LOCAL, HASH_IMAGEN, MODELO, TOKEN_MONITOR, USUARIO_SGA,
                                      config_cuentas_locales, config_sga)

SESION_REQUERIDA = {"detail": "Sesión requerida"}
NO_VALIDA = {"detail": "Solicitud no válida"}
BEARER = {"Authorization": f"Bearer {TOKEN_MONITOR}"}
ORIGEN = "https://materiales.example"


def _sin_origin(cliente):
    del cliente.headers["origin"]
    return cliente


# --- Origen -------------------------------------------------------------------------------------

@pytest.mark.parametrize("metodo,ruta,sesion", [
    ("POST", "/auth/ingresar", False), ("POST", "/auth/salir", True), ("PUT", "/asignaturas/{aid}/recursos/{rid}", True),
    ("DELETE", "/asignaturas/{aid}/plan-evaluacion/pesos", True)])
def test_post_sin_origin_403(escenario, abrir_cliente, metodo, ruta, sesion):
    c = _sin_origin(abrir_cliente(config_sga(), escenario.sesion_docente if sesion else None))
    r = c.request(metodo, ruta.format(aid=escenario.aid, rid=escenario.rid), json={})
    assert (r.status_code, r.json()) == (403, {"detail": "Origen no permitido"})
    assert "set-cookie" not in r.headers


@pytest.mark.parametrize("origen", ["null", "https://intruso.example", ORIGEN + ".intruso", ORIGEN + "/"])
def test_post_con_otro_origin_403(cliente_api, origen):
    r = cliente_api.post("/auth/ingresar", json={"usuario": USUARIO_SGA, "clave": CLAVE_SGA}, headers={"Origin": origen})
    assert (r.status_code, r.json()) == (403, {"detail": "Origen no permitido"})
    assert "set-cookie" not in r.headers


def test_get_no_exige_origin(escenario, abrir_cliente):
    c = _sin_origin(abrir_cliente(config_sga(), escenario.sesion_docente))
    assert c.get("/auth/yo").status_code == 200


# --- Sesión -------------------------------------------------------------------------------------

@pytest.mark.parametrize("metodo,ruta", [
    ("GET", "/auth/yo"), ("GET", "/materias"), ("GET", "/asignaturas"), ("GET", "/privacidad"),
    ("GET", "/admin/consumo"), ("GET", "/consumo"), ("POST", "/consumo/desbloquear"), ("POST", "/auth/salir"),
    ("GET", "/asignaturas/{aid}/menu"), ("GET", "/asignaturas/{aid}/recursos/{rid}/exportar"),
    ("POST", "/asignaturas/{aid}/chat"), ("GET", "/salud/vivo/extra"), ("GET", "/docs"), ("GET", "/openapi.json")])
def test_protegida_sin_cookie_401(escenario, cliente_api, metodo, ruta):
    r = cliente_api.request(metodo, ruta.format(aid=escenario.aid, rid=escenario.rid), json={})
    assert (r.status_code, r.json()) == (401, SESION_REQUERIDA)
    assert r.headers["content-type"] == "application/json"


def test_cookie_inventada_401(cliente_api):
    cliente_api.cookies.set("sesion", "inventada")
    assert (cliente_api.get("/auth/yo").status_code, cliente_api.get("/auth/yo").json()) == (401, SESION_REQUERIDA)


def test_rutas_publicas_sin_sesion(escenario, cliente_api):
    """Ninguna de estas pide sesión; cada una responde lo suyo."""
    assert cliente_api.get("/salud").status_code == 200
    assert cliente_api.head("/salud").status_code == 405  # /salud solo declara GET.
    assert cliente_api.get("/salud/vivo").json() == {"estado": "ok"}
    assert cliente_api.get("/salud/listo").json() == {"estado": "ok"}
    assert cliente_api.get("/auth/modo").json() == {"acceso_prueba": False, "cuentas_locales": False}
    for ruta in ("/v1/capabilities", "/v1/health", "/v1/events"):
        assert cliente_api.get(ruta, headers=BEARER).status_code == 200
    r = cliente_api.post("/auth/ingresar", json={"usuario": USUARIO_SGA, "clave": "clave-errada"})
    assert (r.status_code, r.json()) == (401, {"detail": "Usuario o clave incorrectos"})
    r = cliente_api.post("/auth/ingresar", json={"usuario": USUARIO_SGA, "clave": CLAVE_SGA})
    assert r.status_code == 200 and r.json()["correo"] == "docente.uno@uti.edu.ec"
    r = cliente_api.post("/auth/prueba", json={})
    assert (r.status_code, r.json()) == (404, {"detail": "No encontrado"})


def test_auth_prueba_es_publica(abrir_cliente):
    c = abrir_cliente(config_cuentas_locales(acceso_prueba=True))
    r = c.post("/auth/prueba", json={})
    assert (r.status_code, r.json()) == (200, {"mensaje": "Sesión iniciada"})
    assert c.get("/auth/yo").json()["correo"] == "invitado@uti.edu.ec"


def test_metodos_no_publicos_de_rutas_publicas_piden_sesion(cliente_api):
    # Solo GET/HEAD de /salud, /auth/modo y /v1/* son públicos; otro método va por la sesión primero.
    r = cliente_api.post("/auth/modo", json={})
    assert (r.status_code, r.json()) == (401, SESION_REQUERIDA)
    r = cliente_api.post("/v1/events", json={}, headers=BEARER)
    assert (r.status_code, r.json()) == (401, SESION_REQUERIDA)


# --- Monitor (/v1/*) ----------------------------------------------------------------------------

@pytest.mark.parametrize("ruta", ["/v1/capabilities", "/v1/health", "/v1/events"])
def test_v1_sin_token_configurado_503(abrir_cliente, ruta):
    c = abrir_cliente(config_sga(monitor_token_hash=None))
    r = c.get(ruta, headers=BEARER)
    assert (r.status_code, r.json()) == (503, {"detail": "El acceso del monitor no está configurado"})


@pytest.mark.parametrize("cabecera", [None, "Bearer otro-token", f"Basic {TOKEN_MONITOR}", "Bearer ", TOKEN_MONITOR])
@pytest.mark.parametrize("ruta", ["/v1/capabilities", "/v1/health", "/v1/events"])
def test_v1_bearer_incorrecto_401(cliente_api, ruta, cabecera):
    r = cliente_api.get(ruta, headers={"Authorization": cabecera} if cabecera else {})
    assert (r.status_code, r.json()) == (401, {"detail": "Token del monitor inválido"})


def test_v1_no_acepta_la_sesion_ni_el_token_abre_otras_rutas(escenario, abrir_cliente):
    c = abrir_cliente(config_sga(), escenario.sesion_docente)
    assert c.get("/v1/capabilities").status_code == 401
    c.cookies.clear()
    r = c.get("/auth/yo", headers=BEARER)
    assert (r.status_code, r.json()) == (401, SESION_REQUERIDA)


# --- Sondas y cuotas ----------------------------------------------------------------------------

def test_sondas_no_consumen_cuota(escenario, abrir_cliente):
    c = abrir_cliente(config_sga(limite_ip_minuto=1), escenario.sesion_docente)
    esperar_minuto_holgado(5)  # 20 sondas y dos solicitudes en la misma ventana de un minuto.
    for _ in range(5):
        for metodo in ("GET", "HEAD"):
            assert c.request(metodo, "/salud/vivo").status_code == 200
            assert c.request(metodo, "/salud/listo").status_code == 200
    assert c.get("/auth/yo").status_code == 200  # La única solicitud de la cuota.
    r = c.get("/auth/yo")
    assert (r.status_code, r.json()) == (429, {"detail": "Demasiadas solicitudes"})
    # Agotada la cuota, las sondas siguen respondiendo.
    assert c.get("/salud/vivo").status_code == 200 and c.head("/salud/listo").status_code == 200


def test_sondas_no_consumen_cuota_de_usuario(escenario, abrir_cliente):
    c = abrir_cliente(config_sga(limite_usuario_minuto=1), escenario.sesion_docente)
    esperar_minuto_holgado()
    for _ in range(3):
        assert c.get("/salud/vivo").status_code == 200 and c.get("/salud/listo").status_code == 200
    assert c.get("/auth/yo").status_code == 200


def test_cuota_excedida_429_con_retry_after(escenario, abrir_cliente):
    c = abrir_cliente(config_sga(limite_usuario_minuto=1), escenario.sesion_docente)
    esperar_minuto_holgado()
    assert c.get("/auth/yo").status_code == 200
    r = c.get("/auth/yo")
    assert (r.status_code, r.json()) == (429, {"detail": "Demasiadas solicitudes"})
    assert re.fullmatch(r"[1-9]\d*", r.headers["retry-after"]) and int(r.headers["retry-after"]) <= 60
    assert r.headers["access-control-allow-origin"] == ORIGEN  # CORS envuelve el rechazo.


def test_cuota_por_ip_429_con_retry_after(abrir_cliente):
    c = abrir_cliente(config_sga(limite_ip_minuto=1))
    esperar_minuto_holgado()
    assert c.get("/auth/modo").status_code == 200
    r = c.get("/auth/modo")
    assert (r.status_code, r.json()) == (429, {"detail": "Demasiadas solicitudes"})
    assert int(r.headers["retry-after"]) >= 1


def test_chat_429_con_retry_after(escenario, abrir_cliente):
    c = abrir_cliente(config_sga(), escenario.sesion_docente)

    def pedir():
        return c.post(f"/asignaturas/{escenario.aid}/chat", json={"peticion_id": str(uuid4()), "mensaje": "Ajusta",
                                                                   "recurso_id": None, "revision": None})
    # El escenario ya tiene un pedido en cola: caben dos más.
    assert [pedir().status_code for _ in range(2)] == [202, 202]
    r = pedir()
    assert (r.status_code, r.json()) == (429, {"detail": "Espera a que terminen tus ajustes pendientes"})
    assert r.headers["retry-after"] == "30"


def test_ingreso_bloqueado_429_con_retry_after(cliente_api):
    for _ in range(4):
        assert cliente_api.post("/auth/ingresar", json={"usuario": USUARIO_SGA, "clave": "mala"}).status_code == 401
    r = cliente_api.post("/auth/ingresar", json={"usuario": USUARIO_SGA, "clave": "mala"})
    assert (r.status_code, r.json()) == (429, {"detail": "Demasiados intentos"})
    assert r.headers["retry-after"] == "900" and "set-cookie" not in r.headers


# --- Validación ---------------------------------------------------------------------------------

def _generar(e):
    return f"/asignaturas/{e.aid}/generar"


VALIDO = {"ambito": {"tipo": "clase", "id": "M2-S2"}, "herramientas": ["cuestionario"], "cantidad": 4}


@pytest.mark.parametrize("caso,kwargs", [
    ("json_roto", {"content": b"{no es json", "headers": {"Content-Type": "application/json"}}),
    ("cuerpo_vacio", {"content": b"", "headers": {"Content-Type": "application/json"}}),
    ("campo_extra", {"json": {**VALIDO, "extra": 1}}),
    ("entero_como_texto", {"json": {**VALIDO, "cantidad": "4"}}),
    ("booleano_como_entero", {"json": {**VALIDO, "cantidad": True}}),
    ("falta_campo", {"json": {"herramientas": ["cuestionario"]}}),
])
def test_cuerpo_invalido_422(escenario, abrir_cliente, caso, kwargs):
    c = abrir_cliente(config_sga(), escenario.sesion_docente)
    r = c.post(_generar(escenario), **kwargs)
    assert (r.status_code, r.json()) == (422, NO_VALIDA)


@pytest.mark.parametrize("metodo,ruta,kwargs", [
    ("GET", "/asignaturas/no-uuid/menu", {}),
    ("GET", "/asignaturas/{aid}/recursos/no-uuid", {}),
    ("GET", "/asignaturas/{aid}/chat/123", {}),
    ("PUT", "/asignaturas/{aid}/momentos/0/contexto", {"json": {"revision": 0, "texto": "x"}}),
    ("PUT", "/asignaturas/{aid}/momentos/21/contexto", {"json": {"revision": 0, "texto": "x"}}),
    ("PUT", "/asignaturas/{aid}/momentos/dos/contexto", {"json": {"revision": 0, "texto": "x"}}),
    ("GET", "/asignaturas/{aid}/descarga", {"params": {"momento": 21}}),
    ("GET", "/asignaturas/{aid}/recursos", {"params": {"limite": 201}}),
    ("GET", "/asignaturas/{aid}/recursos/{rid}/imagenes/NO-ES-HASH", {}),
    ("GET", "/asignaturas/{aid}/recursos/{rid}/exportar", {"params": {"formato": "odt"}}),
])
def test_parametro_invalido_422(escenario, abrir_cliente, metodo, ruta, kwargs):
    c = abrir_cliente(config_sga(), escenario.sesion_docente)
    r = c.request(metodo, ruta.format(aid=escenario.aid, rid=escenario.rid), **kwargs)
    assert (r.status_code, r.json()) == (422, NO_VALIDA)
    assert "no-uuid" not in r.text and "odt" not in r.text  # Sin eco de lo recibido.


# --- Límites del cuerpo -------------------------------------------------------------------------

def test_json_grande_413_con_cors(escenario, abrir_cliente):
    c = abrir_cliente(config_sga(api_json_max_bytes=1024), escenario.sesion_docente)
    r = c.post(_generar(escenario), content=b"x" * 1025, headers={"Content-Type": "application/json"})
    assert (r.status_code, r.json()) == (413, {"detail": "Solicitud demasiado grande"})
    assert r.headers["access-control-allow-origin"] == ORIGEN
    assert r.headers["access-control-allow-credentials"] == "true"


def test_json_grande_sin_content_length_413(escenario, abrir_cliente):
    c = abrir_cliente(config_sga(api_json_max_bytes=1024), escenario.sesion_docente)
    r = c.post(_generar(escenario), content=iter([b"x" * 600, b"x" * 600]), headers={"Content-Type": "application/json"})
    assert (r.status_code, r.json()) == (413, {"detail": "Solicitud demasiado grande"})


def test_post_anonimo_grande_413(abrir_cliente):
    c = abrir_cliente(config_sga(api_json_max_bytes=1024))
    r = c.post("/auth/ingresar", content=b"x" * 1025, headers={"Content-Type": "application/json"})
    assert (r.status_code, r.json()) == (413, {"detail": "Solicitud demasiado grande"})


def test_post_anonimo_grande_a_ruta_protegida(escenario, abrir_cliente):
    c = abrir_cliente(config_sga(api_json_max_bytes=1024))
    r = c.post(_generar(escenario), content=b"x" * 1025, headers={"Content-Type": "application/json"})
    # Django: cambio aceptado — LimiteJSON corre antes de autenticar, así que esto pasa a 413
    # «Solicitud demasiado grande» (con CORS). En FastAPI la sesión se comprueba primero.
    if api_impl() == "django":
        assert (r.status_code, r.json()) == (413, {"detail": "Solicitud demasiado grande"})
        assert r.headers["access-control-allow-origin"] == ORIGEN
    else:
        assert (r.status_code, r.json()) == (401, SESION_REQUERIDA)


def test_content_length_invalido_400(escenario, abrir_cliente):
    c = abrir_cliente(config_sga(), escenario.sesion_docente)
    r = c.post(_generar(escenario), content=b"{}", headers={"Content-Type": "application/json", "Content-Length": "x"})
    assert (r.status_code, r.json()) == (400, {"detail": "Longitud no válida"})


class _EnvioLento:
    """Transporte que entrega el cuerpo en dos partes con una pausa entre ellas (cliente lento)."""

    def __init__(self, app, pausa_s):
        self.app, self.pausa_s = app, pausa_s

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        resto: list[bytes] = []
        entregas = 0

        async def recibir():
            nonlocal entregas
            entregas += 1
            if entregas == 1:
                mensaje = await receive()
                cuerpo = mensaje.get("body", b"")
                resto.append(cuerpo[len(cuerpo) // 2:])
                return {"type": "http.request", "body": cuerpo[:len(cuerpo) // 2], "more_body": True}
            if entregas == 2:
                await anyio.sleep(self.pausa_s)
                return {"type": "http.request", "body": resto[0], "more_body": False}
            return await receive()

        await self.app(scope, recibir, send)


def test_carga_lenta_408(escenario, abrir_cliente):
    c = abrir_cliente(config_sga(api_json_timeout_s=0.2), escenario.sesion_docente,
                      envolver=lambda app: _EnvioLento(app, 1.0))
    r = c.post(_generar(escenario), json=VALIDO)
    assert (r.status_code, r.json()) == (408, {"detail": "Se agotó el tiempo de carga"})
    # Django: cambio aceptado — el 408 de LimiteJSON llevará también las cabeceras CORS.
    assert r.headers["access-control-allow-origin"] == ORIGEN


def test_carga_normal_con_envio_en_partes(escenario, abrir_cliente):
    c = abrir_cliente(config_sga(api_json_timeout_s=5), escenario.sesion_docente,
                      envolver=lambda app: _EnvioLento(app, 0.05))
    assert c.post(_generar(escenario), json=VALIDO).status_code == 202


# --- Cuentas locales y PDF ----------------------------------------------------------------------

def test_pdf_con_otro_content_type_415(escenario, abrir_cliente):
    c = abrir_cliente(config_cuentas_locales(), escenario.sesion_local)
    for tipo in ("application/json", "text/plain", "application/pdfx"):
        r = c.post("/silabos/pdf", content=b"%PDF-1.7", headers={"Content-Type": tipo})
        assert (r.status_code, r.json()) == (415, {"detail": "Sube el sílabo en PDF"})


def test_pdf_que_no_es_pdf_422(escenario, abrir_cliente):
    c = abrir_cliente(config_cuentas_locales(), escenario.sesion_local)
    r = c.post("/silabos/pdf", content=b"no es un pdf", headers={"Content-Type": "application/pdf"})
    assert (r.status_code, r.json()) == (422, {"detail": "El archivo no es un PDF"})


def test_pdf_de_cuenta_sga_403(escenario, abrir_cliente):
    c = abrir_cliente(config_cuentas_locales(), escenario.sesion_docente)
    r = c.post("/silabos/pdf", content=b"%PDF-1.7", headers={"Content-Type": "application/pdf"})
    assert (r.status_code, r.json()) == (403, {"detail": "Tus materias vienen del SGA"})


def test_crear_cuenta_201(escenario, abrir_cliente):
    c = abrir_cliente(config_cuentas_locales(), escenario.sesion_admin)
    r = c.post("/admin/cuentas", json={"correo": "otra.cuenta@uti.edu.ec", "clave": "clave-inicial-7"})
    assert (r.status_code, r.json()) == (201, {"correo": "otra.cuenta@uti.edu.ec"})
    r = c.post("/admin/cuentas", json={"correo": "otra.cuenta@uti.edu.ec", "clave": "clave-inicial-7"})
    assert (r.status_code, r.json()) == (422, {"detail": "Ya existe una cuenta con ese correo"})


def test_rutas_de_cuentas_locales_no_existen_sin_el_modo(escenario, abrir_cliente):
    c = abrir_cliente(config_sga(), escenario.sesion_admin)
    for metodo, ruta in (("GET", "/admin/cuentas"), ("POST", "/admin/cuentas"), ("POST", "/auth/clave")):
        r = c.request(metodo, ruta, json={"correo": "x@uti.edu.ec", "clave": "c", "actual": "a", "nueva": "n"})
        assert (r.status_code, r.json()) == (404, {"detail": "No encontrado"})


def test_admin_requiere_rol(escenario, abrir_cliente):
    c = abrir_cliente(config_cuentas_locales(), escenario.sesion_docente)
    assert (c.get("/admin/cuentas").status_code, c.get("/admin/cuentas").json()) == (403, {"detail": "Solo administradores"})
    c = abrir_cliente(config_sga(), escenario.sesion_docente)
    assert (c.get("/admin/consumo").status_code, c.get("/admin/consumo").json()) == (403, {"detail": "Solo administradores"})


def test_consumo_sin_desbloquear_403(escenario, abrir_cliente):
    c = abrir_cliente(config_sga(), escenario.sesion_docente)
    r = c.get("/consumo")
    assert (r.status_code, r.json()) == (403, {"detail": "Ingresa la clave del panel"})
    r = c.post("/consumo/desbloquear", json={"clave": "otra"})
    assert (r.status_code, r.json()) == (403, {"detail": "Clave incorrecta"})


# --- Base de datos e IA caídas ------------------------------------------------------------------

@pytest.mark.parametrize("metodo,ruta", [
    ("GET", "/auth/yo"), ("GET", "/auth/modo"), ("GET", "/asignaturas"), ("POST", "/auth/ingresar"),
    ("GET", "/materias"), ("GET", "/asignaturas/{aid}/menu"),
    ("GET", "/asignaturas/{aid}/herramientas"), ("GET", "/asignaturas/{aid}/trabajos"),
    ("GET", "/asignaturas/{aid}/recursos"), ("GET", "/asignaturas/{aid}/recursos/{rid}"),
    ("GET", "/asignaturas/{aid}/recursos/{rid_presentacion}/imagenes/{hash_}"),
    ("GET", "/asignaturas/{aid}/recursos/{rid}/exportar")])
def test_base_caida_503(escenario, abrir_cliente, metodo, ruta):
    c = abrir_cliente(config_sga(), escenario.sesion_docente)
    assert c.get("/auth/yo").status_code == 200  # La conexión ya estaba abierta en el pool.
    tumbar_base(c)
    ruta = ruta.format(aid=escenario.aid, rid=escenario.rid, rid_presentacion=escenario.rid_presentacion,
                       hash_=HASH_IMAGEN)
    r = c.request(metodo, ruta, json={"usuario": USUARIO_SGA, "clave": CLAVE_SGA})
    assert (r.status_code, r.json()) == (503, {"detail": "Servicio temporalmente no disponible"})


def test_base_caida_salud_listo_503(escenario, abrir_cliente):
    c = abrir_cliente(config_sga())
    tumbar_base(c)
    r = c.get("/salud/listo")
    assert (r.status_code, r.json()) == (503, {"estado": "no-listo"})
    assert r.headers["cache-control"] == "no-store"
    assert c.get("/salud/vivo").status_code == 200


def test_servidor_de_ia_caido_503(escenario, abrir_cliente, monkeypatch):
    def caido(*args, **kwargs):
        raise ServidorNoDisponible("detalle interno")

    monkeypatch.setattr(ServicioRecursos, "catalogo", caido)
    c = abrir_cliente(config_sga(), escenario.sesion_docente)
    r = c.get(f"/asignaturas/{escenario.aid}/herramientas")
    assert (r.status_code, r.json()) == (503, {"detail": "Servidor de IA no disponible"})
    assert "detalle interno" not in r.text


def test_salud_con_ia_caida_503(cliente_api):
    cliente_api.ia.caido = True
    r = cliente_api.get("/salud")
    assert (r.status_code, r.json()) == (503, {"estado": "degradado", "ia": False, "agentes": ["general", "ingenierias"]})
    assert MODELO not in r.text and "ia.test" not in r.text


# --- 404 y 405 ----------------------------------------------------------------------------------

def test_ruta_desconocida_404_json(escenario, abrir_cliente):
    c = abrir_cliente(config_sga(), escenario.sesion_docente)
    r = c.get("/no-existe")
    assert (r.status_code, r.json()) == (404, {"detail": "Not Found"})
    assert r.headers["content-type"] == "application/json"
    r = c.post("/no-existe", json={})
    assert (r.status_code, r.json()) == (404, {"detail": "Not Found"})


def test_ruta_con_barra_final(escenario, abrir_cliente):
    c = abrir_cliente(config_sga(), escenario.sesion_docente)
    r = c.get("/auth/yo/", follow_redirects=False)
    # Django: cambio aceptado — una ruta con barra final da 404 JSON en lugar de esta redirección 307.
    if api_impl() == "django":
        assert (r.status_code, r.json()) == (404, {"detail": "Not Found"})
        assert r.headers["content-type"] == "application/json" and "location" not in r.headers
    else:
        assert r.status_code == 307 and r.headers["location"] == "https://api.test/auth/yo"


def test_metodo_no_permitido_405_json(escenario, abrir_cliente):
    c = abrir_cliente(config_sga(), escenario.sesion_docente)
    for metodo, ruta in (("DELETE", "/auth/yo"), ("PUT", "/materias"), ("POST", f"/asignaturas/{escenario.aid}/menu")):
        r = c.request(metodo, ruta)
        assert (r.status_code, r.json()) == (405, {"detail": "Method Not Allowed"})
        assert r.headers["content-type"] == "application/json"
    assert c.delete("/auth/yo").headers["allow"] == "GET"


# --- CORS ---------------------------------------------------------------------------------------

def test_preflight_cors_origen_permitido(cliente_api):
    r = cliente_api.options("/auth/ingresar", headers={"Origin": ORIGEN, "Access-Control-Request-Method": "POST",
                                                       "Access-Control-Request-Headers": "content-type"})
    assert (r.status_code, r.text) == (200, "OK")
    assert {k: v for k, v in r.headers.items() if k != "content-length"} == {
        "vary": "Origin, Access-Control-Request-Method, Access-Control-Request-Headers, "
                "Access-Control-Request-Private-Network",
        "access-control-allow-methods": "GET, POST, PUT, DELETE",
        "access-control-max-age": "600",
        "access-control-allow-credentials": "true",
        "access-control-allow-headers": "Accept, Accept-Language, Content-Language, Content-Type",
        "access-control-allow-origin": ORIGEN,
        "content-type": "text/plain; charset=utf-8",
    }


def test_preflight_cors_origen_no_permitido(cliente_api):
    r = cliente_api.options("/auth/ingresar", headers={"Origin": "https://intruso.example",
                                                       "Access-Control-Request-Method": "POST"})
    assert (r.status_code, r.text) == (400, "Disallowed CORS origin")
    assert "access-control-allow-origin" not in r.headers


def test_respuesta_simple_lleva_cors(escenario, abrir_cliente):
    c = abrir_cliente(config_sga(), escenario.sesion_docente)
    r = c.get("/auth/yo")
    assert r.headers["access-control-allow-origin"] == ORIGEN
    assert r.headers["access-control-allow-credentials"] == "true"
    assert r.headers["vary"] == "Origin"
    r = c.get("/auth/yo", headers={"Origin": "https://intruso.example"})
    assert r.status_code == 200 and "access-control-allow-origin" not in r.headers


# --- Cookies ------------------------------------------------------------------------------------

# Django: cambio aceptado — Django agrega expires junto a max_age
COOKIE_SESION = re.compile(r'sesion=[^;"]+; HttpOnly; Max-Age=604800; Path=/; SameSite=lax; Secure')
COOKIE_BORRADA = re.compile(r'sesion=""; expires=[A-Z][a-z]{2}, \d{2} [A-Z][a-z]{2} \d{4} \d{2}:\d{2}:\d{2} GMT; '
                            r'HttpOnly; Max-Age=0; Path=/; SameSite=lax; Secure')


def test_cookie_de_ingreso_y_de_salida(cliente_api):
    r = cliente_api.post("/auth/ingresar", json={"usuario": USUARIO_SGA, "clave": CLAVE_SGA})
    assert r.status_code == 200
    [cookie] = r.headers.get_list("set-cookie")
    assert COOKIE_SESION.fullmatch(cookie), cookie
    r = cliente_api.post("/auth/salir")
    assert (r.status_code, r.json()) == (200, {"mensaje": "Sesión cerrada"})
    [cookie] = r.headers.get_list("set-cookie")
    assert COOKIE_BORRADA.fullmatch(cookie), cookie


def test_cookie_de_acceso_de_prueba(abrir_cliente):
    c = abrir_cliente(config_cuentas_locales(acceso_prueba=True))
    [cookie] = c.post("/auth/prueba", json={}).headers.get_list("set-cookie")
    assert COOKIE_SESION.fullmatch(cookie), cookie


def test_cookie_del_panel_de_consumo(escenario, abrir_cliente):
    c = abrir_cliente(config_sga(), escenario.sesion_docente)
    from tests.contrato.escenario import CLAVE_CONSUMO
    r = c.post("/consumo/desbloquear", json={"clave": CLAVE_CONSUMO})
    assert (r.status_code, r.content) == (204, b"")
    [cookie] = r.headers.get_list("set-cookie")
    assert re.fullmatch(r"consumo=\d+\.[0-9a-f]{64}; HttpOnly; Max-Age=1800; Path=/; SameSite=lax; Secure", cookie)
    assert c.get("/consumo").status_code == 200


def test_ingreso_fallido_no_deja_cookie(cliente_api):
    r = cliente_api.post("/auth/ingresar", json={"usuario": USUARIO_SGA, "clave": "mala"})
    assert r.status_code == 401 and "set-cookie" not in r.headers


# --- Fin de la sesión ---------------------------------------------------------------------------

def test_salir_y_repetir_401(escenario, abrir_cliente):
    c = abrir_cliente(config_sga(), escenario.sesion_docente)
    assert c.post("/auth/salir").status_code == 200
    c.cookies.set("sesion", escenario.sesion_docente)  # Aunque el navegador conservara la cookie.
    assert (c.get("/auth/yo").status_code, c.get("/auth/yo").json()) == (401, SESION_REQUERIDA)
    r = c.post("/auth/salir")
    assert (r.status_code, r.json()) == (401, SESION_REQUERIDA)


def test_cuenta_desactivada_401_en_la_siguiente_solicitud(escenario, abrir_cliente):
    local = abrir_cliente(config_cuentas_locales(), escenario.sesion_local)
    assert local.get("/auth/yo").json()["correo"] == CUENTA_LOCAL
    admin = abrir_cliente(config_cuentas_locales(), escenario.sesion_admin)
    r = admin.post(f"/admin/cuentas/{CUENTA_LOCAL}/estado", json={"activa": False})
    assert (r.status_code, r.content) == (204, b"")
    r = local.get("/auth/yo")
    assert (r.status_code, r.json()) == (401, SESION_REQUERIDA)


def test_clave_restablecida_cierra_la_sesion(escenario, abrir_cliente):
    local = abrir_cliente(config_cuentas_locales(), escenario.sesion_local)
    admin = abrir_cliente(config_cuentas_locales(), escenario.sesion_admin)
    assert admin.post(f"/admin/cuentas/{CUENTA_LOCAL}/clave", json={"clave": "clave-nueva-contrato-4"}).status_code == 204
    assert (local.get("/auth/yo").status_code, local.get("/auth/yo").json()) == (401, SESION_REQUERIDA)
