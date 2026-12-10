"""Chat de ajustes y regenerar una pregunta (`/asignaturas/{asig}/…`): el puerto de `app/api/chat.py`.

`ControlAcceso` ya exigió la sesión; `request.usuario` es el correo, como `request.state.usuario` en FastAPI.
Pertenencia y permisos (404/403, siempre con `editar=True`), la deduplicación por `peticion_id` (409), las
cuotas (429 con `Retry-After`) y el encolado los decide `ServicioChat`, con las mismas llamadas que FastAPI.
Ninguna llamada al modelo ocurre en HTTP: el pedido queda en la cola y lo atiende el worker.

- Los parámetros de ruta y de query se validan con los tipos y límites de FastAPI (`parametro`, `consulta`);
  los cuerpos, con `Pedido` y `Regeneracion` de `app.web.esquemas`. Lo inválido es 422 «Solicitud no válida».
- Enviar y regenerar responden 202, como en FastAPI.
"""
from __future__ import annotations

from typing import Annotated
from uuid import UUID

from pydantic import Field
from rest_framework.response import Response
from rest_framework.views import APIView

from app.chat.servicio import ServicioChat
from app.web import contenedor
from app.web.esquemas import Pedido, Regeneracion
from app.web.vistas.comun import consulta, cuerpo, parametro

# Los límites de `historial` en `app/api/chat.py` (`Query` con `ge`/`le`).
LIMITE = Annotated[int, Field(ge=1, le=50)]  # limite: int = Query(20, ge=1, le=50)
ANTES = Annotated[int | None, Field(ge=1, le=9223372036854775807)]  # antes: int | None = Query(None, ge=1, le=…)


def _servicio() -> ServicioChat:
    # Como FastAPI (`ServicioChat(request.app.state.recursos)`): un servicio por solicitud sobre los recursos.
    return ServicioChat(contenedor.obtener().recursos)


class Chat(APIView):
    """POST encola un pedido de ajustes (202); GET lista el historial del usuario en el Proyecto Formativo."""
    http_method_names = ["get", "post"]

    def post(self, request, asig: str):
        aid = parametro(asig, UUID)
        datos = cuerpo(request, Pedido)
        return Response(_servicio().enviar(aid, request.usuario, **datos.model_dump()), status=202)

    def get(self, request, asig: str):
        aid = parametro(asig, UUID)
        limite, antes = consulta(request, "limite", LIMITE, 20), consulta(request, "antes", ANTES)
        return Response(_servicio().listar(aid, request.usuario, limite, antes))


class PedidoChat(APIView):
    http_method_names = ["get"]

    def get(self, request, asig: str, pedido: str):
        aid, pid = parametro(asig, UUID), parametro(pedido, UUID)
        return Response(_servicio().obtener(aid, request.usuario, pid))


class Regenerar(APIView):
    http_method_names = ["post"]

    def post(self, request, asig: str, rid: str, item: str):
        aid, recurso = parametro(asig, UUID), parametro(rid, UUID)
        datos = cuerpo(request, Regeneracion)
        return Response(_servicio().regenerar(aid, request.usuario, recurso, item, datos.peticion_id, datos.revision,
                                              datos.motivo), status=202)
