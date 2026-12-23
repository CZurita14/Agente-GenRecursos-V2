"""Cola, orquestador, coordinador y ejecutores sobre el ORM (Tarea 12e) frente al SQL que reemplazan.

- Equivalencia: la misma operación con el código de `99719a9` (`tests/datos/sql_99719a9`, sobre el puente) y con el
  del ORM, en dos asignaturas gemelas; deben quedar las mismas filas en todas las tablas que toca un trabajo.
- Carreras de la cola: un trabajo no se toma dos veces, el carril no se comparte y un lease ajeno o vencido no vale.
- Conexiones: un trabajo ocupa un solo cupo de `default`, y un corte de la base no lo cierra como «error».
- Transacciones: el cierre del coordinador y la publicación del chat se confirman enteros o nada.
- Chat (m-3 de la 12c): el `lock_timeout` de 2 s y el candado consultivo por usuario.
"""
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import timedelta
from pathlib import Path
from uuid import uuid4

import django.db
import psycopg
import pytest
from django.db import connection, connections, transaction
from django.test.utils import CaptureQueriesContext
from psycopg.types.json import Jsonb

from app.agentes import coordinador as coordinador_orm
from app.agentes import mensajes, orquestador
from app.agentes.facultades import cargar_perfiles
from app.agentes.workers import WORKERS
from app.chat import ejecutor
from app.chat.servicio import ServicioChat
from app.cola import trabajos as cola
from app.cola.trabajos import Ambito
from app.config import Ajustes
from app.db.crudo import conexion_perdida
from app.errores import ErrorDominio
from app.evaluacion.servicio import solicitar_clasificacion
from app.llm.cliente import ClienteSimulado, ServidorNoDisponible
from tests.datos.sql_99719a9 import mensajes as mensajes_sql
from tests.datos.sql_99719a9 import orquestador as orquestador_sql
from tests.datos.sql_99719a9 import trabajos as cola_sql
from tests.prueba_coordinador import WorkerPrueba, cliente_revisor, revisor_contado
from tests.prueba_evaluacion_servicio import _con_sin_rotulo, _responder

RAIZ = Path(__file__).resolve().parents[2]
SQL, ORM = "sql@uti.edu.ec", "orm@uti.edu.ec"
CONFIG = dict(_env_file=None, database_url="postgresql://x", llm_base_url="http://h/v1", llm_model="m",
              entorno="desarrollo")


@pytest.fixture
def perfiles():
    return cargar_perfiles(RAIZ / "agentes")


@pytest.fixture
def workers_falsos(monkeypatch):
    monkeypatch.setitem(WORKERS, "cuestionario", WorkerPrueba())
    monkeypatch.setitem(WORKERS, "ficha_clase", WorkerPrueba("ficha_clase"))


def _asignatura(conn, silabo=None, dueno=ORM, codigo=None):
    datos = silabo.model_dump(mode="json") if silabo is not None else {}
    return conn.execute("insert into asignatura (dueno,codigo_pf,version_silabo,agente,silabo) "
                        "values (%s,%s,%s,'ingenierias',%s) returning id",
                        (dueno, codigo or (silabo.proyecto_formativo.codigo if silabo else uuid4().hex),
                         silabo.proyecto_formativo.version if silabo else "v1", Jsonb(datos))).fetchone()["id"]


def _trabajo(conn, aid=None, *, estado="generando", worker="w1", lease_s=60, version=3, intentos=1):
    """Un trabajo en el estado pedido; `lease_s=None` lo deja sin lease."""
    return conn.execute(
        "insert into trabajo (asignatura_id,agente,ambito_tipo,ambito_id,herramienta,parametros,estado,worker_id,"
        "lease_hasta,lease_version,intentos,lotes_total,lotes_hechos,tokens_entrada,tokens_salida) values "
        "(%s,'ingenierias','clase','M2-S1','cuestionario','{\"n\": [1, {\"a\": null}]}',%s,%s,"
        "clock_timestamp()+make_interval(secs=>%s),%s,%s,5,2,10,20) returning id",
        (aid or _asignatura(conn), estado, worker, lease_s, version, intentos)).fetchone()["id"]


def _estado(conn, tid, operacion, valio) -> dict:
    """La fila del trabajo; las horas que fija la cola, como distancia a `actualizado` (el mismo `now()`)."""
    f = conn.execute(
        "select *, lease_hasta-actualizado lease_rel, disponible_desde-actualizado espera_rel, "
        "actualizado > creado avanzo from trabajo where id=%s", (tid,)).fetchone()
    fijas = {"id", "asignatura_id", "creado", "actualizado", "lease_hasta", "disponible_desde"}
    if not (operacion == "espera" and valio):
        fijas.add("espera_rel")  # Es el DEFAULT de la inserción.
    if not (operacion == "renovar" and valio):
        fijas.add("lease_rel")  # Solo `renovar_lease` lo fija; en las demás, basta si sigue teniendo lease.
        f["con_lease"] = f["lease_hasta"] is not None
    return {k: v for k, v in f.items() if k not in fijas}


# --- Cola: cada función frente a su SQL -------------------------------------------------------------------------

_CERCOS = [dict(), dict(worker_id="w1"), dict(worker_id="w1", lease_version=3), dict(worker_id="w1", lease_version=2),
           dict(worker_id="otro", lease_version=3)]
_SITUACIONES = [dict(), dict(lease_s=-1), dict(lease_s=None), dict(estado="revisando"), dict(estado="listo"),
                dict(estado="en_espera", intentos=0), dict(intentos=9)]
