"""Cuotas por IP bajo Django: la IP sale del transporte y `X-Forwarded-For` solo cuenta desde un proxy confiable.

Las pruebas HTTP van contra la app ASGI de Django (LimiteJSON → Django → ControlAcceso) sobre el esquema de la
prueba, con la misma fábrica de conexiones del contrato. Ninguna ruta de estas pruebas tiene vista todavía: las
públicas responden 404 JSON, y eso basta para ver si la cuota se consumió (429) o no.
"""
import pytest
from django.test import RequestFactory
from starlette.testclient import TestClient

from app.control.identidad import ProxyInvalido
from app.errores import ErrorDominio
from app.web.identidad import autorizar_monitor, ip_cliente_django, ip_de_scope
from tests.contrato.apoyo import app_django, esperar_minuto_holgado
from tests.contrato.escenario import BASE_URL, FabricaConexiones, TransporteIA, config_sga

PROXY = "10.0.0.5"
CONFIABLES = ["10.0.0.0/24"]
DEMASIADAS = (429, {"detail": "Demasiadas solicitudes"})


@pytest.fixture
def abrir(conn):
    """`abrir(config, ip)`: cliente de la app Django cuyo transporte llega desde `ip`."""
    fabrica, pila = FabricaConexiones(conn._esquema), []

    def _abrir(config, ip):
        cliente = TestClient(app_django(config, conexion=fabrica, transporte=TransporteIA()), base_url=BASE_URL,
                             headers={"Origin": config.api_origen}, client=(ip, 40000))
        pila.append(cliente.__enter__())
        return cliente

    yield _abrir
    for cliente in pila:
        cliente.__exit__(None, None, None)
    fabrica.cerrar()


def _estado(r):
    return r.status_code, r.json()


# --- La IP que se usa ----------------------------------------------------------------------------

def _solicitud(remota, xff=None):
    extra = {"HTTP_X_FORWARDED_FOR": xff} if xff is not None else {}
    return RequestFactory().get("/auth/modo", REMOTE_ADDR=remota, **extra)


def test_ip_directa_sin_proxy():
    assert ip_cliente_django(_solicitud("203.0.113.9", "198.51.100.1"), []) == "203.0.113.9"


def test_ip_de_un_proxy_confiable_toma_el_ultimo_salto_no_confiable():
    solicitud = _solicitud(PROXY, "198.51.100.1, 203.0.113.7, 10.0.0.6")
    assert ip_cliente_django(solicitud, CONFIABLES) == "203.0.113.7"


def test_ip_mapeada_y_sin_transporte():
    assert ip_cliente_django(_solicitud("::ffff:203.0.113.9"), []) == "203.0.113.9"
    solicitud = RequestFactory().get("/auth/modo")
    del solicitud.META["REMOTE_ADDR"]
    assert ip_cliente_django(solicitud, []) == "sin-ip"


@pytest.mark.parametrize("xff", ["no-es-ip", "1.1.1.1," * 10 + "1.1.1.1", "1" * 2049])
def test_cadena_invalida_desde_proxy_confiable(xff):
    with pytest.raises(ProxyInvalido):
        ip_cliente_django(_solicitud(PROXY, xff), CONFIABLES)


def test_ip_del_scope_igual_que_la_de_django():
    """LimiteJSON (ASGI) y ControlAcceso (Django) cuentan la misma IP; con varias cabeceras, Django las une."""
    scope = {"type": "http", "client": (PROXY, 1), "headers": [(b"x-forwarded-for", b"198.51.100.1"),
                                                              (b"x-forwarded-for", b"203.0.113.7")]}
    assert ip_de_scope(scope, CONFIABLES) == "203.0.113.7"
    assert ip_de_scope({"type": "http", "headers": []}, CONFIABLES) == "sin-ip"


# --- Token del monitor (/v1/*) --------------------------------------------------------------------

def _monitor(cabecera=None):
    extra = {"HTTP_AUTHORIZATION": cabecera} if cabecera is not None else {}
    return RequestFactory().get("/v1/health", **extra)


def test_autorizar_monitor_con_el_token_correcto():
    from tests.contrato.escenario import TOKEN_MONITOR
    config = config_sga()
    assert autorizar_monitor(_monitor(f"Bearer {TOKEN_MONITOR}"), config) == config.monitor_agent_id
    assert autorizar_monitor(_monitor(f"bearer  {TOKEN_MONITOR} "), config) == config.monitor_agent_id


@pytest.mark.parametrize("cabecera", [None, "Bearer otro-token", "Basic x", "Bearer ", "solo-token"])
def test_autorizar_monitor_rechaza_401(cabecera):
    with pytest.raises(ErrorDominio) as exc:
        autorizar_monitor(_monitor(cabecera), config_sga())
    assert (exc.value.codigo, exc.value.mensaje) == (401, "Token del monitor inválido")


