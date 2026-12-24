"""El migrador SQL de la versión anterior (`app/db/migrar.py` de `6853b25`), solo para las pruebas.

Arma el esquema de cada prueba (fixture `conn`) y hace de base heredada en las de `adoptar_esquema`. En producción
el esquema lo crea o lo adopta Django (`manage.py adoptar_esquema`).
"""
from pathlib import Path

from psycopg.errors import Error as ErrorPsycopg

from app.db.conexion import ConexionDjango
from app.db.esquema import CANDADO_MIGRACIONES

# Los 23 SQL viven en la app de Django: la migración 0001 de `nucleo` los ejecuta tal cual.
DIR = Path(__file__).resolve().parents[1] / "app" / "nucleo" / "sql"


def aplicar_migraciones(conn: ConexionDjango) -> list[str]:
    """Serializa descubrimiento, creación inicial y aplicación completa.

    Requiere autocommit: cada SQL corre en su propia transacción, mientras el
    candado de sesión permanece adquirido incluso entre commits/rollbacks.
    """
    if not conn.autocommit:
        raise ValueError("El migrador requiere autocommit")
    conn.execute("select pg_advisory_lock(%s)", (CANDADO_MIGRACIONES,))
    try:
        rutas = sorted(DIR.glob("*.sql"))
        conn.execute(
            "create table if not exists migracion ("
            "nombre text primary key, aplicada timestamptz not null default now())"
        )
        hechas = {f["nombre"] for f in conn.execute("select nombre from migracion").fetchall()}
        aplicadas = []
        for ruta in rutas:
            if ruta.name in hechas:
                continue
            with conn.transaction():
                conn.execute(ruta.read_text(encoding="utf-8"))
                conn.execute("insert into migracion (nombre) values (%s)", (ruta.name,))
            aplicadas.append(ruta.name)
        return aplicadas
    finally:
        # Si la conexión se rompió, cerrar también libera el candado del servidor.
        try:
            conn.execute("select pg_advisory_unlock(%s)", (CANDADO_MIGRACIONES,))
        except ErrorPsycopg:
            conn.close()
            raise
