"""Las versiones ORM de la Tarea 12a: mismas filas, orden, candados y `on conflict` que su SQL."""
from types import SimpleNamespace

import psycopg
import pytest
from django.db import transaction
from psycopg.types.json import Jsonb

from app.agentes.facultades import cargar_catalogo, cargar_perfiles
from app.asignaturas.servicio import ServicioAsignaturas, exigir_acceso_orm
from app.config import RAIZ
from app.errores import ErrorDominio
from app.fuentes.searchapi import fuentes_momento_orm
from app.herramientas.imagenes import Imagen, guardar_orm, leer_orm
from app.sga.sincronizar import MateriaEstado, procesar, registrar_materia_orm
from tests.prueba_fuentes import _asignatura, _config, _http
from tests.prueba_imagenes import PNG


@pytest.fixture
def servicio(conn):
    return ServicioAsignaturas(cargar_catalogo(RAIZ / "kb/catalogo.yaml"), cargar_perfiles(RAIZ / "agentes"))


def _asig(conn, dueno, codigo, nombre="Uno", activa=True):
    return conn.execute("insert into asignatura (dueno,codigo_pf,version_silabo,agente,silabo,activa_sga) "
                        "values (%s,%s,'1','ingenierias',%s,%s) returning id",
                        (dueno, codigo, Jsonb({"proyecto_formativo": {"nombre": nombre}}), activa)).fetchone()["id"]


def test_listar_una_fila_por_asignatura_con_rol_y_orden(conn, servicio):
    a1 = _asig(conn, "yo@uti.edu.ec", "PF-1", "Propia")
    a2 = _asig(conn, "otro@uti.edu.ec", "PF-2", "Compartida")
    _asig(conn, "otro@uti.edu.ec", "PF-3", "Ajena")
    _asig(conn, "yo@uti.edu.ec", "PF-4", "Inactiva", activa=False)
    # La propia tiene otros accesos: no debe repetirse (la condición del correo va en el ON del join).
    conn.execute("insert into asignatura_acceso values (%s,'a@uti.edu.ec','editor'),(%s,'b@uti.edu.ec','lector')",
                 (a1, a1))
    conn.execute("insert into asignatura_acceso values (%s,'yo@uti.edu.ec','lector')", (a2,))
    filas = servicio.listar("yo@uti.edu.ec")
    assert [(f["id"], f["codigo_pf"], f["nombre"], f["rol"]) for f in filas] == [
        (a1, "PF-1", "Propia", "dueno"), (a2, "PF-2", "Compartida", "lector")]
    assert list(filas[0]) == ["id", "dueno", "codigo_pf", "version_silabo", "agente", "nombre", "rol"]


def test_exigir_acceso_orm_requiere_atomic_y_retiene_la_fila(conn):
    aid = _asig(conn, "yo@uti.edu.ec", "PF-1")
    conn.execute("insert into asignatura_acceso values (%s,'lector@uti.edu.ec','lector')", (aid,))
    with pytest.raises(RuntimeError):
        exigir_acceso_orm(aid, "yo@uti.edu.ec")
    with transaction.atomic():
        fila, rol = exigir_acceso_orm(aid, "yo@uti.edu.ec", editar=True)
        assert (fila.id, rol) == (aid, "dueno")
        with pytest.raises(psycopg.errors.LockNotAvailable):  # FOR SHARE: nadie la actualiza mientras tanto.
            conn.execute("select id from asignatura where id=%s for update nowait", (aid,))
    with transaction.atomic():
        assert exigir_acceso_orm(aid, "lector@uti.edu.ec")[1] == "lector"
        with pytest.raises(ErrorDominio) as e:
            exigir_acceso_orm(aid, "lector@uti.edu.ec", editar=True)
        assert e.value.codigo == 403
    conn.execute("update asignatura set activa_sga=false where id=%s", (aid,))
    with transaction.atomic(), pytest.raises(ErrorDominio) as e:
        exigir_acceso_orm(aid, "yo@uti.edu.ec")
    assert e.value.codigo == 404


