"""Rutas de ingreso con el SGA y sesiones. El middleware comprueba origen y sesión."""
from fastapi import APIRouter, HTTPException, Request, Response

from app.api.orm import con_orm
from app.auth.servicio import AuthError, normalizar_correo
from app.web.esquemas import AccesoPrueba, Ingreso

router = APIRouter(prefix="/auth")
INVITADO = "invitado@uti.edu.ec"


def servicio(request):
    if request.app.state.auth is None:
        raise AuthError(503, "Autenticación no configurada")
    return request.app.state.auth


COOKIE = dict(max_age=7 * 24 * 3600, httponly=True, secure=True, samesite="lax", path="/")


@router.post("/ingresar")
@con_orm  # Sincroniza con el SGA (`ServicioAsignaturas.guardar`) y lista las materias.
def ingresar(datos: Ingreso, request: Request, response: Response):
    usuario = datos.usuario.strip()
    if request.app.state.control is not None:
        # Solo la cuota (y el bloqueo, en el servicio) ignoran mayúsculas; el SGA recibe lo tecleado.
        request.app.state.control.usuario_publico(usuario.lower())
    auth = servicio(request)
    token = auth.ingresar(usuario, datos.clave, getattr(request.state, "ip", "sin-ip"))
    correo = auth.identificar(token)
    request.state.usuario = correo
    response.set_cookie("sesion", token, **COOKIE)
    # Misma consulta y mismo orden que GET /materias.
    return {"correo": correo, "materias": request.app.state.asignaturas.materias(correo)}


@router.get("/modo")
def modo(request: Request):
    """Público: la pantalla de ingreso decide si ofrece entrar sin código."""
    config = request.app.state.config
    return {"acceso_prueba": config.acceso_prueba, "cuentas_locales": config.cuentas_locales}


@router.post("/prueba")
@con_orm  # Cuota (`control_limite`) y `auth_sesion`.
def prueba(datos: AccesoPrueba, request: Request, response: Response):
    # La ruta no existe para quien no tenga el modo encendido; en producción la configuración lo prohíbe.
    if not request.app.state.config.acceso_prueba:
        raise HTTPException(404, "No encontrado")
    correo = normalizar_correo(datos.correo or INVITADO)
    if request.app.state.control is not None:
        request.app.state.control.usuario_publico(correo)
    token = servicio(request).sesion_directa(correo)
    request.state.usuario = correo
    response.set_cookie("sesion", token, **COOKIE)
    return {"mensaje": "Sesión iniciada"}


@router.get("/yo")
@con_orm  # `cuenta_local`.
def yo(request: Request):
    config = request.app.state.config
    rol = "administrador" if request.state.usuario in config.administradores else "docente"
    # Cuenta local (etapa de pruebas): el frontend pide cambiar la clave inicial y ofrece subir el PDF del sílabo.
    local = request.app.state.cuentas.estado(request.state.usuario) if config.cuentas_locales else None
    return {"correo": request.state.usuario, "rol": rol, "cuenta_local": local is not None,
            "cambiar_clave": bool(local and local["cambiar_clave"]), "cuentas_locales": config.cuentas_locales}


@router.post("/salir")
@con_orm  # `auth_sesion`.
def salir(request: Request, response: Response):
    servicio(request).salir(request.cookies.get("sesion"), getattr(request.state, "ip", "sin-ip"))
    response.delete_cookie("sesion", path="/", secure=True, httponly=True, samesite="lax")
    return {"mensaje": "Sesión cerrada"}
