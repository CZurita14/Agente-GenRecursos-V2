"""Cuentas locales de la etapa de pruebas (`CUENTAS_LOCALES=true`): el puerto de `app/api/cuentas.py`.

Sin el modo encendido, las rutas responden 404 «No encontrado» (después de validar el cuerpo, como FastAPI).
`ControlAcceso` ya exigió la sesión y el `Origin`; `request.usuario` es el correo.

- Administración (`/admin/cuentas…`): listar, crear (201), restablecer la clave y activar o desactivar (204).
  El rol de administrador sale de la configuración (403 «Solo administradores»).
- Docente con cuenta local: cambiar su clave (`/auth/clave`, 204; cada intento consume la cuota
  `consumo_clave_usuario_15min`, también sin el modo) y subir el PDF de su sílabo (`/silabos/pdf`).

Orden de FastAPI: ruta y cuerpo (422) → modo (404) → rol (403) → correo institucional (422) → servicio.
El PDF no tiene modelo: modo (404) → `Content-Type` (415) → cuenta local (403) → cuerpo crudo. Su tope
(`silabo_pdf_max_bytes`) lo aplica `LimiteJSON` antes de que Django lea nada.
"""
from __future__ import annotations

from contextlib import closing

from rest_framework.response import Response
from rest_framework.views import APIView

from app.asignaturas import pdf
from app.auth.cuentas import correo_institucional
from app.errores import ErrorDominio
from app.web import contenedor
from app.web.esquemas import CambioClave, Clave, Estado, NuevaCuenta
from app.web.vistas.comun import cuerpo


def _modo(servicios):
    if not servicios.config.cuentas_locales:
        raise ErrorDominio(404, "No encontrado")
    return servicios.cuentas


def _admin(request):
    servicios = contenedor.obtener()
    cuentas = _modo(servicios)
    if request.usuario not in servicios.config.administradores:
        raise ErrorDominio(403, "Solo administradores")
    return cuentas


class Cuentas(APIView):
    http_method_names = ["get", "post"]

    def get(self, request):
        return Response(_admin(request).listar())

    def post(self, request):
        datos = cuerpo(request, NuevaCuenta)
        return Response(_admin(request).crear(datos.correo, datos.nombre, datos.clave, request.usuario), status=201)


class ClaveCuenta(APIView):
    http_method_names = ["post"]

    def post(self, request, correo: str):
        datos = cuerpo(request, Clave)
        _admin(request).restablecer(correo_institucional(correo), datos.clave)
        return Response(status=204)


class EstadoCuenta(APIView):
    http_method_names = ["post"]

    def post(self, request, correo: str):
        datos = cuerpo(request, Estado)
        _admin(request).activar(correo_institucional(correo), datos.activa)
        return Response(status=204)


class CambiarClave(APIView):
    http_method_names = ["post"]

    def post(self, request):
        datos = cuerpo(request, CambioClave)
        servicios = contenedor.obtener()
        if servicios.control is not None:
            # Cada intento cuenta, acierte o no: el mismo tope que la clave del panel de consumo.
            servicios.control.limites.consumir("consumo_clave_usuario_15min", request.usuario)
        _modo(servicios).cambiar_clave(request.usuario, datos.actual, datos.nueva)
        return Response(status=204)


class SilaboPdf(APIView):
    """Cuerpo: el PDF tal cual (`Content-Type: application/pdf`). Solo para cuentas locales."""
    http_method_names = ["post"]

    def post(self, request):
        servicios = contenedor.obtener()
        cuentas = _modo(servicios)
        correo = request.usuario
        if request.headers.get("content-type", "").split(";")[0].strip() != "application/pdf":
            raise ErrorDominio(415, "Sube el sílabo en PDF")
        if cuentas.estado(correo) is None:
            raise ErrorDominio(403, "Tus materias vienen del SGA")
        datos = request._request.body
        try:
            with closing(servicios.conexion()) as conn:
                conn.autocommit = True
                estado = pdf.importar(conn, correo, datos, servicios.asignaturas)
        except pdf.PdfNoDisponible as e:
            raise ErrorDominio(503, str(e)) from None
        except pdf.SilaboPdfIlegible as e:
            raise ErrorDominio(422, str(e)) from None
        return Response({"codigo_pf": estado.codigo_pf, "nombre": estado.nombre, "estado": estado.estado,
                         "fallos": estado.fallos, "asignatura_id": estado.asignatura_id})