_OPERACIONES = {
    "avance": lambda m, c, t, k: m.registrar_avance(*c, t, estado="verificando", lotes_total=7, tokens=(3, 4), **k),
    "avance_ceros": lambda m, c, t, k: m.registrar_avance(*c, t, lotes_hechos=0, rondas_revision=2, **k),
    "solo_tokens": lambda m, c, t, k: m.registrar_avance(*c, t, tokens=(1, 0), **k),
    "terminar": lambda m, c, t, k: m.terminar(*c, t, "listo", **k),
    "terminar_error": lambda m, c, t, k: m.terminar(*c, t, "error", "motivo", **k),
    "espera": lambda m, c, t, k: m.poner_en_espera(*c, t, **k) is not None,
    "renovar": lambda m, c, t, k: m.renovar_lease(*c, t, k.get("worker_id", "w1"), 90,
                                                  lease_version=k.get("lease_version")),
}


@pytest.mark.parametrize("operacion", _OPERACIONES)
def test_operaciones_de_la_cola_iguales_al_sql(conn, operacion):
    hechas = set()
    for situacion in _SITUACIONES:
        for cerco in _CERCOS:
            a, b = _trabajo(conn, **situacion), _trabajo(conn, **situacion)
            sql = _OPERACIONES[operacion](cola_sql, (conn,), a, cerco)
            orm = _OPERACIONES[operacion](cola, (), b, cerco)
            assert orm == sql, (situacion, cerco)
            fila = _estado(conn, b, operacion, sql)
            assert fila == _estado(conn, a, operacion, sql), (situacion, cerco)
            assert fila["avanzo"] is sql  # `actualizado` avanza solo si la operación valió.
            hechas.add(sql)
    assert hechas == {True, False}


def test_poner_en_espera_devuelve_la_hora_guardada(conn):
    tid = _trabajo(conn, intentos=2)
    hora = cola.poner_en_espera(tid, worker_id="w1", lease_version=3)
    f = conn.execute("select disponible_desde, disponible_desde-actualizado espera from trabajo where id=%s",
                     (tid,)).fetchone()
    assert hora == f["disponible_desde"] and f["espera"] == timedelta(seconds=120)


def test_tomar_siguiente_igual_al_sql(conn):
    """Paso a paso sobre la misma cola: el SQL en una transacción que se deshace y luego el ORM de verdad."""
    assert cola._TOMAR == cola_sql._TOMAR
    x, y, z = (_asignatura(conn) for _ in range(3))
    _trabajo(conn, x, lease_s=-5, intentos=0)                                  # Vencido: se retoma y suma un intento.
    _trabajo(conn, x, estado="en_cola", worker=None, lease_s=None, version=0)  # Espera su carril.
    _trabajo(conn, y, lease_s=60)                                              # Vigente: su carril no se toca.
    _trabajo(conn, y, estado="en_cola", worker=None, lease_s=None)
    _trabajo(conn, z, estado="en_espera", worker=None, lease_s=None, intentos=4)  # Disponible: no suma intento.
    tomados = []
    for _ in range(3):
        with conn.transaction(force_rollback=True):
            sql = cola_sql.tomar_siguiente(conn, "w9", 45)
        orm = cola.tomar_siguiente("w9", 45)
        if sql is None:
            assert orm is None
            continue
        relojes = {"lease_hasta", "actualizado"}
        assert {k: v for k, v in vars(orm).items() if k not in relojes} == \
            {k: v for k, v in vars(sql).items() if k not in relojes}
        assert orm.lease_hasta - orm.actualizado == sql.lease_hasta - sql.actualizado == timedelta(seconds=45)
        assert [vars(t) for t in cola.listar(orm.asignatura_id)] == \
            [vars(t) for t in cola_sql.listar(conn, orm.asignatura_id)]
        tomados.append((orm.asignatura_id, orm.intentos, orm.lease_version))
    assert tomados == [(x, 1, 4), (z, 4, 4)]


def test_mensajes_iguales_al_sql(conn, silabo):
    aid = _asignatura(conn, silabo)
    a, b = _trabajo(conn, aid, estado="listo"), _trabajo(conn, aid, estado="listo")
    for tid, guardar in ((a, lambda m: mensajes_sql.guardar(conn, m)), (b, mensajes.guardar)):
        ids = dict(trabajo_id=tid, asignatura_id=aid)
        guardar(mensajes.Devolucion(**ids, item_id="i1", motivo="ñ «cita»", ronda=1))
        guardar(mensajes.CheckpointRevision(**ids, ronda=1, pendientes=["i1"], motivos={"i1": "x"}))
    for tid in (a, b):
        for tipo in (None, mensajes.Devolucion, mensajes.Cierre):
            assert mensajes.leer(tid, tipo) == mensajes_sql.leer(conn, tid, tipo)
    filas = [conn.execute("select tipo, cuerpo - 'trabajo_id' cuerpo, asignatura_id from mensaje where trabajo_id=%s "
                          "order by id", (t,)).fetchall() for t in (a, b)]
    assert filas[0] == filas[1] and len(filas[0]) == 2


# --- Trabajos completos: el orquestador de 99719a9 frente al del ORM ----------------------------------------------

_TABLAS = {"trabajo": "creado, herramienta", "mensaje": "id", "recurso": "creado, herramienta",
           "recurso_edicion": "id", "chat_pedido": "orden", "clasificacion_silabo": "creado", "fuente_momento": "momento",
           "busqueda_web": "id"}
_RELOJES = {"creado", "actualizado", "disponible_desde", "orden", "peticion_id", "consultado", "segundos"}


def _huella(conn, aid, usuario) -> dict:
    """Todas las filas de la asignatura, con los identificadores sustituidos por su orden de aparición."""
    tablas = {t: conn.execute(f"select * from {t} where asignatura_id=%s order by {orden}",  # noqa: S608
                              (aid,)).fetchall() for t, orden in _TABLAS.items()}
    nombres = {str(aid): "asignatura", usuario: "docente"}
    for tabla in ("trabajo", "recurso", "chat_pedido"):
        nombres |= {str(f["id"]): f"{tabla}-{n}" for n, f in enumerate(tablas[tabla])}
    limpio = {}
    for tabla, filas in tablas.items():
        fuera = _RELOJES | ({"id"} if tabla in ("mensaje", "recurso_edicion", "busqueda_web") else set())
        texto = json.dumps([{k: v for k, v in f.items() if k not in fuera} for f in filas], default=str,
                           ensure_ascii=False)
        for identificador, nombre in nombres.items():
            texto = texto.replace(identificador, nombre)
        limpio[tabla] = json.loads(texto)
    return limpio


