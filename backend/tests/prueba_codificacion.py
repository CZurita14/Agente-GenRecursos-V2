"""Codificación JSON y mapa de errores de la capa Django (T9): lo mismo que hoy responde FastAPI.

- `RenderizadorJSON` sigue la semántica de `jsonable_encoder`: fechas con `isoformat()` (`+00:00` y
  microsegundos completos, nunca `Z` ni milisegundos), `Decimal` entero como `int`, UUID como texto y JSON
  compacto sin escapar acentos.
- `manejador_drf` (y `ControlAcceso.process_exception` para las vistas que no son de DRF) traducen cada
  excepción al mismo código y texto de FastAPI, sin eco del mensaje interno.
- Un 204 conserva `Content-Type: application/json` (DRF lo quita cuando el cuerpo está vacío).
"""
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta, timezone
from decimal import Decimal
from enum import Enum
import json
import logging
from uuid import UUID

import django.db
import django.http
import psycopg
import pydantic
import pytest
from django.urls import path
from rest_framework import exceptions as drf
from rest_framework.decorators import api_view
from rest_framework.response import Response

from app.auth.servicio import AuthError
from app.control.limites import LimiteExcedido
from app.errores import ErrorDominio
from app.llm.cliente import ServidorNoDisponible
from app.web.codificacion import ParserJSON, RenderizadorJSON, a_json
from app.web.excepciones import manejador_drf
from config.urls import urlpatterns as RUTAS_API

UID = UUID("12345678-1234-5678-1234-567812345678")


class Color(Enum):
    MORADO = "morado"


class Modelo(pydantic.BaseModel):
    creado: datetime
    total: Decimal


@dataclass
class Punto:
    x: int


def _render(datos) -> str:
    return RenderizadorJSON().render(datos).decode("utf-8")


# --- RenderizadorJSON ---------------------------------------------------------------------------

def test_fecha_utc_con_microsegundos_sale_con_mas_cero_cero():
    assert _render({"f": datetime(2026, 12, 8, 10, 0, 0, 123456, tzinfo=UTC)}) == \
        '{"f":"2026-12-08T10:00:00.123456+00:00"}'


def test_fecha_sin_microsegundos_y_otras_zonas():
    assert _render([datetime(2026, 12, 8, 10, tzinfo=UTC),
                    datetime(2026, 12, 8, 10, 0, 0, 5000, tzinfo=timezone(timedelta(hours=-5)))]) == \
        '["2026-12-08T10:00:00+00:00","2026-12-08T10:00:00.005000-05:00"]'


def test_fecha_sin_hora_y_duracion():
    assert _render({"d": date(2026, 1, 2), "t": timedelta(minutes=1, milliseconds=500)}) == '{"d":"2026-01-02","t":60.5}'


def test_decimal_entero_sale_como_int_y_fraccionario_como_float():
    texto = _render({"a": Decimal("4000000001"), "b": Decimal("1.50"), "c": Decimal("2E+1")})
    assert texto == '{"a":4000000001,"b":1.5,"c":20}'
    crudo = json.loads(texto, parse_int=lambda n: ("int", n), parse_float=lambda n: ("float", n))
    assert crudo["a"] == ("int", "4000000001")


def test_uuid_enum_conjuntos_y_tuplas():
    assert _render({"id": UID, "color": Color.MORADO, "t": (1, 2), "s": frozenset({3})}) == \
        '{"id":"12345678-1234-5678-1234-567812345678","color":"morado","t":[1,2],"s":[3]}'


def test_modelos_pydantic_y_dataclasses():
    # Un modelo se vuelca en modo JSON de Pydantic, como en `jsonable_encoder` (ahí la fecha UTC sale con `Z`).
    modelo = Modelo(creado=datetime(2026, 1, 1, tzinfo=UTC), total=Decimal("3"))
    assert _render({"m": modelo, "p": Punto(1)}) == '{"m":{"creado":"2026-01-01T00:00:00Z","total":"3"},"p":{"x":1}}'


VALORES = [
    {"f": datetime(2026, 12, 8, 10, 0, 0, 123456, tzinfo=UTC), "g": datetime(2026, 12, 8, tzinfo=UTC)},
    [date(2026, 1, 2), timedelta(seconds=90.25), Decimal("4000000001"), Decimal("1.50"), Decimal("2E+1")],
    {"id": UID, "color": Color.MORADO, "t": (1, "dos"), "n": None, "b": False, "x": 1.5},
    {"m": Modelo(creado=datetime(2026, 1, 1, 5, tzinfo=UTC), total=Decimal("3.25")), "p": Punto(4)},
    {"anidado": [{"d": Decimal("0"), "lista": [Decimal("-7"), b"bytes"]}]},
]


