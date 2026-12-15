"""`ControlAcceso`: el control de acceso de `app/api/aplicacion.py` (middleware `acceso`) en Django.

Va después de `Cors` en `MIDDLEWARE`, así que sus rechazos también llevan CORS. Reglas, como hoy:
- `GET`/`HEAD` exactos de `/salud/vivo` y `/salud/listo` pasan sin cuotas, sesión ni bitácora.
- Cuota por IP (`control.ip`), salvo que `LimiteJSON` ya la cobró (marca `genrecursos.cuota_ip`).
- `X-Forwarded-For` ilegible desde un proxy confiable → 400 «Cadena de proxy inválida».
- Todo método que no sea GET, HEAD u OPTIONS exige `Origin` igual a `API_ORIGEN` → 403.
- Públicas: GET/HEAD de `/salud`, `/auth/modo` y `/v1/*` (que se autentica con su token, ver
  `app.web.identidad.autorizar_monitor`), y POST de `/auth/ingresar` y `/auth/prueba`. El resto exige la
  cookie `sesion` vigente (`ServicioAuth.identificar`) → si no, 401 «Sesión requerida»; luego la cuota por
  usuario (`control.usuario`).
- Siempre, también en los rechazos, `control.registrar` con la IP, el usuario (si lo hay), la operación
  sin datos de la URL, el método, el estado y la duración.

`request.usuario` y `request.ip` quedan en la solicitud de Django. Las vistas de ingreso y de prueba fijan
el usuario en `request._request.usuario` (la solicitud de Django detrás de la de DRF) para que la bitácora
lo registre.

Formato: un 204 conserva `Content-Type: application/json` (DRF lo quita cuando el cuerpo está vacío y
FastAPI lo manda). Las excepciones de las vistas de Django que no son de DRF pasan por el mismo mapa que
`manejador_drf` (`process_exception`).
"""
from __future__ import annotations

import time

from app.control.identidad import ProxyInvalido, operacion_segura
from app.web import contenedor
from app.web.cuerpo import MARCA_CUOTA, SONDAS
from app.web.excepciones import respuesta_error, respuesta_json
from app.web.identidad import ip_cliente_django

PUBLICAS_LECTURA = frozenset({"/salud", "/auth/modo"})
PUBLICAS_POST = frozenset({"/auth/ingresar", "/auth/prueba"})


def _formato_fastapi(respuesta) -> None:
    """Cabeceras como las de FastAPI.

    - Un 204 conserva `Content-Type: application/json` (DRF lo quita con el cuerpo vacío).
    - `Allow` solo en el 405 y sin `OPTIONS` (DRF la agrega a toda respuesta y siempre lista `OPTIONS`;
      FastAPI la manda solo al rechazar el método, con los métodos que la ruta declara).
    """
    if respuesta.status_code == 204 and not respuesta.has_header("Content-Type"):
        respuesta["Content-Type"] = "application/json"
    if respuesta.has_header("Allow"):
        if respuesta.status_code != 405:
            del respuesta["Allow"]
        else:
            metodos = [m.strip() for m in respuesta["Allow"].split(",") if m.strip() and m.strip() != "OPTIONS"]
            respuesta["Allow"] = ", ".join(metodos)


def es_publica(metodo: str, ruta: str) -> bool:
    return ((metodo in {"GET", "HEAD"} and (ruta in PUBLICAS_LECTURA or ruta.startswith("/v1/")))
            or (metodo == "POST" and ruta in PUBLICAS_POST))


# TEMPORAL: la retira la 12f (cuando ninguna vista pida ya el puente).
def _soltar_orm() -> None:
    """Devuelve al pool la conexión del ORM que tomaron la cuota y la sesión, antes de la vista.

    La vista puede pedir el puente (`/consumo`, `/admin/consumo`, `/v1/*`), que sale del mismo pool `default`:
    sin esto, el hilo retendría dos cupos durante toda la vista (Tarea 6). Con `CONN_MAX_AGE = 0`, `close()` la
    devuelve al pool; una vista que use el ORM toma otra. Dentro de un `atomic()` (pruebas que envuelven la
    solicitud) no se toca.
    """
    from django.db import connection
    if not connection.in_atomic_block:
        connection.close()


class ControlAcceso:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if request.method in {"GET", "HEAD"} and request.path in SONDAS:
            return self.get_response(request)
        inicio = time.monotonic()
        servicios = contenedor.obtener()
        config, control = servicios.config, servicios.control
        request.usuario = None
        try:
            ip, proxy_invalido = ip_cliente_django(request, config.proxies_confiables), False
        except ProxyInvalido:
            ip, proxy_invalido = "proxy-invalido", True  # Cuota separada; nunca la del proxy legítimo.
        request.ip = ip  # El registro de ingresos guarda la misma IP que usan las cuotas.
        operacion = operacion_segura(request.path)
        try:
            respuesta = self._proteger(request, servicios, ip, operacion, proxy_invalido)
        except Exception as exc:  # noqa: BLE001 - el mapa decide (429, 503 o 500 sin detalle)
            respuesta = respuesta_error(exc)
        _formato_fastapi(respuesta)
        if control is not None:
            control.registrar(ip, request.usuario, operacion, request.method, respuesta.status_code,
                              int((time.monotonic() - inicio) * 1000))
        return respuesta

    def _proteger(self, request, servicios, ip, operacion, proxy_invalido):
        config, control = servicios.config, servicios.control
        if control is not None and not getattr(request, "scope", {}).get(MARCA_CUOTA):
            control.ip(ip, operacion, request.method)
        if proxy_invalido:
            return respuesta_json({"detail": "Cadena de proxy inválida"}, 400)
        if request.method not in {"GET", "HEAD", "OPTIONS"} and request.headers.get("origin") != config.api_origen:
            return respuesta_json({"detail": "Origen no permitido"}, 403)
        if not es_publica(request.method, request.path):
            usuario = None
            token = request.COOKIES.get("sesion")
            if servicios.auth is not None and token:
                usuario = servicios.auth.identificar(token)
            if usuario is None:
                return respuesta_json({"detail": "Sesión requerida"}, 401)
            request.usuario = usuario
            if control is not None:
                control.usuario(usuario, operacion, request.method)
        _soltar_orm()
        return self.get_response(request)

    def process_exception(self, request, exception):
        """Vistas de Django que no son de DRF: el mismo mapa (DRF ya maneja las suyas con `manejador_drf`)."""
        return respuesta_error(exception)


class SoloMonitor:
    """Única capa del servidor aparte del Monitor (`config.asgi_monitor`), como `crear_app_monitor` de FastAPI.

    Sin CORS, sesión, `Origin`, cuotas ni bitácora: `/v1/*` se autentica con su token en la vista. Tampoco
    valida `Host` (no hay `CommonMiddleware`), como Starlette: el Monitor escucha en la IP institucional y la
    lista `ALLOWED_HOSTS` de la API no se amplía. Lo que sí hace:
    - resuelve con `config.urls_monitor` (solo `/v1/*`; el resto es 404 JSON);
    - deja `Allow` y el 204 como FastAPI (`_formato_fastapi`) y pone `Content-Length` (lo hacía Starlette);
    - las excepciones fuera de DRF pasan por el mismo mapa (`respuesta_error`).
    """
    URLCONF = "config.urls_monitor"

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        request.urlconf = self.URLCONF
        respuesta = self.get_response(request)
        _formato_fastapi(respuesta)
        if not respuesta.streaming and not respuesta.has_header("Content-Length"):
            respuesta["Content-Length"] = str(len(respuesta.content))
        return respuesta

    def process_exception(self, request, exception):
        return respuesta_error(exception)
