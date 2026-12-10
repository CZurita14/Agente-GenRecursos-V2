"""Piezas que comparten las vistas DRF: el cuerpo y los parámetros leídos como FastAPI, las descargas con sus
cabeceras y la cookie de sesión. `consulta` lee un parámetro de query y `descarga` arma la respuesta binaria.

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

from django.http import HttpResponse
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


def consulta(request, nombre: str, tipo, omision=None, *, lista: bool = False):
    """Un parámetro de query leído como FastAPI 0.165 (`_get_multidict_value`) y validado con `tipo`.

    - Ausente → `omision`, sin validarla. Si es una lista (`lista=True`), una lista vacía también.
    - Repetido sin ser lista → el último valor (lo mismo dan Starlette y `QueryDict.get`).
    - Presente, aunque sea vacío (`?limite=`) → se valida: lo inválido es 422 sin eco.
    `tipo` lleva los límites de FastAPI (`Annotated[int, Field(ge=…, le=…)]`); hay que declararlo a nivel de
    módulo, porque `parametro` guarda en caché un `TypeAdapter` por tipo.
    """
    valor = request.query_params.getlist(nombre) if lista else request.query_params.get(nombre)
    if valor is None or (lista and not valor):
        return omision
    return parametro(valor, tipo)


def descarga(contenido: bytes | str, tipo: str | None, cabeceras: dict[str, str]) -> HttpResponse:
    """Respuesta binaria con las cabeceras de `fastapi.responses.Response(contenido, media_type=tipo, headers=…)`.

    Como Starlette: un `text/*` sin `charset` lleva `; charset=utf-8` (y el texto se codifica en UTF-8), y sin
    tipo no hay `Content-Type`. `Content-Length` lo pone `CommonMiddleware`, como Starlette, con el largo
    del cuerpo. Es un `HttpResponse` de Django: no pasa por el renderer JSON.
    """
    if tipo is not None and tipo.startswith("text/") and "charset=" not in tipo.lower():
        tipo += "; charset=utf-8"
    respuesta = HttpResponse(contenido, content_type=tipo or "application/octet-stream")
    if tipo is None:
        del respuesta["Content-Type"]
    for nombre, valor in cabeceras.items():
        respuesta[nombre] = valor
    return respuesta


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
