"""El panel de consumo, el Monitor y las sondas sobre el ORM (Tarea 12f) frente al SQL de `7fc20dd`.

La referencia es `tests/datos/sql_7fc20dd/`: los módulos de antes, literales, sobre el puente. Las dos versiones leen
las mismas filas (ninguna escribe) y se comparan los datos y el JSON que saldría por DRF y por FastAPI. Además:
- el tope de 3 s por consulta corta en las dos y no sigue en la conexión;
- una solicitud ocupa un solo cupo de `default` y lo devuelve, en Django y en FastAPI;
- `ERRORES_BASE`, `conexion_perdida` y el cierre del puente (`test_sin_psycopg_directo`).
"""
import ast
from datetime import date, datetime, timedelta, timezone
import json
from pathlib import Path
import re
import signal
import subprocess
import sys
import os
import time
from uuid import UUID, uuid4

import django.db
from django.db import connection, connections, transaction
from django.test.utils import CaptureQueriesContext
from fastapi.encoders import jsonable_encoder
from fastapi.testclient import TestClient
import psycopg
from psycopg.types.json import Jsonb
import pytest
from rest_framework.renderers import JSONRenderer

from app.config import Ajustes
from app.control import monitor, panel
from app.db.crudo import ERRORES_BASE, conexion_perdida, filas, independiente, lectura
from app.errores import ErrorDominio
from tests.acceso import dar_acceso
from tests.datos.sql_7fc20dd import monitor as monitor_sql, panel as panel_sql
from tests.prueba_worker_django import _en_uso

BACKEND = Path(__file__).resolve().parents[1]
YO, OTRO, NADIE = "yo@uti.edu.ec", "otro@uti.edu.ec", "nadie@uti.edu.ec"
HOY = date(2026, 12, 14)
SIN_CREDITO = Ajustes(_env_file=None, database_url="no-usar", llm_base_url="http://no-usar/v1", llm_model="m")


def _utc(*partes) -> datetime:
    return datetime(*partes, tzinfo=timezone.utc)


def _resultado(funcion, *args):
    try:
        return "ok", funcion(*args)
    except ErrorDominio as exc:
        return "error", exc.codigo, exc.mensaje


def _iguales(orm, sql):
    """Los mismos datos, con los mismos tipos y el mismo JSON en DRF y en FastAPI."""
    def tipos(x):
        if isinstance(x, dict):
            return {k: tipos(v) for k, v in x.items()}
        return [tipos(v) for v in x] if isinstance(x, (list, tuple)) else type(x)
    assert orm == sql
    assert tipos(orm) == tipos(sql)
    assert JSONRenderer().render(orm) == JSONRenderer().render(sql)
    assert json.dumps(jsonable_encoder(orm)) == json.dumps(jsonable_encoder(sql))
    return orm


# --- Siembra -----------------------------------------------------------------------------------------------

def _asignatura(conn, dueno, codigo, nombre) -> UUID:
    return conn.execute("insert into asignatura (dueno,codigo_pf,version_silabo,agente,silabo) "
                        "values (%s,%s,'1','ingenierias',%s) returning id",
                        (dueno, codigo, Jsonb({"proyecto_formativo": {"nombre": nombre}}))).fetchone()["id"]


def _trabajo(conn, aid, creado, *, herramienta="tarjetas", tipo="generacion", estado="listo", error=None, tid=None,
             segundos=20.5, ambito=("clase", "M2-S1")) -> UUID:
    tid = tid or uuid4()
    conn.execute("insert into trabajo (id,asignatura_id,agente,ambito_tipo,ambito_id,herramienta,tipo,estado,error,"
                 "tokens_entrada,tokens_salida,creado,actualizado) values (%s,%s,'general',%s,%s,%s,%s,%s,%s,3000,1000,"
                 "%s,%s)", (tid, aid, *ambito, herramienta, tipo, estado, error, creado,
                            creado + timedelta(seconds=segundos)))
    return tid


