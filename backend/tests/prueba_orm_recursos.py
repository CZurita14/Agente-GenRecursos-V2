"""Las copias ORM de la Tarea 12b frente a su SQL: mismas filas sobre el mismo escenario.

- `_crear_trabajos` (copia de `orquestador.crear_trabajos` + `cola.encolar`, TEMPORAL 12e);
- `material_momento_orm` frente a `material_momento(conn)`;
- `_generar_sin_ia_orm` frente a `ServicioRecursos._generar_sin_ia(conn)` (TEMPORAL 12c);
- `_recurso_orm` y `como_fila` frente a `_recurso(conn)` y `select *`;
- `trabajos` y `listar` frente al SQL literal que reemplazan.
"""
from pathlib import Path

import pytest
from django.db import transaction
from psycopg.types.json import Jsonb

from app.agentes.facultades import cargar_catalogo, cargar_perfiles
from app.agentes.orquestador import SolicitudGeneracion, crear_asignatura, crear_trabajos
from app.asignaturas.servicio import como_fila
from app.cola.trabajos import Ambito
from app.momentos.contexto import material_momento, material_momento_orm
from app.nucleo.models import Asignatura
from app.recursos.servicio import (ServicioRecursos, _crear_trabajos, _generar_sin_ia_orm, _recurso,
                                   _recurso_orm)

RAIZ = Path(__file__).resolve().parents[2]
DUENO = "docente@uti.edu.ec"
# Columnas que dependen de la fila (identidad, asignatura, hora de inserción): todo lo demás debe coincidir.
_PROPIAS = {"id", "asignatura_id", "trabajo_id", "creado", "actualizado", "disponible_desde"}


@pytest.fixture
def perfiles():
    return cargar_perfiles(RAIZ / "agentes")


def _asignatura(conn, silabo, perfiles, dueno):
    return crear_asignatura(conn, dueno=dueno, silabo=silabo, catalogo=cargar_catalogo(RAIZ / "kb/catalogo.yaml"),
                            perfiles=perfiles)


def _material(conn, aid, silabo):
    """Contexto del docente en M2 y una guía validada de M2 (más una de M3 sin validar, que no cuenta)."""
    conn.execute("insert into momento_contexto (asignatura_id,momento,texto,revision,actualizado_por) "
                 "values (%s,2,'Contexto ficticio de una cooperativa del cantón.',1,%s)", (aid, DUENO))
    for momento, validado in (("M2", True), ("M3", False)):
        tid = conn.execute("insert into trabajo (asignatura_id,agente,ambito_tipo,ambito_id,herramienta,estado) "
                           "values (%s,'general','momento',%s,'guia_estudio','listo') returning id",
                           (aid, momento)).fetchone()["id"]
        conn.execute("insert into recurso (trabajo_id,asignatura_id,ambito_id,herramienta,version_silabo,contenido,"
                     "evidencia,estado,validado_por,validado_en) values (%s,%s,%s,'guia_estudio',%s,%s,'{}','listo',"
                     "%s,case when %s then now() end)",
                     (tid, aid, momento, silabo.proyecto_formativo.version,
                      Jsonb({"introduccion": {"objetivos": [f"Objetivo ficticio de {momento}"]}}),
                      DUENO if validado else None, validado))


def _filas(conn, tabla, ids):
    filas = conn.execute(f"select * from {tabla} where id = any(%s)", (list(ids),)).fetchall()  # noqa: S608
    por_id = {str(f["id"]): {k: v for k, v in f.items() if k not in _PROPIAS} for f in filas}
    return [por_id[str(i)] for i in ids]


