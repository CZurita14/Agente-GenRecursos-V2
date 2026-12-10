"""Entrada ASGI de Django: `config.asgi` falla al importar con un entorno roto y `LimiteJSON` acota el cuerpo.

`LimiteJSON` (ASGI puro) corre antes de Django: aplica la cuota por IP, acota el cuerpo y responde 400, 408,
413 y 429 con las cabeceras CORS del origen permitido, y registra cada rechazo en la bitácora de accesos.
"""
import asyncio
import importlib
import json
import sys

import pytest

from app.control.limites import LimiteExcedido
from app.web import contenedor
from app.web.cuerpo import LimiteJSON
from tests.contrato.escenario import config_cuentas_locales, config_sga


# --- config.asgi ----------------------------------------------------------------------------------

def _importar_asgi(monkeypatch):
    monkeypatch.delitem(sys.modules, "config.asgi", raising=False)
    return importlib.import_module("config.asgi")


def test_asgi_falla_al_importar_si_el_entorno_esta_roto(monkeypatch):
    """Un entorno roto tumba el arranque en vez de servir «sano» y fallar en la primera solicitud."""
    def roto():
        raise RuntimeError("configuración incompleta")

    monkeypatch.setattr(contenedor, "obtener", roto)
    with pytest.raises(RuntimeError, match="configuración incompleta"):
        _importar_asgi(monkeypatch)


def test_asgi_arma_el_contenedor_al_importar(monkeypatch):
    llamadas = []
    monkeypatch.setattr(contenedor, "obtener", lambda: llamadas.append(1))
    modulo = _importar_asgi(monkeypatch)
    assert llamadas == [1] and callable(modulo.application)


def test_asgi_responde_el_ciclo_de_vida(monkeypatch):
    monkeypatch.setattr(contenedor, "obtener", lambda: None)
    modulo = _importar_asgi(monkeypatch)
    enviados = []
    entradas = iter([{"type": "lifespan.startup"}, {"type": "lifespan.shutdown"}])

    async def recibir():
        return next(entradas)

    async def enviar(mensaje):
        enviados.append(mensaje["type"])

    asyncio.run(modulo.application({"type": "lifespan"}, recibir, enviar))
    assert enviados == ["lifespan.startup.complete", "lifespan.shutdown.complete"]


# --- LimiteJSON -----------------------------------------------------------------------------------

class _Control:
    def __init__(self, agotado=False):
        self.agotado, self.ips, self.registros = agotado, [], []

    def ip(self, ip, operacion, metodo):
        self.ips.append((ip, operacion, metodo))
        if self.agotado:
            raise LimiteExcedido(12)

    def registrar(self, ip, actor, operacion, metodo, estado, duracion_ms):
        self.registros.append((ip, actor, operacion, metodo, estado))


class _Servicios:
    def __init__(self, config, control):
        self.config, self.control = config, control


def _correr(config, *, metodo="PUT", ruta="/asignaturas/x/recursos/y", cuerpo=(b"{}",), cabeceras=None,
            origen="https://materiales.example", pausa=0.0, desconectar=False, control=None, sin_control=False):
    """Pasa una solicitud por LimiteJSON; devuelve (estado, cabeceras, cuerpo, lo que recibió la app, scope)."""
    control = None if sin_control else (control or _Control())
    trozos = list(cuerpo)
    if cabeceras is None:
        cabeceras = [(b"content-length", str(sum(map(len, trozos))).encode())]
    if origen:
        cabeceras = [*cabeceras, (b"origin", origen.encode())]
    scope = {"type": "http", "method": metodo, "path": ruta, "headers": cabeceras, "client": ("203.0.113.9", 1)}
    enviados, recibido = [], []

    async def recibir():
        if desconectar:
            return {"type": "http.disconnect"}
        if pausa and len(trozos) == 1:
            await asyncio.sleep(pausa)
        trozo = trozos.pop(0)
        return {"type": "http.request", "body": trozo, "more_body": bool(trozos)}

    async def enviar(mensaje):
        enviados.append(mensaje)

    async def app(scope_app, receive, send):
        recibido.append((await receive())["body"])
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    middleware = LimiteJSON(app, servicios=lambda: _Servicios(config, control))
    asyncio.run(middleware(scope, recibir, enviar))
    inicio = enviados[0]
    cabeceras_resp = {k.decode(): v.decode() for k, v in inicio["headers"]}
    contenido = b"".join(m.get("body", b"") for m in enviados[1:])
    return inicio["status"], cabeceras_resp, contenido, recibido, scope


