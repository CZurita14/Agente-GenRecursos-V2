"""Servidor aparte para el Monitor de Agentes UTI: solo la API UTI v1 (/v1), nada más del Generador.

Puede escuchar en la IP institucional (p. ej. 172.18.3.25:8766) sin exponer en la red el resto de la
API, que sigue en 127.0.0.1. Usa la misma base de datos y el mismo token del monitor
(MONITOR_TOKEN_HASH). Uso: python -m app.monitor_servidor --host 172.18.3.25 --port 8766

`main` sirve la versión de Django (`config.asgi_monitor`). `crear_app_monitor` (FastAPI) queda para volver
atrás hasta que la Tarea 13 retire FastAPI.
"""
import argparse
from contextlib import asynccontextmanager
import logging

from fastapi import FastAPI

from app.api.monitor_uti import router
from app.config import Ajustes, ajustes
from app.db.conexion import asegurar_django, conectar
from app.db.pool import PoolConexiones


def crear_app_monitor(config: Ajustes | None = None, *, conexion=None) -> FastAPI:
    config = config or ajustes()
    if conexion is None:
        asegurar_django()  # Las conexiones salen del pool de Django (el puente), que las reutiliza.
        pool = PoolConexiones(conectar, max_inactivas=0)
    else:
        pool = PoolConexiones(conexion)

    @asynccontextmanager
    async def vida(app):
        logging.getLogger("uvicorn.access").disabled = True  # no registrar rutas ni cabeceras
        try:
            yield
        finally:
            pool.cerrar()

    app = FastAPI(lifespan=vida, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.config = config
    app.state.conexion = pool
    app.include_router(router)
    return app


def main(argv=None):
    import uvicorn
    parser = argparse.ArgumentParser(description="API UTI v1 del Generador para el Monitor de Agentes")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8766)
    args = parser.parse_args(argv)
    if not 1 <= args.port <= 65535:
        parser.error("Puerto fuera de rango")
    uvicorn.run("config.asgi_monitor:application", host=args.host, port=args.port, proxy_headers=False,
                access_log=False)


if __name__ == "__main__":
    main()
