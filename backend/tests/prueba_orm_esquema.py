"""El ORM ve el esquema de la prueba (receptor de `connection_created` del conftest, Tarea 12a)."""
from concurrent.futures import ThreadPoolExecutor

from django.db import connection
from psycopg.types.json import Jsonb


def _sembrar(conn) -> str:
    return str(conn.execute("insert into asignatura (dueno,codigo_pf,version_silabo,agente,silabo) "
                            "values ('dueno@uti.edu.ec','PF-ORM','1','ingenierias',%s) returning id",
                            (Jsonb({}),)).fetchone()["id"])


def _ver(aid):
    from app.nucleo.models import Asignatura
    with connection.cursor() as cur:
        cur.execute("show search_path")
        ruta = cur.fetchone()[0]
    return ruta, list(Asignatura.objects.filter(id=aid).values_list("codigo_pf", flat=True))


def test_orm_del_hilo_principal_ve_lo_que_sembro_conn(conn):
    aid = _sembrar(conn)
    assert _ver(aid) == (f"{conn._esquema}, public", ["PF-ORM"])


def test_orm_desde_otro_hilo_ve_lo_que_sembro_conn(conn):
    aid = _sembrar(conn)
    with ThreadPoolExecutor(max_workers=2) as pool:
        vistos = [f.result(timeout=10) for f in [pool.submit(_ver, aid) for _ in range(2)]]
    assert vistos == [(f"{conn._esquema}, public", ["PF-ORM"])] * 2


def test_sin_esquema_activo_el_orm_usa_public(bd_django):
    with connection.cursor() as cur:
        cur.execute("show search_path")
        assert cur.fetchone()[0] == "public"
