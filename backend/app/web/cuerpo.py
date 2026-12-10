"""`LimiteJSON` en ASGI puro: la primera capa de la app Django, antes de que Django lea el cuerpo.

Django lee el cuerpo completo antes de pasar por sus middlewares, así que el tope del cuerpo no puede vivir
en `ControlAcceso`. Por eso, a diferencia de FastAPI (donde corría después de autenticar), aquí corre antes:
un POST anónimo demasiado grande recibe 413 en lugar de 401 (cambio aceptado y fijado por el contrato).

Para POST, PUT y PATCH, en este orden:
1. Cuota por IP (`control.ip`), antes de leer un solo byte: un cliente que satura con cuerpos grandes o
   lentos gasta su cuota igual. La marca `genrecursos.cuota_ip` en el `scope` evita que `ControlAcceso`
   la cobre otra vez.
2. `Content-Length` ilegible → 400; declarado negativo o mayor que el tope → 413.
3. Lectura con plazo (`api_json_timeout_s`) → 408; más bytes que el tope → 413; desconexión → 400.
4. La app recibe el cuerpo entero en un solo mensaje.

Cada rechazo lleva las cabeceras CORS de Starlette (`app.web.cors.cabeceras_simples`) y se registra en la
bitácora de accesos (sin actor: todavía no se autenticó a nadie). Los errores de la cuota usan el mismo mapa
que el resto (`app.web.excepciones.traducir`): 429 con `Retry-After`, 503 con la base caída y 500 si no.
"""
from __future__ import annotations

import asyncio
import time

from asgiref.sync import sync_to_async

from app.control.identidad import ProxyInvalido, operacion_segura
from app.web.cors import cabeceras_simples
from app.web.excepciones import json_bytes, traducir
from app.web.identidad import ip_de_scope

METODOS_CON_CUERPO = frozenset({"POST", "PUT", "PATCH"})
MARCA_CUOTA = "genrecursos.cuota_ip"


def _servicios_del_proceso():
    from app.web.contenedor import obtener
    return obtener()


def _cabecera(scope, nombre: bytes) -> str | None:
    for clave, valor in scope.get("headers", []):
        if clave.lower() == nombre:
            return valor.decode("latin-1")
    return None


class LimiteJSON:
    def __init__(self, app, *, servicios=_servicios_del_proceso):
        self.app = app
        self.servicios = servicios

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["method"] not in METODOS_CON_CUERPO:
            await self.app(scope, receive, send)
            return
        inicio = time.monotonic()
        servicios = self.servicios()
        config, control = servicios.config, servicios.control
        try:
            ip = ip_de_scope(scope, config.proxies_confiables)
        except ProxyInvalido:
            ip = "proxy-invalido"  # Cuota separada para rechazos (ControlAcceso responde 400 después).
        operacion = operacion_segura(scope.get("path", ""))

        async def responder(estado, detalle, cabeceras=None):
            await self._responder(send, scope, config, estado, detalle, cabeceras or {})
            if control is not None:
                await sync_to_async(control.registrar)(ip, None, operacion, scope["method"], estado,
                                                       int((time.monotonic() - inicio) * 1000))

        if control is not None:
            try:
                await sync_to_async(control.ip)(ip, operacion, scope["method"])
            except Exception as exc:  # noqa: BLE001 - el mapa decide (429, 503 o 500 sin detalle)
                await responder(*traducir(exc))
                return
            scope[MARCA_CUOTA] = True

        maximo = config.api_json_max_bytes
        if config.cuentas_locales and scope.get("path") == "/silabos/pdf":
            maximo = config.silabo_pdf_max_bytes  # El PDF del sílabo (etapa de pruebas) tiene su propio tope.
        try:
            declarado = int(_cabecera(scope, b"content-length") or "0")
        except ValueError:
            await responder(400, "Longitud no válida")
            return
        if declarado < 0 or declarado > maximo:
            await responder(413, "Solicitud demasiado grande")
            return
        cuerpo = bytearray()
        try:
            async with asyncio.timeout(config.api_json_timeout_s):
                while True:
                    mensaje = await receive()
                    if mensaje["type"] == "http.disconnect":
                        await responder(400, "Carga interrumpida")
                        return
                    bloque = mensaje.get("body", b"")
                    if len(cuerpo) + len(bloque) > maximo:
                        await responder(413, "Solicitud demasiado grande")
                        return
                    cuerpo.extend(bloque)
                    if not mensaje.get("more_body", False):
                        break
        except TimeoutError:
            await responder(408, "Se agotó el tiempo de carga")
            return

        entregado = False

        async def recibir():
            nonlocal entregado
            if entregado:
                return await receive()
            entregado = True
            return {"type": "http.request", "body": bytes(cuerpo), "more_body": False}

        await self.app(scope, recibir, send)

    @staticmethod
    async def _responder(send, scope, config, estado, detalle, cabeceras):
        cuerpo = json_bytes({"detail": detalle})
        encabezados = [("content-type", "application/json"), ("content-length", str(len(cuerpo))),
                       *cabeceras.items(), *cabeceras_simples(_cabecera(scope, b"origin"), config.api_origen)]
        await send({"type": "http.response.start", "status": estado,
                    "headers": [(k.lower().encode("latin-1"), v.encode("latin-1")) for k, v in encabezados]})
        await send({"type": "http.response.body", "body": cuerpo})
