"""API UTI v1 para el Monitor de Agentes de la UTI en FastAPI: rutas finas sobre `app.control.monitor`.

El token, las capacidades, la salud y los eventos (con su privacidad) viven en `app.control.monitor`, que
comparten FastAPI y Django. Sus errores (`ErrorDominio`) se vuelven `HTTPException` aquí: el servidor aparte
del Monitor (`crear_app_monitor`) no registra los manejadores de la API.
"""
from fastapi import APIRouter, HTTPException, Query, Request

from app.api.orm import con_orm
from app.control import monitor
from app.errores import ErrorDominio

router = APIRouter(prefix="/v1")


def _http(funcion, *args):
    try:
        return funcion(*args)
    except ErrorDominio as exc:
        raise HTTPException(exc.codigo, exc.mensaje) from None


def _autorizar(request: Request) -> str:
    return _http(monitor.autorizar, request.headers.get("authorization", ""), request.app.state.config)


@router.get("/capabilities")
def capacidades(request: Request):
    return monitor.capacidades(_autorizar(request))


@router.get("/health")
@con_orm  # `llamada_llm`.
def salud(request: Request):
    _autorizar(request)
    return monitor.salud()


@router.get("/events")
@con_orm  # Trabajos y sincronizaciones.
def eventos(request: Request, limit: int = Query(100, ge=1, le=100), cursor: str | None = None):
    agente = _autorizar(request)
    return _http(monitor.eventos, agente, limit, cursor)
