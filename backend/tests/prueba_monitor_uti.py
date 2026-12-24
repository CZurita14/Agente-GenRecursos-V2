"""API UTI v1 para el Monitor de Agentes: token, capacidades, salud y eventos sin datos personales.

Cada prueba corre contra tres apps: la API de FastAPI (`crear_app`), la de Django (`config.asgi`) y el servidor
aparte del Monitor en Django (`config.asgi_monitor`), que solo expone `/v1/*`. El servidor del Monitor se
compara además, solicitud por solicitud, con el de FastAPI (`crear_app_monitor`).
"""
from contextlib import ExitStack, closing
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.api.aplicacion import crear_app
from app.auth.servicio import ServicioAuth
from app.config import Ajustes
from app.sga.simulado import ProveedorSimulado

ORIGEN = "https://materiales.example"
SGA = Path(__file__).parent / "fixtures" / "sga"
TOKEN = "token-de-prueba-del-monitor-0123456789"
AGENTE = "generador-recursos-uti"
CORREO = "docente.privado@uti.edu.ec"


IMPLEMENTACIONES = ("fastapi", "django", "monitor")


class AppDjango:
    """`config.asgi` o `config.asgi_monitor` con su propio contenedor (el del proceso se restituye al salir)."""

    def __init__(self, modulo: str, contenedor):
        self.modulo, self.contenedor = modulo, contenedor

    @property
    def asignaturas(self):
        return self.contenedor.asignaturas

    async def __call__(self, scope, receive, send):
        import importlib
        from app.web import contenedor as modulo
        anterior = modulo.fijar(self.contenedor)
        try:
            await importlib.import_module(self.modulo).application(scope, receive, send)
        finally:
            modulo.fijar(anterior)


def app_django(modulo, config, *, auth=None, conexion):
    from app.web.contenedor import construir
    servicios = construir(config, auth=auth, conexion=conexion)
    servicios.iniciar()
    return AppDjango(modulo, servicios)


def _asignaturas(app):
    return app.asignaturas if isinstance(app, AppDjango) else app.state.asignaturas


@pytest.fixture(params=IMPLEMENTACIONES)
def impl(request):
    return request.param


@pytest.fixture
def entorno(nueva_conexion, impl):
    auth = ServicioAuth("s" * 48, ProveedorSimulado(SGA), bitacora=lambda: closing(nueva_conexion()))

    def construir(**kw):
        kw.setdefault("monitor_token_hash", hashlib.sha256(TOKEN.encode()).hexdigest())
        config = Ajustes(_env_file=None, database_url="no-usar", llm_base_url="http://no-usar/v1",
                         llm_model="m", api_origen=ORIGEN, auth_secreto="s" * 48, **kw)
        if impl == "fastapi":
            return crear_app(config, auth=auth, conexion=nueva_conexion)
        modulo = "config.asgi" if impl == "django" else "config.asgi_monitor"
        return app_django(modulo, config, auth=auth, conexion=nueva_conexion)

    with ExitStack() as pila:
        def cliente(app):
            # La API de Django valida `Host` (`ALLOWED_HOSTS`); el servidor del Monitor no, como Starlette.
            base = "https://api.test" if impl == "django" else ORIGEN
            return pila.enter_context(TestClient(app, base_url=base))
        yield construir, cliente


def _h(token=TOKEN):
    return {"Authorization": f"Bearer {token}"}


def _trabajo(conn, aid, herramienta, estado, *, tipo="generacion", hace=timedelta(minutes=5), error=None):
    tid = uuid4()
    creado = datetime.now(timezone.utc) - hace
    conn.execute("insert into trabajo (id,asignatura_id,agente,ambito_tipo,ambito_id,herramienta,tipo,estado,error,"
                 "tokens_entrada,tokens_salida,creado,actualizado) values (%s,%s,'general','clase','M2-S1',%s,%s,%s,%s,"
                 "3000,1000,%s,%s)", (tid, aid, herramienta, tipo, estado, error, creado, creado + timedelta(seconds=20)))
    conn.execute("insert into llamada_llm (trabajo_id,asignatura_id,rol,tokens_entrada,tokens_salida,segundos,ok,creado,"
                 "modelo,tokens_cache,costo_usd) values (%s,%s,'worker',3000,1000,2.0,%s,%s,'deepseek-v4-pro',0,0.0086)",
                 (tid, aid, estado != "error", creado))
    return tid


