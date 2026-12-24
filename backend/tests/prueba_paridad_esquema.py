"""Paridad del esquema de Django con el de los 23 SQL y adopción de una base existente (Tarea 5).

Cada prueba trabaja en esquemas propios de la base de pruebas (como el fixture `conn`) y los borra al
terminar. Django llega a cada esquema por un alias temporal cuya conexión solo ve ese esquema
(`search_path`), así `migrate` y `adoptar_esquema` lo tratan como una base entera.
"""
import copy
import shutil
import uuid
from pathlib import Path

import pytest
from django.apps import apps
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import DEFAULT_DB_ALIAS, connections
from django.db.models import NOT_PROVIDED, AutoField, BigAutoField

from app.db.conexion import conectar
from app.db.esquema import CANDADO_MIGRACIONES, TABLAS_AUTH_DJANGO, diferencias, firma, ignorada
from tests import migrador_sql as migrar

DIR_SQL = Path(__file__).resolve().parents[1] / "app" / "nucleo" / "sql"


# --- Apoyo --------------------------------------------------------------------------------------

@pytest.fixture
def esquema_vacio(bd_django):
    nombre = f"prueba_{uuid.uuid4().hex[:8]}"
    c = conectar()
    c.autocommit = True
    try:
        c.execute(f"create schema {nombre}")
        yield nombre
    finally:
        c.execute(f"drop schema if exists {nombre} cascade")
        c.close()


@pytest.fixture
def django_en(bd_django, django_db_blocker):
    """Fábrica de alias de Django sobre un esquema de la base de pruebas, sin pool y solo con ese esquema."""
    creados: list[str] = []

    def _alias(esquema: str) -> str:
        # La misma base que el puente (`conectar()`): la de pruebas de pytest-django.
        cfg = copy.deepcopy(connections.settings[DEFAULT_DB_ALIAS])
        opciones = {k: v for k, v in cfg["OPTIONS"].items() if k != "pool"}
        opciones["options"] = f"-c search_path={esquema}"
        cfg.update(OPTIONS=opciones, CONN_MAX_AGE=0)
        alias = f"esquema_{esquema}"
        connections.settings[alias] = cfg
        creados.append(alias)
        return alias

    with django_db_blocker.unblock():
        yield _alias
        for alias in creados:
            connections[alias].close()
            del connections[alias]
            del connections.settings[alias]


def _conexion(esquema: str):
    c = conectar()
    c.autocommit = True
    c.execute(f"set search_path to {esquema}")
    return c


def _conteos(c, esquema: str) -> dict[str, int]:
    """Filas por tabla del esquema (las del sistema y `migracion`; sin las de Django)."""
    nombres = [f["relname"] for f in c.execute(
        "select c.relname from pg_class c join pg_namespace n on n.oid=c.relnamespace "
        "where n.nspname=%s and c.relkind in ('r','p')", (esquema,)).fetchall()]
    return {t: c.execute(f'select count(*) n from {esquema}."{t}"').fetchone()["n"]
            for t in sorted(nombres) if t == "migracion" or not ignorada(t)}


def _nucleo_aplicada(c, esquema: str) -> bool:
    existe = c.execute("select to_regclass(%s) r", (f"{esquema}.django_migrations",)).fetchone()["r"]
    if existe is None:
        return False
    return c.execute(f"select count(*) n from {esquema}.django_migrations where app='nucleo' and name='0001_initial'"
                     ).fetchone()["n"] == 1


def _sql_incrustados():
    from app.nucleo.management.commands.adoptar_esquema import sql_de_la_0001
    return sql_de_la_0001()


# --- La 0001 y los modelos -----------------------------------------------------------------------

def test_sql_incrustados_iguales_a_los_archivos():
    """La 0001 lleva los 23 SQL incrustados: deben ser idénticos (y en el mismo orden) a los de `app/nucleo/sql`."""
    archivos = sorted(migrar.DIR.glob("*.sql"))
    assert migrar.DIR.resolve() == DIR_SQL.resolve()
    assert len(archivos) == 23
    assert _sql_incrustados() == [(r.name, r.read_text(encoding="utf-8")) for r in archivos]