def _llamada(conn, creado, rol="worker", *, tid=None, aid=None, e=1000, s=500, seg=1.25, ok=True, modelo=None, cache=0,
             costo=None):
    conn.execute("insert into llamada_llm (trabajo_id,asignatura_id,rol,tokens_entrada,tokens_salida,segundos,ok,creado,"
                 "modelo,tokens_cache,costo_usd) values (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                 (tid, aid, rol, e, s, seg, ok, creado, modelo, cache, costo))


@pytest.fixture
def consumo_sembrado(conn):
    """Un Proyecto Formativo propio, uno compartido y uno ajeno, con llamadas dentro, en los bordes y fuera."""
    ids = {c: _asignatura(conn, d, f"PF-{c}", n) for c, d, n in (
        ("propio", YO, "Análisis"), ("compartido", OTRO, "Redes"), ("ajeno", OTRO, "Ajeno"), ("vacio", YO, "Vacío"))}
    dar_acceso(conn, ids["compartido"], YO, "lector")
    dentro = _utc(2026, 12, 10, 12, 30, 0, 123456)
    t1 = _trabajo(conn, ids["propio"], dentro, herramienta="cuestionario")
    t2 = _trabajo(conn, ids["compartido"], dentro + timedelta(hours=1), estado="error", error="x")
    chat = _trabajo(conn, ids["propio"], dentro + timedelta(hours=2), herramienta="chat", tipo="chat")
    t3 = _trabajo(conn, ids["ajeno"], dentro)
    _llamada(conn, dentro, "worker", tid=t1, aid=ids["propio"], e=10_000, s=4_000, modelo="deepseek-v4-pro", cache=8_000,
             costo=0.02)
    _llamada(conn, dentro, "revisor", tid=t1, aid=ids["propio"], e=30_000, s=6_000, seg=9.1, ok=False,
             modelo="deepseek-v4-pro", costo=0.03)
    _llamada(conn, dentro, "coordinador", tid=chat, aid=ids["propio"], e=2_000, s=500)
    _llamada(conn, dentro, "clasificador", aid=ids["compartido"], e=70, s=7)
    _llamada(conn, dentro, "worker", tid=t2, aid=ids["compartido"], e=3_000, s=1_000)
    _llamada(conn, dentro, "worker", tid=t3, aid=ids["ajeno"], e=900_000, s=900_000)
    _llamada(conn, dentro, "limpieza", e=1, s=2)  # Sin trabajo ni Proyecto Formativo.
    # Bordes de la semana [2026-12-08, 2026-12-15): el primer instante entra y el último no.
    _llamada(conn, _utc(2026, 12, 8), "revisor", tid=t1, aid=ids["propio"], e=11, s=0)
    _llamada(conn, _utc(2026, 12, 15), "revisor", tid=t1, aid=ids["propio"], e=13_000_000, s=0)
    _llamada(conn, _utc(2026, 12, 7, 23, 59, 59, 999999), "worker", tid=t1, aid=ids["propio"], e=17_000_000, s=0)
    conn.execute("insert into fuente_momento (asignatura_id,momento,fuentes) values (%s,2,%s)",
                 (ids["propio"], Jsonb([{"url": "u1"}, {"url": "u2"}])))
    conn.execute("insert into busqueda_web (asignatura_id,momento,motor,consulta,ok,segundos,creado) values "
                 "(%s,2,'google','q1',true,1.25,%s),(%s,3,'google','q2',false,0.5,%s),(%s,2,'google','q3',true,2,%s)",
                 (ids["propio"], dentro, ids["compartido"], dentro, ids["ajeno"], dentro))
    return ids


INTERVALOS = [(None, None), (date(2026, 12, 8), date(2026, 12, 14)), (date(2026, 12, 7), date(2026, 12, 15)),
              (None, date(2026, 12, 7)), (date(2026, 11, 14), None), (date(2026, 11, 13), None),
              (date(2026, 12, 15), date(2026, 12, 14)), (date(2026, 1, 1), date(2026, 1, 2))]


# --- /admin/consumo ------------------------------------------------------------------------------------------

@pytest.mark.parametrize("desde,hasta", INTERVALOS + [(None, date(1, 1, 3)), (date(9999, 12, 30), date.max)])
def test_consumo_admin_igual_al_sql(consumo_sembrado, nueva_conexion, desde, hasta):
    orm = _resultado(panel.consumo_admin, desde, hasta, HOY)
    sql = _resultado(panel_sql.consumo_admin, nueva_conexion, desde, hasta, HOY)
    _iguales(orm, sql)


def test_consumo_admin_agrupa_por_rol_y_respeta_los_bordes(consumo_sembrado):
    d = panel.consumo_admin(None, None, HOY)
    assert [(f["rol"], f["llamadas"], f["tokens_entrada"], f["fallos"]) for f in d["por_rol"]] == [
        ("coordinador", 1, 2_000, 0), ("otro", 2, 71, 0), ("revisor", 2, 30_011, 1), ("worker", 3, 913_000, 0)]
    assert d["totales"]["llamadas"] == 8 and d["totales"]["tokens_salida"] == 911_509


# --- /consumo ------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("asignatura", [None, "propio", "compartido", "vacio", "ajeno", "inexistente"])
@pytest.mark.parametrize("correo", [YO, OTRO, NADIE])
def test_consumo_cuenta_igual_al_sql(consumo_sembrado, nueva_conexion, correo, asignatura):
    aid = consumo_sembrado.get(asignatura, uuid4()) if asignatura else None
    orm = _resultado(panel.consumo_cuenta, SIN_CREDITO, correo, None, None, aid, HOY)
    sql = _resultado(panel_sql.consumo_cuenta, nueva_conexion, SIN_CREDITO, correo, None, None, aid, HOY)
    _iguales(orm, sql)
    visibles = {YO: {"propio", "compartido", "vacio"}, OTRO: {"compartido", "ajeno"}, NADIE: set()}[correo]
    if asignatura and asignatura not in visibles:
        assert orm == ("error", 404, "Proyecto Formativo inexistente")
    else:
        esperados = {asignatura} if asignatura else visibles
        assert {p["codigo_pf"] for p in orm[1]["proyectos"]} == {f"PF-{c}" for c in esperados}


@pytest.mark.parametrize("desde,hasta", INTERVALOS)
def test_consumo_cuenta_intervalos_igual_al_sql(consumo_sembrado, nueva_conexion, desde, hasta):
    orm = _resultado(panel.consumo_cuenta, SIN_CREDITO, YO, desde, hasta, None, HOY)
    sql = _resultado(panel_sql.consumo_cuenta, nueva_conexion, SIN_CREDITO, YO, desde, hasta, None, HOY)
    _iguales(orm, sql)


def test_consumo_cuenta_valores(consumo_sembrado):
    d = panel.consumo_cuenta(SIN_CREDITO, YO, None, None, None, HOY)
    assert d["totales"] == {"llamadas": 6, "tokens_entrada": 45_081, "tokens_salida": 11_507, "segundos": 15.3,
                            "fallos": 1, "tokens_cache": 8_000}
    assert [(h["herramienta"], h["recursos"], h["tokens"]) for h in d["por_herramienta"]] == [
        ("cuestionario", 1, 50_011), ("tarjetas", 1, 4_000)]
    assert d["chat"] == {"pedidos": 1, "tokens": 2_500}
    assert (d["busqueda_web"]["creditos"], d["busqueda_web"]["fallidas"]) == (2, 1)
    assert [(m["codigo_pf"], m["momento"], m["fuentes"]) for m in d["busqueda_web"]["por_momento"]] == [
        ("PF-compartido", 3, 0), ("PF-propio", 2, 2)]
    assert [r["estado"] for r in d["recientes"]] == ["error", "listo"]


# --- Monitor: eventos y salud ----------------------------------------------------------------------------------

@pytest.fixture
def inicio_fijo(monkeypatch):
    """El instante de `servicio.iniciado`, el mismo en los dos módulos y en medio de lo sembrado."""
    for m in (monitor, monitor_sql):
        monkeypatch.setattr(m, "INICIO_SERVICIO", _utc(2026, 12, 10, 12, 30, 15))


@pytest.fixture
def eventos_sembrados(conn, inicio_fijo):
    aid, base = _asignatura(conn, YO, "PF-1", "Uno"), _utc(2026, 12, 10, 12, 30, 0, 123456)
    estados = [("tarjetas", "generacion", "listo", None), ("cuestionario", "generacion", "requiere_revision", None),
               ("presentacion", "generacion", "error", "JsonInvalido: x"), ("sin_nombre", "generacion", "error", None),
               ("chat", "chat", "listo", None), ("chat", "chat", "error", "agotado"), ("chat", "chat", "error", None),
               ("ficha_clase", "generacion", "en_cola", None), ("clasificacion", "clasificacion", "listo", None)]
    # De a tres con el mismo instante: el orden y el cursor dependen también del id.
    for i, (herramienta, tipo, estado, error) in enumerate(estados):
        _trabajo(conn, aid, base + timedelta(seconds=10 * (i // 3)), herramienta=herramienta, tipo=tipo, estado=estado,
                 error=error, tid=UUID(int=1000 - i), segundos=10 if i % 2 else 7.123456,
                 ambito=("asignatura", "asignatura") if i == 1 else ("clase", "M2-S1"))
    for i, (estado, fallos) in enumerate([("importada", []), ("invalida", ["inclusion: falta", "ñandú: 1 < 2"]),
                                          ("invalida", []), ("no_disponible", ["tiempo"]), ("sin_cambios", ["no sale"]),
                                          ("invalida", ["z" * 2000, {"campo": [1, None]}])]):
        conn.execute("insert into materia_sga (correo,id_sga,codigo_pf,paralelo,nombre,carrera,estado_sga,estado,fallos,"
                     "sincronizada) values (%s,%s,%s,'1','MATERIA','SOFTWARE','ACTIVA',%s,%s,%s)",
                     (YO, str(9000 + i), f"S{i}", estado, Jsonb(fallos), base + timedelta(seconds=5 * i)))
    return aid


@pytest.mark.parametrize("limite", [1, 2, 3, 7, 100])
def test_eventos_igual_al_sql_pagina_a_pagina(eventos_sembrados, nueva_conexion, limite):
    cursor, ids = None, []
    for _ in range(60):
        orm = monitor.eventos("agente", limite, cursor)
        _iguales(orm, monitor_sql.eventos(nueva_conexion, "agente", limite, cursor))
        ids += [e["id"] for e in orm["events"]]
        cursor = orm["nextCursor"]
        if not orm["hasMore"]:
            break
    # 5 solicitudes, 8 finales (con chat y clasificación), 5 sílabos y el arranque del servicio.
    assert len(ids) == len(set(ids)) == 5 + 8 + 5 + 1
    vacia = monitor.eventos("agente", limite, cursor)
    assert _iguales(vacia, monitor_sql.eventos(nueva_conexion, "agente", limite, cursor))["events"] == []


def test_eventos_lee_los_fallos_del_silabo_como_lista(eventos_sembrados):
    mensajes = [e["message"] for e in monitor.eventos("agente", 100, None)["events"] if e["type"] == "silabo.invalido"]
    assert mensajes[0] == "Sílabo de la materia S1 rechazado: inclusion: falta; ñandú: 1 < 2."
    assert mensajes[1] == "Sílabo de la materia S2 rechazado: no cumple el contrato."
    assert len(mensajes) == 3


def test_eventos_sin_filas_igual_al_sql(conn, nueva_conexion, inicio_fijo):
    orm = monitor.eventos("agente", 10, None)
    assert [e["type"] for e in _iguales(orm, monitor_sql.eventos(nueva_conexion, "agente", 10, None))["events"]] == [
        "servicio.iniciado"]
    assert _resultado(monitor.eventos, "agente", 10, "basura") == ("error", 400, "Cursor inválido")


@pytest.mark.parametrize("llamadas,estado,tasa", [
    ([], "ready", None), ([(True, 5)], "ready", 0.0), ([(True, 5), (False, 5)], "ready", 0.5),
    ([(True, 5), (False, 5), (False, 14)], "degraded", 0.6667), ([(True, 5), (True, 1), (False, 14)], "ready", 0.3333),
    ([(True, 5), (False, 16), (False, 16)], "ready", 0.0), ([(False, 16)] * 3, "ready", None)])
def test_salud_igual_al_sql(conn, nueva_conexion, llamadas, estado, tasa):
    ahora = conn.execute("select now() n").fetchone()["n"]
    for ok, minutos in llamadas:
        _llamada(conn, ahora - timedelta(minutes=minutos), ok=ok)
    orm, sql = monitor.salud(), monitor_sql.salud(nueva_conexion)
    for d in (orm, sql):  # Métricas del proceso: cambian entre lecturas.
        d["metrics"] = {k: v for k, v in d["metrics"].items() if k == "errorRate"}
    assert _iguales(orm, sql) == {"status": estado, "metrics": {} if tasa is None else {"errorRate": tasa}}


# --- Tope de 3 s y transacción -----------------------------------------------------------------------------------

@pytest.mark.parametrize("leer", [lambda: panel.consumo_admin(None, None, HOY),
                                  lambda: panel.consumo_cuenta(SIN_CREDITO, YO, None, None, None, HOY),
                                  monitor.salud, lambda: monitor.eventos("agente", 5, None)],
                         ids=["admin", "cuenta", "salud", "eventos"])
def test_cada_lectura_va_en_una_transaccion_con_su_tope(conn, leer):
    previo = filas("show statement_timeout")
    with CaptureQueriesContext(connection) as consultas:
        leer()
    sql = [q["sql"] for q in consultas.captured_queries]
    assert sql[0] == "BEGIN" and sql[1] == "set local statement_timeout to '3s'" and sql[-1] == "COMMIT"
    assert sql.count("BEGIN") == 1 and len(sql) >= 4  # Todas las consultas, en la misma transacción.
    assert filas("show statement_timeout") == previo  # `set local`: no sigue en la conexión.


def test_una_consulta_bloqueada_se_corta_a_los_3_s_como_antes(conn, nueva_conexion):
    with conn.transaction():
        conn.execute("lock table llamada_llm in access exclusive mode")
        inicio = time.monotonic()
        with pytest.raises(django.db.OperationalError) as orm:
            panel.consumo_admin(None, None, HOY)
        assert 2 < time.monotonic() - inicio < 6
        with pytest.raises(psycopg.errors.QueryCanceled):
            panel_sql.consumo_admin(nueva_conexion, None, None, HOY)
        assert monitor.salud()["status"] == monitor_sql.salud(nueva_conexion)["status"] == "not_ready"
    assert isinstance(orm.value.__cause__, psycopg.errors.QueryCanceled)
    assert isinstance(orm.value, ERRORES_BASE) and not conexion_perdida(orm.value)
    assert panel.consumo_admin(None, None, HOY)["por_rol"] == []  # La conexión del hilo sigue sana.


# --- Un cupo por solicitud -----------------------------------------------------------------------------------------

RUTAS = [("/admin/consumo", {}), ("/consumo", {}), ("/v1/health", None), ("/v1/events", None)]


@pytest.mark.parametrize("impl", ["fastapi", "django"])
def test_una_solicitud_ocupa_un_cupo_y_lo_devuelve(conn, nueva_conexion, monkeypatch, impl):
    """Cuotas, sesión y vista comparten la conexión del ORM; ninguna pide el puente ni la deja prestada."""
    from app.api.aplicacion import crear_app
    from app.auth.servicio import ServicioAuth
    from tests.contrato.apoyo import app_django
    from tests.contrato.escenario import ADMIN, BASE_URL, SECRETO, TOKEN_MONITOR, config_sga

    aparte, durante = nueva_conexion(), []
    aparte.close()
    config = config_sga()
    construir = crear_app if impl == "fastapi" else app_django
    app = construir(config, conexion=nueva_conexion, transporte=None)
    sesion = ServicioAuth(SECRETO, None).sesion_directa(ADMIN)
    connection.close()
    original = filas

    def medir(sql, params=None):
        salida = original(sql, params)
        durante.append(_en_uso())
        return salida

    for modulo in ("app.control.panel.filas", "app.control.consumo.filas", "app.control.monitor.filas"):
        monkeypatch.setattr(modulo, medir)
    with TestClient(app, base_url=BASE_URL, headers={"Origin": config.api_origen}) as c:
        c.cookies.set("sesion", sesion)
        # El pool propio de la prueba (bitácoras inyectadas) guarda una conexión: se abre antes de medir.
        assert c.get("/auth/yo").status_code == 200
        base = _en_uso()
        for ruta, cabeceras in RUTAS:
            durante.clear()
            if cabeceras is None:
                cabeceras = {"Authorization": f"Bearer {TOKEN_MONITOR}"}
            r = c.get(ruta, headers=cabeceras)
            assert r.status_code == 200, (ruta, r.text)
            assert durante and set(durante) == {base + 1}, ruta
            assert _en_uso() == base, ruta


def _ruta_fastapi(modulo, funcion):
    import importlib
    return getattr(importlib.import_module(f"app.api.{modulo}"), funcion)


@pytest.mark.parametrize("modulo,funcion,params", [("admin", "consumo", {}), ("consumo", "consumo", {}),
                                                   ("monitor_uti", "salud", {}), ("monitor_uti", "eventos", {"limit": 5})])
def test_las_rutas_de_fastapi_devuelven_la_conexion_del_hilo(conn, modulo, funcion, params):
    """`con_orm` en cada ruta. Con la API completa no se ve: el middleware suelta después la del mismo hilo."""
    from types import SimpleNamespace
    from tests.contrato.escenario import ADMIN, TOKEN_MONITOR, config_sga
    solicitud = SimpleNamespace(state=SimpleNamespace(usuario=ADMIN), cookies={},
                                headers={"authorization": f"Bearer {TOKEN_MONITOR}"},
                                app=SimpleNamespace(state=SimpleNamespace(config=config_sga())))
    connection.ensure_connection()
    base = _en_uso()
    assert _ruta_fastapi(modulo, funcion)(solicitud, **params)
    assert connection.connection is None and _en_uso() == base - 1


# --- Sondas --------------------------------------------------------------------------------------------------------

def test_preparado_falla_con_la_base_caida_y_no_retiene_conexiones(bd_django, monkeypatch):
    from django.db.backends.postgresql.base import DatabaseWrapper

    from app.operacion import preparado
    perfiles = {"general": object()}
    connection.close()
    assert preparado(SIN_CREDITO, perfiles=perfiles)
    base = _en_uso()

    def caida(self, conn_params):
        raise psycopg.OperationalError("conexión rechazada (prueba)")

    with monkeypatch.context() as m:
        m.setattr(DatabaseWrapper, "get_new_connection", caida)
        assert not preparado(SIN_CREDITO, perfiles=perfiles)
    assert preparado(SIN_CREDITO, perfiles=perfiles) and _en_uso() == base


# --- Errores de la base sin importar psycopg --------------------------------------------------------------------------

def test_errores_base_cubre_el_orm_y_los_prestamos(conn):
    with pytest.raises(ERRORES_BASE) as orm:
        filas("select 1/0")
    with pytest.raises(ERRORES_BASE) as prestamo, independiente() as c:
        c.execute("select 1/0")
    assert isinstance(orm.value, django.db.Error) and isinstance(prestamo.value, psycopg.Error)
    assert not isinstance(ValueError("x"), ERRORES_BASE)


def test_el_worker_sigue_tras_errores_de_django_y_de_psycopg(conn, monkeypatch, tmp_path):
    """El consumidor registra los dos tipos y vuelve a tomar trabajo; cualquier otro error lo detiene."""
    import worker
    monkeypatch.setenv("WORKER_SALUD_ARCHIVO", str(tmp_path / "salud.json"))
    monkeypatch.setattr(worker, "preparar_esquema", lambda *a, **k: None)
    monkeypatch.setattr(worker, "ajustes", lambda: Ajustes(
        _env_file=None, database_url="postgresql://x", llm_base_url="http://h/v1", llm_model="m", entorno="desarrollo",
        llm_max_concurrencia=1))
    errores, ciclos = [psycopg.OperationalError("caída"), django.db.OperationalError("caída")], []

    def trabajar(*a, **k):
        ciclos.append(1)
        if errores:
            raise errores.pop(0)
        signal.raise_signal(signal.SIGTERM)
        return False

    monkeypatch.setattr(worker, "trabajar_uno", trabajar)
    worker.main()
    assert len(ciclos) == 3


@pytest.mark.parametrize("ajuste,estado", [("idle_in_transaction_session_timeout", "25P03"),
                                           ("transaction_timeout", "25P04")])
def test_conexion_perdida_reconoce_los_cierres_por_tiempo_de_transaccion(conn, ajuste, estado):
    """m-2 de la 12e: el servidor cierra la conexión con un error que psycopg clasifica como `InternalError`."""
    if connection.cursor().connection.info.server_version < 170000 and estado == "25P04":
        pytest.skip("transaction_timeout existe desde PostgreSQL 17")
    try:
        with pytest.raises(django.db.Error) as error, transaction.atomic():
            filas(f"set local {ajuste} to '100ms'")
            time.sleep(0.6)
            filas("select 1")
    finally:
        connection.close()
        connections["default"].pool.check()
    assert error.value.__cause__.sqlstate == estado
    assert conexion_perdida(error.value)


def test_conexion_perdida_no_confunde_otros_errores_de_la_clase_25(conn):
    with pytest.raises(django.db.Error) as error, transaction.atomic():
        filas("set transaction read only")
        filas("create table no_se_crea (x int)")
    assert error.value.__cause__.sqlstate == "25006" and not conexion_perdida(error.value)


# --- Cierre del puente --------------------------------------------------------------------------------------------------

def _fuentes():
    return [*sorted((BACKEND / "app").rglob("*.py")), BACKEND / "worker.py"]


def _usos_psycopg(fuente: str) -> set[str]:
    """Lo que un módulo toma de psycopg, psycopg_pool y el puente (`conectar`, `Jsonb`), leído del árbol sintáctico.

    Ve cualquier forma de importar (`import psycopg.errors as e`, `from psycopg_pool import …`) y `conectar` también
    sin paréntesis, pasado como fábrica. No mira comentarios ni docstrings.
    """
    usos = set()
    for nodo in ast.walk(ast.parse(fuente)):
        if isinstance(nodo, ast.Import):
            usos |= {a.name for a in nodo.names if a.name.split(".")[0] in {"psycopg", "psycopg_pool"}}
        elif isinstance(nodo, ast.ImportFrom):
            if (nodo.module or "").split(".")[0] in {"psycopg", "psycopg_pool"}:
                usos |= {f"{nodo.module}.{a.name}" for a in nodo.names}
            usos |= {a.name for a in nodo.names if a.name in {"conectar", "Jsonb"}}
        elif isinstance(nodo, ast.Name) and nodo.id in {"conectar", "Jsonb"}:
            usos.add(nodo.id)
        elif isinstance(nodo, ast.Attribute) and nodo.attr in {"conectar", "Jsonb"}:
            usos.add(nodo.attr)
    return usos


# Lo único que puede usar psycopg fuera de `crudo.py` y `conexion.py`: clases, nunca conexiones ni SQL.
_PSYCOPG_PERMITIDO = {
    # Clases de error para reconocer la causa de un error del ORM (`__cause__`) y entregarla como 503 o 409.
    "app/asignaturas/servicio.py": {"psycopg.errors.LockNotAvailable"},
    "app/control/limites.py": {"psycopg.errors.LockNotAvailable"},
    "app/cola/trabajos.py": {"psycopg.errors.UniqueViolation"},
    "app/momentos/servicio.py": {"psycopg_pool.PoolTimeout"},
    # Formato de fila del catálogo de PostgreSQL: comparan el esquema, no son acceso a datos del dominio.
    "app/db/esquema.py": {"psycopg.rows.tuple_row"},
    "app/nucleo/management/commands/adoptar_esquema.py": {"psycopg.rows.tuple_row"},
    # Se retiran con FastAPI (Tarea 13d): entonces estas entradas sobran y la igualdad de abajo lo exige.
    "app/db/migrar.py": {"psycopg.errors.Error"},
    "app/db/pool.py": {"psycopg.errors.Error", "psycopg.errors.InterfaceError", "psycopg.pq.TransactionStatus"},
    "app/web/contenedor.py": {"conectar"},
}


def test_sin_psycopg_directo():
    """Solo `app/db/crudo.py` y `app/db/conexion.py` tratan con psycopg y con el puente; el resto, lo declarado."""
    fuentes = _fuentes()
    assert len(fuentes) > 80
    usos = {f.relative_to(BACKEND).as_posix(): _usos_psycopg(f.read_text(encoding="utf-8")) for f in fuentes}
    assert usos.pop("app/db/crudo.py") and usos.pop("app/db/conexion.py")
    assert {f: u for f, u in usos.items() if u} == _PSYCOPG_PERMITIDO


@pytest.mark.parametrize("fuente,uso", [
    ("import psycopg", "psycopg"), ("import psycopg.errors as e", "psycopg.errors"), ("import os, psycopg_pool", "psycopg_pool"),
    ("from psycopg.errors import DeadlockDetected", "psycopg.errors.DeadlockDetected"),
    ("from psycopg import sql", "psycopg.sql"), ("def f():\n    from psycopg_pool import ConnectionPool", "psycopg_pool.ConnectionPool"),
    ("Pool(conectar)", "conectar"), ("Pool(conexion.conectar)", "conectar"),
    ("from app.db.conexion import conectar as abrir", "conectar"), ("Jsonb({})", "Jsonb")])
def test_la_guarda_ve_cada_forma_de_usar_psycopg(fuente, uso):
    assert uso in _usos_psycopg(fuente)
    assert not _usos_psycopg('"""psycopg y conectar() en un docstring"""\nx = 1  # import psycopg')


def test_no_quedan_interfaces_temporales():
    assert [f.name for f in _fuentes() if "TEMPORAL:" in f.read_text(encoding="utf-8")] == []


def test_el_worker_importa_sin_django_configurado():
    """El servicio `worker` no fija `DJANGO_SETTINGS_MODULE` (m-1 de la 12e): importar no debe leer los settings."""
    entorno = {k: v for k, v in os.environ.items() if k != "DJANGO_SETTINGS_MODULE"}
    r = subprocess.run([sys.executable, "-c", "import worker"], cwd=BACKEND, capture_output=True, text=True, timeout=120,
                       env=entorno)
    assert r.returncode == 0, r.stderr
