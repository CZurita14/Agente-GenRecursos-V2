"""Parser, renderer y negociación de DRF con la codificación de FastAPI.

- `a_json` reproduce `fastapi.encoders.jsonable_encoder` para los tipos que devuelve la API: fechas con
  `isoformat()` (`+00:00` y microsegundos completos; el `JSONEncoder` de DRF y `DjangoJSONEncoder` darían `Z`
  y milisegundos), un `Decimal` sin decimales como `int` (las sumas de `bigint` llegan como `numeric`),
  UUID como texto, `timedelta` en segundos, enumeraciones por su valor, conjuntos y tuplas como listas,
  modelos Pydantic y dataclasses como diccionarios.
- `RenderizadorJSON` escribe JSON compacto en UTF-8 sin escapar acentos y sin NaN, como `JSONResponse`.
  `Content-Type: application/json`, sin `charset`.
- `ParserJSON` lee el cuerpo con `json.loads`, como Starlette. Lo ilegible es `ParseError` (→ 422).
- `NegociacionFija`: el `Accept` del cliente no cambia la respuesta (FastAPI nunca responde 406). Se acepta
  JSON (`application/json` o `+json`); otro `Content-Type` es `UnsupportedMediaType` (→ 422).
"""
from __future__ import annotations

import dataclasses
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from enum import Enum
import ipaddress
import json
from pathlib import PurePath
from uuid import UUID

import pydantic
from rest_framework.exceptions import ParseError
from rest_framework.negotiation import BaseContentNegotiation
from rest_framework.parsers import BaseParser
from rest_framework.renderers import BaseRenderer

from app.web.excepciones import json_bytes


def _decimal(valor: Decimal):
    return int(valor) if valor.as_tuple().exponent >= 0 else float(valor)


def a_json(valor):
    """Convierte `valor` en tipos JSON con la semántica de `jsonable_encoder`."""
    if valor is None or isinstance(valor, (str, bool, int, float)):
        return valor
    if isinstance(valor, dict):
        return {a_json(k): a_json(v) for k, v in valor.items()}
    if isinstance(valor, (list, tuple, set, frozenset)):
        return [a_json(v) for v in valor]
    if isinstance(valor, pydantic.BaseModel):
        return a_json(valor.model_dump(mode="json"))
    if dataclasses.is_dataclass(valor) and not isinstance(valor, type):
        return a_json(dataclasses.asdict(valor))
    if isinstance(valor, Enum):
        return a_json(valor.value)
    if isinstance(valor, (datetime, date, time)):
        return valor.isoformat()
    if isinstance(valor, timedelta):
        return valor.total_seconds()
    if isinstance(valor, Decimal):
        return _decimal(valor)
    if isinstance(valor, bytes):
        return valor.decode()
    if isinstance(valor, (UUID, PurePath, ipaddress.IPv4Address, ipaddress.IPv6Address, ipaddress.IPv4Network,
                          ipaddress.IPv6Network, ipaddress.IPv4Interface, ipaddress.IPv6Interface)):
        return str(valor)
    if hasattr(valor, "__iter__"):  # generadores y otras secuencias
        return [a_json(v) for v in valor]
    raise TypeError(f"Tipo no serializable a JSON: {type(valor).__name__}")


class RenderizadorJSON(BaseRenderer):
    media_type = "application/json"
    format = "json"
    charset = None

    def render(self, data, accepted_media_type=None, renderer_context=None):
        if data is None:
            return b""
        return json_bytes(a_json(data))


class ParserJSON(BaseParser):
    media_type = "application/json"

    def parse(self, stream, media_type=None, parser_context=None):
        try:
            return json.loads(stream.read())
        except ValueError as exc:  # JSONDecodeError y UnicodeDecodeError
            raise ParseError("JSON no válido") from exc


def _es_json(tipo: str) -> bool:
    principal = tipo.split(";", 1)[0].strip().lower()
    if not principal.startswith("application/"):
        return False
    sub = principal.removeprefix("application/")
    return sub == "json" or sub.endswith("+json")


class NegociacionFija(BaseContentNegotiation):
    def select_parser(self, request, parsers):
        return parsers[0] if parsers and _es_json(request.content_type or "") else None

    def select_renderer(self, request, renderers, format_suffix=None):
        return renderers[0], renderers[0].media_type
