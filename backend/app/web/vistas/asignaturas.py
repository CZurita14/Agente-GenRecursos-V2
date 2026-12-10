"""`/materias`, `/asignaturas` y `/asignaturas/{asig}/menu`: el puerto de `app/api/asignaturas.py`.

`ControlAcceso` ya exigió la sesión; `request.usuario` es el correo, como `request.state.usuario` en FastAPI.
El permiso sobre el Proyecto Formativo (404 si no existe o el SGA ya no lo lista, 403 sin acceso) lo decide el
servicio con `exigir_acceso`, igual que hoy. Estas rutas no tienen cuerpo ni modelos de entrada.
"""
from __future__ import annotations

from uuid import UUID

from rest_framework.response import Response
from rest_framework.views import APIView

from app.web import contenedor
from app.web.vistas.comun import parametro


class Materias(APIView):
    http_method_names = ["get"]

    def get(self, request):
        return Response(contenedor.obtener().asignaturas.materias(request.usuario))


class Asignaturas(APIView):
    http_method_names = ["get"]

    def get(self, request):
        return Response(contenedor.obtener().asignaturas.listar(request.usuario))


class Menu(APIView):
    http_method_names = ["get"]

    def get(self, request, asig: str):
        aid = parametro(asig, UUID)  # Como `asig: UUID` en FastAPI: no es UUID → 422 sin eco.
        return Response(contenedor.obtener().asignaturas.menu(aid, request.usuario))