def test_migrate_igual_a_sql(conn, esquema_vacio, django_en):
    """El esquema que crea `migrate` es idéntico al que crea `aplicar_migraciones`."""
    call_command("migrate", database=django_en(esquema_vacio), interactive=False, verbosity=0)
    otra = _conexion(esquema_vacio)
    try:
        con_sql, con_django = firma(conn, conn._esquema), firma(otra, esquema_vacio)
        assert diferencias(con_sql, con_django) == []
        assert con_sql == con_django
        assert len(con_django["tablas"]) == 25
        # La 0001 también deja la tabla `migracion` del migrador viejo, con los 23 SQL registrados.
        nombres = {f["nombre"] for f in otra.execute("select nombre from migracion").fetchall()}
        assert nombres == {r.name for r in migrar.DIR.glob("*.sql")}
        assert migrar.aplicar_migraciones(otra) == []
        # Django creó sus propias tablas, que la firma ignora.
        assert {"django_migrations", "django_content_type", *TABLAS_AUTH_DJANGO} <= {
            f["relname"] for f in otra.execute(
                "select c.relname from pg_class c join pg_namespace n on n.oid=c.relnamespace "
                "where n.nspname=%s and c.relkind='r'", (esquema_vacio,)).fetchall()}
    finally:
        otra.close()


@pytest.mark.django_db
def test_modelos_sin_cambios_pendientes():
    """`makemigrations --check --dry-run` termina sin cambios: los modelos coinciden con el estado de la 0001."""
    call_command("makemigrations", check=True, dry_run=True, verbosity=0)


# (tabla, columna) que el ORM no expresa exacto: `real` se modela con FloatField (double precision).
APROXIMADAS = {("llamada_llm", "segundos"): ("real", "double precision")}


def test_modelos_iguales_a_las_columnas(conn):
    """26 modelos: las 25 tablas del sistema y `migracion`, con las mismas columnas, tipo, nulabilidad y default."""
    from django.db import connection
    esperada = firma(conn, conn._esquema)["tablas"]
    modelos = {m._meta.db_table: m for m in apps.get_app_config("nucleo").get_models()}
    assert len(modelos) == 26
    assert set(modelos) == set(esperada) | {"migracion"}
    for tabla, cols in esperada.items():
        campos = {f.column: f for f in modelos[tabla]._meta.concrete_fields if f.column}
        assert list(campos) and set(campos) == set(cols["columnas"]), tabla
        for nombre, col in cols["columnas"].items():
            f = campos[nombre]
            tipo = f.db_type(connection).replace(" GENERATED BY DEFAULT AS IDENTITY", "")
            tipo = {"serial": "integer", "bigserial": "bigint"}.get(tipo, tipo).replace(", ", ",")
            if (tabla, nombre) in APROXIMADAS:
                assert (col["tipo"], tipo) == APROXIMADAS[(tabla, nombre)]
            else:
                assert tipo == col["tipo"], (tabla, nombre)
            assert f.null == col["nulo"], (tabla, nombre)
            automatico = isinstance(f, (AutoField, BigAutoField))
            assert (f.db_default is not NOT_PROVIDED or automatico) == (col["default"] is not None), (tabla, nombre)


# --- adoptar_esquema -----------------------------------------------------------------------------

def test_adoptar_base_existente(conn, django_en):
    """Una base de producción (23 SQL + datos reales de varias tablas) se adopta sin tocar esquema ni datos.

    Única excepción: la 0002 cierra las sesiones de token opaco (cada docente ingresa una vez más)."""
    from tests.contrato.escenario import escenario_completo
    escenario_completo(conn)
    antes, firma_antes = _conteos(conn, conn._esquema), firma(conn, conn._esquema)
    assert sum(1 for t, n in antes.items() if n and t != "migracion") >= 10
    assert antes["auth_sesion"] > 0

    call_command("adoptar_esquema", database=django_en(conn._esquema), verbosity=0)

    assert _conteos(conn, conn._esquema) == {**antes, "auth_sesion": 0}
    assert firma(conn, conn._esquema) == firma_antes
    assert _nucleo_aplicada(conn, conn._esquema)
    # `migrate` siguió con las apps de Django: sus tablas existen, las del sistema siguen intactas.
    assert conn.execute(f"select to_regclass('{conn._esquema}.auth_user') r").fetchone()["r"] is not None


def test_adoptar_es_idempotente(conn, django_en):
    alias = django_en(conn._esquema)
    call_command("adoptar_esquema", database=alias, verbosity=0)
    firma_adoptada = firma(conn, conn._esquema)
    call_command("adoptar_esquema", database=alias, verbosity=0)
    assert firma(conn, conn._esquema) == firma_adoptada
    assert _nucleo_aplicada(conn, conn._esquema)