def _gemelos(conn, silabo, perfiles, encolar, cliente, *, veces=1, config=None):
    """Encola y procesa lo mismo con cada versión; devuelve las dos huellas."""
    huellas = []
    for usuario in (SQL, ORM):
        aid = _asignatura(conn, silabo, usuario)
        encolar(aid, usuario)
        for _ in range(veces):
            conn.execute("update trabajo set disponible_desde=now() where estado='en_espera' and asignatura_id=%s", (aid,))
            if usuario == SQL:
                assert orquestador_sql.procesar_uno(conn, cliente(), perfiles, "w", 360, config=config)
            else:
                assert orquestador.procesar_uno(cliente(), perfiles, "w", 360, config=config)
        huellas.append(_huella(conn, aid, usuario))
    return huellas


def _pedir(herramienta="cuestionario", ambito=Ambito("clase", "M2-S1"), cantidad=4):
    return lambda aid, _: orquestador.crear_trabajos(
        orquestador.SolicitudGeneracion(aid, ambito, [herramienta], cantidad))


class _Caido(ClienteSimulado):
    def contar_tokens(self, mensajes):
        raise ServidorNoDisponible("fuera de red")


@pytest.mark.parametrize("herramienta,cliente,estado", [
    ("cuestionario", cliente_revisor, "listo"),
    ("cuestionario", lambda: revisor_contado(ambiguos=["i3"])[0], "requiere_revision"),  # Con rondas de corrección.
    ("ficha_clase", cliente_revisor, "listo"),
    ("cuestionario", lambda: _Caido({}), "en_espera"),
    ("cuestionario", lambda: ClienteSimulado({"revisor": lambda _: 1 / 0}), "error"),
])
def test_generacion_igual_al_sql(conn, silabo, perfiles, workers_falsos, herramienta, cliente, estado):
    sql, orm = _gemelos(conn, silabo, perfiles, _pedir(herramienta), cliente)
    assert orm == sql
    assert [t["estado"] for t in orm["trabajo"]] == [estado]
    assert len(orm["recurso"]) == (1 if estado in ("listo", "requiere_revision") else 0)
    assert len(orm["mensaje"]) >= 3


def test_reanudacion_igual_al_sql(conn, silabo, perfiles, workers_falsos):
    """Servidor caído en la revisión y luego sano: el segundo intento parte de los mismos mensajes durables."""
    intentos = []

    def cliente():
        intentos.append(1)
        return _Caido({}) if len(intentos) % 2 else cliente_revisor()

    sql, orm = _gemelos(conn, silabo, perfiles, _pedir(), cliente, veces=2)
    assert orm == sql
    assert (orm["trabajo"][0]["estado"], orm["trabajo"][0]["intentos"]) == ("listo", 1)


@pytest.mark.parametrize("respuesta,estado", [(_responder(), "lista"), (["no es json"] * 3, "error")])
def test_clasificacion_igual_al_sql(conn, datos, perfiles, respuesta, estado):
    silabo = _con_sin_rotulo(datos)
    sql, orm = _gemelos(conn, silabo, perfiles, lambda aid, _: solicitar_clasificacion(aid, "ingenierias", silabo),
                        lambda: ClienteSimulado({"clasificador": respuesta if callable(respuesta) else list(respuesta)}))
    assert orm == sql
    assert orm["clasificacion_silabo"][0]["estado"] == estado
    assert bool(orm["clasificacion_silabo"][0]["tipos"]) == (estado == "lista")


def _con_recurso(conn, silabo, perfiles, usuario):
    """Asignatura con un cuestionario ya generado y validado; devuelve (aid, fila del recurso)."""
    aid = _asignatura(conn, silabo, usuario)
    _pedir()(aid, usuario)
    assert orquestador.procesar_uno(cliente_revisor(), perfiles, "previo", 360)
    conn.execute("update recurso set validado_por=%s, validado_en='2026-01-01' where asignatura_id=%s", (usuario, aid))
    return aid, conn.execute("select * from recurso where asignatura_id=%s", (aid,)).fetchone()


def _nuevo(contenido):
    nuevo = deepcopy(contenido)
    nuevo[0]["pregunta"] = "¿Qué procedimiento debe emplearse para analizar los datos de este contexto ficticio?"
    return nuevo


_AJUSTE = dict(accion="ajustar_recurso", mensaje_al_docente="Ajusto.", rutas=[], instrucciones="Precisar")
_CHAT = {
    "ajustar": ("completado", lambda r: {**_AJUSTE, "recurso_id": str(r["id"]), "items": ["i1"]}),
    "sin_cambios": ("completado", lambda r: {**_AJUSTE, "recurso_id": str(r["id"]), "items": ["i1"]}),
    "duplicados": ("error", lambda r: {**_AJUSTE, "recurso_id": str(r["id"]), "items": ["i1", "i1"]}),
    "aclarar": ("completado", lambda r: dict(accion="aclarar", mensaje_al_docente="¿Cuál?")),
    "generar": ("completado", lambda r: dict(accion="generar", mensaje_al_docente="Genero.", cantidad=4,
                                             ambito=dict(tipo="clase", id="M2-S1"), herramientas=["cuestionario"],
                                             instrucciones="Breve")),
    "sin_ia": ("completado", lambda r: dict(accion="generar", mensaje_al_docente="Genero.", cantidad=4,
                                            ambito=dict(tipo="momento", id="M2"), herramientas=["lista_evidencia"],
                                            instrucciones="")),
    "conflicto": ("conflicto", lambda r: dict(accion="aclarar", mensaje_al_docente="¿Cuál?")),
    "sin_permiso": ("error", lambda r: dict(accion="aclarar", mensaje_al_docente="¿Cuál?")),
}


