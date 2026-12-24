"""Contrato P7: sondas sin IA/cuotas, preparación y latido por consumidor."""
import httpx
import psycopg
import pytest
from starlette.testclient import TestClient

from app.config import Ajustes
from tests.contrato.apoyo import app_django
from tests.contrato.escenario import BASE_URL
from tests.prueba_paridad_esquema import django_en  # noqa: F401 - fixture: alias de Django sobre un esquema


def config(**kw):
    return Ajustes(_env_file=None, database_url='postgresql://no-usar',
                   llm_base_url='http://no-usar/v1', llm_model='prueba',
                   auth_secreto='x' * 32, **kw)


@pytest.mark.parametrize('ruta', ['/salud/vivo', '/salud/listo'])
@pytest.mark.parametrize('metodo', ['get', 'head'])
def test_salud_interna_sin_cuotas_ni_ia(ruta, metodo, bd_django, monkeypatch):
    from django.db import connection
    from django.db.backends.postgresql.base import DatabaseWrapper
    def fallo(*_): raise psycopg.OperationalError('credencial-privada')
    connection.close()
    monkeypatch.setattr(DatabaseWrapper, 'get_new_connection', fallo)  # La sonda va por el ORM.
    def ia(_): raise AssertionError('No debe consultar IA')
    app = app_django(config(), conexion=fallo, transporte=httpx.MockTransport(ia))
    with TestClient(app, base_url=BASE_URL) as c:
        r = getattr(c, metodo)(ruta)
        assert r.status_code == (200 if ruta.endswith('vivo') else 503)
        if metodo == 'get':
            assert r.json() == {'estado': 'ok' if ruta.endswith('vivo') else 'no-listo'}
        assert 'privada' not in r.text


def test_preparado_exige_migraciones_y_perfiles(conn, django_en, monkeypatch):
    """Tarea 11: «sin migraciones pendientes según Django», no la tabla `migracion` heredada.

    El esquema de `conn` tiene los 23 SQL (la tabla `migracion` completa) pero ninguna migración de Django."""
    from app.operacion import preparado
    general = {'general': object()}
    assert preparado(config(), perfiles=general)  # Base de pruebas: migrate completo.
    assert not preparado(config(), perfiles=general, database=django_en(conn._esquema))
    assert not preparado(config(), perfiles={})
    # La base caída: la sonda va por el ORM (desde la 12f ya no recibe la fábrica del puente).
    from django.db.backends.postgresql.base import DatabaseWrapper
    def caida(*_): raise psycopg.OperationalError('credencial-privada')
    monkeypatch.setattr(DatabaseWrapper, 'get_new_connection', caida)
    assert not preparado(config(), perfiles=general)


def test_latido_todos_consumidores_y_reinicio(tmp_path):
    from app.operacion import LatidoWorker, salud_worker
    reloj = [100.0]
    identidad = lambda pid: 'inicio-A'
    ruta = tmp_path / 'worker-salud.json'
    latido = LatidoWorker(ruta, 2, reloj=lambda: reloj[0], identidad=identidad)
    latido.pulsar(0)
    latido.escribir()
    cfg = config(llm_max_concurrencia=2)
    assert not salud_worker(cfg, ruta=ruta, reloj=lambda: reloj[0], identidad=identidad)
    latido.pulsar(1)
    latido.escribir()
    assert salud_worker(cfg, ruta=ruta, reloj=lambda: reloj[0], identidad=identidad)
    assert not salud_worker(cfg, ruta=ruta, reloj=lambda: reloj[0], identidad=lambda pid: 'inicio-B')
    reloj[0] += 2 * max(cfg.llm_timeout_s, cfg.llm_timeout_revisor_s) + 61
    latido.pulsar(0)
    latido.escribir()
    assert not salud_worker(cfg, ruta=ruta, reloj=lambda: reloj[0], identidad=identidad)


def test_cli_error_generico(monkeypatch, capsys):
    from app import operacion
    monkeypatch.setattr(operacion, 'ajustes', lambda: (_ for _ in ()).throw(ValueError('secreto')))
    assert operacion.main(['preparado']) == 1
    assert capsys.readouterr().out.strip() == '{"estado": "no-listo"}'
