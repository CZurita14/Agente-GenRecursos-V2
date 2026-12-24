"""Punto de entrada ASGI de Django (uvicorn config.asgi:application).

Orden: `LimiteJSON` (cuota por IP y tope del cuerpo, antes de que Django lea nada) →
`TopeSimultaneas` (40 a la vez; las demás esperan) → Django (`Cors` →
`ControlAcceso`) → vistas.

Al importar se arma el contenedor de servicios (`obtener()`): un entorno roto (configuración incompleta,
agentes o catálogo ilegibles) tumba el arranque en vez de dejar un proceso «sano» que falla en cada solicitud.

El ciclo de vida ASGI (`lifespan`) se responde aquí: el `ASGIHandler` de Django solo acepta `http`.
"""
import os

from django.core.asgi import get_asgi_application

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")

_django = get_asgi_application()

from app.web import contenedor  # noqa: E402  (después de django.setup())
from app.web.cuerpo import LimiteJSON  # noqa: E402
from app.web.tope import TopeSimultaneas  # noqa: E402

contenedor.obtener()

_api = LimiteJSON(TopeSimultaneas(_django))


async def application(scope, receive, send):
    if scope["type"] == "lifespan":
        while True:
            mensaje = await receive()
            if mensaje["type"] == "lifespan.startup":
                await send({"type": "lifespan.startup.complete"})
            elif mensaje["type"] == "lifespan.shutdown":
                await send({"type": "lifespan.shutdown.complete"})
                return
    await _api(scope, receive, send)
