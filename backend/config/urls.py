"""Rutas de Django. FastAPI sigue sirviendo la API hasta el corte; la Tarea 10 agrega el resto de las vistas.

`/v1/*` son las mismas rutas del servidor del Monitor (`config.urls_monitor`). `/esquema` solo con `DEBUG`.

Sin barra final (`APPEND_SLASH = False`). Lo que no existe responde 404 JSON y un fallo no previsto 500 JSON,
con los textos de FastAPI.
"""
from django.conf import settings
from django.urls import path
from drf_spectacular.views import SpectacularAPIView

from app.web.excepciones import ERROR_INTERNO, NO_ENCONTRADO, respuesta_json
from app.web.vistas import asignaturas, auth, chat, consumo, cuentas, momentos, privacidad, recursos, salud
from config.urls_monitor import URLS_MONITOR

urlpatterns = [
    path("salud", salud.Salud.as_view()),
    path("salud/vivo", salud.Vivo.as_view()),
    path("salud/listo", salud.Listo.as_view()),
    path("auth/ingresar", auth.Ingresar.as_view()),
    path("auth/modo", auth.Modo.as_view()),
    path("auth/prueba", auth.Prueba.as_view()),
    path("auth/yo", auth.Yo.as_view()),
    path("auth/salir", auth.Salir.as_view()),
    path("privacidad", privacidad.Privacidad.as_view()),
    path("materias", asignaturas.Materias.as_view()),
    path("asignaturas", asignaturas.Asignaturas.as_view()),
    path("asignaturas/<str:asig>/menu", asignaturas.Menu.as_view()),
    path("asignaturas/<str:asig>/herramientas", recursos.Herramientas.as_view()),
    path("asignaturas/<str:asig>/generar", recursos.Generar.as_view()),
    path("asignaturas/<str:asig>/trabajos", recursos.Trabajos.as_view()),
    path("asignaturas/<str:asig>/recursos", recursos.Recursos.as_view()),
    path("asignaturas/<str:asig>/recursos/<str:rid>", recursos.Recurso.as_view()),
    path("asignaturas/<str:asig>/recursos/<str:rid>/imagenes/<str:hash_>", recursos.Imagen.as_view()),
    path("asignaturas/<str:asig>/recursos/<str:rid>/validar", recursos.Validar.as_view()),
    path("asignaturas/<str:asig>/recursos/<str:rid>/exportar", recursos.Exportar.as_view()),
    path("asignaturas/<str:asig>/momentos", momentos.Momentos.as_view()),
    path("asignaturas/<str:asig>/momentos/<str:numero>/contexto", momentos.Contexto.as_view()),
    path("asignaturas/<str:asig>/plan-evaluacion", momentos.PlanEvaluacion.as_view()),
    path("asignaturas/<str:asig>/plan-evaluacion/pesos", momentos.Pesos.as_view()),
    path("asignaturas/<str:asig>/plan-evaluacion/lote", momentos.Lote.as_view()),
    path("asignaturas/<str:asig>/descarga/resumen", momentos.ResumenDescarga.as_view()),
    path("asignaturas/<str:asig>/descarga", momentos.Descarga.as_view()),
    path("asignaturas/<str:aid>/chat", chat.Chat.as_view()),
    path("asignaturas/<str:aid>/chat/<str:pedido>", chat.PedidoChat.as_view()),
    path("asignaturas/<str:aid>/recursos/<str:rid>/items/<str:item>/regenerar", chat.Regenerar.as_view()),
    path("admin/consumo", consumo.ConsumoAdmin.as_view()),
    path("consumo", consumo.Consumo.as_view()),
    path("consumo/desbloquear", consumo.Desbloquear.as_view()),
    path("admin/cuentas", cuentas.Cuentas.as_view()),
    path("admin/cuentas/<str:correo>/clave", cuentas.ClaveCuenta.as_view()),
    path("admin/cuentas/<str:correo>/estado", cuentas.EstadoCuenta.as_view()),
    path("auth/clave", cuentas.CambiarClave.as_view()),
    path("silabos/pdf", cuentas.SilaboPdf.as_view()),
    *URLS_MONITOR,
]

if settings.DEBUG:
    # El esquema OpenAPI (drf-spectacular) solo en desarrollo: en producción la API no publica su forma.
    urlpatterns.append(path("esquema", SpectacularAPIView.as_view()))


def solicitud_incorrecta(request, exception=None):
    """400 de Django (p. ej. `Host` no permitido): JSON sin traza ni eco de lo recibido."""
    return respuesta_json({"detail": "Solicitud incorrecta"}, 400)


def prohibido(request, exception=None):
    return respuesta_json({"detail": "Acceso denegado"}, 403)


def no_encontrado(request, exception=None):
    return respuesta_json({"detail": NO_ENCONTRADO}, 404)


def error_interno(request):
    return respuesta_json({"detail": ERROR_INTERNO}, 500)


handler400 = "config.urls.solicitud_incorrecta"
handler403 = "config.urls.prohibido"
handler404 = "config.urls.no_encontrado"
handler500 = "config.urls.error_interno"
