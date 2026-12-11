"""Punto de entrada ASGI del servidor aparte del Monitor de Agentes (uvicorn config.asgi_monitor:application).

Solo la API UTI v1 (`config.urls_monitor`), como `crear_app_monitor` de FastAPI: una sola capa
(`app.web.middleware.SoloMonitor`) en lugar de `MIDDLEWARE`, así que no hay CORS, control de acceso, cuotas,
bitácora ni `LimiteJSON`. Puede escuchar en la IP institucional sin exponer el resto de la API, que sigue en
`config.asgi`.

Cuerpos: las rutas son GET y FastAPI nunca leía el cuerpo. Django, en cambio, lo lee entero (a un archivo
temporal) antes de cualquier middleware; por eso aquí Django recibe siempre una solicitud sin cuerpo y los
bytes que mande el cliente no se leen (sin tope que vigilar ni disco que llenar).

Arranca como `config.asgi`: al importar se arma el contenedor de servicios (`obtener()`), así un entorno roto
tumba el arranque, y el ciclo de vida ASGI (`lifespan`) se responde aquí.
"""
import os

import django
from django.core.handlers.asgi import ASGIHandler
from django.core.handlers.exception import convert_exception_to_response

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
django.setup(set_prefix=False)

from app.web import contenedor  # noqa: E402  (después de django.setup())
from app.web.middleware import SoloMonitor  # noqa: E402


class ManejadorMonitor(ASGIHandler):
    """`ASGIHandler` cuya cadena es solo `SoloMonitor` (no lee `settings.MIDDLEWARE`, que es la de la API)."""

    def load_middleware(self, is_async=False):
        self._view_middleware = []
        self._template_response_middleware = []
        self._exception_middleware = []
        vista = convert_exception_to_response(self._get_response_async if is_async else self._get_response)
        capa = SoloMonitor(self.adapt_method_mode(False, vista, is_async))
        self._exception_middleware.append(capa.process_exception)
        self._middleware_chain = self.adapt_method_mode(is_async, convert_exception_to_response(capa), False)


contenedor.obtener()

_monitor = ManejadorMonitor()


async def application(scope, receive, send):
    if scope["type"] == "lifespan":
        while True:
            mensaje = await receive()
            if mensaje["type"] == "lifespan.startup":
                await send({"type": "lifespan.startup.complete"})
            elif mensaje["type"] == "lifespan.shutdown":
                await send({"type": "lifespan.shutdown.complete"})
                return
    if scope["type"] != "http":
        await _monitor(scope, receive, send)
        return
    entregado = False

    async def sin_cuerpo():
        nonlocal entregado
        if entregado:
            # Django solo vuelve a llamar para notar la desconexión: los bytes del cliente se descartan.
            while True:
                mensaje = await receive()
                if mensaje["type"] != "http.request":
                    return mensaje
        entregado = True
        return {"type": "http.request", "body": b"", "more_body": False}

    scope = {**scope, "headers": [(k, v) for k, v in scope.get("headers", [])
                                  if k.lower() not in (b"content-length", b"transfer-encoding")]}
    await _monitor(scope, sin_cuerpo, send)
