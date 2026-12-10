"""Piezas que comparten las vistas DRF: el cuerpo leído como lo lee FastAPI y la cookie de sesión.

`cuerpo(request, Modelo)` valida con el modelo Pydantic de `app.web.esquemas` lo que FastAPI le pasaría:
- sin cuerpo → `None` (el modelo es obligatorio: 422, aunque todos sus campos sean opcionales);
- con `application/json` o `application/*+json` → el JSON decodificado (ilegible: 422);
- sin `Content-Type` o con otro tipo → los bytes crudos, que ningún modelo acepta (422).
Un `pydantic.ValidationError` o un `ParseError` llegan a `traducir` como 422 «Solicitud no válida».
"""
from __future__ import annotations

import json

from rest_framework.exceptions import ParseError

from app.web.codificacion import _es_json

# Los atributos de la cookie de FastAPI (`app/api/auth.py`).
SESION_MAX_AGE = 7 * 24 * 3600


def cuerpo(request, modelo):
    crudo = request._request.body
    if not crudo:
        datos = None
    elif not _es_json(request.content_type or ""):
        datos = crudo
    else:
        try:
            datos = json.loads(crudo)
        except ValueError as exc:  # JSONDecodeError y UnicodeDecodeError
            raise ParseError("JSON no válido") from exc
    return modelo.model_validate(datos)


def fijar_sesion(respuesta, token: str) -> None:
    """`Set-Cookie` igual al de Starlette: sin `expires` (Django lo agrega junto a `max_age`)."""
    respuesta.set_cookie("sesion", token, max_age=SESION_MAX_AGE, httponly=True, secure=True, samesite="lax",
                         path="/")
    respuesta.cookies["sesion"]["expires"] = ""  # Un atributo vacío no se emite.


def borrar_sesion(respuesta) -> None:
    """Como `delete_cookie` de Starlette: `expires` en 1970, `Max-Age=0`, `Secure` y `HttpOnly`."""
    respuesta.delete_cookie("sesion", path="/", samesite="lax")
    respuesta.cookies["sesion"]["secure"] = True
    respuesta.cookies["sesion"]["httponly"] = True