def test_adoptar_base_vacia_ejecuta_migrate(conn, esquema_vacio, django_en):
    call_command("adoptar_esquema", database=django_en(esquema_vacio), verbosity=0)
    otra = _conexion(esquema_vacio)
    try:
        assert _nucleo_aplicada(otra, esquema_vacio)
        assert firma(otra, esquema_vacio) == firma(conn, conn._esquema)
    finally:
        otra.close()


def test_adoptar_rechaza_esquema_distinto(conn, django_en):
    """Una diferencia de esquema detiene la adopción, la nombra y no muestra datos."""
    conn.execute("insert into docente (correo,nombre,primer_ingreso,ultimo_ingreso) "
                 "values ('dato.secreto@uti.edu.ec','Nombre Secreto',now(),now())")
    conn.execute("alter table docente alter column nombre drop default")
    conn.execute("drop index chat_pendiente")
    conn.execute("alter table recurso add column extra int")
    antes = _conteos(conn, conn._esquema)

    with pytest.raises(CommandError) as error:
        call_command("adoptar_esquema", database=django_en(conn._esquema), verbosity=0)

    mensaje = str(error.value)
    assert "«docente», columna «nombre»: default" in mensaje
    assert "falta el índice «chat_pendiente»" in mensaje
    assert "tabla «recurso»: sobra la columna «extra»" in mensaje
    assert "secreto" not in mensaje.lower()
    assert not _nucleo_aplicada(conn, conn._esquema)
    assert _conteos(conn, conn._esquema) == antes
    # La firma de referencia se calculó en un esquema efímero: no quedó nada.
    assert conn.execute("select count(*) n from pg_namespace where nspname like 'adopcion_ref_%'").fetchone()["n"] == 0


def test_adoptar_rechaza_estado_intermedio(esquema_vacio, django_en, monkeypatch, tmp_path):
    """Con 22 de los 23 SQL aplicados no se adopta y se explica por qué."""
    previas = tmp_path / "previas"
    previas.mkdir()
    for ruta in sorted(DIR_SQL.glob("*.sql"))[:22]:
        shutil.copy(ruta, previas / ruta.name)
    monkeypatch.setattr(migrar, "DIR", previas)
    c = _conexion(esquema_vacio)
    try:
        migrar.aplicar_migraciones(c)
        with pytest.raises(CommandError) as error:
            call_command("adoptar_esquema", database=django_en(esquema_vacio), verbosity=0)
        mensaje = str(error.value)
        assert "estado intermedio" in mensaje
        assert "22 de 23" in mensaje
        assert "021_pesos_docente.sql" in mensaje
        assert not _nucleo_aplicada(c, esquema_vacio)
        assert c.execute("select to_regclass('pesos_docente') r").fetchone()["r"] is None
    finally:
        c.close()


def test_adoptar_rechaza_tablas_sin_registro_del_migrador(conn, django_en):
    conn.execute("drop table migracion")
    with pytest.raises(CommandError, match="no la tabla «migracion»"):
        call_command("adoptar_esquema", database=django_en(conn._esquema), verbosity=0)
    assert not _nucleo_aplicada(conn, conn._esquema)


def test_firma_no_ignora_las_tablas_auth_del_sistema():
    assert not {t for t in ("auth_sesion", "auth_bloqueo", "auth_registro", "auth_reto") if ignorada(t)}
    assert all(ignorada(t) for t in TABLAS_AUTH_DJANGO | {"migracion", "django_migrations", "django_content_type"})


@pytest.mark.parametrize("falla", [False, True])
def test_adoptar_retiene_el_candado_y_lo_suelta(conn, django_en, monkeypatch, falla):
    """Dos `migrar` a la vez, o el de la versión anterior, no se pisan: mismo candado, también si la adopción falla."""
    from app.nucleo.management.commands.adoptar_esquema import Command

    def libre():
        tomado = conn.execute("select pg_try_advisory_lock(%s) ok", (CANDADO_MIGRACIONES,)).fetchone()["ok"]
        if tomado:
            conn.execute("select pg_advisory_unlock(%s)", (CANDADO_MIGRACIONES,))
        return tomado

    durante = []

    def adoptar(self, *args):
        durante.append(libre())
        if falla:
            raise ValueError("privado")

    monkeypatch.setattr(Command, "_adoptar", adoptar)
    alias = django_en(conn._esquema)
    if falla:
        with pytest.raises(ValueError):
            call_command("adoptar_esquema", database=alias, verbosity=0)
    else:
        call_command("adoptar_esquema", database=alias, verbosity=0)
    assert durante == [False] and libre()
