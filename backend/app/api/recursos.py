"""Rutas A4: permisos y pertenencia se resuelven en ServicioRecursos."""
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Path, Query, Request
from fastapi.responses import Response

from app.api.orm import con_orm
from app.cola.trabajos import Ambito
from app.exportar.html import cabecera_descarga
from app.web.esquemas import Edicion, Generacion, Validacion

router = APIRouter(prefix="/asignaturas/{asig}")


@router.get("/herramientas")
@con_orm
def catalogo(asig: UUID, request: Request, ambito: Literal["clase", "momento", "asignatura"] = "clase",
             id: str | None = Query(None, min_length=1, max_length=100)):
    # Con `id`, el catálogo aplica la regla §9.4.2 del momento concreto.
    return request.app.state.recursos.catalogo(asig, request.state.usuario, ambito, id)


@router.post("/generar", status_code=202)
@con_orm
def generar(asig: UUID, datos: Generacion, request: Request):
    return request.app.state.recursos.generar(asig, request.state.usuario,
        Ambito(datos.ambito.tipo, datos.ambito.id), datos.herramientas, datos.cantidad,
        datos.instrucciones, datos.perfil_dificultad)


@router.get("/trabajos")
@con_orm
def trabajos(asig: UUID, request: Request, limite: int = Query(50, ge=1, le=200),
             desde: int = Query(0, ge=0, le=100000), ids: list[UUID] | None = Query(None, max_length=40)):
    return request.app.state.recursos.trabajos(asig, request.state.usuario, limite, desde, ids)


@router.get("/recursos")
@con_orm
def listar(asig: UUID, request: Request, limite: int = Query(50, ge=1, le=200),
           desde: int = Query(0, ge=0, le=100000)):
    return request.app.state.recursos.listar(asig, request.state.usuario, limite, desde)


@router.get("/recursos/{rid}")
@con_orm
def obtener(asig: UUID, rid: UUID, request: Request):
    return request.app.state.recursos.obtener(asig, rid, request.state.usuario)


@router.put("/recursos/{rid}")
@con_orm
def editar(asig: UUID, rid: UUID, datos: Edicion, request: Request):
    return request.app.state.recursos.editar(asig, rid, request.state.usuario, datos.revision, datos.contenido)


@router.get("/recursos/{rid}/imagenes/{hash_}")
@con_orm
def imagen(asig: UUID, rid: UUID, request: Request, hash_: str = Path(pattern=r"^[0-9a-f]{64}$")):
    datos, tipo = request.app.state.recursos.imagen(asig, rid, request.state.usuario, hash_)
    return Response(datos, media_type=tipo, headers={"Cache-Control": "private, max-age=86400",
                                                     "X-Content-Type-Options": "nosniff"})


@router.post("/recursos/{rid}/validar")
@con_orm
def validar(asig: UUID, rid: UUID, datos: Validacion, request: Request):
    return request.app.state.recursos.validar(asig, rid, request.state.usuario, datos.revision)


@router.get("/recursos/{rid}/exportar")
@con_orm
def exportar(asig: UUID, rid: UUID, request: Request, formato: Literal["html", "pdf", "docx", "pptx"] = "html",
             version: Literal["estudiante", "docente"] = "estudiante"):
    nombre, contenido = request.app.state.recursos.exportar(asig, rid, request.state.usuario, formato, version)
    mime = {"html": "text/html", "pdf": "application/pdf", "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            "pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation"}
    return Response(contenido, media_type=mime[formato], headers={"Content-Disposition": cabecera_descarga(nombre),
                                            "Cache-Control": "private, no-store",
                                            "X-Content-Type-Options": "nosniff"})
