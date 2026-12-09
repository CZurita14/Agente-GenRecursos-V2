"""Fixtures compartidas de las pruebas del backend."""
import copy
import json
import uuid
from pathlib import Path

import psycopg
import pytest

from app.config import ajustes
from app.db.conexion import conectar
from app.db.migrar import aplicar_migraciones
from app.silabo.modelo import SilaboUTI


@pytest.fixture(autouse=True)
def _limpiar_ajustes():
    ajustes.cache_clear()
    yield
    ajustes.cache_clear()


# --- Base de datos (Tarea 2) ------------------------------------------------

@pytest.fixture(scope="session")
def django_db_setup(request, django_test_environment, django_db_blocker, django_db_use_migrations,
                    django_db_keepdb, django_db_createdb, django_db_modify_db_settings):
    """El de pytest-django, pero la base de pruebas existe siempre (`default` y sus espejos).

    pytest-django solo la crea si alguna prueba lleva `django_db`; las del puente (`bd_django`, `conn`)
    no lo llevan. Antes de borrarla se cierran los pools del puente, que la tendrían abierta.
    """
    from django.db import connections
    from django.test.utils import setup_databases, teardown_databases
    from pytest_django.fixtures import _disable_migrations, _get_databases_for_setup

    if not django_db_use_migrations:
        _disable_migrations()
    argumentos = {"keepdb": True} if django_db_keepdb and not django_db_createdb else {}
    alias, serializados = _get_databases_for_setup(request.session.items)
    with django_db_blocker.unblock():
        configuracion = setup_databases(verbosity=request.config.option.verbose, interactive=False,
                                        aliases=set(alias) | set(connections),
                                        serialized_aliases=serializados, **argumentos)
        # `migrate` dejó abierta la conexión por hilo del ORM: con el pool retendría un cupo de `default`
        # toda la sesión (la Ronda 1 de la T6 la encontró ocupando uno de los 10).
        for nombre in connections:
            connections[nombre].close()
    yield
    with django_db_blocker.unblock():
        for nombre in connections:
            connections[nombre].close()
            connections[nombre].close_pool()
        if not django_db_keepdb:
            teardown_databases(configuracion, verbosity=request.config.option.verbose)


@pytest.fixture
def bd_django(django_db_setup, django_db_blocker):
    """Base de pruebas de pytest-django abierta para el puente (`app.db.conexion`).

    Equivale a `django_db(transaction=True)` sin el vaciado de tablas al terminar: no hay transacción
    envolvente (cada préstamo confirma de verdad, como en producción) y cada prueba trabaja en su propio
    esquema, que borra al terminar.
    """
    with django_db_blocker.unblock():
        yield


@pytest.fixture
def conn(bd_django):
    """Conexión autocommit del puente (base de pruebas de Django) a un esquema propio con las migraciones."""
    esquema = f"prueba_{uuid.uuid4().hex[:8]}"
    c = conectar()
    try:
        c.autocommit = True
        try:
            c.execute(f"create schema {esquema}")
            c.execute(f"set search_path to {esquema}")
            aplicar_migraciones(c)
            c._esquema = esquema
            yield c
        finally:
            if not c.closed and c.info.transaction_status != psycopg.pq.TransactionStatus.IDLE:
                c.rollback()  # Una prueba que termina con la transacción abierta no deja el esquema.
            c.execute(f"drop schema if exists {esquema} cascade")
    finally:
        c.close()


@pytest.fixture
def nueva_conexion(conn):
    """Fábrica de conexiones extra del puente sobre el mismo esquema (concurrencia): cada una es distinta."""
    abiertas: list[psycopg.Connection] = []

    def _nueva() -> psycopg.Connection:
        c = conectar()
        c.autocommit = True
        c.execute(f"set search_path to {conn._esquema}")
        abiertas.append(c)
        return c

    yield _nueva
    for c in abiertas:
        c.close()


# --- Sílabo (Tarea 3) -------------------------------------------------------

_RUTA_SILABO = Path(__file__).parent / "fixtures" / "silabo_datos.json"
_DATOS_SILABO = json.loads(_RUTA_SILABO.read_text(encoding="utf-8"))


@pytest.fixture
def datos() -> dict:
    """Copia nueva de los datos del sílabo de Análisis de Datos, mutable por prueba."""
    return copy.deepcopy(_DATOS_SILABO)


@pytest.fixture
def silabo(datos) -> SilaboUTI:
    """Sílabo de Análisis de Datos (M2 y M3) validado."""
    return SilaboUTI.model_validate(datos)


# --- Contenedor de servicios (Tarea 7) --------------------------------------

@pytest.fixture
def contenedor_override():
    """`contenedor_override(config=None, **inyecciones)`: instala un contenedor armado con `transporte`,
    `auth` o `conexion` inyectados, y restituye el anterior al terminar la prueba."""
    from app.web import contenedor

    anterior = contenedor.fijar(None)

    def instalar(config=None, **inyecciones):
        servicios = contenedor.construir(config or ajustes(), **inyecciones)
        contenedor.fijar(servicios)
        return servicios

    yield instalar
    contenedor.fijar(anterior)
