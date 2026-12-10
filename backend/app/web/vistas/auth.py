"""Rutas de ingreso y sesión (`/auth/*`), el puerto de `app/api/auth.py`. `/auth/clave` va con las cuentas.

`ControlAcceso` ya comprobó el `Origin` y, salvo en `/auth/ingresar`, `/auth/prueba` y `/auth/modo`, la sesión
(`request.usuario`). Lo que fijan el ingreso y el acceso de prueba se escribe en `request._request.usuario`,
para que la bitácora de accesos registre a quién entró.
"""
from __future__ import annotations

from rest_framework.response import Response
from rest_framework.views import APIView

from app.auth.servicio import AuthError, normalizar_correo
from app.errores import ErrorDominio
from app.web import contenedor
from app.web.esquemas import AccesoPrueba, Ingreso
from app.web.vistas.comun import borrar_sesion, cuerpo, fijar_sesion

INVITADO = "invitado@uti.edu.ec"


def _auth(servicios):
    if servicios.auth is None:
        raise AuthError(503, "Autenticación no configurada")
    return servicios.auth


class Ingresar(APIView):
    http_method_names = ["post"]

    def post(self, request):
        datos = cuerpo(request, Ingreso)
        servicios = contenedor.obtener()
        usuario = datos.usuario.strip()
        if servicios.control is not None:
            # Solo la cuota (y el bloqueo, en el servicio) ignoran mayúsculas; el SGA recibe lo tecleado.
            servicios.control.usuario_publico(usuario.lower())
        auth = _auth(servicios)
        token = auth.ingresar(usuario, datos.clave, getattr(request, "ip", "sin-ip"))
        correo = auth.identificar(token)
        request._request.usuario = correo
        # Misma consulta y mismo orden que GET /materias.
        respuesta = Response({"correo": correo, "materias": servicios.asignaturas.materias(correo)})
        fijar_sesion(respuesta, token)
        return respuesta


class Modo(APIView):
    """Público: la pantalla de ingreso decide si ofrece entrar sin código."""
    http_method_names = ["get"]

    def get(self, request):
        config = contenedor.obtener().config
        return Response({"acceso_prueba": config.acceso_prueba, "cuentas_locales": config.cuentas_locales})


class Prueba(APIView):
    http_method_names = ["post"]

    def post(self, request):
        datos = cuerpo(request, AccesoPrueba)
        servicios = contenedor.obtener()
        # La ruta no existe para quien no tenga el modo encendido; en producción la configuración lo prohíbe.
        if not servicios.config.acceso_prueba:
            raise ErrorDominio(404, "No encontrado")
        correo = normalizar_correo(datos.correo or INVITADO)
        if servicios.control is not None:
            servicios.control.usuario_publico(correo)
        token = _auth(servicios).sesion_directa(correo)
        request._request.usuario = correo
        respuesta = Response({"mensaje": "Sesión iniciada"})
        fijar_sesion(respuesta, token)
        return respuesta


class Yo(APIView):
    http_method_names = ["get"]

    def get(self, request):
        servicios = contenedor.obtener()
        config, usuario = servicios.config, request.usuario
        rol = "administrador" if usuario in config.administradores else "docente"
        # Cuenta local (etapa de pruebas): el frontend pide cambiar la clave inicial y ofrece subir el PDF del sílabo.
        local = servicios.cuentas.estado(usuario) if config.cuentas_locales else None
        return Response({"correo": usuario, "rol": rol, "cuenta_local": local is not None,
                         "cambiar_clave": bool(local and local["cambiar_clave"]),
                         "cuentas_locales": config.cuentas_locales})


class Salir(APIView):
    http_method_names = ["post"]

    def post(self, request):
        _auth(contenedor.obtener()).salir(request.COOKIES.get("sesion"), getattr(request, "ip", "sin-ip"))
        respuesta = Response({"mensaje": "Sesión cerrada"})
        borrar_sesion(respuesta)
        return respuesta
