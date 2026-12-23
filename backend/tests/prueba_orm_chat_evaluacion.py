"""Las consultas ORM de la Tarea 12c frente a su SQL original: mismas filas sobre el mismo escenario.

- `evaluacion.servicio`: la lectura de `clasificacion_silabo`, `solicitar_clasificacion` (FOR UPDATE, encolado y
  upsert), `pesos_confirmados`, `guardar_pesos` (upsert) y `borrar_pesos`;
- `cola.encolar`;
- `chat.servicio`: el historial y el pedido (`p.*` + `t.estado` con INNER JOIN), las dos cuotas y el INSERT
  `returning *` de `enviar`.

El SQL de referencia es el literal que reemplazan (copiado de `b9a1971`; `encolar_sql`, de `99719a9`).
"""
from uuid import uuid4

import pytest
from django.db import transaction
from psycopg.types.json import Jsonb

from app.chat.servicio import ServicioChat, _historial, _pedido, _pendientes, _recientes
from app.cola.trabajos import Ambito, encolar
from app.evaluacion.norma import norma_de
from app.evaluacion.servicio import (HERRAMIENTA, _clasificacion, _lectura_incompleta, borrar_pesos, guardar_pesos,
                                     huella, pesos_confirmados, sin_rotulo, solicitar_clasificacion)
from app.silabo.modelo import SilaboUTI
from tests.datos.sql_99719a9.trabajos import encolar as encolar_sql

DUENO = "docente@uti.edu.ec"
OTRO = "otro@uti.edu.ec"
# Columnas que dependen de la fila (identidad, asignatura, hora de inserción): todo lo demás debe coincidir.
_PROPIAS = {"id", "asignatura_id", "trabajo_id", "creado", "actualizado", "disponible_desde", "orden", "peticion_id"}


def _asignatura(conn, silabo, dueno=DUENO, codigo="PF-12C"):
    return conn.execute("insert into asignatura (dueno, codigo_pf, version_silabo, agente, silabo) "
                        "values (%s, %s, 'v1', 'general', %s) returning id",
                        (dueno, codigo, Jsonb(silabo.model_dump(mode="json")))).fetchone()["id"]


def _sin_propias(fila):
    return {k: v for k, v in fila.items() if k not in _PROPIAS}


def _con_sin_rotulo(datos):
    sesion = datos["momentos"][0]["sesiones"][0]
    sesion["docente"]["texto"] = "Mesa redonda con invitados del sector productivo."
    sesion["autonomo"]["texto"] = "Bitácora reflexiva sobre la experiencia con el dataset del caso."
    return SilaboUTI.model_validate(datos)


# --- evaluacion.servicio ---------------------------------------------------------------------------------------

def _solicitar_sql(conn, asignatura_id, agente, silabo):
    """`solicitar_clasificacion` tal como era sobre el puente (b9a1971)."""
    faltan = sin_rotulo(silabo, norma_de(silabo.proyecto_formativo.modalidad))
    if not faltan:
        return "no_necesaria"
    h = huella(silabo)
    with conn.transaction():
        fila = conn.execute("select estado, tipos from clasificacion_silabo where asignatura_id=%s and huella=%s for update",
                            (asignatura_id, h)).fetchone()
        if fila is not None and (fila["estado"] == "en_curso" or (
                fila["estado"] == "lista" and not _lectura_incompleta(silabo, faltan, fila["tipos"]))):
            return fila["estado"]
        trabajo_id = encolar_sql(conn, asignatura_id=asignatura_id, agente=agente, ambito=Ambito("asignatura", "asignatura"),
                                 herramienta=HERRAMIENTA, parametros={"silabo": silabo.model_dump(mode="json"), "huella": h},
                                 tipo="clasificacion")
        conn.execute(
            "insert into clasificacion_silabo (asignatura_id, huella, estado, trabajo_id) values (%s,%s,'en_curso',%s) "
            "on conflict (asignatura_id, huella) do update set estado='en_curso', trabajo_id=excluded.trabajo_id, "
            "actualizado=now()", (asignatura_id, h, trabajo_id))
    return "en_curso"