def test_registrar_materia_orm_hace_upsert_con_now(conn):
    materia = SimpleNamespace(id_sga="9", codigo_pf="PF-1", paralelo="A", nombre="Uno", carrera="Software",
                              estado="ACTIVA")
    estado = MateriaEstado(id_sga="9", codigo_pf="PF-1", paralelo="A", nombre="Uno", estado="invalida",
                           fallos=["x: falta"])
    registrar_materia_orm("yo@uti.edu.ec", materia, estado)
    primera = conn.execute("select * from materia_sga").fetchone()
    aid = _asig(conn, "yo@uti.edu.ec", "PF-1")
    registrar_materia_orm("yo@uti.edu.ec", SimpleNamespace(**{**vars(materia), "nombre": "Dos"}),
                          MateriaEstado(id_sga="9", codigo_pf="PF-1", paralelo="A", nombre="Dos",
                                        estado="importada", asignatura_id=str(aid)))
    filas = conn.execute("select * from materia_sga").fetchall()
    assert len(filas) == 1 and primera["fallos"] == ["x: falta"] and primera["estado_sga"] == "ACTIVA"
    assert (filas[0]["nombre"], filas[0]["estado"], filas[0]["fallos"], filas[0]["asignatura_id"]) == (
        "Dos", "importada", [], aid)
    assert filas[0]["sincronizada"] > primera["sincronizada"]


def test_procesar_sin_pedir_conserva_la_asignatura_previa(conn, servicio):
    aid = _asig(conn, "yo@uti.edu.ec", "PF-1")
    materia = SimpleNamespace(id_sga="9", codigo_pf="PF-1", paralelo="A", nombre="Uno")
    estado = procesar(None, None, materia, "yo@uti.edu.ec", servicio, pedir=False)
    assert (estado.estado, estado.asignatura_id) == ("no_disponible", str(aid))
    otra = SimpleNamespace(id_sga="8", codigo_pf="PF-2", paralelo="A", nombre="Dos")
    assert procesar(None, None, otra, "yo@uti.edu.ec", servicio, pedir=False).asignatura_id is None


def test_imagenes_orm_guardar_es_idempotente_y_leer(conn):
    imagen = Imagen(PNG, "image/png", "Ana", "Licencia Pexels", "Pexels", "")
    guardar_orm(imagen)
    guardar_orm(imagen)
    assert leer_orm(imagen.hash) == (PNG, "image/png") and leer_orm("0" * 64) is None
    assert conn.execute("select count(*) n from imagen").fetchone()["n"] == 1


def test_fuentes_momento_orm_guarda_y_mide(conn, silabo):
    ctx, aid = _asignatura(conn, silabo)
    llamadas = []
    primera = fuentes_momento_orm(_config(), aid, 2, list(ctx.contenidos), ctx.carrera,
                                  bases=("google_scholar", "scielo"), http=_http(llamadas))
    segunda = fuentes_momento_orm(_config(), aid, 2, list(ctx.contenidos), ctx.carrera,
                                  bases=("google_scholar", "scielo"), http=_http(llamadas))
    assert primera == segunda and len(primera) == 2 and len(llamadas) == 2
    fila = conn.execute("select creditos,consultas from fuente_momento where asignatura_id=%s", (aid,)).fetchone()
    assert fila["creditos"] == 2 and len(fila["consultas"]) == 2
    fuentes_momento_orm(_config(), aid, 3, list(ctx.contenidos), ctx.carrera,
                        bases=("google_scholar", "scielo"), http=_http([], estado=500))
    filas = conn.execute("select momento,ok,resultados,segundos from busqueda_web order by id").fetchall()
    assert [(f["momento"], f["ok"]) for f in filas] == [(2, True), (2, True), (3, False), (3, False)]
    assert filas[0]["resultados"] == 5 and all(f["segundos"] >= 0 for f in filas)
    assert conn.execute("select count(*) n from fuente_momento where momento=3").fetchone()["n"] == 0