@pytest.mark.parametrize("valor", VALORES)
def test_a_json_igual_que_jsonable_encoder(valor):
    """Mientras FastAPI siga instalado, la referencia es su propio `jsonable_encoder`."""
    from fastapi.encoders import jsonable_encoder
    assert json_texto(a_json(valor)) == json_texto(jsonable_encoder(valor))


def json_texto(valor) -> str:
    return json.dumps(valor, sort_keys=True)


def test_json_compacto_sin_escapar_acentos():
    assert _render({"texto": "Proyecto Formativo: diseño", "n": None, "ok": True}) == \
        '{"texto":"Proyecto Formativo: diseño","n":null,"ok":true}'


def test_vacio_y_nan():
    assert RenderizadorJSON().render(None) == b""
    with pytest.raises(ValueError):
        _render({"x": float("nan")})


def test_media_type_sin_charset():
    assert RenderizadorJSON.media_type == "application/json" and RenderizadorJSON.charset is None


def test_a_json_no_toca_lo_que_ya_es_json():
    datos = {"a": [1, 2.5, "x", None, False]}
    assert a_json(datos) == datos


# --- ParserJSON ---------------------------------------------------------------------------------

def _parsear(contenido: bytes):
    import io
    return ParserJSON().parse(io.BytesIO(contenido), "application/json", {})


def test_parser_lee_json():
    assert _parsear('{"texto": "ñ"}'.encode()) == {"texto": "ñ"}


@pytest.mark.parametrize("contenido", [b"{no es json", b"\xff\xfe", b""])
def test_parser_rechaza_lo_ilegible(contenido):
    with pytest.raises(drf.ParseError):
        _parsear(contenido)


# --- Mapa de errores ----------------------------------------------------------------------------

def _validacion() -> pydantic.ValidationError:
    try:
        Modelo.model_validate({"creado": "no-es-fecha", "total": "secreto-recibido"})
    except pydantic.ValidationError as exc:
        return exc
    raise AssertionError("se esperaba un ValidationError")


SERVICIO = {"detail": "Servicio temporalmente no disponible"}
NO_VALIDA = {"detail": "Solicitud no válida"}


@pytest.mark.parametrize("exc,estado,cuerpo,reintentar", [
    (LimiteExcedido(17), 429, {"detail": "Demasiadas solicitudes"}, "17"),
    (ErrorDominio(409, "Otro docente editó el recurso"), 409, {"detail": "Otro docente editó el recurso"}, None),
    (ErrorDominio(429, "Espera", reintentar=30), 429, {"detail": "Espera"}, "30"),
    (ErrorDominio(429, "Espera", reintentar=0), 429, {"detail": "Espera"}, "0"),
    (AuthError(429, "Demasiados intentos", 900), 429, {"detail": "Demasiados intentos"}, "900"),
    (AuthError(401, "Usuario o clave incorrectos"), 401, {"detail": "Usuario o clave incorrectos"}, None),
    (AuthError(401, "Sin espera", 0), 401, {"detail": "Sin espera"}, None),  # Como FastAPI: 0 no manda Retry-After.
    (ServidorNoDisponible("detalle interno"), 503, {"detail": "Servidor de IA no disponible"}, None),
    (psycopg.errors.LockNotAvailable("candado del lote"), 503, SERVICIO, None),
    (psycopg.OperationalError("base caída"), 503, SERVICIO, None),
    (django.db.OperationalError("base caída"), 503, SERVICIO, None),
    (django.db.IntegrityError("duplicado"), 503, SERVICIO, None),
    (_validacion(), 422, NO_VALIDA, None),
    (drf.ValidationError({"campo": ["valor-secreto"]}), 422, NO_VALIDA, None),
    (drf.ParseError("JSON roto"), 422, NO_VALIDA, None),
    (drf.UnsupportedMediaType("text/plain"), 422, NO_VALIDA, None),
    (drf.MethodNotAllowed("DELETE"), 405, {"detail": "Method Not Allowed"}, None),
    (drf.NotFound(), 404, {"detail": "Not Found"}, None),
    (django.http.Http404("ruta secreta"), 404, {"detail": "Not Found"}, None),
    (RuntimeError("valor-secreto"), 500, {"detail": "No se pudo completar la solicitud"}, None),
    (drf.PermissionDenied("x"), 500, {"detail": "No se pudo completar la solicitud"}, None),
])
def test_manejador_drf(exc, estado, cuerpo, reintentar):
    r = manejador_drf(exc, {})
    assert (r.status_code, json.loads(r.content)) == (estado, cuerpo)
    assert r["Content-Type"] == "application/json"
    assert r.get("Retry-After") == reintentar
    assert "secreto" not in r.content.decode() and "interno" not in r.content.decode()


