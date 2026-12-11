"""Panel de consumo (`/consumo`, `/consumo/desbloquear`) y resumen global (`/admin/consumo`): el puerto de
`app/api/consumo.py` y `app/api/admin.py`, sobre `app.control.panel` (las mismas consultas y textos).

- `desde`/`hasta` se validan como el `date` de FastAPI y `asignatura` como su `UUID` (422 sin eco), antes del
  permiso: administradores entran directo; el resto necesita la cookie `consumo` del desbloqueo (403).
- El desbloqueo valida el cuerpo, exige clave configurada (503), cobra la cuota `consumo_clave_usuario_15min`
  en cada intento y deja la cookie `consumo` con los atributos de Starlette (204).
"""
from __future__ import annotations

from datetime import date, datetime, timezone
from uuid import UUID

from rest_framework.response import Response
from rest_framework.views import APIView

from app.control import panel
from app.control.clave import verificar
from app.errores import ErrorDominio
from app.web import contenedor
from app.web.esquemas import Desbloqueo
from app.web.vistas.comun import consulta, cuerpo

FECHA = date | None  # desde/hasta: date | None = None
ASIGNATURA = UUID | None  # asignatura: UUID | None = None


def _ahora() -> datetime:
    return datetime.now(timezone.utc)


class ConsumoAdmin(APIView):
    http_method_names = ["get"]

    def get(self, request):
        desde, hasta = consulta(request, "desde", FECHA), consulta(request, "hasta", FECHA)
        servicios = contenedor.obtener()
        if request.usuario not in servicios.config.administradores:
            raise ErrorDominio(403, "Solo administradores")
        return Response(panel.consumo_admin(servicios.conexion, desde, hasta, _ahora().date()))


class Consumo(APIView):
    http_method_names = ["get"]

    def get(self, request):
        desde, hasta = consulta(request, "desde", FECHA), consulta(request, "hasta", FECHA)
        asignatura = consulta(request, "asignatura", ASIGNATURA)
        servicios = contenedor.obtener()
        config = servicios.config
        if request.usuario not in config.administradores and not panel.desbloqueado(
                request.COOKIES.get(panel.COOKIE, ""), request.COOKIES.get("sesion", ""),
                config.auth_secreto.get_secret_value(), _ahora()):
            raise ErrorDominio(403, "Ingresa la clave del panel")
        return Response(panel.consumo_cuenta(servicios.conexion, config, request.usuario, desde, hasta, asignatura,
                                             _ahora().date()))


class Desbloquear(APIView):
    http_method_names = ["post"]

    def post(self, request):
        datos = cuerpo(request, Desbloqueo)
        servicios = contenedor.obtener()
        config = servicios.config
        if config.consumo_clave_hash is None or config.auth_secreto is None:
            raise ErrorDominio(503, "El panel de consumo no tiene clave configurada")
        if servicios.control is not None:
            # Cada intento cuenta, acierte o no: 5 cada 15 minutos por usuario.
            servicios.control.limites.consumir("consumo_clave_usuario_15min", request.usuario)
        if not verificar(datos.clave, config.consumo_clave_hash.get_secret_value()):
            raise ErrorDominio(403, "Clave incorrecta")
        respuesta = Response(status=204)
        valor = panel.cookie_desbloqueo(request.COOKIES.get("sesion", ""), config.auth_secreto.get_secret_value(),
                                        _ahora())
        respuesta.set_cookie(panel.COOKIE, valor, max_age=int(panel.DURACION.total_seconds()), httponly=True,
                             secure=True, samesite="lax", path="/")
        respuesta.cookies[panel.COOKIE]["expires"] = ""  # Como Starlette: solo `Max-Age`.
        return respuesta
