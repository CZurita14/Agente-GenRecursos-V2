"""Rutas de Django. FastAPI sigue sirviendo la API hasta el corte; la Tarea 10 agrega el resto de las vistas.

Sin barra final (`APPEND_SLASH = False`). Lo que no existe responde 404 JSON y un fallo no previsto 500 JSON,
con los textos de FastAPI.
"""
from django.urls import path

from app.web.excepciones import ERROR_INTERNO, NO_ENCONTRADO, respuesta_json
from app.web.vistas.salud import Salud

urlpatterns = [
    path("salud", Salud.as_view()),
]


def no_encontrado(request, exception=None):
    return respuesta_json({"detail": NO_ENCONTRADO}, 404)


def error_interno(request):
    return respuesta_json({"detail": ERROR_INTERNO}, 500)


handler404 = "config.urls.no_encontrado"
handler500 = "config.urls.error_interno"