def test_autorizar_monitor_sin_token_configurado_503():
    with pytest.raises(ErrorDominio) as exc:
        autorizar_monitor(_monitor("Bearer x"), config_sga(monitor_token_hash=None))
    assert (exc.value.codigo, exc.value.mensaje) == (503, "El acceso del monitor no está configurado")


# --- Cuotas por IP con la app Django --------------------------------------------------------------

def test_dos_ips_no_comparten_cuota(abrir):
    config = config_sga(limite_ip_minuto=1)
    a, b = abrir(config, "203.0.113.1"), abrir(config, "203.0.113.2")
    esperar_minuto_holgado()
    assert a.get("/auth/modo").status_code == 404  # Sin vista todavía: la cuota sí se consumió.
    assert b.get("/auth/modo").status_code == 404  # Otra IP, otra cuota.
    r = a.get("/auth/modo")
    assert _estado(r) == DEMASIADAS and int(r.headers["retry-after"]) >= 1
    assert _estado(b.get("/auth/modo")) == DEMASIADAS


def test_xff_desde_proxy_confiable(abrir):
    """Detrás del proxy confiable cada cliente tiene su cuota; el proxy no la comparte entre todos."""
    proxy = abrir(config_sga(limite_ip_minuto=1, proxies_confiables=CONFIABLES), PROXY)
    esperar_minuto_holgado()
    uno, otro = {"X-Forwarded-For": "203.0.113.1"}, {"X-Forwarded-For": "203.0.113.2"}
    assert proxy.get("/auth/modo", headers=uno).status_code == 404
    assert proxy.get("/auth/modo", headers=otro).status_code == 404
    assert _estado(proxy.get("/auth/modo", headers=uno)) == DEMASIADAS
    # Lo que el cliente antepone a la cadena no lo saca de su cuota.
    assert _estado(proxy.get("/auth/modo", headers={"X-Forwarded-For": "198.51.100.9, 203.0.113.2"})) == DEMASIADAS


def test_xff_desde_proxy_no_confiable_da_400(abrir):
    """Un X-Forwarded-For de quien no es proxy confiable no cambia la cuota; una cadena ilegible del proxy da 400."""
    config = config_sga(limite_ip_minuto=1, proxies_confiables=CONFIABLES)
    cliente, proxy = abrir(config, "203.0.113.50"), abrir(config, PROXY)
    esperar_minuto_holgado()
    assert cliente.get("/auth/modo", headers={"X-Forwarded-For": "198.51.100.1"}).status_code == 404
    # Otra IP inventada en la cabecera: la cuota sigue siendo la del transporte, ya agotada.
    assert _estado(cliente.get("/auth/modo", headers={"X-Forwarded-For": "198.51.100.2"})) == DEMASIADAS
    r = proxy.get("/auth/modo", headers={"X-Forwarded-For": "no-es-ip"})
    assert _estado(r) == (400, {"detail": "Cadena de proxy inválida"})
    assert r.headers["access-control-allow-origin"] == config.api_origen
    # Los rechazos tienen su propia cuota: nunca consumen la del proxy legítimo.
    assert proxy.get("/auth/modo", headers={"X-Forwarded-For": "203.0.113.60"}).status_code == 404
    assert _estado(proxy.get("/auth/modo", headers={"X-Forwarded-For": "otra-basura"})) == DEMASIADAS


def test_post_con_cuerpo_consume_la_cuota_una_sola_vez(abrir):
    """LimiteJSON aplica la cuota por IP antes de leer el cuerpo; ControlAcceso no la vuelve a cobrar."""
    cliente = abrir(config_sga(limite_ip_minuto=2), "203.0.113.70")
    esperar_minuto_holgado()
    assert cliente.post("/auth/ingresar", json={}).status_code == 404  # 1 de 2.
    assert cliente.get("/auth/modo").status_code == 404                # 2 de 2.
    assert _estado(cliente.get("/auth/modo")) == DEMASIADAS


def test_cuerpo_grande_tambien_consume_cuota(abrir):
    cliente = abrir(config_sga(limite_ip_minuto=1, api_json_max_bytes=16), "203.0.113.80")
    esperar_minuto_holgado()
    r = cliente.post("/auth/ingresar", content=b"x" * 17, headers={"Content-Type": "application/json"})
    assert _estado(r) == (413, {"detail": "Solicitud demasiado grande"})
    r = cliente.post("/auth/ingresar", content=b"x" * 17, headers={"Content-Type": "application/json"})
    assert _estado(r) == DEMASIADAS and r.headers["access-control-allow-origin"] == "https://materiales.example"
