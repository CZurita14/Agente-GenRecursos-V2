"""Piezas del contrato que dependen de la implementación (API_IMPL) y comparación con el golden.

- `API_IMPL=fastapi` (por omisión) construye la app con `crear_app`.
- `API_IMPL=django` usa `config.asgi.application` con un contenedor propio por cliente (`app_django`). Con la
  10f están las 46 rutas: el inventario de `rutas_de` (que lee el URLconf) es el mismo que el de FastAPI.
- `CONTRATO_REGENERAR=1` reescribe los golden (solo con FastAPI). Cualquier otro valor compara.
"""
from __future__ import annotations

from datetime import UTC, datetime
import difflib
import json
import os
from pathlib import Path
import re
import time

import psycopg
import pytest

GOLDEN = Path(__file__).resolve().parent / "golden"
IMPLEMENTACIONES = ("fastapi", "django")


class ImplementacionAusente(RuntimeError):
    """La implementación pedida en API_IMPL aún no existe."""


def api_impl() -> str:
    impl = os.environ.get("API_IMPL", "fastapi").strip().lower() or "fastapi"
    if impl not in IMPLEMENTACIONES:
        raise ImplementacionAusente(f"API_IMPL={impl!r} no es válida; use una de {IMPLEMENTACIONES}")
    return impl


def regenerar() -> bool:
    return os.environ.get("CONTRATO_REGENERAR") == "1"


# --- App por implementación ---------------------------------------------------------------------

class AppDjango:
    """La app ASGI de Django (`config.asgi.application`) con su propio contenedor de servicios.

    El contenedor del proceso es uno solo (`app.web.contenedor`): cada solicitud instala el de esta app y al
    terminar restituye el anterior. Así conviven en una prueba clientes con configuraciones distintas (por
    ejemplo, SGA y cuentas locales) y nada queda instalado entre pruebas.
    """

    def __init__(self, contenedor):
        self.contenedor = contenedor

    async def __call__(self, scope, receive, send):
        from app.web import contenedor as modulo
        anterior = modulo.fijar(self.contenedor)
        try:
            from config.asgi import application  # La primera importación arma `obtener()`: el instalado.
            await application(scope, receive, send)
        finally:
            modulo.fijar(anterior)


def app_django(config, *, conexion, transporte) -> AppDjango:
    from app.web.contenedor import construir
    servicios = construir(config, transporte=transporte, conexion=conexion)
    servicios.iniciar()
    return AppDjango(servicios)


def construir_app(config, *, conexion, transporte):
    """App ASGI de la implementación elegida, sobre la base de la prueba y la IA simulada."""
    impl = api_impl()
    if impl == "fastapi":
        from app.api.aplicacion import crear_app
        return crear_app(config, transporte=transporte, conexion=conexion)
    return app_django(config, conexion=conexion, transporte=transporte)


def rutas_de(app) -> list[tuple[str, str]]:
    """(métodos separados por coma, ruta) de cada ruta declarada, en el formato de FastAPI."""
    impl = api_impl()
    if impl == "fastapi":
        from fastapi.routing import APIRoute

        def recorrer(rutas, prefijo=""):
            for r in rutas:
                if isinstance(r, APIRoute):
                    yield ",".join(sorted(r.methods)), prefijo + r.path
                elif hasattr(r, "original_router"):  # FastAPI 0.165: include_router deja un _IncludedRouter
                    yield from recorrer(r.original_router.routes, prefijo + r.include_context.prefix)
        return sorted(recorrer(app.routes))
    return sorted(_rutas_django())


def _rutas_django():
    """Lo mismo desde el URLconf de Django: `<str:asig>` se escribe `{asig}` y cada método va en su tupla.

    FastAPI declara una ruta por método (salvo las sondas, que declaran GET y HEAD juntos); una vista de DRF
    atiende varios métodos. Por eso cada método sale por separado y HEAD solo aparece unido a GET cuando la
    vista lo declara (las sondas). OPTIONS no cuenta: ninguna ruta de FastAPI lo declara.

    Solo cuentan los métodos de `http_method_names` que la vista implementa (`hasattr`). HEAD declarado cuenta
    si hay `get`: Django lo atiende con `get`. Sin declararlo en `http_method_names`, HEAD no cuenta (405).
    """
    from django.urls import URLPattern, get_resolver

    def recorrer(patrones, prefijo=""):
        for p in patrones:
            if isinstance(p, URLPattern):
                yield prefijo + str(p.pattern), p.callback
            else:
                yield from recorrer(p.url_patterns, prefijo + str(p.pattern))

    for patron, vista in recorrer(get_resolver().url_patterns):
        ruta = "/" + re.sub(r"<(?:\w+:)?(\w+)>", r"{\1}", patron)
        cls = getattr(vista, "cls", None)
        metodos = [m.upper() for m in getattr(cls, "http_method_names", [])
                   if m not in {"options", "trace"} and (hasattr(cls, m) or m == "head" and hasattr(cls, "get"))]
        if "HEAD" in metodos and "GET" in metodos:
            metodos.remove("HEAD")
            metodos[metodos.index("GET")] = "GET,HEAD"
        for metodo in metodos:
            yield metodo, ruta


