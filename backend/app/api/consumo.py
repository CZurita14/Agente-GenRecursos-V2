"""Panel de consumo de tokens. Solo los proyectos formativos de la cuenta; administradores o clave del panel.

Intervalos, consultas, cookie firmada y saldo de SearchAPI viven en `app.control.panel` (lo comparte Django).
La clave nunca llega a logs ni a la bitácora (que no guarda cuerpos). El desbloqueo deja una cookie
HttpOnly firmada con AUTH_SECRETO, ligada al hash del token de sesión y válida 30 minutos.
"""
from datetime import date, datetime, timezone
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request, Response

from app.api.orm import con_orm
from app.control import panel
from app.control.clave import verificar
from app.web.esquemas import Desbloqueo

router = APIRouter(prefix="/consumo")
DURACION = panel.DURACION
COOKIE = dict(max_age=int(DURACION.total_seconds()), httponly=True, secure=True, samesite="lax", path="/")


def _ahora() -> datetime:
    return datetime.now(timezone.utc)


def _secreto(request: Request) -> str:
    return request.app.state.config.auth_secreto.get_secret_value()


def _desbloqueado(request: Request) -> bool:
    return panel.desbloqueado(request.cookies.get(panel.COOKIE, ""), request.cookies.get("sesion", ""),
                              _secreto(request), _ahora())


def _exigir_acceso(request: Request) -> None:
    if request.state.usuario in request.app.state.config.administradores:
        return
    if not _desbloqueado(request):
        raise HTTPException(403, "Ingresa la clave del panel")


@router.post("/desbloquear", status_code=204)
@con_orm  # Cuota (`control_limite`).
def desbloquear(datos: Desbloqueo, request: Request, response: Response):
    config = request.app.state.config
    if config.consumo_clave_hash is None or config.auth_secreto is None:
        raise HTTPException(503, "El panel de consumo no tiene clave configurada")
    if request.app.state.control is not None:
        # Cada intento cuenta, acierte o no: 5 cada 15 minutos por usuario.
        request.app.state.control.limites.consumir("consumo_clave_usuario_15min", request.state.usuario)
    if not verificar(datos.clave, config.consumo_clave_hash.get_secret_value()):
        raise HTTPException(403, "Clave incorrecta")
    response.set_cookie(panel.COOKIE, panel.cookie_desbloqueo(request.cookies.get("sesion", ""), _secreto(request),
                                                              _ahora()), **COOKIE)


@router.get("")
@con_orm  # Permisos y agregados del panel.
def consumo(request: Request, desde: date | None = None, hasta: date | None = None, asignatura: UUID | None = None):
    _exigir_acceso(request)
    return panel.consumo_cuenta(request.app.state.config, request.state.usuario, desde, hasta, asignatura,
                                _ahora().date())