def _chat(conn, silabo, perfiles, monkeypatch, caso, usuario):
    """Deja encolado el pedido del caso y el modelo simulado; devuelve la asignatura y el recurso."""
    from app.chat.acciones import validar_accion
    aid, r = _con_recurso(conn, silabo, perfiles, usuario)
    datos = validar_accion(_CHAT[caso][1](r))
    monkeypatch.setattr("app.chat.interprete.interpretar", lambda *a, **k: datos)
    nuevo = r["contenido"] if caso == "sin_cambios" else _nuevo(r["contenido"])
    monkeypatch.setattr("app.chat.ajustes.regenerar", lambda *a, **k: (nuevo, {"i1": ["alerta"]}, {
        "alcance": ["i1"], "veredictos": [{"item_id": "i1", "revisor": "devuelto", "motivo": ""}]}))
    ServicioChat(None).enviar(aid, usuario, uuid4(), "Haz más precisa la pregunta 1", r["id"], r["revision"])
    if caso == "conflicto":
        conn.execute("update recurso set revision=5 where id=%s", (r["id"],))
    if caso == "sin_permiso":
        conn.execute("update asignatura set dueno='x-'||dueno where id=%s", (aid,))
    return aid, r


@pytest.mark.parametrize("caso", _CHAT)
def test_chat_igual_al_sql(conn, silabo, perfiles, workers_falsos, monkeypatch, caso):
    huellas = []
    for usuario in (SQL, ORM):
        aid, _ = _chat(conn, silabo, perfiles, monkeypatch, caso, usuario)
        if usuario == SQL:
            assert orquestador_sql.procesar_uno(conn, cliente_revisor(), perfiles, "w", 360)
        else:
            assert orquestador.procesar_uno(cliente_revisor(), perfiles, "w", 360)
        huellas.append(_huella(conn, aid, usuario))
        conn.execute("update trabajo set estado='listo' where estado='en_cola'")  # El siguiente toma solo lo suyo.
    sql, orm = huellas
    assert orm == sql
    assert orm["chat_pedido"][0]["estado"] == _CHAT[caso][0]
    assert orm["trabajo"][1]["estado"] == "listo" and orm["trabajo"][1]["tipo"] == "chat"
    assert len(orm["recurso_edicion"]) == (caso == "ajustar")
    if caso == "ajustar":
        assert (orm["recurso"][0]["revision"], orm["recurso"][0]["validado_por"]) == (1, None)
        assert orm["recurso_edicion"][0]["verificaciones"]["i1"][0] == "alerta"
    assert len(orm["trabajo"]) == (3 if caso in ("generar", "sin_ia") else 2)


def test_historial_y_contexto_del_interprete_iguales_al_sql(conn, silabo, perfiles, workers_falsos, monkeypatch):
    """Los 6 últimos completados del mismo docente y asignatura, del más viejo al más nuevo, y el mismo contexto."""
    from app.chat.acciones import validar_accion
    recibidos = []

    def interpretar(cliente, **kw):
        recibidos.append(json.dumps([kw["historial"], {**kw["contexto"], "recurso": {
            **kw["contexto"]["recurso"], "id": "recurso"}}], ensure_ascii=False))
        return validar_accion(dict(accion="aclarar", mensaje_al_docente="¿Cuál?"))

    monkeypatch.setattr("app.chat.interprete.interpretar", interpretar)
    for usuario in (SQL, ORM):
        aid, r = _con_recurso(conn, silabo, perfiles, usuario)
        for n in range(8):
            for quien, estado in ((usuario, "completado"), (usuario, "error"), ("ajeno@uti.edu.ec", "completado")):
                conn.execute("insert into chat_pedido (asignatura_id,usuario,peticion_id,mensaje,respuesta,estado,"
                             "silabo,creado) values (%s,%s,%s,%s,'r',%s,'{}',now()-interval '1 day')",
                             (aid, quien, uuid4(), f"{estado}-{quien == usuario}-{n}", estado))
        ServicioChat(None).enviar(aid, usuario, uuid4(), "Haz un ajuste", r["id"], r["revision"])
        if usuario == SQL:
            assert orquestador_sql.procesar_uno(conn, cliente_revisor(), perfiles, "w", 360)
        else:
            assert orquestador.procesar_uno(cliente_revisor(), perfiles, "w", 360)
    assert recibidos[0] == recibidos[1]
    historial = json.loads(recibidos[1])[0]
    assert [m["content"] for m in historial if m["role"] == "user"] == [f"completado-True-{n}" for n in range(2, 8)]


def test_crear_asignatura_igual_al_sql(conn, silabo, perfiles):
    """Alta y versión nueva (upsert): cambian versión, agente y sílabo; el id y las demás columnas se conservan."""
    from app.agentes.facultades import cargar_catalogo
    catalogo = cargar_catalogo(RAIZ / "kb/catalogo.yaml")
    pf = silabo.proyecto_formativo.model_copy(update={"version": "9.9"})
    nuevo = silabo.model_copy(update={"facultad": "FACULTAD DE ASTRONOMÍA", "proyecto_formativo": pf})
    filas = []
    for version in (silabo, nuevo):
        datos = dict(silabo=version, catalogo=catalogo, perfiles=perfiles)
        ids = [orquestador_sql.crear_asignatura(conn, dueno=SQL, **datos), orquestador.crear_asignatura(dueno=ORM, **datos)]
        a, b = (conn.execute("select * from asignatura where id=%s", (i,)).fetchone() for i in ids)
        assert (a.pop("dueno"), b.pop("dueno")) == (SQL, ORM)
        propias = {"id", "creado"}
        assert {k: v for k, v in a.items() if k not in propias} == {k: v for k, v in b.items() if k not in propias}
        filas.append(b)
    assert filas[0]["id"] == filas[1]["id"] and filas[0]["creado"] == filas[1]["creado"]
    assert filas[1]["silabo"] == nuevo.model_dump(mode="json") != filas[0]["silabo"]
    assert (filas[0]["agente"], filas[1]["agente"], filas[1]["version_silabo"]) == ("ingenierias", "general", "9.9")