def _clasificacion_fila(conn, aid):
    return conn.execute("select * from clasificacion_silabo where asignatura_id=%s", (aid,)).fetchone()


def _trabajos(conn, aid):
    return [_sin_propias(f) for f in conn.execute("select * from trabajo where asignatura_id=%s order by creado, id",
                                                  (aid,)).fetchall()]


@pytest.mark.parametrize("previo", [None, "error", "en_curso", "lista", "lista_incompleta"])
def test_solicitar_clasificacion_igual_al_sql(conn, datos, previo):
    silabo = _con_sin_rotulo(datos)
    h = huella(silabo)
    sql_aid, orm_aid = _asignatura(conn, silabo), _asignatura(conn, silabo, OTRO)
    faltan = sin_rotulo(silabo, norma_de(silabo.proyecto_formativo.modalidad))
    for aid in (sql_aid, orm_aid):
        if previo is not None:
            estado = "lista" if previo.startswith("lista") else previo
            tipos = {k: "avance" for k in faltan}
            if previo == "lista_incompleta":
                tipos.pop(next(iter(tipos)))  # Solo cuenta en posgrado: en grado sigue «lista».
            conn.execute("insert into clasificacion_silabo (asignatura_id,huella,estado,tipos,creado,actualizado) "
                         "values (%s,%s,%s,%s,'2020-01-01','2020-01-01')", (aid, h, estado, Jsonb(tipos)))

    sql = _solicitar_sql(conn, sql_aid, "general", silabo)
    orm = solicitar_clasificacion(orm_aid, "general", silabo)
    assert orm == sql
    assert _trabajos(conn, orm_aid) == _trabajos(conn, sql_aid)
    f_sql, f_orm = _clasificacion_fila(conn, sql_aid), _clasificacion_fila(conn, orm_aid)
    assert _sin_propias(f_orm) == _sin_propias(f_sql)
    assert (f_orm["trabajo_id"] is None) == (f_sql["trabajo_id"] is None)
    if f_orm["trabajo_id"] is not None:  # Apunta al trabajo que encoló, de su asignatura.
        assert conn.execute("select asignatura_id from trabajo where id=%s",
                            (f_orm["trabajo_id"],)).fetchone()["asignatura_id"] == orm_aid
    # `creado` se conserva y `actualizado` avanza (now()) solo si se encoló, en los dos.
    for fila in (f_sql, f_orm):
        assert (fila["creado"].year == 2020) == (previo is not None)
        assert (fila["actualizado"].year == 2020) == (sql != "en_curso" or previo == "en_curso")
    # La lectura de `plan_actividades` (sin FOR UPDATE) y la de `solicitar_clasificacion` (con FOR UPDATE).
    for aid in (sql_aid, orm_aid, uuid4()):
        esperado = conn.execute("select estado, tipos from clasificacion_silabo where asignatura_id=%s and huella=%s",
                                (aid, h)).fetchone()
        assert _clasificacion(aid, h) == esperado
        with transaction.atomic():
            assert _clasificacion(aid, h, bloquear=True) == esperado


def test_solicitar_clasificacion_retiene_el_for_update(conn, datos):
    """El FOR UPDATE de `clasificacion_silabo` sigue en la transacción: otro no la toma hasta que termina."""
    import psycopg

    silabo = _con_sin_rotulo(datos)
    aid = _asignatura(conn, silabo)
    conn.execute("insert into clasificacion_silabo (asignatura_id,huella,estado) values (%s,%s,'error')",
                 (aid, huella(silabo)))
    with transaction.atomic():
        _clasificacion(aid, huella(silabo), bloquear=True)
        with pytest.raises(psycopg.errors.LockNotAvailable):
            conn.execute("select 1 from clasificacion_silabo where asignatura_id=%s for update nowait", (aid,))


