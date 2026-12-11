"""Rutas de materias y asignaturas del docente; los sílabos llegan del SGA, no se suben."""
from uuid import UUID

from fastapi import APIRouter, Request

from app.api.orm import con_orm

router = APIRouter()


@router.get("/materias")
@con_orm
def materias(request: Request):
    return request.app.state.asignaturas.materias(request.state.usuario)


@router.get("/asignaturas")
@con_orm
def listar(request: Request):
    return request.app.state.asignaturas.listar(request.state.usuario)


@router.get("/asignaturas/{asig}/menu")
@con_orm
def menu(asig: UUID, request: Request):
    return request.app.state.asignaturas.menu(asig, request.state.usuario)