_PARCHES_BASE: list = []


def tumbar_base(cliente) -> None:
    """Punto de extensión «base caída»: cierra lo abierto y hace fallar las conexiones nuevas.

    - El puente y las bitácoras: la fábrica inyectada levanta `psycopg.OperationalError` y el pool suelta sus
      conexiones (FastAPI: `app.state.conexion`; Django: la de su contenedor).
    - El ORM (cuotas, sesión, auth, cuentas y lo convertido en la 12a–c): `get_new_connection` del backend de
      PostgreSQL levanta `psycopg.OperationalError` (Django lo entrega como `django.db.OperationalError`) y se
      cierran las conexiones del ORM de este hilo. Las de los hilos de las rutas ya se cerraron al terminar su
      solicitud (`request_finished` en Django, `con_orm` en FastAPI). El parche lo deshace `_base_restituida`
      (conftest del contrato) al terminar la prueba.
    """
    from django.db import connections
    from django.db.backends.postgresql.base import DatabaseWrapper

    def caida(self, conn_params):
        raise psycopg.OperationalError("conexión rechazada (base caída en la prueba)")

    cliente.fabrica.caida = True
    if api_impl() == "fastapi":
        cliente.api.state.conexion.cerrar()
    else:
        cliente.api.contenedor.conexion.cerrar()
    parche = pytest.MonkeyPatch()
    parche.setattr(DatabaseWrapper, "get_new_connection", caida)
    _PARCHES_BASE.append(parche)
    connections.close_all()


def restituir_base() -> None:
    """Deshace los parches de `tumbar_base` (lo llama el conftest del contrato después de cada prueba)."""
    while _PARCHES_BASE:
        _PARCHES_BASE.pop().undo()


INICIO_FIJO = datetime(2026, 1, 1, tzinfo=UTC)


def fijar_inicio_servicio(monkeypatch) -> None:
    """Fija el instante de `servicio.iniciado` de /v1/events antes de sembrar el escenario.

    Se toma al importar `app.control.monitor` (`INICIO_SERVICIO`), que comparten FastAPI y Django. Según qué
    prueba importe primero el módulo, el evento quedaba antes o después de lo sembrado y cambiaba de lugar en
    el golden.
    """
    from app.control import monitor
    monkeypatch.setattr(monitor, "INICIO_SERVICIO", INICIO_FIJO)


def esperar_minuto_holgado(margen_s: float = 3.0) -> None:
    """Las cuotas cuentan en ventanas fijas alineadas al minuto (control/limites.py). Si faltan menos de
    `margen_s` segundos para el siguiente minuto, espera a que cambie: así dos solicitudes seguidas caen
    en la misma ventana. Sirve para cualquier implementación."""
    resto = 60 - time.time() % 60
    if resto < margen_s:
        time.sleep(resto + 0.2)


def variables_de_ajustes() -> set[str]:
    """Nombres de las variables de entorno que lee `Ajustes`, sacados del propio modelo."""
    from app.config import Ajustes
    prefijo = Ajustes.model_config.get("env_prefix", "") or ""
    nombres = set()
    for nombre, campo in Ajustes.model_fields.items():
        for alias in (nombre, campo.alias, campo.validation_alias):
            if isinstance(alias, str):
                nombres.add((prefijo + alias).upper())
    return nombres


# --- Normalización ------------------------------------------------------------------------------

