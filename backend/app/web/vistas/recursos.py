"""Recursos, imágenes y exportar (`/asignaturas/{asig}/…`): el puerto de `app/api/recursos.py`.

`ControlAcceso` ya exigió la sesión; `request.usuario` es el correo, como `request.state.usuario` en FastAPI.
Pertenencia y permisos (404/403, edición y lector) los decide `ServicioRecursos`, con las mismas llamadas que
FastAPI: estas vistas solo validan la entrada y dan forma a la respuesta.

- Los parámetros de ruta y de query se validan con los tipos y límites de FastAPI (`parametro`, `consulta`);
  los cuerpos, con los modelos de `app.web.esquemas`. Lo inválido es 422 «Solicitud no válida», sin eco.
- El JSON sale con `Response` de DRF (renderer de la Tarea 9). La imagen y la exportación son `HttpResponse`
  con las cabeceras exactas de FastAPI.
"""
from __future__ import annotations

from typing import Annotated, Literal
from uuid import UUID

from pydantic import Field
from rest_framework.response import Response
from rest_framework.views import APIView

from app.cola.trabajos import Ambito
from app.exportar.html import cabecera_descarga
from app.web import contenedor
from app.web.esquemas import Edicion, Generacion, Validacion
from app.web.vistas.comun import consulta, cuerpo, descarga, parametro

# Los tipos y límites de los parámetros de `app/api/recursos.py`.
AMBITO = Literal["clase", "momento", "asignatura"]
AMBITO_ID = Annotated[str | None, Field(min_length=1, max_length=100)]
LIMITE = Annotated[int, Field(ge=1, le=200)]
DESDE = Annotated[int, Field(ge=0, le=100000)]
IDS = Annotated[list[UUID] | None, Field(max_length=40)]
HASH = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
FORMATO = Literal["html", "pdf", "docx", "pptx"]
VERSION = Literal["estudiante", "docente"]

MIME = {"html": "text/html", "pdf": "application/pdf",
        "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation"}


def _servicio():
    return contenedor.obtener().recursos


class Herramientas(APIView):
    http_method_names = ["get"]

    def get(self, request, asig: str):
        aid = parametro(asig, UUID)
        ambito = consulta(request, "ambito", AMBITO, "clase")
        # Con `id`, el catálogo aplica la regla §9.4.2 del momento concreto.
        ambito_id = consulta(request, "id", AMBITO_ID)
        return Response(_servicio().catalogo(aid, request.usuario, ambito, ambito_id))


class Generar(APIView):
    http_method_names = ["post"]

    def post(self, request, asig: str):
        aid = parametro(asig, UUID)
        datos = cuerpo(request, Generacion)
        return Response(_servicio().generar(aid, request.usuario, Ambito(datos.ambito.tipo, datos.ambito.id),
                                            datos.herramientas, datos.cantidad, datos.instrucciones,
                                            datos.perfil_dificultad), status=202)


class Trabajos(APIView):
    http_method_names = ["get"]

    def get(self, request, asig: str):
        aid = parametro(asig, UUID)
        limite, desde = consulta(request, "limite", LIMITE, 50), consulta(request, "desde", DESDE, 0)
        ids = consulta(request, "ids", IDS, lista=True)
        return Response(_servicio().trabajos(aid, request.usuario, limite, desde, ids))


class Recursos(APIView):
    http_method_names = ["get"]

    def get(self, request, asig: str):
        aid = parametro(asig, UUID)
        limite, desde = consulta(request, "limite", LIMITE, 50), consulta(request, "desde", DESDE, 0)
        return Response(_servicio().listar(aid, request.usuario, limite, desde))


class Recurso(APIView):
    http_method_names = ["get", "put"]

    def get(self, request, asig: str, rid: str):
        aid, recurso = parametro(asig, UUID), parametro(rid, UUID)
        return Response(_servicio().obtener(aid, recurso, request.usuario))

    def put(self, request, asig: str, rid: str):
        aid, recurso = parametro(asig, UUID), parametro(rid, UUID)
        datos = cuerpo(request, Edicion)
        return Response(_servicio().editar(aid, recurso, request.usuario, datos.revision, datos.contenido))


class Imagen(APIView):
    http_method_names = ["get"]

    def get(self, request, asig: str, rid: str, hash_: str):
        aid, recurso, h = parametro(asig, UUID), parametro(rid, UUID), parametro(hash_, HASH)
        datos, tipo = _servicio().imagen(aid, recurso, request.usuario, h)
        return descarga(datos, tipo, {"Cache-Control": "private, max-age=86400", "X-Content-Type-Options": "nosniff"})


class Validar(APIView):
    http_method_names = ["post"]

    def post(self, request, asig: str, rid: str):
        aid, recurso = parametro(asig, UUID), parametro(rid, UUID)
        datos = cuerpo(request, Validacion)
        return Response(_servicio().validar(aid, recurso, request.usuario, datos.revision))


class Exportar(APIView):
    http_method_names = ["get"]

    def get(self, request, asig: str, rid: str):
        aid, recurso = parametro(asig, UUID), parametro(rid, UUID)
        formato = consulta(request, "formato", FORMATO, "html")
        version = consulta(request, "version", VERSION, "estudiante")
        nombre, contenido = _servicio().exportar(aid, recurso, request.usuario, formato, version)
        return descarga(contenido, MIME[formato], {"Content-Disposition": cabecera_descarga(nombre),
                                                   "Cache-Control": "private, no-store",
                                                   "X-Content-Type-Options": "nosniff"})
