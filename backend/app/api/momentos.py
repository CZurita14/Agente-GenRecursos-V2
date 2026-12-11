"""Rutas de momentos: trazabilidad, contexto del docente y descarga del perfil docente."""
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Path, Query, Request
from fastapi.responses import Response

from app.api.orm import con_orm
from app.exportar.html import cabecera_descarga
from app.web.esquemas import ContextoMomento, Parcial, PesosDocente

router = APIRouter(prefix="/asignaturas/{asig}")


@router.get("/momentos")
@con_orm
def momentos(asig: UUID, request: Request):
    return request.app.state.momentos.momentos(asig, request.state.usuario)


@router.get("/plan-evaluacion")
@con_orm
def plan_evaluacion(asig: UUID, request: Request):
    """Plan de evaluación implícito en el sílabo (norma del RRA, bloques, pesos sugeridos y alertas)."""
    return request.app.state.momentos.plan_evaluacion(asig, request.state.usuario)


@router.put("/plan-evaluacion/pesos")
@con_orm
def guardar_pesos(asig: UUID, datos: PesosDocente, request: Request):
    """El docente confirma o ajusta los pesos dentro de cada calificación (V4-4); devuelve el plan actualizado."""
    return request.app.state.momentos.guardar_pesos(asig, request.state.usuario, datos.pesos)


@router.get("/plan-evaluacion/lote")
@con_orm
def lote_parcial(asig: UUID, request: Request, bloque: int = Query(1, ge=1, le=10),
                 momento: int | None = Query(None, ge=1, le=99)):
    """V5-1: herramientas que «Preparar el parcial» encolaría y su costo estimado (no encola nada)."""
    return request.app.state.momentos.lote_parcial(asig, request.state.usuario, bloque, momento)


@router.post("/plan-evaluacion/lote", status_code=202)
@con_orm
def preparar_parcial(asig: UUID, datos: Parcial, request: Request):
    """V5-1: encola las herramientas de las evaluaciones del bloque (recalculadas en el servidor)."""
    return request.app.state.momentos.preparar_parcial(asig, request.state.usuario, datos.bloque, datos.momento)


@router.delete("/plan-evaluacion/pesos")
@con_orm
def restaurar_pesos(asig: UUID, request: Request):
    """Vuelve a los pesos sugeridos para la versión actual del sílabo."""
    return request.app.state.momentos.restaurar_pesos(asig, request.state.usuario)


@router.put("/momentos/{numero}/contexto")
@con_orm
def guardar_contexto(asig: UUID, datos: ContextoMomento, request: Request, numero: int = Path(ge=1, le=20)):
    return request.app.state.momentos.guardar_contexto(asig, request.state.usuario, numero, datos.revision,
                                                       datos.texto)


@router.get("/descarga/resumen")
@con_orm
def resumen_descarga(asig: UUID, request: Request):
    return request.app.state.momentos.resumen_descarga(asig, request.state.usuario)


@router.get("/descarga")
@con_orm
def descarga(asig: UUID, request: Request, momento: Annotated[int | None, Query(ge=1, le=20)] = None):
    nombre, contenido = request.app.state.momentos.descarga(asig, request.state.usuario, momento)
    return Response(contenido, media_type="application/zip",
                    headers={"Content-Disposition": cabecera_descarga(nombre), "Cache-Control": "private, no-store",
                             "X-Content-Type-Options": "nosniff"})