_UUID = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
# La fecha y hora se reemplaza por un marcador que conserva cuántos dígitos fraccionarios trae y su sufijo
# de zona tal cual: `<FECHA_HORA.6+00:00>`. Así fallan tanto `Z` en lugar de `+00:00` como recortar los
# microsegundos a milisegundos (`<FECHA_HORA.3+00:00>`, lo que hace `DjangoJSONEncoder`).
_FECHA_HORA = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.(\d+))?(Z|[+-]\d{2}:\d{2})?")
_FECHA = re.compile(r"(?<![\dA-Za-z])\d{4}-\d{2}-\d{2}(?![\dA-Za-z])")
_EPOCA_US = re.compile(r"(?<![\d.])1\d{15}(?![\d.])")  # microsegundos desde 1970 (ids de eventos del monitor)
_FECHA_HTTP = re.compile(r"[A-Z][a-z]{2}, \d{2} [A-Z][a-z]{2} \d{4} \d{2}:\d{2}:\d{2} GMT")
# Valores que cambian en cada corrida y no son fechas ni UUID: se reemplazan por su tipo JSON,
# de modo que un entero que pase a decimal (o al revés) sigue haciendo fallar la prueba.
VOLATILES = frozenset({"nextCursor", "cpuPercent", "memoryMb", "durationMs", "segundos", "segundos_promedio"})


def _texto(valor: str) -> str:
    valor = _UUID.sub("<uuid>", valor)
    valor = _FECHA_HORA.sub(lambda m: f"<FECHA_HORA.{len(m.group(1) or '')}{m.group(2) or ''}>", valor)
    valor = _EPOCA_US.sub("<epoca-us>", valor)
    return _FECHA.sub("AAAA-MM-DD", valor)


def _tipo(valor) -> str:
    return "<" + {bool: "bool", int: "int", float: "float", str: "str", type(None): "null",
                  list: "list", dict: "dict"}[type(valor)] + ">"


def normalizar(valor, volatiles=VOLATILES):
    if isinstance(valor, dict):
        return {k: (_tipo(v) if k in volatiles else normalizar(v, volatiles)) for k, v in valor.items()}
    if isinstance(valor, list):
        return [normalizar(v, volatiles) for v in valor]
    if isinstance(valor, str):
        return _texto(valor)
    return valor


def _cookie(valor: str) -> str:
    nombre, _, resto = valor.partition("=")
    contenido, sep, atributos = resto.partition(";")
    contenido = contenido if contenido in ('""', "") else "<valor>"
    return _FECHA_HTTP.sub("<fecha-http>", f"{nombre}={contenido}{sep}{atributos}")


CABECERAS = ("content-type", "content-disposition", "cache-control", "x-content-type-options", "retry-after",
             "access-control-allow-origin", "access-control-allow-credentials")


def observar(respuesta, *, binario: bool = False, volatiles=VOLATILES) -> dict:
    """Lo que el contrato fija de una respuesta: estado, cabeceras relevantes, cookies y cuerpo."""
    cabeceras = {k: _texto(respuesta.headers[k]) for k in CABECERAS if k in respuesta.headers}
    cookies = sorted(_cookie(v) for v in respuesta.headers.get_list("set-cookie"))
    salida = {"estado": respuesta.status_code, "cabeceras": cabeceras}
    if cookies:
        salida["set-cookie"] = cookies
    if binario:
        salida["cuerpo"] = {"bytes_iniciales": respuesta.content[:4].hex(), "vacio": not respuesta.content}
    elif respuesta.status_code == 204 or not respuesta.content:
        salida["cuerpo"] = None
        salida["cuerpo_crudo"] = respuesta.content.decode("latin-1")
    else:
        salida["cuerpo"] = normalizar(respuesta.json(), volatiles)
    return salida


def _canonico(valor) -> str:
    # Texto JSON canónico: distingue 1234 de 1234.0 y true de 1, que en Python son iguales.
    return json.dumps(valor, ensure_ascii=False, indent=2, sort_keys=True)


def comparar_golden(nombre: str, observado: dict) -> None:
    ruta = GOLDEN / f"{nombre}.json"
    if regenerar():
        if api_impl() != "fastapi":
            raise ImplementacionAusente("El golden solo se regenera con API_IMPL=fastapi")
        GOLDEN.mkdir(exist_ok=True)
        ruta.write_text(_canonico(observado) + "\n", encoding="utf-8", newline="\n")
        return
    assert ruta.exists(), f"Falta {ruta.name}; se genera con CONTRATO_REGENERAR=1 y API_IMPL=fastapi"
    esperado, actual = _canonico(json.loads(ruta.read_text(encoding="utf-8"))), _canonico(observado)
    if actual != esperado:
        diferencias = "\n".join(difflib.unified_diff(esperado.splitlines(), actual.splitlines(), "golden", "respuesta",
                                                     lineterm="", n=2))
        raise AssertionError(f"La respuesta difiere del golden {ruta.name}:\n{diferencias[:6000]}")
