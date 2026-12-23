"""Comprobación de las conexiones que entregan los pools de `config.settings`."""
from psycopg_pool import ConnectionPool


def comprobar(conn) -> None:
    """`check` del pool: prueba la conexión al entregarla y, si está muerta, saca también las demás muertas en reposo.

    Es lo que haría `CONN_HEALTH_CHECKS` (`ConnectionPool.check_connection`) más el vaciado. psycopg_pool descarta una
    conexión muerta por intento y, desde la segunda, espera 1, 2, 4… s entre intentos: tras un reinicio de PostgreSQL
    con varias en reposo, las primeras solicitudes esperarían segundos o agotarían el `timeout`. Con `pool.check()` el
    segundo intento ya encuentra una conexión viva o abre una nueva.
    """
    try:
        ConnectionPool.check_connection(conn)
    except Exception:
        pool = getattr(conn, "_pool", None)  # Lo fija `getconn` antes de comprobar.
        if pool is not None:
            pool.check()
        raise
