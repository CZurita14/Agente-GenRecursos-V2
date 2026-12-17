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

Cualquier otro método (GET, HEAD, DELETE, OPTIONS…) que declare `Content-Length > 0` o `Transfer-Encoding`
pasa por los pasos 2 y 3 con el mismo tope y el mismo plazo, sin cobrar cuota (las sondas siguen libres; la
cuota de estos métodos la cobra `ControlAcceso`). Los bytes se leen y se descartan sin guardarlos, y Django
recibe un cuerpo vacío, como FastAPI, que nunca los leía. Sin esto, Django volcaría cualquier cuerpo a un
archivo temporal antes de sus middlewares: un cliente anónimo podría llenar el disco u ocupar la conexión
goteando bytes. Solo el 413 y el 408 difieren de FastAPI.

`control.ip` y `control.registrar` corren en el ejecutor por omisión (`thread_sensitive=False`): fuera del
ciclo de una solicitud de Django no hay `ThreadSensitiveContext`, y con el valor por omisión todas las
solicitudes del proceso harían fila en un único hilo. Las dos usan la conexión del ORM de ese hilo del ejecutor,
que ninguna solicitud de Django cierra: `control.ip` cobra la cuota por IP, y `control.registrar`, con un 429,
cobra `audit_429_minuto` antes de escribir la bitácora (esta va por su propia conexión, `independiente`). Por
eso las dos van envueltas en `_soltando_orm`, que devuelve la conexión al pool al terminar (y descarta una rota
al empezar).

Cada rechazo lleva las cabeceras CORS de Starlette (`app.web.cors.cabeceras_simples`) y se registra en la
bitácora de accesos (sin actor: todavía no se autenticó a nadie). Los errores de la cuota usan el mismo mapa
que el resto (`app.web.excepciones.traducir`): 429 con `Retry-After`, 503 con la base caída y 500 si no.
"""
from __future__ import annotations

import asyncio
import time

from asgiref.sync import sync_to_async

from django.db import close_old_connections

from app.control.identidad import ProxyInvalido, operacion_segura
from app.web.cors import cabeceras_simples
from app.web.excepciones import json_bytes, traducir
from app.web.identidad import ip_de_scope

METODOS_CON_CUERPO = frozenset({"POST", "PUT", "PATCH"})
MARCA_CUOTA = "genrecursos.cuota_ip"


def _servicios_del_proceso():
    from app.web.contenedor import obtener
    return obtener()


SONDAS = frozenset({"/salud/vivo", "/salud/listo"})


def _declara_cuerpo(scope) -> bool:
    """`Content-Length` distinto de 0 (o ilegible, que se rechaza después) o cualquier `Transfer-Encoding`."""
    longitud = _cabecera(scope, b"content-length")
    return _cabecera(scope, b"transfer-encoding") is not None or (longitud is not None and longitud.strip() != "0")


def _cabecera(scope, nombre: bytes) -> str | None:
    for clave, valor in scope.get("headers", []):
        if clave.lower() == nombre:
            return valor.decode("latin-1")
    return None



def _soltando_orm(funcion):
    """Para lo que corre en un hilo del ejecutor fuera del ciclo de una solicitud (sin `request_finished`).

    `close_old_connections()` al entrar descarta una conexión del ORM rota y al salir la devuelve al pool
    (`CONN_MAX_AGE = 0`), como `con_orm` en las rutas de FastAPI.
    """
    def envoltura(*args, **kwargs):
        close_old_connections()
        try:
            return funcion(*args, **kwargs)
        finally:
            close_old_connections()
    return envoltura

class LimiteJSON:
    def __init__(self, app, *, servicios=_servicios_del_proceso):
        self.app = app
        self.servicios = servicios

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        con_cuerpo = scope["method"] in METODOS_CON_CUERPO
        if not con_cuerpo and not _declara_cuerpo(scope):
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
        # Las sondas no dejan bitácora ni cobran cuota, tampoco cuando se rechaza su cuerpo.
        sonda = scope["method"] in {"GET", "HEAD"} and scope.get("path") in SONDAS

        async def responder(estado, detalle, cabeceras=None):
            await self._responder(send, scope, config, estado, detalle, cabeceras or {})
            if control is not None and not sonda:
                await sync_to_async(_soltando_orm(control.registrar), thread_sensitive=False)(
                    ip, None, operacion, scope["method"], estado, int((time.monotonic() - inicio) * 1000))

        if control is not None and con_cuerpo:
            try:
                await sync_to_async(_soltando_orm(control.ip), thread_sensitive=False)(ip, operacion, scope["method"])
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
        cuerpo, leidos = bytearray(), 0
        try:
            async with asyncio.timeout(config.api_json_timeout_s):
                while True:
                    mensaje = await receive()
                    if mensaje["type"] == "http.disconnect":
                        await responder(400, "Carga interrumpida")
                        return
                    bloque = mensaje.get("body", b"")
                    leidos += len(bloque)
                    if leidos > maximo:
                        await responder(413, "Solicitud demasiado grande")
                        return
                    if con_cuerpo:
                        cuerpo.extend(bloque)  # Los demás métodos descartan sus bytes sin guardarlos.
                    if not mensaje.get("more_body", False):
                        break
        except TimeoutError:
            await responder(408, "Se agotó el tiempo de carga")
            return
        if not con_cuerpo:
            # Django recibe una solicitud sin cuerpo, como si nunca lo hubiera tenido.
            scope = {**scope, "headers": [(k, v) for k, v in scope.get("headers", [])
                                          if k.lower() not in (b"content-length", b"transfer-encoding")]}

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