@pytest.fixture
def sembrado(entorno, silabo, conn):
    construir, cliente = entorno
    app = construir()
    c = cliente(app)
    aid = _asignaturas(app).guardar(CORREO, silabo)["id"]
    _trabajo(conn, aid, "tarjetas", "listo", hace=timedelta(minutes=30))
    _trabajo(conn, aid, "cuestionario", "requiere_revision", hace=timedelta(minutes=20))
    _trabajo(conn, aid, "presentacion", "error", hace=timedelta(minutes=10), error="JsonInvalido: no se pudo completar el trabajo")
    _trabajo(conn, aid, "chat", "listo", tipo="chat", hace=timedelta(minutes=5))
    conn.execute("insert into materia_sga (correo,id_sga,codigo_pf,paralelo,nombre,carrera,estado_sga,estado,fallos,sincronizada) "
                 "values (%s,'9001','S91-SIMU-3-90001-9001','1','MATERIA','SOFTWARE','ACTIVA','invalida',%s,%s)",
                 (CORREO, json.dumps(["inclusion: falta"]), datetime.now(timezone.utc) - timedelta(minutes=2)))
    return app, c


# --- autenticación ---------------------------------------------------------------------------


@pytest.mark.parametrize("ruta", ["/v1/capabilities", "/v1/health", "/v1/events"])
def test_sin_token_401_y_no_usa_la_sesion(sembrado, ruta):
    _, c = sembrado
    assert c.get(ruta).status_code == 401
    assert c.get(ruta, headers=_h("otro-token")).status_code == 401
    assert c.get(ruta, headers=_h()).status_code == 200


def test_sin_token_configurado_503(entorno):
    construir, cliente = entorno
    c = cliente(construir(monitor_token_hash=None))
    assert c.get("/v1/capabilities", headers=_h()).status_code == 503


def test_el_token_del_monitor_no_abre_el_resto_de_la_api(sembrado, impl):
    _, c = sembrado
    # La API pide la sesión; el servidor del Monitor ni siquiera tiene la ruta.
    assert c.get("/asignaturas", headers=_h()).status_code == (404 if impl == "monitor" else 401)


# --- capacidades y salud ---------------------------------------------------------------------


def test_capacidades(sembrado):
    _, c = sembrado
    assert c.get("/v1/capabilities", headers=_h()).json() == {
        "protocolVersion": "1", "agentId": AGENTE, "configuration": False, "training": False, "weightRules": {}}


def test_salud(sembrado):
    _, c = sembrado
    d = c.get("/v1/health", headers=_h()).json()
    assert d["status"] in ("ready", "degraded")
    m = d["metrics"]
    assert m["errorRate"] == 0.5  # en los últimos 15 minutos hubo 2 llamadas a la IA y 1 falló (con menos de 3, sigue ready)
    assert set(m) <= {"cpuPercent", "memoryMb", "errorRate"}
    assert all(v is None or v >= 0 for v in m.values())


def test_salud_degradada_con_muchos_fallos(entorno, silabo, conn):
    construir, cliente = entorno
    app = construir()
    c = cliente(app)
    aid = _asignaturas(app).guardar(CORREO, silabo)["id"]
    for _ in range(3):
        _trabajo(conn, aid, "tarjetas", "error")
    assert c.get("/v1/health", headers=_h()).json()["status"] == "degraded"


