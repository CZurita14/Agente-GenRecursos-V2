"""Rutas del servidor aparte del Monitor de Agentes (`config.asgi_monitor`): solo la API UTI v1 (`/v1/*`).

`URLS_MONITOR` también entra en `config.urls` (la API las sirve igual, como FastAPI). Todo lo demás es 404 JSON
con los textos de FastAPI; los manejadores son los de la API.
"""
from django.urls import path

from app.web.vistas import monitor

URLS_MONITOR = [
    path("v1/capabilities", monitor.Capacidades.as_view()),
    path("v1/health", monitor.Salud.as_view()),
    path("v1/events", monitor.Eventos.as_view()),
]

urlpatterns = list(URLS_MONITOR)

handler400 = "config.urls.solicitud_incorrecta"
handler403 = "config.urls.prohibido"
handler404 = "config.urls.no_encontrado"
handler500 = "config.urls.error_interno"