def test_cuerpo_valido_pasa_entero_y_marca_la_cuota():
    control = _Control()
    estado, _, contenido, recibido, scope = _correr(config_sga(), cuerpo=(b'{"a"', b":1}"), control=control)
    assert (estado, contenido, recibido) == (200, b"ok", [b'{"a":1}'])
    assert control.ips == [("203.0.113.9", "recurso", "PUT")] and control.registros == []
    assert scope["genrecursos.cuota_ip"] is True


@pytest.mark.parametrize("caso,estado,detalle", [
    ("largo", 413, "Solicitud demasiado grande"),
    ("fragmentado", 413, "Solicitud demasiado grande"),
    ("longitud_invalida", 400, "Longitud no válida"),
    ("longitud_negativa", 413, "Solicitud demasiado grande"),
    ("lento", 408, "Se agotó el tiempo de carga"),
    ("desconexion", 400, "Carga interrumpida"),
])
def test_rechazos_con_cors_y_bitacora(caso, estado, detalle):
    config = config_sga(api_json_max_bytes=6, api_json_timeout_s=0.05)
    argumentos = {
        "largo": {"cuerpo": (b"x" * 7,)},
        "fragmentado": {"cuerpo": (b"xxxx", b"xxxx"), "cabeceras": []},
        "longitud_invalida": {"cabeceras": [(b"content-length", b"x")]},
        "longitud_negativa": {"cabeceras": [(b"content-length", b"-1")]},
        "lento": {"cuerpo": (b"{", b"}"), "pausa": 1.0},
        "desconexion": {"desconectar": True},
    }[caso]
    control = _Control()
    obtenido, cabeceras, contenido, recibido, _ = _correr(config, control=control, **argumentos)
    assert (obtenido, json.loads(contenido)) == (estado, {"detail": detalle}) and recibido == []
    assert cabeceras["content-type"] == "application/json"
    assert cabeceras["access-control-allow-origin"] == "https://materiales.example"
    assert cabeceras["access-control-allow-credentials"] == "true" and cabeceras["vary"] == "Origin"
    assert control.registros == [("203.0.113.9", None, "recurso", "PUT", estado)]


def test_origen_ajeno_no_recibe_allow_origin():
    estado, cabeceras, *_ = _correr(config_sga(api_json_max_bytes=6), cuerpo=(b"x" * 7,),
                                    origen="https://intruso.example")
    assert estado == 413 and "access-control-allow-origin" not in cabeceras
    # Como el CORSMiddleware de Starlette: con Origin, `allow-credentials` va siempre; `Vary` también.
    assert cabeceras["access-control-allow-credentials"] == "true" and cabeceras["vary"] == "Origin"
    estado, cabeceras, *_ = _correr(config_sga(api_json_max_bytes=6), cuerpo=(b"x" * 7,), origen=None)
    assert estado == 413 and cabeceras == {"content-type": "application/json", "content-length": "39",
                                           "vary": "Origin"}


def test_cuota_agotada_429_antes_de_leer():
    control = _Control(agotado=True)
    estado, cabeceras, contenido, recibido, _ = _correr(config_sga(), cuerpo=(b"x" * 10_000_000,), control=control)
    assert (estado, json.loads(contenido)) == (429, {"detail": "Demasiadas solicitudes"})
    assert cabeceras["retry-after"] == "12" and recibido == []
    assert cabeceras["access-control-allow-origin"] == "https://materiales.example"
    assert control.registros == [("203.0.113.9", None, "recurso", "PUT", 429)]


def test_base_caida_en_la_cuota_503():
    import psycopg

    class Caido(_Control):
        def ip(self, *a):
            raise psycopg.OperationalError("base caída")

    estado, _, contenido, *_ = _correr(config_sga(), control=Caido())
    assert (estado, json.loads(contenido)) == (503, {"detail": "Servicio temporalmente no disponible"})


def test_get_y_sin_control_pasan_sin_tocar_nada():
    control = _Control(agotado=True)
    estado, *_ , scope = _correr(config_sga(), metodo="GET", cuerpo=(b"",), control=control)
    assert estado == 200 and control.ips == [] and "genrecursos.cuota_ip" not in scope
    # Sin AUTH_SECRETO no hay control: solo el tope del cuerpo.
    estado, *_ = _correr(config_sga(api_json_max_bytes=6), cuerpo=(b"x" * 7,), sin_control=True)
    assert estado == 413