def test_salud_sin_llamadas_omite_la_tasa(entorno):
    construir, cliente = entorno
    m = cliente(construir()).get("/v1/health", headers=_h()).json()["metrics"]
    assert "errorRate" not in m


# --- eventos ---------------------------------------------------------------------------------


def _todos(c, limit=100):
    eventos, cursor = [], None
    for _ in range(20):
        r = c.get("/v1/events", headers=_h(), params={"limit": limit, **({"cursor": cursor} if cursor else {})}).json()
        assert r["agentId"] == AGENTE and isinstance(r["nextCursor"], str) and r["nextCursor"]
        eventos += r["events"]
        cursor = r["nextCursor"]
        if not r["hasMore"]:
            return eventos, cursor
    raise AssertionError("no terminó")


def test_eventos_de_generacion_chat_y_silabo(sembrado):
    _, c = sembrado
    eventos, _ = _todos(c)
    tipos = [(e["type"], e["status"], e["severity"]) for e in eventos]
    assert ("servicio.iniciado", "ok", "info") in tipos
    assert ("recurso.generado", "ok", "info") in tipos
    assert ("recurso.revision_requerida", "needs_review", "warning") in tipos
    assert ("recurso.fallido", "failed", "error") in tipos
    assert ("chat.atendido", "ok", "info") in tipos
    assert ("silabo.invalido", "failed", "warning") in tipos
    assert sum(e["type"] == "recurso.solicitado" for e in eventos) == 3
    fechas = [e["timestamp"] for e in eventos]
    assert fechas == sorted(fechas)
    assert len({e["id"] for e in eventos}) == len(eventos)
    generado = next(e for e in eventos if e["type"] == "recurso.generado")
    assert generado["metadata"] == {"durationMs": 20000, "count": 4000, "success": True}
    assert "Tarjetas" in generado["message"] and "Momento 2, sesión 1" in generado["message"]


def test_eventos_sin_datos_personales(sembrado):
    _, c = sembrado
    texto = json.dumps(_todos(c)[0], ensure_ascii=False)
    assert CORREO not in texto and "@" not in texto
    assert "inclusion: falta" in texto  # el fallo nombra la ruta del campo, nunca su valor


def test_paginacion_por_cursor_sin_repetir_ni_perder(sembrado):
    _, c = sembrado
    todos, _ = _todos(c)
    por_paginas, _ = _todos(c, limit=2)
    assert [e["id"] for e in por_paginas] == [e["id"] for e in todos]


def test_cursor_final_no_repite_y_trae_lo_nuevo(sembrado, conn):
    app, c = sembrado
    _, cursor = _todos(c)
    r = c.get("/v1/events", headers=_h(), params={"cursor": cursor}).json()
    assert r["events"] == [] and r["hasMore"] is False and r["nextCursor"] == cursor
    aid = conn.execute("select id from asignatura").fetchone()["id"]
    _trabajo(conn, aid, "tarjetas", "listo", hace=timedelta(seconds=-60))
    nuevos = c.get("/v1/events", headers=_h(), params={"cursor": cursor}).json()["events"]
    assert {e["type"] for e in nuevos} == {"recurso.solicitado", "recurso.generado"}


def test_cursor_invalido_400(sembrado):
    _, c = sembrado
    assert c.get("/v1/events", headers=_h(), params={"cursor": "basura"}).status_code == 400


def test_limite_maximo_100(sembrado):
    _, c = sembrado
    assert c.get("/v1/events", headers=_h(), params={"limit": 101}).status_code == 422


def test_comando_token_monitor(tmp_path, capsys):
    from app import operacion
    destino = tmp_path / "token.txt"
    assert operacion.main(["token-monitor", str(destino)]) == 0
    token = destino.read_text(encoding="utf-8").strip()
    salida = capsys.readouterr().out.strip()
    assert len(token) >= 40 and token not in salida
    assert salida == hashlib.sha256(token.encode()).hexdigest()
    assert operacion.main(["token-monitor", str(destino)]) != 0 or destino.read_text(encoding="utf-8").strip() == token


