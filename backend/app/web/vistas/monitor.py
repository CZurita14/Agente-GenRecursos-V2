"""API UTI v1 del Monitor de Agentes (`/v1/*`): el puerto de `app/api/monitor_uti.py` sobre `app.control.monitor`.

La sirven la API (`config.urls`, pública para `ControlAcceso`) y el servidor aparte del Monitor
(`config.urls_monitor`). Se autentica con su propio token Bearer (503 sin token configurado, 401 si no
coincide); la sesión de los docentes no sirve aquí. Como en FastAPI, `limit` (1..100, omisión 100) y `cursor`
se validan antes del token.
"""
from __future__ import annotations

from typing import Annotated

from pydantic import Field
from rest_framework.response import Response
from rest_framework.views import APIView

from app.control import monitor
from app.web import contenedor
from app.web.vistas.comun import consulta

LIMITE = Annotated[int, Field(ge=1, le=100)]  # limit: int = Query(100, ge=1, le=100)
CURSOR = str | None  # cursor: str | None = None


def _autorizar(request, servicios) -> str:
    return monitor.autorizar(request.headers.get("authorization", ""), servicios.config)


class Capacidades(APIView):
    http_method_names = ["get"]

    def get(self, request):
        return Response(monitor.capacidades(_autorizar(request, contenedor.obtener())))


class Salud(APIView):
    http_method_names = ["get"]

    def get(self, request):
        servicios = contenedor.obtener()
        _autorizar(request, servicios)
        return Response(monitor.salud(servicios.conexion))


class Eventos(APIView):
    http_method_names = ["get"]

    def get(self, request):
        limite, cursor = consulta(request, "limit", LIMITE, 100), consulta(request, "cursor", CURSOR)
        servicios = contenedor.obtener()
        agente = _autorizar(request, servicios)
        return Response(monitor.eventos(servicios.conexion, agente, limite, cursor))