def test_crear_trabajos_retiene_la_asignatura(conn, silabo):
    """FOR SHARE hasta que confirme quien llama: el sílabo no cambia entre la instantánea y el encolado."""
    aid = _asignatura(conn, silabo)
    with transaction.atomic():
        _pedir()(aid, ORM)
        # `no key update` y no `update`: el INSERT de `trabajo` ya toma un KEY SHARE por la FK, que no basta.
        with pytest.raises(psycopg.errors.LockNotAvailable):
            conn.execute("select id from asignatura where id=%s for no key update nowait", (aid,))
        conn.execute("select id from asignatura where id=%s for share nowait", (aid,))  # Compartido: otros la leen.


def test_relojes_y_bloqueos_como_en_el_sql(conn, silabo, perfiles, workers_falsos):
    """`clock_timestamp()` en el cerco y en lo que escribe el coordinador; `now()` en la cola; ningún `lock_timeout`."""
    aid = _asignatura(conn, silabo)
    _pedir()(aid, ORM)
    with CaptureQueriesContext(connection) as consultas:
        assert orquestador.procesar_uno(cliente_revisor(), perfiles, "w", 360)
    sentencias = [c["sql"] for c in consultas.captured_queries]
    bloqueos = [s for s in sentencias if s.startswith("SELECT") and "FOR UPDATE" in s]
    assert bloqueos and all("\"lease_hasta\" > (clock_timestamp())" in s or "\"lease_hasta\" > clock_timestamp()" in s
                            for s in bloqueos)
    cambios = [s for s in sentencias if s.startswith('UPDATE "trabajo"')]
    renovaciones = [s for s in cambios if '"lease_hasta" = (now()' in s]
    assert renovaciones and all('"actualizado" = now()' in s for s in renovaciones)
    assert all("clock_timestamp()" in s.split(" WHERE ")[1] for s in renovaciones if '"lease_version" = (' not in s)
    del_coordinador = [s for s in cambios if s not in renovaciones]
    assert del_coordinador and all('"actualizado" = clock_timestamp()' in s for s in del_coordinador)
    assert not any("lock_timeout" in s for s in sentencias)


# --- Carreras de la cola --------------------------------------------------------------------------------------------

def _en_hilos(n, funcion):
    """Corre `funcion(k)` en `n` hilos que salen juntos, cada uno con su conexión del ORM; la devuelve al terminar."""
    salida = threading.Barrier(n, timeout=20)

    def correr(k):
        try:
            connection.ensure_connection()
            salida.wait()
            return funcion(k)
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=n) as pool:
        return [f.result(timeout=60) for f in [pool.submit(correr, k) for k in range(n)]]


def test_concurrencia_cada_trabajo_se_toma_una_vez_y_el_carril_no_se_comparte(conn):
    asignaturas = [_asignatura(conn) for _ in range(5)]
    esperados = {_trabajo(conn, a, estado="en_cola", worker=None, lease_s=None, version=0, intentos=0)
                 for a in asignaturas for _ in range(5)}
    cerrojo, activos, tomados, choques = threading.Lock(), set(), [], []

    def consumir(k):
        vacias = 0
        while vacias < 200 and len(tomados) < len(esperados):
            t = cola.tomar_siguiente(f"w{k}", 60)
            if t is None:
                vacias += 1
                time.sleep(0.005)
                continue
            vacias = 0
            with cerrojo:
                if t.asignatura_id in activos:
                    choques.append(t.id)
                activos.add(t.asignatura_id)
                tomados.append(t.id)
            cerco = dict(worker_id=f"w{k}", lease_version=t.lease_version)
            assert cola.renovar_lease(t.id, f"w{k}", 60, lease_version=t.lease_version)
            assert cola.registrar_avance(t.id, tokens=(1, 1), **cerco)
            with cerrojo:
                activos.discard(t.asignatura_id)
            assert cola.terminar(t.id, "listo", **cerco)

    _en_hilos(8, consumir)
    assert choques == [] and len(tomados) == len(esperados) and set(tomados) == esperados
    filas = conn.execute("select distinct estado, lease_version, intentos, tokens_entrada, worker_id from trabajo"
                         ).fetchall()
    assert filas == [dict(estado="listo", lease_version=1, intentos=0, tokens_entrada=11, worker_id=None)]


def test_concurrencia_un_lease_vencido_lo_retoma_uno_solo(conn):
    tid = _trabajo(conn, lease_s=-1, version=1, intentos=0)
    tomados = [t for t in _en_hilos(8, lambda k: cola.tomar_siguiente(f"w{k}", 60)) if t is not None]
    assert len(tomados) == 1 and tomados[0].id == tid and tomados[0].lease_version == 2
    # El anterior no renueva, avanza, cierra ni pospone; el nuevo, sí.
    viejo = dict(worker_id="w1", lease_version=1)
    assert not cola.renovar_lease(tid, "w1", 60, lease_version=1)
    assert not cola.registrar_avance(tid, tokens=(1, 1), **viejo)
    assert not cola.terminar(tid, "listo", **viejo) and cola.poner_en_espera(tid, **viejo) is None
    assert cola.renovar_lease(tid, tomados[0].worker_id, 60, lease_version=2)