# --- servidor aparte del monitor (8766) --------------------------------------------------------


def _config_monitor(**kw):
    kw.setdefault("monitor_token_hash", hashlib.sha256(TOKEN.encode()).hexdigest())
    return Ajustes(_env_file=None, database_url="no-usar", llm_base_url="http://no-usar/v1", llm_model="m",
                   auth_secreto="s" * 48, **kw)


def _servidor_monitor(impl, config, conexion):
    if impl == "fastapi":
        from app.monitor_servidor import crear_app_monitor
        return crear_app_monitor(config)
    return app_django("config.asgi_monitor", config, conexion=conexion)


@pytest.mark.parametrize("servidor", ["fastapi", "django"])
def test_servidor_del_monitor_solo_expone_v1(nueva_conexion, servidor):
    with TestClient(_servidor_monitor(servidor, _config_monitor(), nueva_conexion)) as c:
        assert c.get("/v1/capabilities", headers=_h()).json()["agentId"] == AGENTE
        assert c.get("/v1/health", headers=_h()).status_code == 200
        assert c.get("/v1/events", headers=_h()).status_code == 200
        assert c.get("/v1/capabilities").status_code == 401
        for ruta in ("/asignaturas", "/auth/yo", "/salud", "/consumo", "/docs", "/openapi.json", "/esquema",
                     "/salud/vivo", "/auth/modo"):
            assert c.get(ruta, headers=_h()).status_code == 404, ruta
        # Barra final: FastAPI redirige (307); Django responde 404 JSON (cambio aceptado).
        r = c.get("/v1/capabilities/", headers=_h(), follow_redirects=False)
        assert r.status_code == (307 if servidor == "fastapi" else 404)


def _comparable(r):
    """Estado, cabeceras y cuerpo; de `/v1/health` se quitan las métricas del proceso (cambian entre lecturas)."""
    cuerpo = r.content
    if r.request.url.path == "/v1/health" and r.status_code == 200:
        datos = r.json()
        datos["metrics"] = {k: v for k, v in datos["metrics"].items() if k not in {"cpuPercent", "memoryMb"}}
        cuerpo = datos
    cabeceras = sorted((k, v) for k, v in r.headers.items() if not (k == "content-length" and isinstance(cuerpo, dict)))
    return r.status_code, cabeceras, cuerpo