def test_500_registra_solo_el_tipo(caplog):
    with caplog.at_level(logging.WARNING):
        manejador_drf(RuntimeError("correo docente.uno@uti.edu.ec"), {})
    assert "RuntimeError" in caplog.text and "docente.uno" not in caplog.text


def test_lock_not_available_igual_que_fastapi():
    """El candado ocupado de `preparar_parcial` (T6) da lo mismo que en FastAPI: 503 por ser `psycopg.Error`."""
    from fastapi import FastAPI
    from starlette.testclient import TestClient

    from app.api.errores import registrar_errores

    api = FastAPI()
    registrar_errores(api)

    @api.get("/candado")
    def candado():
        raise psycopg.errors.LockNotAvailable("candado del lote")

    r = TestClient(api).get("/candado")
    django_r = manejador_drf(psycopg.errors.LockNotAvailable("candado del lote"), {})
    assert (r.status_code, r.json()) == (django_r.status_code, json.loads(django_r.content)) == (503, SERVICIO)


# --- Por la pila completa de Django -------------------------------------------------------------

@api_view(["POST"])
def _vacio(request):
    return Response(status=204)


@api_view(["GET"])
def _datos(request):
    return Response({"creado": datetime(2026, 12, 8, 10, 0, 0, 123456, tzinfo=UTC), "total": Decimal("12"),
                     "id": UID})


@api_view(["GET"])
def _candado(request):
    raise psycopg.errors.LockNotAvailable("candado del lote")


@api_view(["POST"])
def _eco(request):
    return Response(request.data)


def _vista_django_cae(request):
    raise django.db.OperationalError("base caída")


def _vista_django_falla(request):
    raise RuntimeError("valor-secreto")


urlpatterns = [
    *RUTAS_API,
    path("prueba/vacio", _vacio), path("prueba/datos", _datos), path("prueba/candado", _candado),
    path("prueba/eco", _eco), path("prueba/django-cae", _vista_django_cae),
    path("prueba/django-falla", _vista_django_falla),
]
handler404 = "config.urls.no_encontrado"
handler500 = "config.urls.error_interno"


@pytest.fixture
def cliente(conn, settings):
    """Cliente de la app Django con este módulo como URLconf y una sesión válida del docente."""
    from starlette.testclient import TestClient

    from tests.contrato.apoyo import app_django
    from tests.contrato.escenario import BASE_URL, FabricaConexiones, TransporteIA, config_sga

    settings.ROOT_URLCONF = __name__
    config, fabrica = config_sga(), FabricaConexiones(conn._esquema)
    app = app_django(config, conexion=fabrica, transporte=TransporteIA())
    sesion = app.contenedor.auth.sesion_directa("docente.uno@uti.edu.ec")
    with TestClient(app, base_url=BASE_URL, headers={"Origin": config.api_origen},
                    cookies={"sesion": sesion}) as c:
        yield c
    fabrica.cerrar()


def test_204_conserva_content_type_json(cliente):
    r = cliente.post("/prueba/vacio", json={})
    assert (r.status_code, r.content) == (204, b"")
    assert r.headers["content-type"] == "application/json"
    assert r.headers["access-control-allow-origin"] == "https://materiales.example"


def test_respuesta_drf_con_fechas_y_decimales(cliente):
    r = cliente.get("/prueba/datos")
    assert r.status_code == 200 and r.headers["content-type"] == "application/json"
    assert r.text == '{"creado":"2026-12-08T10:00:00.123456+00:00","total":12,"id":"12345678-1234-5678-1234-567812345678"}'


def test_vista_drf_con_candado_ocupado_503(cliente):
    assert (cliente.get("/prueba/candado").status_code, cliente.get("/prueba/candado").json()) == (503, SERVICIO)


def test_vista_django_con_base_caida_503(cliente):
    r = cliente.get("/prueba/django-cae")
    assert (r.status_code, r.json()) == (503, SERVICIO) and r.headers["content-type"] == "application/json"


def test_vista_django_que_falla_500_sin_eco(cliente):
    r = cliente.get("/prueba/django-falla")
    assert (r.status_code, r.json()) == (500, {"detail": "No se pudo completar la solicitud"})