@pytest.mark.parametrize("operacion", ["renovar", "terminar", "espera", "avance"])
def test_concurrencia_quien_espera_el_bloqueo_relee_el_lease(conn, operacion):
    """El worker viejo espera la fila mientras otro la retoma: al soltarse, ya no es suya y no la toca."""
    tid = _trabajo(conn)
    pid, resultado = [], []

    def viejo():
        try:
            connection.ensure_connection()
            pid.append(connection.connection.info.backend_pid)
            resultado.append(_OPERACIONES[operacion](cola, (), tid, dict(worker_id="w1", lease_version=3)))
        finally:
            connection.close()

    hilo = threading.Thread(target=viejo, daemon=True)
    with conn.transaction():
        conn.execute("update trabajo set worker_id='w2', lease_version=4 where id=%s", (tid,))
        hilo.start()
        limite = time.monotonic() + 10
        while time.monotonic() < limite and not (pid and conn.execute(
                "select 1 from pg_stat_activity where pid=%s and wait_event_type='Lock'", (pid[0],)).fetchone()):
            time.sleep(0.01)
        assert time.monotonic() < limite, "no esperó el bloqueo"
    hilo.join(10)
    assert resultado == [False]
    f = conn.execute("select estado, worker_id, lease_version, tokens_entrada from trabajo where id=%s", (tid,)).fetchone()
    assert f == dict(estado="generando", worker_id="w2", lease_version=4, tokens_entrada=10)


def test_el_lease_se_juzga_con_la_hora_real(conn):
    """Dentro de una transacción larga `now()` queda quieto: un lease vencido mientras tanto ya no vale."""
    tid = _trabajo(conn, lease_s=0.6)
    with transaction.atomic():
        cola.filas("select now()")
        time.sleep(0.8)
        assert not cola.renovar_lease(tid, "w1", 60, lease_version=3)
        assert not cola.terminar(tid, "listo", worker_id="w1", lease_version=3)
        assert cola.poner_en_espera(tid, worker_id="w1", lease_version=3) is None


# --- Transacciones: todo o nada ---------------------------------------------------------------------------------------

def test_el_cierre_del_coordinador_es_atomico(conn, silabo, perfiles, workers_falsos, monkeypatch):
    """Si falla el último mensaje, tampoco queda el recurso: el trabajo termina en «error», sin publicar."""
    guardar = coordinador_orm.guardar

    def falla_al_cerrar(mensaje):
        if isinstance(mensaje, mensajes.Cierre):
            raise RuntimeError("fallo al cerrar")
        guardar(mensaje)

    monkeypatch.setattr(coordinador_orm, "guardar", falla_al_cerrar)
    aid = _asignatura(conn, silabo)
    _pedir()(aid, ORM)
    assert orquestador.procesar_uno(cliente_revisor(), perfiles, "w", 360)
    huella = _huella(conn, aid, ORM)
    assert huella["recurso"] == [] and huella["trabajo"][0]["estado"] == "error"


@pytest.mark.parametrize("caso", ["ajustar", "generar", "sin_ia"])
def test_la_publicacion_del_chat_es_atomica(conn, silabo, perfiles, workers_falsos, monkeypatch, caso):
    """Si al cerrar el lease ya no es suyo, se deshacen la edición, los trabajos creados y el pedido."""
    aid, _ = _chat(conn, silabo, perfiles, monkeypatch, caso, ORM)
    antes = _huella(conn, aid, ORM)
    monkeypatch.setattr(ejecutor, "terminar", lambda *a, **k: False)
    assert orquestador.procesar_uno(cliente_revisor(), perfiles, "w", 360)  # LeasePerdido: se abandona.
    despues = _huella(conn, aid, ORM)
    assert despues["recurso"] == antes["recurso"] and despues["recurso_edicion"] == []
    assert len(despues["trabajo"]) == 2 and despues["trabajo"][1]["estado"] == "generando"
    assert despues["chat_pedido"][0]["estado"] == "procesando"


def test_el_ejecutor_del_chat_retiene_sus_filas_y_no_pone_lock_timeout(conn, silabo, perfiles, workers_falsos,
                                                                      monkeypatch):
    """Cada paso retiene el trabajo, la asignatura y el recurso. El worker espera el permiso sin límite, como antes:
    el `lock_timeout` es solo de las solicitudes HTTP."""
    _chat(conn, silabo, perfiles, monkeypatch, "ajustar", ORM)
    vistos, original = [], ejecutor._seleccion

    def seleccion(p):
        assert connection.in_atomic_block
        vistos.append(cola.filas("select current_setting('lock_timeout') v")[0]["v"])
        salida = original(p)
        for tabla, fila in (("trabajo", p["trabajo_id"]), ("asignatura", p["asignatura_id"]), ("recurso", p["recurso_id"])):
            with pytest.raises(psycopg.errors.LockNotAvailable):
                conn.execute(f"select id from {tabla} where id=%s for update nowait", (fila,))  # noqa: S608
        return salida

    monkeypatch.setattr(ejecutor, "_seleccion", seleccion)
    assert orquestador.procesar_uno(cliente_revisor(), perfiles, "w", 360)
    assert len(vistos) == 3 and set(vistos) == {"0"}


# --- Conexiones -------------------------------------------------------------------------------------------------------

def _en_uso() -> int:
    estadisticas = connections["default"].pool.get_stats()
    return estadisticas["pool_size"] - estadisticas["pool_available"]


def test_un_trabajo_ocupa_un_solo_cupo_y_lo_devuelve(conn, silabo, perfiles, workers_falsos, monkeypatch):
    import worker
    monkeypatch.setattr("app.db.conexion.conectar", lambda *a, **k: pytest.fail("no debe pedir el puente"))
    _pedir()(_asignatura(conn, silabo), ORM)
    connection.close()
    base, durante, sano = _en_uso(), [], cliente_revisor()
    completar = sano.completar

    def midiendo(*a, **k):
        durante.append((_en_uso() - base, connection.in_atomic_block))
        return completar(*a, **k)

    sano.completar = midiendo
    assert worker.trabajar_uno(Ajustes(**CONFIG), sano, perfiles, "w")
    assert durante and set(durante) == {(1, False)}  # Un cupo, y sin transacción abierta mientras responde la IA.
    assert connection.connection is None and _en_uso() == base
    assert not worker.trabajar_uno(Ajustes(**CONFIG), sano, perfiles, "w")  # En reposo también la devuelve.
    assert connection.connection is None and _en_uso() == base