def test_tope_propio_del_pdf_con_cuentas_locales():
    config = config_cuentas_locales(api_json_max_bytes=6, silabo_pdf_max_bytes=2048)
    estado, *_ = _correr(config, metodo="POST", ruta="/silabos/pdf", cuerpo=(b"x" * 100,))
    assert estado == 200
    estado, *_ = _correr(config_sga(api_json_max_bytes=6, silabo_pdf_max_bytes=2048), metodo="POST",
                         ruta="/silabos/pdf", cuerpo=(b"x" * 100,))
    assert estado == 413


# --- Ronda de corrección 1 ------------------------------------------------------------------------

def test_cuotas_concurrentes_no_hacen_fila_en_un_solo_hilo():
    """La cuota de varias solicitudes a la vez corre en paralelo, no detrás de un único hilo del proceso."""
    import time

    class Lento(_Control):
        def ip(self, ip, operacion, metodo):
            time.sleep(0.3)

    config, n = config_sga(), 5

    async def una():
        cuerpo = [b"{}"]

        async def recibir():
            return {"type": "http.request", "body": cuerpo.pop() if cuerpo else b"", "more_body": False}

        async def enviar(mensaje):
            pass

        async def app(scope, receive, send):
            await receive()
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b""})

        control = Lento()
        scope = {"type": "http", "method": "POST", "path": "/auth/ingresar", "client": ("203.0.113.9", 1),
                 "headers": [(b"content-length", b"2")]}
        await LimiteJSON(app, servicios=lambda: _Servicios(config, control))(scope, recibir, enviar)

    async def todas():
        await asyncio.gather(*(una() for _ in range(n)))

    inicio = time.monotonic()
    asyncio.run(todas())
    assert time.monotonic() - inicio < 0.3 * n * 0.6  # En fila serían 1,5 s.


@pytest.mark.parametrize("metodo", ["GET", "HEAD", "DELETE", "OPTIONS"])
def test_metodo_sin_cuerpo_con_cuerpo_grande_413(metodo):
    control = _Control()
    estado, cabeceras, contenido, recibido, _ = _correr(config_sga(api_json_max_bytes=6), metodo=metodo,
                                                        ruta="/auth/yo", cuerpo=(b"x" * 7,), control=control)
    assert (estado, json.loads(contenido), recibido) == (413, {"detail": "Solicitud demasiado grande"}, [])
    assert cabeceras["access-control-allow-origin"] == "https://materiales.example"
    assert control.ips == []  # La cuota de estos métodos la cobra ControlAcceso, no LimiteJSON.


def test_get_con_cuerpo_fragmentado_sin_longitud_413():
    estado, *_ = _correr(config_sga(api_json_max_bytes=6), metodo="GET", ruta="/auth/yo",
                         cuerpo=(b"xxxx", b"xxxx"), cabeceras=[(b"transfer-encoding", b"chunked")])
    assert estado == 413


def test_get_con_cuerpo_lento_408():
    estado, _, contenido, recibido, _ = _correr(config_sga(api_json_timeout_s=0.05), metodo="GET",
                                                ruta="/auth/yo", cuerpo=(b"{", b"}"), pausa=1.0)
    assert (estado, json.loads(contenido), recibido) == (408, {"detail": "Se agotó el tiempo de carga"}, [])


def test_get_con_cuerpo_chico_pasa_con_cuerpo_vacio():
    """Como FastAPI, que nunca leía estos cuerpos: la vista no recibe nada y la respuesta no cambia."""
    control = _Control()
    estado, _, _, recibido, scope = _correr(config_sga(), metodo="GET", ruta="/auth/yo", cuerpo=(b'{"a"', b":1}"),
                                            control=control)
    assert (estado, recibido) == (200, [b""])
    assert control.ips == [] and "genrecursos.cuota_ip" not in scope


@pytest.mark.parametrize("metodo", ["GET", "HEAD"])
@pytest.mark.parametrize("ruta", ["/salud/vivo", "/salud/listo"])
def test_sondas_con_cuerpo_nunca_cobran_cuota(metodo, ruta):
    control = _Control(agotado=True)
    estado, *_ = _correr(config_sga(), metodo=metodo, ruta=ruta, cuerpo=(b"{}",), control=control)
    assert estado == 200 and control.ips == [] and control.registros == []