def test_crear_trabajos_orm_inserta_las_mismas_filas_que_el_sql(conn, silabo, perfiles):
    sql_aid = _asignatura(conn, silabo, perfiles, DUENO)
    orm_aid = _asignatura(conn, silabo, perfiles, "otro@uti.edu.ec")
    for aid in (sql_aid, orm_aid):
        _material(conn, aid, silabo)
    herramientas = ["cuestionario", "ficha_clase"]

    def pedido(aid):
        return SolicitudGeneracion(aid, Ambito("clase", "M2-S1"), herramientas, cantidad=7, instrucciones="Breve",
                                   perfil_dificultad="fundamentacion")

    sql_ids = crear_trabajos(conn, pedido(sql_aid))
    with transaction.atomic():
        orm_ids = _crear_trabajos(pedido(orm_aid))

    assert len(orm_ids) == len(sql_ids) == 2
    sql, orm = _filas(conn, "trabajo", sql_ids), _filas(conn, "trabajo", orm_ids)
    assert orm == sql
    assert [f["herramienta"] for f in orm] == herramientas
    assert {f["estado"] for f in orm} == {"en_cola"} and {f["tipo"] for f in orm} == {"generacion"}
    assert "Objetivo ficticio de M2" in orm[0]["parametros"]["material_momento"]
    assert "M3" not in orm[0]["parametros"]["material_momento"]


@pytest.mark.parametrize("herramientas", [["cuestionario", "inexistente"], ["cuestionario", "cuestionario"], []])
def test_crear_trabajos_orm_rechaza_igual_y_no_encola(conn, silabo, perfiles, herramientas):
    aid = _asignatura(conn, silabo, perfiles, DUENO)
    pedido = SolicitudGeneracion(aid, Ambito("clase", "M2-S1"), herramientas)
    with pytest.raises(ValueError) as sql_error:
        crear_trabajos(conn, pedido)
    with pytest.raises(ValueError) as orm_error, transaction.atomic():
        _crear_trabajos(pedido)
    assert str(orm_error.value) == str(sql_error.value)
    assert conn.execute("select count(*) n from trabajo").fetchone()["n"] == 0


@pytest.mark.parametrize("ambito_tipo,ambito_id,herramienta", [
    ("clase", "M2-S1", "cuestionario"), ("momento", "M2", "guia_estudio"), ("momento", "M2", "rubrica"),
    ("clase", "M3-S1", "cuestionario"), ("asignatura", "asignatura", "hoja_ruta")])
def test_material_momento_orm_igual_al_sql(conn, silabo, perfiles, ambito_tipo, ambito_id, herramienta):
    aid = _asignatura(conn, silabo, perfiles, DUENO)
    _material(conn, aid, silabo)
    assert (material_momento_orm(aid, ambito_tipo, ambito_id, herramienta)
            == material_momento(conn, aid, ambito_tipo, ambito_id, herramienta))


def test_generar_sin_ia_orm_igual_al_sql_y_recurso_orm_igual(conn, silabo, perfiles):
    sql_aid = _asignatura(conn, silabo, perfiles, DUENO)
    orm_aid = _asignatura(conn, silabo, perfiles, "otro@uti.edu.ec")
    ambito, herramientas = Ambito("asignatura", "asignatura"), ["hoja_ruta"]

    sql_fila = conn.execute("select * from asignatura where id=%s", (sql_aid,)).fetchone()
    orm_fila = como_fila(Asignatura.objects.get(id=orm_aid))
    assert orm_fila.keys() == sql_fila.keys()
    assert como_fila(Asignatura.objects.get(id=sql_aid)) == sql_fila  # `como_fila` es la fila de `select *`.

    with conn.transaction():
        sql = ServicioRecursos._generar_sin_ia(conn, sql_aid, sql_fila, ambito, herramientas)["trabajos"]
    with transaction.atomic():
        orm = _generar_sin_ia_orm(orm_aid, orm_fila, ambito, herramientas)["trabajos"]
    assert [{k: v for k, v in t.items() if k not in ("id", "recurso_id")} for t in orm] == \
        [{k: v for k, v in t.items() if k not in ("id", "recurso_id")} for t in sql]
    assert _filas(conn, "trabajo", [t["id"] for t in orm]) == _filas(conn, "trabajo", [t["id"] for t in sql])
    assert _filas(conn, "recurso", [t["recurso_id"] for t in orm]) == \
        _filas(conn, "recurso", [t["recurso_id"] for t in sql])

    rid = sql[0]["recurso_id"]
    assert _recurso_orm(sql_aid, rid) == _recurso(conn, sql_aid, rid)