def test_encolar_orm_igual_al_sql(conn, silabo):
    sql_aid, orm_aid = _asignatura(conn, silabo), _asignatura(conn, silabo, OTRO)
    pedido = dict(agente="general", ambito=Ambito("asignatura", "asignatura"), herramienta="chat",
                  parametros={"pedido_id": "x", "anidado": {"a": [1, 2]}}, tipo="chat")
    sql = encolar_sql(conn, asignatura_id=sql_aid, **pedido)
    with transaction.atomic():
        orm = encolar(asignatura_id=orm_aid, **pedido)
    assert _trabajos(conn, orm_aid) == _trabajos(conn, sql_aid)
    assert {sql, orm} == {f["id"] for f in conn.execute("select id from trabajo").fetchall()}
    # Sin `tipo`, «generacion», como el DEFAULT de `encolar`.
    sin_tipo = {k: v for k, v in pedido.items() if k != "tipo"}
    encolar_sql(conn, asignatura_id=sql_aid, **sin_tipo)
    encolar(asignatura_id=orm_aid, **sin_tipo)
    assert _trabajos(conn, orm_aid) == _trabajos(conn, sql_aid)


def _pesos_sql(conn, aid, h):
    fila = conn.execute("select pesos, confirmado_por, confirmado_en from pesos_docente "
                        "where asignatura_id=%s and huella=%s", (aid, h)).fetchone()
    otra = conn.execute("select 1 from pesos_docente where asignatura_id=%s and huella<>%s limit 1", (aid, h)).fetchone()
    return fila, fila is None and otra is not None


_GUARDAR_SQL = ("insert into pesos_docente (asignatura_id, huella, pesos, confirmado_por) values (%s,%s,%s,%s) "
                "on conflict (asignatura_id, huella) do update set pesos=excluded.pesos, "
                "confirmado_por=excluded.confirmado_por, confirmado_en=now()")


def test_pesos_igual_al_sql(conn, silabo):
    sql_aid, orm_aid = _asignatura(conn, silabo), _asignatura(conn, silabo, OTRO)
    a, b, c = "a" * 64, "b" * 64, "c" * 64
    pesos = {"M1-S1/autonomo": 7.5, "M1-S2/practico": 2.5}

    # Alta (INSERT) y luego cambio (ON CONFLICT … DO UPDATE) con `confirmado_en` viejo: avanza a now().
    for aid in (sql_aid, orm_aid):
        conn.execute("insert into pesos_docente (asignatura_id,huella,pesos,confirmado_por,confirmado_en) "
                     "values (%s,%s,'{}','antes@uti.edu.ec','2020-01-01')", (aid, b))
    conn.execute(_GUARDAR_SQL, (sql_aid, a, Jsonb(pesos), DUENO))
    guardar_pesos(orm_aid, a, pesos, DUENO)
    conn.execute(_GUARDAR_SQL, (sql_aid, b, Jsonb(pesos), DUENO))
    guardar_pesos(orm_aid, b, pesos, DUENO)

    filas = {aid: conn.execute("select huella,pesos,confirmado_por,confirmado_en from pesos_docente "
                               "where asignatura_id=%s order by huella", (aid,)).fetchall() for aid in (sql_aid, orm_aid)}
    assert [{k: v for k, v in f.items() if k != "confirmado_en"} for f in filas[orm_aid]] == \
        [{k: v for k, v in f.items() if k != "confirmado_en"} for f in filas[sql_aid]]
    assert all(f["confirmado_en"].year != 2020 for aid in filas for f in filas[aid])

    # Lectura: esta huella, otra huella con pesos (desactualizados) y una asignatura sin pesos.
    for aid in (sql_aid, orm_aid, uuid4()):
        for h in (a, c):
            assert pesos_confirmados(aid, h) == _pesos_sql(conn, aid, h)
    assert pesos_confirmados(orm_aid, c) == (None, True)

    # Borrado: solo la huella pedida.
    conn.execute("delete from pesos_docente where asignatura_id=%s and huella=%s", (sql_aid, a))
    borrar_pesos(orm_aid, a)
    restantes = {aid: [f["huella"] for f in conn.execute("select huella from pesos_docente where asignatura_id=%s",
                                                         (aid,)).fetchall()] for aid in (sql_aid, orm_aid)}
    assert restantes[orm_aid] == restantes[sql_aid] == [b]


# --- chat.servicio ---------------------------------------------------------------------------------------------

