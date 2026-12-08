"""Piezas del contrato que dependen de la implementación (API_IMPL) y comparación con el golden.

- `API_IMPL=fastapi` (por omisión) construye la app con `crear_app`.
- `API_IMPL=django` todavía no existe: falla con un mensaje claro al pedir la app, nunca al colectar.
- `CONTRATO_REGENERAR=1` reescribe los golden (solo con FastAPI). Cualquier otro valor compara.
"""
from __future__ import annotations

import difflib
import json
import os
from pathlib import Path
import re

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

def construir_app(config, *, conexion, transporte):
    """App ASGI de la implementación elegida, sobre la base de la prueba y la IA simulada."""
    impl = api_impl()
    if impl == "fastapi":
        from app.api.aplicacion import crear_app
        return crear_app(config, transporte=transporte, conexion=conexion)
    raise ImplementacionAusente("API_IMPL=django: la app Django aún no existe en esta rama "
                                "(la construye la migración; hasta entonces use API_IMPL=fastapi)")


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
    raise ImplementacionAusente("API_IMPL=django: rutas_de aún no sabe leer el URLconf de Django")


def tumbar_base(cliente) -> None:
    """Punto de extensión «base caída»: cierra lo abierto y hace fallar las conexiones nuevas.

    - FastAPI: la fábrica inyectada levanta `psycopg.OperationalError` y el pool suelta sus conexiones.
    - Django (pendiente): `connection.close()` y hacer fallar `ensure_connection` con `OperationalError`.
    """
    impl = api_impl()
    if impl == "fastapi":
        cliente.fabrica.caida = True
        cliente.api.state.conexion.cerrar()
        return
    raise ImplementacionAusente("API_IMPL=django: tumbar_base debe cerrar la conexión de Django y "
                                "hacer fallar ensure_connection")


# --- Normalización ------------------------------------------------------------------------------

_UUID = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
# La fecha se reemplaza por su forma; el sufijo de zona (+00:00, Z, …) queda tal cual y se compara.
_FECHA_HORA = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?")
_FECHA = re.compile(r"(?<![\dA-Za-z])\d{4}-\d{2}-\d{2}(?![\dA-Za-z])")
_EPOCA_US = re.compile(r"(?<![\d.])1\d{15}(?![\d.])")  # microsegundos desde 1970 (ids de eventos del monitor)
_FECHA_HTTP = re.compile(r"[A-Z][a-z]{2}, \d{2} [A-Z][a-z]{2} \d{4} \d{2}:\d{2}:\d{2} GMT")
# Valores que cambian en cada corrida y no son fechas ni UUID: se reemplazan por su tipo JSON,
# de modo que un entero que pase a decimal (o al revés) sigue haciendo fallar la prueba.
VOLATILES = frozenset({"nextCursor", "cpuPercent", "memoryMb", "durationMs", "segundos", "segundos_promedio"})


def _texto(valor: str) -> str:
    valor = _UUID.sub("<uuid>", valor)
    valor = _FECHA_HORA.sub("AAAA-MM-DDTHH:MM:SS[.ffffff]", valor)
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
