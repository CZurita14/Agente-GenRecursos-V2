"""Fixtures del contrato HTTP: cliente de caja negra sobre la app que elige API_IMPL."""
from contextlib import ExitStack

import pytest
from starlette.testclient import TestClient

from app.config import ajustes
from tests.contrato.apoyo import (ImplementacionAusente, construir_app, fijar_inicio_servicio,
                                  restituir_base, variables_de_ajustes)
from tests.contrato.escenario import (BASE_URL, FabricaConexiones, TransporteIA, config_cuentas_locales,
                                      config_sga, escenario_completo)


@pytest.fixture(autouse=True)
def _entorno_aislado(monkeypatch):
    """Las configuraciones del contrato no leen el entorno de la shell ni el `.env`.

    Quita todas las variables que lee `Ajustes` (recorridas desde el modelo): con `SEARCHAPI_KEY` o un
    `LIMITE_*` exportados cambiarían los golden y saldría una llamada real a la red. Antes se deja en
    caché `ajustes()`, que solo usa `conectar()` para llegar a la base de pruebas (la limpia el conftest raíz).
    Fija además el instante de inicio del servicio que muestra /v1/events.
    """
    ajustes()
    for nombre in variables_de_ajustes():
        monkeypatch.delenv(nombre, raising=False)
    fijar_inicio_servicio(monkeypatch)


@pytest.fixture(autouse=True)
def _base_restituida():
    """Deshace el parche del ORM de `tumbar_base` al terminar cada prueba (pase o falle)."""
    try:
        yield
    finally:
        restituir_base()


@pytest.fixture
def escenario(conn):
    return escenario_completo(conn)


@pytest.fixture
def abrir_cliente(conn):
    """Fábrica de clientes: `abrir_cliente(config, sesion=None, envolver=None)`.

    Cada cliente lleva `Origin` igual a `config.api_origen`, `base_url="https://api.test"`, su fábrica
    de conexiones (`.fabrica`, sobre el esquema de la prueba) y su IA simulada (`.ia`).
    """
    pila, fabricas = ExitStack(), []

    def abrir(config, sesion: str | None = None, envolver=None) -> TestClient:
        fabrica, ia = FabricaConexiones(conn._esquema), TransporteIA()
        fabricas.append(fabrica)
        try:
            app, ausente = construir_app(config, conexion=fabrica, transporte=ia), None
        except ImplementacionAusente as exc:
            app, ausente = None, str(exc)
        if ausente:
            pytest.fail(ausente, pytrace=False)
        # `envolver` simula el transporte (p. ej. un cliente que envía el cuerpo despacio), no toca la app.
        asgi = envolver(app) if envolver else app
        cliente = pila.enter_context(TestClient(asgi, base_url=BASE_URL, headers={"Origin": config.api_origen}))
        cliente.fabrica, cliente.ia, cliente.config, cliente.api = fabrica, ia, config, app
        if sesion:
            cliente.cookies.set("sesion", sesion)
        return cliente

    try:
        yield abrir
    finally:
        pila.close()
        for fabrica in fabricas:
            fabrica.cerrar()


@pytest.fixture
def cliente_api(abrir_cliente):
    """Cliente sin sesión sobre la configuración con el SGA."""
    return abrir_cliente(config_sga())


@pytest.fixture
def cliente_local(abrir_cliente):
    """Cliente sin sesión sobre la configuración de cuentas locales."""
    return abrir_cliente(config_cuentas_locales())