_PEDIDOS_SQL = ("select p.*,t.estado estado_trabajo from chat_pedido p join trabajo t on t.id=p.trabajo_id "
                "where p.asignatura_id=%s and p.usuario=%s and (%s::bigint is null or orden<%s) "
                "order by orden desc limit %s")
_PEDIDO_SQL = ("select p.*,t.estado estado_trabajo from chat_pedido p join trabajo t on t.id=p.trabajo_id "
               "where p.id=%s and p.asignatura_id=%s and p.usuario=%s")
_PENDIENTES_SQL = ("select count(*) n from chat_pedido p join trabajo t on t.id=p.trabajo_id "
                   "where p.usuario=%s and t.estado in ('en_cola','en_espera','generando','verificando','revisando')")
_RECIENTES_SQL = "select count(*) n from chat_pedido where usuario=%s and creado > now()-interval '1 hour'"


_ACTIVOS = ("generando", "verificando", "revisando")


def _pedido_sembrado(conn, aid, usuario, estado_trabajo, creado="now()", *, con_trabajo=True, silabo=None):
    tid = None
    if con_trabajo:
        # `trabajo_carril` admite un solo trabajo activo por asignatura: cada activo va en una asignatura propia
        # (la FK de `chat_pedido.trabajo_id` es solo a `trabajo(id)`, así que el JOIN no lo nota).
        dueno = _asignatura(conn, silabo, f"carril-{uuid4().hex[:8]}@uti.edu.ec") if estado_trabajo in _ACTIVOS else aid
        tid = conn.execute("insert into trabajo (asignatura_id,agente,ambito_tipo,ambito_id,herramienta,estado,tipo) "
                           "values (%s,'general','asignatura','asignatura','chat',%s,'chat') returning id",
                           (dueno, estado_trabajo)).fetchone()["id"]
    return conn.execute(f"insert into chat_pedido (asignatura_id,usuario,peticion_id,mensaje,silabo,trabajo_id,creado) "  # noqa: S608
                        f"values (%s,%s,%s,'Ajusta algo','{{}}',%s,{creado}) returning id",
                        (aid, usuario, uuid4(), tid)).fetchone()["id"]


def test_historial_pedido_y_cuotas_igual_al_sql(conn, silabo):
    aid, otra = _asignatura(conn, silabo), _asignatura(conn, silabo, OTRO)
    ids = []
    for estado, creado in (("en_cola", "now()"), ("error", "now()-interval '59 minutes'"),
                           ("generando", "now()-interval '61 minutes'"), ("listo", "now()-interval '2 hours'"),
                           ("revisando", "now()"), ("en_espera", "now()-interval '30 minutes'")):
        ids.append(_pedido_sembrado(conn, aid, DUENO, estado, creado, silabo=silabo))
    sin_trabajo = _pedido_sembrado(conn, aid, DUENO, None, con_trabajo=False)  # El INNER JOIN lo deja fuera.
    ajenos = [_pedido_sembrado(conn, otra, DUENO, "en_cola"),  # Otra asignatura, el mismo usuario.
              _pedido_sembrado(conn, aid, OTRO, "verificando", "now()-interval '10 minutes'", silabo=silabo)]
    ordenes = [f["orden"] for f in conn.execute("select orden from chat_pedido where asignatura_id=%s and usuario=%s "
                                                "order by orden", (aid, DUENO)).fetchall()]

    for limite, antes in ((21, None), (3, None), (2, ordenes[3]), (50, ordenes[0]), (1, ordenes[-1] + 1)):
        orm = _historial(aid, DUENO, limite, antes)
        sql = conn.execute(_PEDIDOS_SQL, (aid, DUENO, antes, antes, limite)).fetchall()
        assert orm == sql
        assert all(list(o) == list(s) for o, s in zip(orm, sql))  # También el orden de las claves.
    assert sin_trabajo not in {f["id"] for f in _historial(aid, DUENO, 50, None)}

    for pedido, usuario, asignatura in ((ids[1], DUENO, aid), (sin_trabajo, DUENO, aid), (ajenos[0], DUENO, aid),
                                        (ajenos[1], OTRO, aid), (ajenos[1], DUENO, aid), (uuid4(), DUENO, aid)):
        assert _pedido(asignatura, usuario, pedido) == conn.execute(_PEDIDO_SQL, (pedido, asignatura, usuario)).fetchone()
    assert _pedido(aid, DUENO, ids[1]) is not None and _pedido(aid, DUENO, sin_trabajo) is None

    for usuario in (DUENO, OTRO, "nadie@uti.edu.ec"):
        assert _pendientes(usuario) == conn.execute(_PENDIENTES_SQL, (usuario,)).fetchone()["n"]
        assert _recientes(usuario) == conn.execute(_RECIENTES_SQL, (usuario,)).fetchone()["n"]
    assert (_pendientes(DUENO), _recientes(DUENO)) == (5, 6)  # Sin «listo» ni «error»; sin los de más de 1 hora.


