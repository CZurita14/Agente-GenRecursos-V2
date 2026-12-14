from uuid import UUID

from fastapi import APIRouter, Query, Request

from app.api.orm import con_orm
from app.chat.servicio import ServicioChat
from app.web.esquemas import Pedido, Regeneracion

router = APIRouter(prefix='/asignaturas/{aid}')


@router.post('/chat', status_code=202)
@con_orm
def enviar(aid: UUID, datos: Pedido, request: Request):
    return ServicioChat(request.app.state.recursos).enviar(aid, request.state.usuario, **datos.model_dump())


@router.get('/chat')
@con_orm
def historial(aid: UUID, request: Request, limite: int = Query(20, ge=1, le=50), antes: int | None = Query(None, ge=1, le=9223372036854775807)):
    return ServicioChat(request.app.state.recursos).listar(aid, request.state.usuario, limite, antes)


@router.get('/chat/{pedido}')
@con_orm
def estado(aid: UUID, pedido: UUID, request: Request):
    return ServicioChat(request.app.state.recursos).obtener(aid, request.state.usuario, pedido)


@router.post('/recursos/{rid}/items/{item}/regenerar', status_code=202)
@con_orm
def regenerar(aid: UUID, rid: UUID, item: str, datos: Regeneracion, request: Request):
    return ServicioChat(request.app.state.recursos).regenerar(aid, request.state.usuario, rid, item, datos.peticion_id,
                                                              datos.revision, datos.motivo)
