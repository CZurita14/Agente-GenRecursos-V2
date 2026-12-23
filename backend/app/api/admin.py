"""Solo métricas agregadas; el rol procede de configuración, nunca del cliente. Consulta: `app.control.panel`."""
from datetime import date, datetime, timezone

from fastapi import APIRouter, HTTPException, Request

from app.api.orm import con_orm
from app.control import panel

router = APIRouter()


@router.get("/admin/consumo")
@con_orm  # `llamada_llm`.
def consumo(request: Request, desde: date | None = None, hasta: date | None = None):
    if request.state.usuario not in request.app.state.config.administradores:
        raise HTTPException(403, "Solo administradores")
    return panel.consumo_admin(desde, hasta, datetime.now(timezone.utc).date())