def test_servidor_del_monitor_django_igual_a_fastapi(nueva_conexion, silabo, conn, monkeypatch):
    """El contrato `/v1/*` contra `config.asgi_monitor`: cada solicitud, igual que en `crear_app_monitor`."""
    from app.control import monitor
    monkeypatch.setattr(monitor, "INICIO_SERVICIO", datetime(2026, 1, 1, tzinfo=timezone.utc))
    auth = ServicioAuth("s" * 48, ProveedorSimulado(SGA), bitacora=lambda: closing(nueva_conexion()))
    api = app_django("config.asgi", _config_monitor(), auth=auth, conexion=nueva_conexion)
    aid = api.asignaturas.guardar(CORREO, silabo)["id"]
    _trabajo(conn, aid, "tarjetas", "listo", hace=timedelta(minutes=30))
    _trabajo(conn, aid, "presentacion", "error", hace=timedelta(minutes=10), error="JsonInvalido: fallo")
    _trabajo(conn, aid, "chat", "listo", tipo="chat", hace=timedelta(minutes=5))
    sin_token = _config_monitor(monitor_token_hash=None)
    with ExitStack() as pila:
        def abrir(impl, config):
            import os
            from tests.referencia_fastapi import ClienteReferencia
            if impl == "fastapi":
                clave = f"monitor#{'token' if config.monitor_token_hash else 'sin-token'}"
                de = "fastapi" if os.environ.get("GRABAR_REFERENCIA") else "django"
                return pila.enter_context(ClienteReferencia(_servidor_monitor(de, config, nueva_conexion), clave=clave,
                                                            base_url=ORIGEN))
            return pila.enter_context(TestClient(_servidor_monitor(impl, config, nueva_conexion), base_url=ORIGEN))
        pares = [{i: abrir(i, _config_monitor()) for i in ("fastapi", "django")},
                 {i: abrir(i, sin_token) for i in ("fastapi", "django")}]
        cursor = pares[0]["fastapi"].get("/v1/events", headers=_h(), params={"limit": 2}).json()["nextCursor"]
        casos = [("GET", ruta, cabeceras, params)
                 for ruta in ("/v1/capabilities", "/v1/health", "/v1/events")
                 for cabeceras in (_h(), {}, _h("otro"), {"Authorization": f"Basic {TOKEN}"},
                                   {"Authorization": "Bearer "}, {"Authorization": TOKEN})
                 for params in ({},)]
        casos += [("GET", "/v1/events", _h(), p) for p in (
            {"limit": 1}, {"limit": 2}, {"limit": 100}, {"limit": 0}, {"limit": 101}, {"limit": "x"}, {"limit": ""},
            {"cursor": cursor}, {"cursor": cursor, "limit": 1}, {"cursor": "basura"}, {"cursor": ""},
            {"limit": 101, "cursor": "basura"}, [("limit", "x"), ("limit", "3")])]
        casos += [("GET", "/v1/events", {}, {"limit": 101}), ("GET", "/v1/events", {}, {"cursor": "basura"})]
        casos += [(m, "/v1/capabilities", _h(), {}) for m in ("POST", "PUT", "DELETE", "HEAD", "OPTIONS")]
        casos += [("GET", r, _h(), {}) for r in ("/v1", "/v1/config", "/v1/healthz", "/nada", "/")]
        casos += [("POST", "/v1/events", {**_h(), "Content-Type": "application/json"}, {})]
        for clientes in pares:
            for metodo, ruta, cabeceras, params in casos:
                f, d = (clientes[i].request(metodo, ruta, headers=cabeceras, params=params) for i in ("fastapi", "django"))
                if f.status_code == 422:
                    # Única diferencia: `crear_app_monitor` no registra los manejadores de la API y su 422 repite
                    # lo recibido; Django responde como la API (`/v1/*` de `config.asgi` y de FastAPI), sin eco.
                    assert (d.status_code, d.json()) == (422, {"detail": "Solicitud no válida"}), params
                    continue
                assert _comparable(d) == _comparable(f), (metodo, ruta, cabeceras, params)
        # Un cuerpo enviado a una ruta GET no se lee: mismo 405 que FastAPI.
        f, d = (pares[0][i].post("/v1/events", headers=_h(), content=b"x" * 2_000_000) for i in ("fastapi", "django"))
        assert _comparable(d) == _comparable(f)


def test_monitor_django_con_la_base_caida(nueva_conexion, monkeypatch):
    """`config.asgi_monitor` con la base caída: `/v1/events` da 503 JSON (como la API) y `/v1/health`, `not_ready`."""
    from django.db.backends.postgresql.base import DatabaseWrapper
    import psycopg

    def caida(*_):
        raise psycopg.OperationalError("base caída (prueba)")

    app = app_django("config.asgi_monitor", _config_monitor(), conexion=nueva_conexion)
    with TestClient(app, base_url=ORIGEN) as c:
        assert c.get("/v1/events", headers=_h()).status_code == 200
        monkeypatch.setattr(DatabaseWrapper, "get_new_connection", caida)  # El ORM ya devolvió la suya.
        r = c.get("/v1/events", headers=_h())
        assert (r.status_code, r.headers["content-type"], r.json()) == (
            503, "application/json", {"detail": "Servicio temporalmente no disponible"})
        r = c.get("/v1/health", headers=_h())
        assert r.status_code == 200 and r.json()["status"] == "not_ready"
        assert c.get("/v1/capabilities", headers=_h()).status_code == 200  # No toca la base.