_TRABAJOS_SQL = (
    "select t.id,t.herramienta,t.ambito_tipo,t.ambito_id,t.estado,t.lotes_total,t.lotes_hechos,"
    "t.rondas_revision,t.tokens_entrada,t.tokens_salida,t.creado,t.actualizado,r.id recurso_id,"
    "r.estado recurso_estado,r.revision recurso_revision,"
    "case when t.estado='error' then 'No se pudo completar el trabajo' else null end error "
    "from trabajo t left join recurso r on r.trabajo_id=t.id and r.asignatura_id=t.asignatura_id "
    "where t.asignatura_id=%s and t.tipo='generacion' and (%s::uuid[] is null or t.id=any(%s)) order by case "
    "when t.estado in ('generando','verificando','revisando') then 0 "
    "when t.estado in ('en_cola','en_espera') then 1 else 2 end,t.creado desc,t.id limit %s offset %s")
_LISTAR_SQL = ("select id,trabajo_id,ambito_id,herramienta,version_silabo,estado,revision,"
               "creado,actualizado,validado_por is not null as validado from recurso where asignatura_id=%s "
               "order by creado desc,id limit %s offset %s")


def test_trabajos_y_listar_igual_al_sql(conn, silabo, perfiles):
    aid = _asignatura(conn, silabo, perfiles, DUENO)
    _material(conn, aid, silabo)
    # Estados de los tres grupos del orden, un error, creados empatados y un trabajo de chat (no sale).
    for herramienta, estado, tipo, creado in (
            ("cuestionario", "en_cola", "generacion", "2026-01-01"), ("ficha_clase", "error", "generacion", "2026-01-02"),
            ("caso", "generando", "generacion", "2026-01-01"), ("mapa", "en_espera", "generacion", "2026-01-03"),
            ("glosario", "listo", "generacion", "2026-01-03"), ("x", "en_cola", "chat", "2026-01-04")):
        conn.execute("insert into trabajo (asignatura_id,agente,ambito_tipo,ambito_id,herramienta,estado,tipo,creado) "
                     "values (%s,'general','clase','M2-S1',%s,%s,%s,%s)", (aid, herramienta, estado, tipo, creado))
    # Segunda condición del ON (`r.asignatura_id = t.asignatura_id`): un recurso que apunta a un trabajo de `aid`
    # pero es de otra asignatura no se une. `recurso` solo tiene FK a `trabajo(id)`, no compuesta.
    otra = _asignatura(conn, silabo, perfiles, "otro@uti.edu.ec")
    ajeno = conn.execute("insert into trabajo (asignatura_id,agente,ambito_tipo,ambito_id,herramienta,estado,creado) "
                         "values (%s,'general','clase','M2-S1','ajeno','listo','2026-01-05') returning id",
                         (aid,)).fetchone()["id"]
    conn.execute("insert into recurso (trabajo_id,asignatura_id,ambito_id,herramienta,version_silabo,contenido,"
                 "evidencia,estado) values (%s,%s,'M2-S1','ajeno',%s,'{}','{}','listo')",
                 (ajeno, otra, silabo.proyecto_formativo.version))
    servicio = ServicioRecursos(perfiles)
    todos = [f["id"] for f in conn.execute("select id from trabajo where asignatura_id=%s", (aid,)).fetchall()]
    for limite, desde, ids in ((50, 0, None), (2, 1, None), (50, 0, todos[:3]), (50, 0, []), (50, 0, [ajeno])):
        orm = servicio.trabajos(aid, DUENO, limite, desde, ids)
        sql = conn.execute(_TRABAJOS_SQL, (aid, ids, ids, limite, desde)).fetchall()
        assert orm == sql and [list(f) for f in orm] == [list(f) for f in sql]  # También el orden de las claves.
    fila = servicio.trabajos(aid, DUENO, 50, 0, [ajeno])
    assert len(fila) == 1 and fila[0]["recurso_id"] is None and fila[0]["recurso_estado"] is None
    for limite, desde in ((50, 0), (1, 1)):
        orm = servicio.listar(aid, DUENO, limite, desde)
        sql = conn.execute(_LISTAR_SQL, (aid, limite, desde)).fetchall()
        assert orm == sql and [list(f) for f in orm] == [list(f) for f in sql]
