"""Ciclo de la conexión por hilo del ORM en las rutas de FastAPI (hasta el corte de la Tarea 13).

Django cierra la conexión del ORM con `request_started`/`request_finished`; FastAPI no emite esas señales.
Sin esto, el hilo del threadpool conservaría una conexión rota tras un corte de la base (`ensure_connection`
solo reconecta si no hay ninguna) y retendría su cupo del pool. `con_orm` llama a `close_old_connections()`
al entrar y al salir, dentro de la propia función: en una ruta síncrona corre en el hilo del threadpool que
ejecuta la ruta, no en el event loop. Con `CONN_MAX_AGE = 0`, cerrarla la devuelve al pool (o la descarta
si está rota).
"""
import functools

from django.db import close_old_connections


def con_orm(funcion):
    """Para rutas síncronas (o funciones que corren en `run_in_threadpool`) cuyo camino usa el ORM."""
    @functools.wraps(funcion)
    def envoltura(*args, **kwargs):
        close_old_connections()
        try:
            return funcion(*args, **kwargs)
        finally:
            close_old_connections()
    return envoltura