def test_las_imagenes_se_guardan_con_la_conexion_del_trabajo(conn, monkeypatch):
    from app.agentes.workers import clase
    from app.herramientas.imagenes import Imagen
    from tests.prueba_imagenes import PNG
    imagen = Imagen(PNG, "image/png", "Ana", "Licencia Pexels", "Pexels", "")
    monkeypatch.setattr("app.config.ajustes", lambda: Ajustes(imagenes_activas=True, **CONFIG))
    monkeypatch.setattr("app.herramientas.imagenes.crear_buscador", lambda **k: lambda consulta, usadas: imagen)
    connection.ensure_connection()
    base = _en_uso()
    datos = clase.con_imagenes({"diapositivas": [{"imagen_busqueda": "data"}] * 2}, None)
    assert [d["imagen"] for d in datos["diapositivas"]] == [imagen.credito()] * 2
    assert _en_uso() == base
    assert conn.execute("select count(*) n from imagen").fetchone()["n"] == 1  # Confirmada: la ve otra conexión.


@pytest.fixture
def cortar(conn):
    """Termina el backend de la conexión del ORM de este hilo, como un reinicio de PostgreSQL.

    Al acabar sanea el pool, para no dejar conexiones muertas en reposo.
    """
    yield lambda: conn.execute("select pg_terminate_backend(%s, 5000)", (connection.connection.info.backend_pid,))
    connection.close()
    connections["default"].pool.check()


@pytest.mark.parametrize("momento", ["entre_transacciones", "dentro_de_una"])
def test_un_corte_de_la_base_no_cierra_el_trabajo(conn, silabo, perfiles, workers_falsos, monkeypatch, cortar,
                                                  momento):
    """El trabajo conserva su lease y otro worker lo retoma al vencer; no queda en «error» por reconectar."""
    import worker
    aid = _asignatura(conn, silabo)
    _pedir()(aid, ORM)
    cliente, guardar, cortes = cliente_revisor(), coordinador_orm.guardar, []
    completar = cliente.completar

    def cortando(*a, **k):
        if momento == "entre_transacciones" and not cortes:
            cortes.append(1)
            cortar()
        return completar(*a, **k)

    def guardar_cortando(mensaje):
        if momento == "dentro_de_una" and not cortes and isinstance(mensaje, mensajes.EntregaLote):
            cortes.append(1)
            cortar()
        guardar(mensaje)

    cliente.completar = cortando
    monkeypatch.setattr(coordinador_orm, "guardar", guardar_cortando)
    config = Ajustes(**CONFIG)
    with pytest.raises(django.db.Error):  # `consumir` lo registra y sigue con el siguiente ciclo.
        worker.trabajar_uno(config, cliente, perfiles, "w1")
    assert cortes
    f = conn.execute("select estado,error,worker_id,intentos,lease_hasta>now() vigente from trabajo").fetchone()
    assert f["error"] is None and f["estado"] in cola.ACTIVOS
    assert (f["worker_id"], f["intentos"], f["vigente"]) == ("w1", 0, True)

    conn.execute("update trabajo set lease_hasta=now()-interval '1 s'")
    assert worker.trabajar_uno(config, cliente, perfiles, "w2")  # La conexión rota no se quedó con el hilo.
    f = conn.execute("select estado,intentos from trabajo").fetchone()
    assert f == dict(estado="listo", intentos=1)
    assert conn.execute("select count(*) n from recurso").fetchone()["n"] == 1


def test_el_worker_suelta_la_conexion_anterior_antes_de_tomar(conn, perfiles, monkeypatch):
    """El trabajo nunca empieza con una conexión heredada del hilo, que podría estar rota."""
    import worker
    al_empezar = []
    monkeypatch.setattr(worker, "procesar_uno", lambda *a, **k: al_empezar.append(connection.connection) or False)
    connection.ensure_connection()
    assert worker.trabajar_uno(Ajustes(**CONFIG), cliente_revisor(), perfiles, "w") is False
    assert al_empezar == [None]


def test_un_corte_no_marca_error_en_la_clasificacion(conn, datos, cortar):
    silabo = _con_sin_rotulo(datos)
    aid = _asignatura(conn, silabo)
    assert solicitar_clasificacion(aid, "ingenierias", silabo) == "en_curso"

    def responder(mensajes_):
        cortar()
        return _responder()(mensajes_)

    with pytest.raises(django.db.Error):
        orquestador.procesar_uno(ClienteSimulado({"clasificador": responder}), {}, "w1", 360)
    connection.close()
    assert conn.execute("select estado from clasificacion_silabo").fetchone()["estado"] == "en_curso"
    assert conn.execute("select estado,error from trabajo").fetchone() == dict(estado="generando", error=None)


# --- Recuperaciones agotadas (m-5 de la 12e) ----------------------------------------------------------------------------

def test_recuperaciones_agotadas_cierran_la_clasificacion_y_se_puede_pedir_otra(conn, datos):
    silabo = _con_sin_rotulo(datos)
    aid = _asignatura(conn, silabo)
    solicitar_clasificacion(aid, "ingenierias", silabo)
    conn.execute("update trabajo set intentos=5")
    assert orquestador.procesar_uno(ClienteSimulado({}), {}, "w", 360)
    assert conn.execute("select estado from trabajo").fetchone()["estado"] == "error"
    assert conn.execute("select estado from clasificacion_silabo").fetchone()["estado"] == "error"
    # Antes quedaba «en_curso» y ya nadie la volvía a encolar.
    assert solicitar_clasificacion(aid, "ingenierias", silabo) == "en_curso"
    assert conn.execute("select count(*) n from trabajo where estado='en_cola'").fetchone()["n"] == 1


