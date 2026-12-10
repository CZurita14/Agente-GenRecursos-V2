"""Mapa de excepciones a respuestas JSON: los mismos códigos y textos que hoy da FastAPI.

`traducir(exc)` es la única tabla. La usan:
- `manejador_drf` (el `EXCEPTION_HANDLER` de DRF, para las vistas de DRF);
- `ControlAcceso` (sus propios fallos y `process_exception` de las vistas de Django que no son de DRF);
- `LimiteJSON` (la cuota por IP antes de leer el cuerpo), en ASGI puro.

Nunca hay eco del mensaje de la excepción ni de lo recibido. Un error inesperado responde 500 y registra
solo el nombre de su tipo (los mensajes pueden llevar correos, SQL o valores del cliente).
"""
from __future__ import annotations

import json
import logging

import django.db
import psycopg
import pydantic
from django.http import Http404, HttpResponse
from rest_framework import exceptions as drf

from app.auth.servicio import AuthError
from app.control.limites import LimiteExcedido
from app.errores import ErrorDominio
from app.llm.cliente import ServidorNoDisponible

log = logging.getLogger(__name__)

SERVICIO_NO_DISPONIBLE = "Servicio temporalmente no disponible"
NO_VALIDA = "Solicitud no válida"
ERROR_INTERNO = "No se pudo completar la solicitud"
NO_ENCONTRADO = "Not Found"
METODO_NO_PERMITIDO = "Method Not Allowed"


def json_bytes(datos) -> bytes:
    """JSON como el de `JSONResponse` de Starlette: compacto, UTF-8 sin escapar y sin NaN."""
    return json.dumps(datos, ensure_ascii=False, allow_nan=False, indent=None, separators=(",", ":")).encode("utf-8")


def respuesta_json(datos, estado: int = 200, cabeceras: dict[str, str] | None = None) -> HttpResponse:
    respuesta = HttpResponse(json_bytes(datos), status=estado, content_type="application/json")
    for nombre, valor in (cabeceras or {}).items():
        respuesta[nombre] = valor
    return respuesta


def traducir(exc: BaseException) -> tuple[int, str, dict[str, str]]:
    """(estado, texto de `detail`, cabeceras) para cualquier excepción."""
    if isinstance(exc, LimiteExcedido):
        return 429, "Demasiadas solicitudes", {"Retry-After": str(exc.reintentar)}
    if isinstance(exc, AuthError):
        # Como el manejador de FastAPI: un `reintentar` de 0 no manda Retry-After.
        return exc.codigo, exc.mensaje, ({"Retry-After": str(exc.reintentar)} if exc.reintentar else {})
    if isinstance(exc, ErrorDominio):
        return exc.codigo, exc.mensaje, ({"Retry-After": str(exc.reintentar)} if exc.reintentar is not None else {})
    if isinstance(exc, ServidorNoDisponible):
        return 503, "Servidor de IA no disponible", {}
    if isinstance(exc, (psycopg.Error, django.db.Error)):
        # Incluye `LockNotAvailable` (el candado ocupado de «Preparar el parcial»), igual que en FastAPI.
        return 503, SERVICIO_NO_DISPONIBLE, {}
    if isinstance(exc, (pydantic.ValidationError, drf.ValidationError, drf.ParseError, drf.UnsupportedMediaType)):
        return 422, NO_VALIDA, {}
    if isinstance(exc, drf.MethodNotAllowed):
        return 405, METODO_NO_PERMITIDO, {}
    if isinstance(exc, (Http404, drf.NotFound)):
        return 404, NO_ENCONTRADO, {}
    log.warning("Solicitud fallida (%s)", type(exc).__name__)
    return 500, ERROR_INTERNO, {}


def respuesta_error(exc: BaseException) -> HttpResponse:
    estado, detalle, cabeceras = traducir(exc)
    return respuesta_json({"detail": detalle}, estado, cabeceras)


def manejador_drf(exc, context):
    """`EXCEPTION_HANDLER` de DRF: nunca devuelve `None` (DRF volvería a lanzar la excepción)."""
    return respuesta_error(exc)