def test_json_roto_y_otro_content_type_422(cliente):
    r = cliente.post("/prueba/eco", content=b"{no es json", headers={"Content-Type": "application/json"})
    assert (r.status_code, r.json()) == (422, NO_VALIDA)
    r = cliente.post("/prueba/eco", content=b"a=1", headers={"Content-Type": "application/x-www-form-urlencoded"})
    assert (r.status_code, r.json()) == (422, NO_VALIDA)
    r = cliente.post("/prueba/eco", json={"texto": "ñ"}, headers={"Accept": "text/html"})
    assert (r.status_code, r.json()) == (200, {"texto": "ñ"})  # Sin 406: el Accept no cambia nada.
    r = cliente.post("/prueba/eco", content=b'{"a":1}', headers={"Content-Type": "application/merge-patch+json"})
    assert (r.status_code, r.json()) == (200, {"a": 1})


def test_metodo_no_permitido_405_json(cliente):
    r = cliente.delete("/prueba/datos")
    assert (r.status_code, r.json()) == (405, {"detail": "Method Not Allowed"})
    assert r.headers["content-type"] == "application/json"
    assert r.headers["allow"] == "GET"  # Como FastAPI: sin OPTIONS.


def test_respuesta_simple_lleva_cors_como_starlette(cliente):
    r = cliente.get("/prueba/datos")
    assert r.headers["access-control-allow-origin"] == "https://materiales.example"
    assert r.headers["access-control-allow-credentials"] == "true" and r.headers["vary"] == "Origin"
    # Ni SecurityMiddleware ni DRF agregan cabeceras que FastAPI no manda.
    assert not {"x-content-type-options", "referrer-policy", "cross-origin-opener-policy", "allow"} & set(r.headers)
    r = cliente.get("/prueba/datos", headers={"Origin": "https://intruso.example"})
    assert r.status_code == 200 and "access-control-allow-origin" not in r.headers


def test_salud_solo_get(cliente):
    assert cliente.get("/salud").json() == {"estado": "ok", "ia": True, "agentes": ["general", "ingenierias"]}
    assert (cliente.head("/salud").status_code, cliente.options("/salud").status_code) == (405, 405)


def test_404_json(cliente):
    r = cliente.get("/no-existe")
    assert (r.status_code, r.json()) == (404, {"detail": "Not Found"})
    assert r.headers["content-type"] == "application/json"


# --- Ronda de corrección 1 ------------------------------------------------------------------------

def _app_sin_base():
    from tests.contrato.apoyo import app_django
    from tests.contrato.escenario import TransporteIA, config_sga

    def sin_base():
        raise AssertionError("esta prueba no debe tocar la base")

    return config_sga(), app_django(config_sga(), conexion=sin_base, transporte=TransporteIA())


def test_host_no_permitido_400_json_sin_registro(caplog):
    from starlette.testclient import TestClient

    config, app = _app_sin_base()
    with caplog.at_level(logging.DEBUG), TestClient(app, base_url="https://intruso.example",
                                                     headers={"Origin": config.api_origen}) as c:
        r = c.get("/salud")
    assert (r.status_code, r.json()) == (400, {"detail": "Solicitud incorrecta"})
    assert r.headers["content-type"] == "application/json" and "Traceback" not in r.text
    # Fuera del registro de httpx (el cliente de la prueba), nadie registra la solicitud ni el host.
    servidor = [x for x in caplog.records if not x.name.startswith(("httpx", "httpcore", "asyncio"))]
    assert servidor == [], [(x.name, x.getMessage()) for x in servidor]


def test_403_json():
    from django.core.exceptions import PermissionDenied
    from django.test import RequestFactory

    from config.urls import prohibido
    r = prohibido(RequestFactory().get("/x"), PermissionDenied("secreto"))
    assert (r.status_code, json.loads(r.content)) == (403, {"detail": "Acceso denegado"})
    assert r["Content-Type"] == "application/json"


def test_preflight_lleva_content_length():
    from starlette.testclient import TestClient

    config, app = _app_sin_base()
    with TestClient(app, base_url="https://api.test") as c:
        r = c.options("/auth/ingresar", headers={"Origin": config.api_origen, "Access-Control-Request-Method": "POST"})
        assert (r.status_code, r.headers.get("content-length")) == (200, "2")
        r = c.options("/auth/ingresar", headers={"Origin": "https://intruso.example",
                                                 "Access-Control-Request-Method": "POST"})
        assert (r.status_code, r.headers.get("content-length")) == (400, str(len(b"Disallowed CORS origin")))