@pytest.mark.parametrize("estado,esperado", [("en_cola", "error"), ("procesando", "error"), ("completado", "completado")])
def test_recuperaciones_agotadas_cierran_el_pedido_de_chat(conn, silabo, estado, esperado):
    aid = _asignatura(conn, silabo)
    ServicioChat(None).enviar(aid, ORM, uuid4(), "Haz un ajuste")
    conn.execute("update trabajo set intentos=5")
    conn.execute("update chat_pedido set estado=%s", (estado,))
    antes = ServicioChat(None).listar(aid, ORM)["pedidos"][0]
    assert orquestador.procesar_uno(ClienteSimulado({}), {}, "w", 360)
    assert conn.execute("select estado from trabajo").fetchone()["estado"] == "error"
    pedido = conn.execute("select estado,respuesta from chat_pedido").fetchone()
    assert pedido["estado"] == esperado
    if esperado == "error":  # El mismo texto que ya veía el docente.
        assert pedido["respuesta"] == ServicioChat(None).listar(aid, ORM)["pedidos"][0]["respuesta"]
        assert "volver a intentarlo" in pedido["respuesta"]
    else:
        assert ServicioChat(None).listar(aid, ORM)["pedidos"][0] == antes


def test_recuperaciones_agotadas_no_tocan_un_trabajo_que_otro_retomo(conn, datos, monkeypatch):
    silabo = _con_sin_rotulo(datos)
    aid = _asignatura(conn, silabo)
    solicitar_clasificacion(aid, "ingenierias", silabo)
    conn.execute("update trabajo set intentos=5")
    tomar = orquestador.tomar_siguiente

    def tomar_y_perder(*a):
        trabajo = tomar(*a)
        conn.execute("update trabajo set lease_version=lease_version+1, worker_id='otro'")
        return trabajo

    monkeypatch.setattr(orquestador, "tomar_siguiente", tomar_y_perder)
    assert orquestador.procesar_uno(ClienteSimulado({}), {}, "w", 360)
    assert conn.execute("select estado from trabajo").fetchone()["estado"] == "generando"
    assert conn.execute("select estado from clasificacion_silabo").fetchone()["estado"] == "en_curso"


def test_conexion_perdida_distingue_el_corte_del_error_de_sentencia(conn, cortar):
    def error_de(sql):
        with pytest.raises(django.db.Error) as e, transaction.atomic():
            cola.filas(sql)
        return e.value

    assert not conexion_perdida(error_de("select 1/0"))
    assert not conexion_perdida(error_de("set local statement_timeout to 20; select pg_sleep(1)"))
    assert not conexion_perdida(ValueError("otro")) and not conexion_perdida(django.db.OperationalError("sin causa"))
    connection.ensure_connection()
    cortar()
    assert conexion_perdida(error_de("select 1"))
    assert conexion_perdida(psycopg.OperationalError("the connection is closed"))


# --- Chat: `lock_timeout` y candado consultivo (m-3 de la 12c) -------------------------------------------------------

def test_enviar_lleva_lock_timeout_y_candado_por_usuario(conn, silabo, monkeypatch):
    from app.chat import servicio
    aid = _asignatura(conn, silabo)
    vistos, original = [], servicio._pendientes

    def pendientes(usuario):
        vistos.append((cola.filas("select current_setting('lock_timeout') v")[0]["v"],
                       *(conn.execute("select pg_try_advisory_xact_lock(hashtextextended(%s, 4242)) v",
                                      (u,)).fetchone()["v"] for u in (usuario, "otro@uti.edu.ec"))))
        return original(usuario)

    monkeypatch.setattr(servicio, "_pendientes", pendientes)
    ServicioChat(None).enviar(aid, ORM, uuid4(), "Haz un ajuste")
    assert vistos == [("2s", False, True)]  # 2 s, su candado tomado y el de otro docente libre.
    assert conn.execute("select pg_try_advisory_xact_lock(hashtextextended(%s, 4242)) v", (ORM,)).fetchone()["v"]


def test_enviar_no_espera_sin_limite_una_asignatura_bloqueada(conn, silabo):
    aid = _asignatura(conn, silabo)
    resultado = []

    def enviar():
        inicio = time.monotonic()
        try:
            ServicioChat(None).enviar(aid, ORM, uuid4(), "Haz un ajuste")
        except Exception as error:  # noqa: BLE001 - se examina abajo
            resultado.append((error, time.monotonic() - inicio))
        finally:
            connection.close()

    hilo = threading.Thread(target=enviar, daemon=True)
    with conn.transaction():
        conn.execute("select id from asignatura where id=%s for update", (aid,))
        hilo.start()
        hilo.join(8)
        colgado = hilo.is_alive()
    hilo.join(8)
    assert not colgado and len(resultado) == 1
    error, segundos = resultado[0]
    assert isinstance(error, psycopg.errors.LockNotAvailable) and 1.5 < segundos < 6


def test_concurrencia_enviar_no_pasa_la_cuota(conn, silabo, monkeypatch):
    """Seis envíos a la vez del mismo docente, en asignaturas distintas: el candado deja pasar solo tres."""
    from app.chat import servicio
    asignaturas = [_asignatura(conn, silabo, codigo=f"PF-{k}") for k in range(6)]
    original = servicio._pendientes

    def lento(usuario):
        n = original(usuario)
        time.sleep(0.1)  # Sin el candado, los seis cuentan antes de que nadie confirme.
        return n

    monkeypatch.setattr(servicio, "_pendientes", lento)

    def enviar(k):
        try:
            return ServicioChat(None).enviar(asignaturas[k], ORM, uuid4(), "Haz un ajuste")["estado"]
        except ErrorDominio as error:
            return error.codigo

    assert sorted(map(str, _en_hilos(6, enviar))) == ["429"] * 3 + ["en_cola"] * 3
    assert conn.execute("select count(*) n from chat_pedido").fetchone()["n"] == 3