def test_enviar_inserta_la_misma_fila_que_el_sql(conn, silabo):
    sql_aid, orm_aid = _asignatura(conn, silabo), _asignatura(conn, silabo, codigo="PF-12C-ORM")
    sql_fila = conn.execute("select * from asignatura where id=%s", (sql_aid,)).fetchone()
    accion = {"accion": "ajustar_recurso", "items": ["x"], "rutas": [], "instrucciones": "Más breve"}
    for entrada in (None, accion):
        peticion = uuid4()
        # El cuerpo de `enviar` sobre el puente (b9a1971), sin recurso.
        with conn.transaction():
            fila = conn.execute(
                "insert into chat_pedido (asignatura_id,usuario,peticion_id,mensaje,recurso_id,revision,accion,"
                "entrada_accion,silabo) values (%s,%s,%s,%s,%s,%s,%s,%s,%s) returning *",
                (sql_aid, OTRO, peticion, "Haz más precisa la pregunta 1", None, None,
                 Jsonb(entrada) if entrada else None, Jsonb(entrada) if entrada else None,
                 Jsonb(sql_fila["silabo"]))).fetchone()
            tid = encolar_sql(conn, asignatura_id=sql_aid, agente=sql_fila["agente"], ambito=Ambito("asignatura", "asignatura"),
                              herramienta="chat", tipo="chat", parametros={"pedido_id": str(fila["id"])})
            conn.execute("update chat_pedido set trabajo_id=%s where id=%s", (tid, fila["id"]))

        publico = ServicioChat(None).enviar(orm_aid, DUENO, peticion, "Haz más precisa la pregunta 1", accion=entrada)
        # `returning *` frente a la fila que entrega el ORM: el público sale de las mismas columnas.
        orm_fila = conn.execute("select * from chat_pedido where id=%s", (publico["id"],)).fetchone()
        assert publico == {k: orm_fila[k] for k in publico}
        assert publico.keys() == {k for k in ('id', 'orden', 'mensaje', 'estado', 'respuesta', 'recurso_id',
                                              'revision_resultado', 'trabajos', 'creado')}
        # La referencia va a nombre de OTRO para no sumar a la cuota de pendientes del docente.
        sql_fila_pedido = conn.execute("select * from chat_pedido where id=%s", (fila["id"],)).fetchone()
        assert orm_fila["usuario"] == DUENO
        assert {**_sin_propias(orm_fila), "usuario": None} == {**_sin_propias(sql_fila_pedido), "usuario": None}
        assert orm_fila["trabajo_id"] is not None
        sql_t, orm_t = (conn.execute("select * from trabajo where id=(select trabajo_id from chat_pedido where id=%s)",
                                     (p,)).fetchone() for p in (fila["id"], publico["id"]))
        assert orm_t["parametros"] == {"pedido_id": str(publico["id"])}
        assert {k: v for k, v in _sin_propias(orm_t).items() if k != "parametros"} == \
            {k: v for k, v in _sin_propias(sql_t).items() if k != "parametros"}
        # La misma petición vuelve el mismo pedido sin insertar otro (deduplicación por `select *`).
        assert ServicioChat(None).enviar(orm_aid, DUENO, peticion, "Haz más precisa la pregunta 1",
                                         accion=entrada) == publico
    assert conn.execute("select count(*) n from chat_pedido where asignatura_id=%s", (orm_aid,)).fetchone()["n"] == 2
