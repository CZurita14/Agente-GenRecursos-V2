"""`TopeSimultaneas`: cuántas solicitudes atiende Django a la vez en el proceso.

En ASGI, Django abre un hilo propio por solicitud (`ThreadSensitiveContext`) y no pone límite. El contenedor
admite 128 procesos e hilos (`pids_limit`): con 150 ingresos a la vez y el SGA lento, Python no podía crear más
hilos y respondía 500, también en las sondas. Aquí las que pasan del tope esperan su turno.

40 es el tope que la API tuvo siempre. Caben con holgura en los 128: hasta 32 hilos más del ejecutor por omisión
(`LimiteJSON`) y los de los tres pools. Si se sube, hay que subir también `pids_limit` en `infra/compose.yaml`.

El cupo se devuelve cuando Django termina, y Django espera a su hilo aunque el cliente se haya ido: nunca hay
más hilos de solicitudes que cupos. Las sondas no hacen fila: con la API llena deben seguir respondiendo.
"""
from __future__ import annotations

import asyncio

from app.web.cuerpo import SONDAS

SIMULTANEAS = 40


class TopeSimultaneas:
    def __init__(self, app, maximo: int = SIMULTANEAS):
        self.app = app
        self._cupos = asyncio.Semaphore(maximo)

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope.get("path") in SONDAS:
            await self.app(scope, receive, send)
            return
        async with self._cupos:
            await self.app(scope, receive, send)
