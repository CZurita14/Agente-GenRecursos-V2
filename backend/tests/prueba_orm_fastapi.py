"""FastAPI recupera la conexión del ORM de su hilo tras un corte (Tarea 12a, ronda de corrección 1).

FastAPI no emite `request_started`/`request_finished`: sin `close_old_connections()` en la ruta, el hilo
del threadpool conservaría para siempre una conexión muerta (`ensure_connection` solo reconecta si no hay
ninguna) y la ruta daría 503 aunque la base ya respondiera.
"""
from contextlib import closing
import anyio.to_thread
import pytest
from fastapi.testclient import TestClient

from app.api.aplicacion import crear_app
from app.auth.servicio import ServicioAuth
from app.config import Ajustes

ORIGEN = "https://materiales.example"
CORREO = "docente.uno@uti.edu.ec"


def _un_hilo() -> None:
    # Un solo hilo en el threadpool: todas las solicitudes reutilizan la misma conexión del ORM del hilo.
    anyio.to_thread.current_default_thread_limiter().total_tokens = 1


def _cortar(conn, tabla: str) -> int:
    """Termina los backends (del ORM) cuya última consulta tocó `tabla`; el puente de la prueba no la toca."""
    filas = conn.execute(
        "select pg_terminate_backend(pid) from pg_stat_activity where datname=current_database() "
        "and pid<>pg_backend_pid() and query like %s", (f'%"{tabla}"%',)).fetchall()
    return len(filas)


@pytest.mark.parametrize("ruta,tabla", [("/asignaturas", "asignatura_acceso"), ("/materias", "materia_sga")])
def test_fastapi_recupera_la_conexion_del_orm_tras_un_corte(nueva_conexion, conn, ruta, tabla):
    auth = ServicioAuth("s" * 48, bitacora=lambda: closing(nueva_conexion()))
    config = Ajustes(_env_file=None, database_url="no-usar", llm_base_url="http://no-usar/v1",
                     llm_model="m", api_origen=ORIGEN, auth_secreto="s" * 48)
    app = crear_app(config, auth=auth, conexion=nueva_conexion)
    try:
        with TestClient(app, base_url=ORIGEN) as c:
            c.portal.call(_un_hilo)
            c.cookies.set("sesion", auth.sesion_directa(CORREO))
            assert c.get(ruta).status_code == 200
            assert _cortar(conn, tabla) >= 1
            # La primera puede encontrarse la conexión muerta (en el hilo o, ya devuelta, en el pool): falla,
            # queda marcada como rota y se descarta. Las siguientes deben responder.
            estados = []
            for _ in range(3):
                estados.append(c.get(ruta).status_code)
                if estados[-1] == 200:
                    break
            assert estados[-1] == 200, estados
    finally:
        # El corte puede dejar otras conexiones muertas en reposo en el pool `default` (no comprueba al
        # entregar; ver T13). Se descartan aquí para que no le toquen a la prueba siguiente.
        from django.db import connections
        connections["default"].close()
        connections["default"].pool.check()
