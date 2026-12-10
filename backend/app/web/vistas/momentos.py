"""Momentos, plan de evaluación y descargas (`/asignaturas/{asig}/…`): el puerto de `app/api/momentos.py`.

`ControlAcceso` ya exigió la sesión; `request.usuario` es el correo, como `request.state.usuario` en FastAPI.
Pertenencia y permisos (404/403, lectura o edición), la norma de evaluación del RRA, el candado del lote
(alias `candados`, 409 si está ocupado) y el ZIP los decide `ServicioMomentos`, con las mismas llamadas que
FastAPI: estas vistas solo validan la entrada y dan forma a la respuesta.

- Los parámetros de ruta y de query se validan con los tipos y límites de FastAPI (`parametro`, `consulta`);
  los cuerpos, con los modelos de `app.web.esquemas`. Lo inválido es 422 «Solicitud no válida», sin eco.
- El JSON sale con `Response` de DRF (renderer de la Tarea 9). El ZIP es un `HttpResponse` con las cabeceras
  exactas de FastAPI.
"""
from __future__ import annotations

from typing import Annotated
from uuid import UUID

from pydantic import Field
from rest_framework.response import Response
from rest_framework.views import APIView

from app.exportar.html import cabecera_descarga
from app.web import contenedor
from app.web.esquemas import ContextoMomento, Parcial, PesosDocente
from app.web.vistas.comun import consulta, cuerpo, descarga, parametro

# Los tipos y límites de los parámetros de `app/api/momentos.py` (`Path`/`Query` con `ge`/`le`).
NUMERO = Annotated[int, Field(ge=1, le=20)]  # numero: int = Path(ge=1, le=20)
BLOQUE = Annotated[int, Field(ge=1, le=10)]  # bloque: int = Query(1, ge=1, le=10)
MOMENTO_LOTE = Annotated[int | None, Field(ge=1, le=99)]  # momento: int | None = Query(None, ge=1, le=99)
MOMENTO_DESCARGA = Annotated[int | None, Field(ge=1, le=20)]  # Annotated[int | None, Query(ge=1, le=20)] = None


def _servicio():
    return contenedor.obtener().momentos


class Momentos(APIView):
    http_method_names = ["get"]

    def get(self, request, asig: str):
        return Response(_servicio().momentos(parametro(asig, UUID), request.usuario))


class PlanEvaluacion(APIView):
    http_method_names = ["get"]

    def get(self, request, asig: str):
        return Response(_servicio().plan_evaluacion(parametro(asig, UUID), request.usuario))


class Pesos(APIView):
    """PUT confirma o ajusta los pesos dentro de cada calificación; DELETE vuelve a los sugeridos."""
    http_method_names = ["put", "delete"]

    def put(self, request, asig: str):
        aid = parametro(asig, UUID)
        datos = cuerpo(request, PesosDocente)
        return Response(_servicio().guardar_pesos(aid, request.usuario, datos.pesos))

    def delete(self, request, asig: str):
        return Response(_servicio().restaurar_pesos(parametro(asig, UUID), request.usuario))


class Lote(APIView):
    """GET estima el lote del bloque (no encola); POST lo encola (202) bajo el candado del lote."""
    http_method_names = ["get", "post"]

    def get(self, request, asig: str):
        aid = parametro(asig, UUID)
        bloque = consulta(request, "bloque", BLOQUE, 1)
        momento = consulta(request, "momento", MOMENTO_LOTE)
        return Response(_servicio().lote_parcial(aid, request.usuario, bloque, momento))

    def post(self, request, asig: str):
        aid = parametro(asig, UUID)
        datos = cuerpo(request, Parcial)
        return Response(_servicio().preparar_parcial(aid, request.usuario, datos.bloque, datos.momento), status=202)


class Contexto(APIView):
    http_method_names = ["put"]

    def put(self, request, asig: str, numero: str):
        aid, n = parametro(asig, UUID), parametro(numero, NUMERO)
        datos = cuerpo(request, ContextoMomento)
        return Response(_servicio().guardar_contexto(aid, request.usuario, n, datos.revision, datos.texto))


class ResumenDescarga(APIView):
    http_method_names = ["get"]

    def get(self, request, asig: str):
        return Response(_servicio().resumen_descarga(parametro(asig, UUID), request.usuario))


class Descarga(APIView):
    http_method_names = ["get"]

    def get(self, request, asig: str):
        aid = parametro(asig, UUID)
        momento = consulta(request, "momento", MOMENTO_DESCARGA)
        nombre, contenido = _servicio().descarga(aid, request.usuario, momento)
        return descarga(contenido, "application/zip", {"Content-Disposition": cabecera_descarga(nombre),
                                                       "Cache-Control": "private, no-store",
                                                       "X-Content-Type-Options": "nosniff"})
