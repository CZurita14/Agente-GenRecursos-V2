"""Piezas que comparten las vistas DRF: el cuerpo y los parámetros leídos como FastAPI, y la cookie de sesión.

`parametro(valor, tipo)` valida un parámetro de ruta (`<str:…>`) como FastAPI valida el suyo: con Pydantic en
modo laxo sobre el texto recibido (`UUID` acepta las mismas grafías). Lo inválido es 422 «Solicitud no válida».

`cuerpo(request, Modelo)` valida con el modelo Pydantic de `app.web.esquemas` lo que FastAPI le pasaría:
- sin cuerpo → `None` (el modelo es obligatorio: 422, aunque todos sus campos sean opcionales);
- con `application/json` o `application/*+json` → el JSON decodificado (ilegible: 422);
- sin `Content-Type` o con otro tipo → los bytes crudos, que ningún modelo acepta (422).
Un `pydantic.ValidationError` o un `ParseError` llegan a `traducir` como 422 «Solicitud no válida».
"""
from __future__ import annotations

from functools import lru_cache
import json

from pydantic import TypeAdapter
from rest_framework.exceptions import ParseError

from app.web.codificacion import es_json

# Los atributos de la cookie de FastAPI (`app/api/auth.py`).
SESION_MAX_AGE = 7 * 24 * 3600


@lru_cache(maxsize=None)
def _adaptador(tipo) -> TypeAdapter:
    return TypeAdapter(tipo)


def parametro(valor: str, tipo):
    """El parámetro de ruta convertido a `tipo`; un `pydantic.ValidationError` es 422 en `traducir`."""
    return _adaptador(tipo).validate_python(valor)


def cuerpo(request, modelo):
    crudo = request._request.body
    if not crudo:
        datos = None
    elif not es_json(request.content_type or ""):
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
    """Cookie vencida con `Max-Age=0`, `Secure`, `HttpOnly` y `SameSite=lax`, como la de FastAPI.

    Única diferencia: Django fija `expires` en 1970, y `delete_cookie` de Starlette manda `expires=0`, que
    se escribe como el instante actual. Las dos fechas ya vencieron y `Max-Age=0` manda sobre ambas.
    """
    respuesta.delete_cookie("sesion", path="/", samesite="lax")
    respuesta.cookies["sesion"]["secure"] = True
    respuesta.cookies["sesion"]["httponly"] = True
