"""Las versiones ORM de la Tarea 12d frente al SQL de `10951be`, en escenarios gemelos.

Cada prueba corre la versión ORM sobre un usuario (o correo) y el SQL original, copiado tal cual, sobre su
gemelo en la conexión del puente, y compara lo que devuelven y cómo quedan las filas.
"""
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import django.db
import pytest
from django.db import connection, connections, transaction
from django.test.utils import CaptureQueriesContext
from fastapi import FastAPI
from psycopg.types.json import Jsonb
from starlette.testclient import TestClient

from app.api.errores import registrar_errores
from app.auth import jwt as sesion_jwt
from app.auth.cuentas import ServicioCuentas
from app.auth.servicio import AuthError, ServicioAuth, _hash_jti
from app.control import consumo
from app.control.clave import verificar
from app.control.limites import ControlLimites
from app.control.mantenimiento import limpiar
from app.db import crudo
from app.sga.sincronizar import _cerrar_sincronizacion
from tests.datos.sql_7fc20dd import consumo as consumo_sql
from tests.prueba_consumo_api import _trabajo

AHORA = datetime(2026, 12, 14, 15, 0, 0, 123456, tzinfo=timezone.utc)
SECRETO = "s" * 48


def _codigo(funcion):
    """Lo que devuelve la función o el (código, reintentar) de su `AuthError`."""
    try:
        return ("ok", funcion())
    except AuthError as exc:
        return ("error", exc.codigo, exc.reintentar)


# --- auth_bloqueo: el SQL de 10951be ---------------------------------------------------------------------

def _sql_reservar(conn, clave_u, ahora):
    with conn.transaction():
        conn.execute("set local lock_timeout to '2s'")
        conn.execute("insert into auth_bloqueo (usuario) values (%s) on conflict do nothing", (clave_u,))
        fila = conn.execute("select * from auth_bloqueo where usuario=%s for update", (clave_u,)).fetchone()
        hasta = fila["bloqueado_hasta"]
        if hasta is not None and hasta > ahora:
            import math
            raise AuthError(429, "Demasiados intentos", max(1, math.ceil((hasta - ahora).total_seconds())))
        intentos = (0 if hasta is not None else fila["intentos"]) + 1
        nuevo = ahora + timedelta(minutes=15) if intentos >= 5 else None
        conn.execute("update auth_bloqueo set intentos=%s,bloqueado_hasta=%s,actualizado=%s where usuario=%s",
                     (intentos, nuevo, ahora, clave_u))
    return intentos, nuevo is not None, nuevo


def _sql_deshacer(conn, clave_u, propio, hasta):
    with conn.transaction():
        conn.execute("set local lock_timeout to '2s'")
        if propio:
            conn.execute("update auth_bloqueo set intentos=greatest(intentos-1,0),bloqueado_hasta=null "
                         "where usuario=%s and bloqueado_hasta=%s", (clave_u, hasta))
        else:
            conn.execute("update auth_bloqueo set intentos=greatest(intentos-1,0) "
                         "where usuario=%s and bloqueado_hasta is null", (clave_u,))


def _sql_cerrar(conn, clave_u, propio, ahora):
    with conn.transaction():
        conn.execute("set local lock_timeout to '2s'")
        fila = conn.execute("select bloqueado_hasta from auth_bloqueo where usuario=%s for update",
                            (clave_u,)).fetchone()
        hasta = fila["bloqueado_hasta"] if fila else None
        if not propio and hasta is not None and hasta > ahora:
            import math
            raise AuthError(429, "Demasiados intentos", max(1, math.ceil((hasta - ahora).total_seconds())))
        conn.execute("delete from auth_bloqueo where usuario=%s", (clave_u,))


def _bloqueo(conn, usuario):
    return conn.execute("select intentos,bloqueado_hasta,actualizado from auth_bloqueo where usuario=%s",
                        (usuario,)).fetchone()


def test_conteo_de_intentos_igual_que_el_sql(conn):
    reloj = [AHORA]
    auth = ServicioAuth(SECRETO, ahora=lambda: reloj[0], bitacora=lambda: pytest.fail("sin bitácora"))
    orm, sql = "usuario-orm", "usuario-sql"
    hasta = {}

    def paso(f_orm, f_sql):
        r_orm, r_sql = _codigo(f_orm), _codigo(f_sql)
        assert r_orm == r_sql
        assert _bloqueo(conn, orm) == _bloqueo(conn, sql)
        return r_orm

    for _ in range(4):
        paso(lambda: auth._reservar(orm), lambda: _sql_reservar(conn, sql, reloj[0]))
    paso(lambda: auth._deshacer(orm, False, None), lambda: _sql_deshacer(conn, sql, False, None))
    assert _bloqueo(conn, orm)["intentos"] == 3
    paso(lambda: auth._reservar(orm), lambda: _sql_reservar(conn, sql, reloj[0]))
    r = paso(lambda: auth._reservar(orm), lambda: _sql_reservar(conn, sql, reloj[0]))
    assert r[1][:2] == (5, True)
    hasta = r[1][2]
    # Con el bloqueo vigente: 429 sin tocar la fila; cerrar con éxito ajeno también da 429.
    assert paso(lambda: auth._reservar(orm), lambda: _sql_reservar(conn, sql, reloj[0]))[:2] == ("error", 429)
    assert paso(lambda: auth._cerrar_con_exito(orm, False),
                lambda: _sql_cerrar(conn, sql, False, reloj[0]))[:2] == ("error", 429)
    # Deshacer el propio levanta el bloqueo; deshacer con otro `hasta` no toca nada.
    paso(lambda: auth._deshacer(orm, True, hasta + timedelta(seconds=1)),
         lambda: _sql_deshacer(conn, sql, True, hasta + timedelta(seconds=1)))
    assert _bloqueo(conn, orm)["bloqueado_hasta"] == hasta
    paso(lambda: auth._deshacer(orm, True, hasta), lambda: _sql_deshacer(conn, sql, True, hasta))
    assert _bloqueo(conn, orm)["intentos"] == 4 and _bloqueo(conn, orm)["bloqueado_hasta"] is None
    # `greatest(intentos-1, 0)`: nunca baja de cero.
    conn.execute("update auth_bloqueo set intentos=0")
    paso(lambda: auth._deshacer(orm, False, None), lambda: _sql_deshacer(conn, sql, False, None))
    assert _bloqueo(conn, orm)["intentos"] == 0
    # Bloqueo vencido: el contador empieza de cero.
    conn.execute("update auth_bloqueo set intentos=5,bloqueado_hasta=%s", (reloj[0] - timedelta(minutes=1),))
    assert paso(lambda: auth._reservar(orm), lambda: _sql_reservar(conn, sql, reloj[0]))[1] == (1, False, None)
    # Éxito: borra la fila (también la de un usuario sin fila).
    paso(lambda: auth._cerrar_con_exito(orm, False), lambda: _sql_cerrar(conn, sql, False, reloj[0]))
    assert _bloqueo(conn, orm) is None
    paso(lambda: auth._cerrar_con_exito(orm, True), lambda: _sql_cerrar(conn, sql, True, reloj[0]))
    # Cerrar con el bloqueo propio sí borra.
    for _ in range(5):
        paso(lambda: auth._reservar(orm), lambda: _sql_reservar(conn, sql, reloj[0]))
    paso(lambda: auth._cerrar_con_exito(orm, True), lambda: _sql_cerrar(conn, sql, True, reloj[0]))
    assert _bloqueo(conn, orm) is None


def test_el_conteo_se_confirma_solo_y_rechaza_anidarse(conn):
    """`atomic(durable=True)`: confirma al salir (como la conexión aparte) y no corre dentro de otro `atomic()`."""
    auth = ServicioAuth(SECRETO, ahora=lambda: AHORA, bitacora=lambda: pytest.fail("sin bitácora"))
    auth._reservar("u")
    assert _bloqueo(conn, "u")["intentos"] == 1  # Ya confirmado: lo ve otra conexión.
    for funcion in (lambda: auth._reservar("u"), lambda: auth._deshacer("u", False, None),
                    lambda: auth._cerrar_con_exito("u", False)):
        with transaction.atomic(), pytest.raises(RuntimeError):
            funcion()
    assert _bloqueo(conn, "u")["intentos"] == 1


# --- Sesiones y docente ------------------------------------------------------------------------------------

def test_sesion_directa_identificar_y_salir_como_el_sql(conn):
    reloj = [AHORA]
    auth = ServicioAuth(SECRETO, ahora=lambda: reloj[0], bitacora=lambda: pytest.fail("sin bitácora"))
    token = auth.sesion_directa(" Docente@UTI.edu.ec ")
    jti = sesion_jwt.jti_de(token, ahora=AHORA)
    fila = conn.execute("select * from auth_sesion").fetchone()
    assert fila == {"token_hash": _hash_jti(jti), "correo": "docente@uti.edu.ec", "creada": AHORA,
                    "actividad": AHORA, "vence": AHORA + sesion_jwt.VIGENCIA}
    reloj[0] = AHORA + timedelta(hours=7)
    assert auth.identificar(token) == "docente@uti.edu.ec"
    assert conn.execute("select actividad from auth_sesion").fetchone()["actividad"] == reloj[0]
    # Lo juzga la base: una sesión revocada o inactiva en la fila no pasa aunque el JWT siga vigente.
    conn.execute("update auth_sesion set vence=%s", (reloj[0],))
    assert auth.identificar(token) is None
    conn.execute("update auth_sesion set vence=%s, actividad=%s",
                 (AHORA + sesion_jwt.VIGENCIA, reloj[0] - timedelta(hours=8)))
    assert auth.identificar(token) is None
    conn.execute("update auth_sesion set actividad=%s", (reloj[0],))
    registros = []
    auth._registrar = lambda evento, ip, **k: registros.append((evento, ip, k))
    auth.salir(token, "10.0.0.9")
    assert conn.execute("select count(*) n from auth_sesion").fetchone()["n"] == 0
    assert registros == [("salida", "10.0.0.9", {"correo": "docente@uti.edu.ec"})]
    auth.salir(token, "10.0.0.9")  # Ya no está: sin registro.
    assert len(registros) == 1


def test_crear_o_actualizar_docente_y_cuenta_local(conn):
    reloj = [AHORA]
    auth = ServicioAuth(SECRETO, ahora=lambda: reloj[0], cuentas_locales=True,
                        bitacora=lambda: pytest.fail("sin bitácora"))
    from app.sga import IdentidadSGA
    auth._crear_o_actualizar_docente(IdentidadSGA("u", "d@uti.edu.ec", "  Nombre  "))
    reloj[0] = AHORA + timedelta(days=1)
    auth._crear_o_actualizar_docente(IdentidadSGA("u", "d@uti.edu.ec", "Otro"))
    assert conn.execute("select * from docente").fetchone() == {
        "correo": "d@uti.edu.ec", "nombre": "Otro", "primer_ingreso": AHORA, "ultimo_ingreso": reloj[0],
        "ingresos": 2}
    assert auth._cuenta_local("local@uti.edu.ec") is None
    assert auth._cuenta_local("no es correo") is None
    conn.execute("insert into cuenta_local (correo,nombre,clave_hash,creada_por) "
                 "values ('local@uti.edu.ec','Local','h','admin')")
    assert auth._cuenta_local("Local@UTI.edu.ec") == {"correo": "local@uti.edu.ec", "nombre": "Local",
                                                      "clave_hash": "h", "activa": True}


# --- Cuentas locales ---------------------------------------------------------------------------------------

def _cuenta(conn, correo):
    return conn.execute("select * from cuenta_local where correo=%s", (correo,)).fetchone()


def test_cuentas_como_el_sql(conn):
    cuentas = ServicioCuentas()
    cuentas.crear(" Uno@UTI.edu.ec ", "  Docente   Uno ", "clave-inicial-1", "admin@uti.edu.ec")
    with pytest.raises(AuthError) as e:
        cuentas.crear("uno@uti.edu.ec", "Otro", "clave-inicial-2", "admin@uti.edu.ec")
    assert (e.value.codigo, e.value.mensaje) == (422, "Ya existe una cuenta con ese correo")
    fila = _cuenta(conn, "uno@uti.edu.ec")
    assert (fila["nombre"], fila["cambiar_clave"], fila["activa"], fila["creada_por"]) == (
        "Docente Uno", True, True, "admin@uti.edu.ec")
    conn.execute("insert into docente (correo,nombre,primer_ingreso,ultimo_ingreso) "
                 "values ('uno@uti.edu.ec','',%s,%s)", (AHORA, AHORA))
    conn.execute("insert into materia_sga (correo,id_sga,codigo_pf,paralelo,nombre,carrera,estado_sga,estado) "
                 "values ('uno@uti.edu.ec','1','PF','A','N','C','activa','importada'),"
                 "('uno@uti.edu.ec','2','PF2','A','N','C','activa','importada')")
    cuentas.crear("dos@uti.edu.ec", "Dos", "clave-inicial-3", "admin@uti.edu.ec")
    conn.execute("update cuenta_local set creada=%s where correo='dos@uti.edu.ec'", (fila["creada"],))
    # El mismo SQL que 10951be (es literal); lo que se fija es su forma y su orden.
    assert cuentas.listar() == conn.execute(
        "select c.correo,c.nombre,c.activa,c.cambiar_clave,c.creada,c.creada_por,d.ultimo_ingreso,"
        "(select count(*) from materia_sga m where m.correo=c.correo) materias "
        "from cuenta_local c left join docente d on d.correo=c.correo order by c.creada desc,c.correo").fetchall()
    assert [(f["correo"], f["materias"], f["ultimo_ingreso"]) for f in cuentas.listar()] == [
        ("dos@uti.edu.ec", 0, None), ("uno@uti.edu.ec", 2, AHORA)]

    def sesion(correo):
        conn.execute("insert into auth_sesion values (%s,%s,%s,%s,%s)",
                     (uuid4().hex, correo, AHORA, AHORA, AHORA + timedelta(days=1)))

    def sesiones(correo):
        return conn.execute("select count(*) n from auth_sesion where correo=%s", (correo,)).fetchone()["n"]

    sesion("uno@uti.edu.ec"), sesion("dos@uti.edu.ec")
    conn.execute("update cuenta_local set cambiar_clave=false")
    # `actualizada = now()`: la hora de inicio de la transacción, no `clock_timestamp()`.
    with transaction.atomic():
        inicio = crudo.filas("select now() ahora")[0]["ahora"]
        cuentas.restablecer("uno@uti.edu.ec", "clave-restablecida-1")
        assert crudo.filas("select actualizada from cuenta_local where correo='uno@uti.edu.ec'")[0][
            "actualizada"] == inicio
    fila = _cuenta(conn, "uno@uti.edu.ec")
    assert fila["cambiar_clave"] is True and verificar("clave-restablecida-1", fila["clave_hash"])
    assert (sesiones("uno@uti.edu.ec"), sesiones("dos@uti.edu.ec")) == (0, 1)
    with pytest.raises(AuthError) as e:
        cuentas.restablecer("nadie@uti.edu.ec", "clave-restablecida-1")
    assert e.value.codigo == 404

    sesion("uno@uti.edu.ec")
    with transaction.atomic():
        inicio = crudo.filas("select now() ahora")[0]["ahora"]
        cuentas.activar("uno@uti.edu.ec", True)  # Activar no cierra sesiones.
        assert crudo.filas("select actualizada from cuenta_local where correo='uno@uti.edu.ec'")[0][
            "actualizada"] == inicio
    assert sesiones("uno@uti.edu.ec") == 1
    cuentas.activar("uno@uti.edu.ec", False)
    assert sesiones("uno@uti.edu.ec") == 0 and _cuenta(conn, "uno@uti.edu.ec")["activa"] is False
    with pytest.raises(AuthError) as e:
        cuentas.activar("nadie@uti.edu.ec", False)
    assert e.value.codigo == 404

    assert cuentas.estado("uno@uti.edu.ec") is None  # Desactivada.
    assert cuentas.estado("dos@uti.edu.ec") == {"cambiar_clave": False}
    assert cuentas.estado("nadie@uti.edu.ec") is None
    with pytest.raises(AuthError) as e:
        cuentas.cambiar_clave("uno@uti.edu.ec", "clave-restablecida-1", "clave-nueva-12")
    assert (e.value.codigo, e.value.mensaje) == (404, "Tu cuenta no usa clave local")
    with pytest.raises(AuthError) as e:
        cuentas.cambiar_clave("dos@uti.edu.ec", "otra-clave-12", "clave-nueva-12")
    assert e.value.codigo == 422
    conn.execute("update cuenta_local set cambiar_clave=true where correo='dos@uti.edu.ec'")
    with transaction.atomic():
        inicio = crudo.filas("select now() ahora")[0]["ahora"]
        cuentas.cambiar_clave("dos@uti.edu.ec", "clave-inicial-3", "clave-nueva-12")
        assert crudo.filas("select actualizada from cuenta_local where correo='dos@uti.edu.ec'")[0][
            "actualizada"] == inicio
    fila = _cuenta(conn, "dos@uti.edu.ec")
    assert fila["cambiar_clave"] is False and verificar("clave-nueva-12", fila["clave_hash"])
    assert sesiones("dos@uti.edu.ec") == 1  # Cambiar la propia no cierra sesiones.


def test_cambiar_clave_bloquea_la_fila_mientras_verifica(conn, monkeypatch):
    """`for update`: mientras compara la clave actual, nadie más cambia ni desactiva la cuenta."""
    import psycopg

    from app.auth import cuentas as modulo
    ServicioCuentas().crear("uno@uti.edu.ec", "Uno", "clave-inicial-1", "admin@uti.edu.ec")
    bloqueada = []

    def verificar_y_probar(clave, hash_):
        try:
            conn.execute("select 1 from cuenta_local where correo='uno@uti.edu.ec' for update nowait")
            bloqueada.append(False)
        except psycopg.errors.LockNotAvailable:
            bloqueada.append(True)
        return verificar(clave, hash_)

    monkeypatch.setattr(modulo, "verificar", verificar_y_probar)
    ServicioCuentas().cambiar_clave("uno@uti.edu.ec", "clave-inicial-1", "clave-nueva-12")
    assert bloqueada == [True]


# --- Cuotas -----------------------------------------------------------------------------------------------

def test_el_cobro_se_confirma_solo_y_rechaza_anidarse(conn):
    control = ControlLimites(SECRETO, {"ip": (3, 60)}, ahora=lambda: AHORA)
    control.consumir("ip", "192.0.2.1")
    assert conn.execute("select contador from control_limite").fetchone()["contador"] == 1
    # Dentro de la transacción de quien llama, un rollback desharía el cobro: se rechaza.
    with transaction.atomic(), pytest.raises(RuntimeError):
        control.consumir("ip", "192.0.2.1")
    assert conn.execute("select contador from control_limite").fetchone()["contador"] == 1


# --- Mantenimiento ----------------------------------------------------------------------------------------

_SQL_LIMPIAR = [
    ("cuotas", "delete from control_limite where vence<clock_timestamp() returning regla k"),
    ("accesos", "delete from acceso_api where creado<clock_timestamp()-make_interval(days=>%(dias)s) "
                "returning operacion k"),
    ("sesiones", "delete from auth_sesion where vence<=clock_timestamp() "
                 "or actividad<=clock_timestamp()-interval '8 hours' returning correo k"),
    ("bloqueos", "delete from auth_bloqueo where actualizado<clock_timestamp()-interval '1 day' "
                 "and coalesce(bloqueado_hasta,'-infinity')<clock_timestamp() returning usuario k"),
    ("ingresos", "delete from auth_registro where creado<clock_timestamp()-interval '90 days' returning correo k"),
]


def _sembrar_seguridad(conn):
    conn.execute("insert into control_limite values ('viejo',%s,now(),1,now()-interval '1 minute'),"
                 "('activo',%s,now(),1,now()+interval '1 minute')", ("a" * 64, "b" * 64))
    conn.execute("insert into acceso_api (operacion,metodo,estado,duracion_ms,ip_hash,creado) values "
                 "('viejo','GET',200,1,'h',now()-interval '11 days'),('dentro','GET',200,1,'h',now()-interval '9 days'),"
                 "('nuevo','GET',200,1,'h',now())")
    conn.execute("insert into auth_sesion values "
                 "('1','inactiva',now()-interval '2 days',now()-interval '9 hours',now()+interval '1 day'),"
                 "('2','vencida',now()-interval '8 days',now()-interval '1 hour',now()-interval '1 minute'),"
                 "('3','activa',now(),now()-interval '7 hours',now()+interval '7 days')")
    conn.execute("insert into auth_bloqueo (usuario,intentos,bloqueado_hasta,actualizado) values "
                 "('viejo-sin-bloqueo',3,null,now()-interval '2 days'),"
                 "('viejo-bloqueo-vencido',5,now()-interval '1 hour',now()-interval '2 days'),"
                 "('viejo-bloqueado',5,now()+interval '15 minutes',now()-interval '2 days'),"
                 "('reciente',1,null,now()-interval '23 hours')")
    conn.execute("insert into auth_registro (evento,correo,ip,creado) values "
                 "('ingreso','viejo','10.0.0.1',now()-interval '91 days'),"
                 "('ingreso','dentro','10.0.0.1',now()-interval '89 days')")


def test_limpiar_borra_lo_mismo_que_el_sql(conn):
    _sembrar_seguridad(conn)
    esperado = {}
    conn.autocommit = False
    try:
        for clave, sql in _SQL_LIMPIAR:
            esperado[clave] = sorted(f["k"] for f in conn.execute(sql, {"dias": 10}).fetchall())
    finally:
        conn.rollback()
        conn.autocommit = True
    assert esperado == {"cuotas": ["viejo"], "accesos": ["viejo"], "sesiones": ["inactiva", "vencida"],
                        "bloqueos": ["viejo-bloqueo-vencido", "viejo-sin-bloqueo"], "ingresos": ["viejo"]}
    with CaptureQueriesContext(connection) as consultas:
        resultado = limpiar(10)
    assert resultado == {clave: len(v) for clave, v in esperado.items()}
    # Un solo DELETE por tabla (sin SELECT previo del colector de Django), con `clock_timestamp()`.
    borrados = [q["sql"] for q in consultas.captured_queries if q["sql"].upper().startswith("DELETE")]
    assert [s.split('"')[1] for s in borrados] == ["control_limite", "acceso_api", "auth_sesion", "auth_bloqueo",
                                                    "auth_registro"]
    assert all("clock_timestamp()" in s and "now()" not in s.lower() for s in borrados)
    # Los mismos operadores: `<` salvo en las sesiones (`vence <= …` o `actividad <= …`).
    assert [(s.count(" < "), s.count(" <= ")) for s in borrados] == [(1, 0), (1, 0), (0, 2), (2, 0), (1, 0)]
    assert not [q for q in consultas.captured_queries if q["sql"].upper().startswith("SELECT")]
    quedan = {"control_limite": "regla", "acceso_api": "operacion", "auth_sesion": "correo",
              "auth_bloqueo": "usuario", "auth_registro": "correo"}
    assert {t: sorted(f["k"] for f in conn.execute(f"select {c} k from {t}").fetchall()) for t, c in quedan.items()} == {
        "control_limite": ["activo"], "acceso_api": ["dentro", "nuevo"], "auth_sesion": ["activa"],
        "auth_bloqueo": ["reciente", "viejo-bloqueado"], "auth_registro": ["dentro"]}


def test_limpiar_lleva_los_topes_en_su_transaccion(conn):
    with CaptureQueriesContext(connection) as consultas:
        limpiar()
    assert consultas.captured_queries[0]["sql"] == "BEGIN"
    sql = _sentencias(consultas)
    assert sql[:2] == ["set local lock_timeout to '2s'", "set local statement_timeout to '10s'"]


# --- Consumo ----------------------------------------------------------------------------------------------

def _asig(conn, dueno, codigo, nombre):
    return conn.execute("insert into asignatura (dueno,codigo_pf,version_silabo,agente,silabo) "
                        "values (%s,%s,'1','ingenierias',%s) returning id",
                        (dueno, codigo, Jsonb({"proyecto_formativo": {"nombre": nombre}}))).fetchone()["id"]


def test_resumen_igual_al_del_puente(conn):
    a1, a2 = _asig(conn, "yo@uti.edu.ec", "PF-1", "Uno"), _asig(conn, "yo@uti.edu.ec", "PF-2", "Dos")
    ajena = _asig(conn, "otro@uti.edu.ec", "PF-3", "Ajena")
    _trabajo(conn, a1, "cuestionario", llamadas=(("worker", 10_000, 4_000, 5.0, True, "deepseek-v4-pro", 8_000, 0.02),
                                                 ("revisor", 30_000, 6_000, 9.0, True, "deepseek-v4-pro", 20_000, 0.03)))
    _trabajo(conn, a2, "tarjetas", llamadas=(("worker", 3_000, 1_000, 1.0, True), ("worker", 1_000, 0, 0.5, False)))
    _trabajo(conn, a1, "chat", tipo="chat", llamadas=(("coordinador", 2_000, 500, 1.0, True),))
    _trabajo(conn, ajena, "cuestionario", llamadas=(("worker", 999_000, 999_000, 9.0, True),))
    ahora = datetime.now(timezone.utc)
    conn.execute("insert into fuente_momento (asignatura_id,momento,fuentes) values (%s,2,%s)",
                 (a1, Jsonb([{"url": "u1"}, {"url": "u2"}])))
    conn.execute("insert into busqueda_web (asignatura_id,momento,motor,consulta,ok,segundos,creado) values "
                 "(%s,2,'google','q1',true,1.25,%s),(%s,2,'google','q2',false,0.5,%s),(%s,3,'google','q3',true,2,%s)",
                 (a1, ahora, a1, ahora, a2, ahora))
    p = ([a1, a2], ahora - timedelta(days=1), ahora + timedelta(minutes=1))
    orm = consumo.resumen(*p)
    assert orm == consumo_sql.resumen(conn, *p)
    assert orm["totales"] == {"llamadas": 5, "tokens_entrada": 46_000, "tokens_salida": 11_500, "segundos": 16.5,
                              "fallos": 1, "tokens_cache": 28_000}
    assert orm["chat"] == {"pedidos": 1, "tokens": 2_500}
    assert {(f["codigo_pf"], f["nombre"], f["tokens"], f["recursos"]) for f in orm["proyectos"]} == {
        ("PF-1", "Uno", 52_500, 1), ("PF-2", "Dos", 5_000, 1)}
    assert orm["busqueda_web"]["creditos"] == 3 and orm["busqueda_web"]["fallidas"] == 1
    assert sorted((f["codigo_pf"], f["momento"], f["creditos"], f["fuentes"])
                  for f in orm["busqueda_web"]["por_momento"]) == [("PF-1", 2, 2, 2), ("PF-2", 3, 1, 0)]
    assert consumo.busqueda_web(p) == consumo_sql.busqueda_web(conn, p)
    vacio = ([], *p[1:])
    assert consumo.resumen(*vacio) == consumo_sql.resumen(conn, *vacio)


# --- Cierre de la sincronización con el SGA ---------------------------------------------------------------

def _sql_cerrar_sincronizacion(conn, correo, lista):
    with conn.transaction():
        conn.execute("delete from materia_sga where correo=%s and not (id_sga = any(%s))",
                     (correo, [m["id_sga"] for m in lista]))
        conn.execute("set local lock_timeout to '2s'")
        codigos = [m["codigo_pf"] for m in lista]
        conn.execute("update asignatura set activa_sga = (codigo_pf = any(%s)) "
                     "where dueno=%s and activa_sga is distinct from (codigo_pf = any(%s))",
                     (codigos, correo, codigos))


class _Materia:
    def __init__(self, id_sga, codigo_pf):
        self.id_sga, self.codigo_pf = id_sga, codigo_pf

    def __getitem__(self, k):
        return getattr(self, k)


def _sembrar_docente(conn, correo):
    for i, activa in ((1, True), (2, False), (3, True)):
        conn.execute("insert into asignatura (dueno,codigo_pf,version_silabo,agente,silabo,activa_sga) "
                     "values (%s,%s,'1','ingenierias','{}',%s)", (correo, f"PF-{i}", activa))
        conn.execute("insert into materia_sga (correo,id_sga,codigo_pf,paralelo,nombre,carrera,estado_sga,estado) "
                     "values (%s,%s,%s,'A','N','C','activa','importada')", (correo, str(i), f"PF-{i}"))


def _estado_docente(conn, correo):
    return (sorted(f["id_sga"] for f in conn.execute("select id_sga from materia_sga where correo=%s",
                                                       (correo,)).fetchall()),
            sorted((f["codigo_pf"], f["activa_sga"]) for f in conn.execute(
                "select codigo_pf,activa_sga from asignatura where dueno=%s", (correo,)).fetchall()))


def _sentencias(consultas):
    """Lo que corrió, sin el BEGIN/COMMIT que anota Django al abrir y cerrar el `atomic()`."""
    return [q["sql"] for q in consultas.captured_queries if q["sql"].upper() not in {"BEGIN", "COMMIT"}]


def _xmin(conn, correo):
    return {f["codigo_pf"]: f["xmin"] for f in conn.execute(
        "select codigo_pf, xmin::text from asignatura where dueno=%s", (correo,)).fetchall()}


@pytest.mark.parametrize("lista", [[("1", "PF-1"), ("2", "PF-2")], [("3", "PF-3")], []])
def test_cerrar_sincronizacion_como_el_sql(conn, lista):
    lista = [_Materia(*m) for m in lista]
    _sembrar_docente(conn, "orm@uti.edu.ec")
    _sembrar_docente(conn, "sql@uti.edu.ec")
    _sembrar_docente(conn, "ajeno@uti.edu.ec")
    ajeno = _estado_docente(conn, "ajeno@uti.edu.ec")
    antes = _xmin(conn, "orm@uti.edu.ec")
    _cerrar_sincronizacion("orm@uti.edu.ec", lista)
    _sql_cerrar_sincronizacion(conn, "sql@uti.edu.ec", lista)
    assert _estado_docente(conn, "orm@uti.edu.ec") == _estado_docente(conn, "sql@uti.edu.ec")
    assert _estado_docente(conn, "ajeno@uti.edu.ec") == ajeno
    # `is distinct from`: las asignaturas que no cambian no se reescriben.
    despues = _xmin(conn, "orm@uti.edu.ec")
    codigos = {m.codigo_pf for m in lista}
    sin_cambio = {c for c, activa in (("PF-1", True), ("PF-2", False), ("PF-3", True)) if (c in codigos) == activa}
    assert {c for c in antes if antes[c] == despues[c]} == sin_cambio


def test_cerrar_sincronizacion_en_una_transaccion_con_lock_timeout(conn):
    with CaptureQueriesContext(connection) as consultas:
        _cerrar_sincronizacion("x@uti.edu.ec", [])
    assert [consultas.captured_queries[0]["sql"], consultas.captured_queries[-1]["sql"]] == ["BEGIN", "COMMIT"]
    sql = _sentencias(consultas)
    assert sql[0].upper().startswith("DELETE") and sql[1] == "set local lock_timeout to '2s'"
    assert sql[2].startswith("update asignatura set activa_sga")


# --- 503 por `django.db.Error` en FastAPI -----------------------------------------------------------------

def test_fastapi_responde_503_ante_un_error_del_orm():
    app = FastAPI()
    registrar_errores(app)

    @app.get("/caida")
    def caida():
        raise django.db.OperationalError("conexión rechazada")

    with TestClient(app) as c:
        r = c.get("/caida")
    assert (r.status_code, r.json()) == (503, {"detail": "Servicio temporalmente no disponible"})


# --- Un cupo de `default` a la vez en Django -------------------------------------------------------------

class _ControlOrm:
    """La cuota y la bitácora del middleware, con un viaje real a la conexión del ORM del hilo."""

    def __init__(self):
        self.conexiones = []

    def ip(self, *args):
        crudo.filas("select 1")
        # El `DatabaseWrapper` de este hilo y su conexión psycopg (`connection` es un proxy que, leído desde
        # otro hilo, resolvería al `DatabaseWrapper` de ese otro hilo).
        envoltura = connections["default"]
        self.conexiones.append((envoltura, envoltura.connection))

    usuario = ip

    def registrar(self, *args):
        pass


class _AuthOrm:
    def identificar(self, token):
        crudo.filas("select 1")
        return "docente@uti.edu.ec"


def test_la_vista_sigue_con_la_conexion_de_la_cuota_y_la_sesion(conn, monkeypatch):
    """Desde la 12f ninguna vista pide el puente: toda la solicitud va por una sola conexión del ORM."""
    from django.http import JsonResponse
    from django.test import RequestFactory

    from app.web import contenedor
    from app.web.middleware import ControlAcceso
    from tests.contrato.escenario import config_sga

    class Servicios:
        config, control, auth = config_sga(), _ControlOrm(), _AuthOrm()

    monkeypatch.setattr(contenedor, "obtener", lambda: Servicios)
    en_la_vista = []

    def vista(request):
        en_la_vista.append(connection.connection)
        return JsonResponse({})

    solicitud = RequestFactory().get("/asignaturas")
    solicitud.COOKIES["sesion"] = "token"
    assert ControlAcceso(vista)(solicitud).status_code == 200
    assert len(Servicios.control.conexiones) == 2 and len(en_la_vista) == 1
    assert en_la_vista[0] is not None and all(c is en_la_vista[0] for _, c in Servicios.control.conexiones)


def test_limite_json_devuelve_la_conexion_del_orm_del_ejecutor(conn):
    """`control.ip` corre en un hilo del ejecutor que ninguna solicitud cierra: se suelta al terminar."""
    from tests.prueba_middleware_django import _correr
    from tests.contrato.escenario import config_sga

    control = _ControlOrm()
    estado, *_ = _correr(config_sga(), control=control)
    assert estado == 200 and len(control.conexiones) == 1
    envoltura, psycopg_conn = control.conexiones[0]
    assert envoltura is not connections["default"]  # Corrió en otro hilo.
    assert psycopg_conn is not None and envoltura.connection is None  # Devuelta al pool.


class _ControlAgotado(_ControlOrm):
    """La cuota por IP ya agotada; `registrar` del 429 cobra `audit_429_minuto` por el ORM, como el real."""

    def __init__(self):
        super().__init__()
        self.estados = []

    def ip(self, *args):
        from app.control.limites import LimiteExcedido
        raise LimiteExcedido(7)

    def registrar(self, ip, actor, operacion, metodo, estado, duracion_ms):
        self.estados.append(estado)
        _ControlOrm.ip(self)


def test_limite_json_devuelve_la_conexion_del_registro_del_429(conn):
    """Django: el 429 de `LimiteJSON` registra en un hilo del ejecutor que ninguna solicitud cierra."""
    from tests.prueba_middleware_django import _correr
    from tests.contrato.escenario import config_sga

    control = _ControlAgotado()
    estado, cabeceras, *_ = _correr(config_sga(), control=control)
    assert (estado, cabeceras["retry-after"], control.estados) == (429, "7", [429])
    envoltura, psycopg_conn = control.conexiones[0]
    assert envoltura is not connections["default"]  # Corrió en otro hilo.
    assert psycopg_conn is not None and envoltura.connection is None  # Devuelta al pool.


def test_fastapi_devuelve_la_conexion_del_registro_del_429(nueva_conexion):
    """FastAPI: el middleware registra el 429 en un hilo del threadpool; `con_orm` devuelve la conexión."""
    from app.api.aplicacion import crear_app
    from app.config import Ajustes

    config = Ajustes(_env_file=None, database_url="no-usar", llm_base_url="http://no-usar/v1",
                     llm_model="m", api_origen="https://materiales.example", auth_secreto=SECRETO)
    app = crear_app(config, conexion=nueva_conexion)
    control = _ControlAgotado()
    with TestClient(app, base_url="https://materiales.example") as c:
        app.state.control = control
        r = c.get("/auth/yo")
    assert (r.status_code, r.headers["retry-after"], control.estados) == (429, "7", [429])
    envoltura, psycopg_conn = control.conexiones[0]
    assert envoltura is not connections["default"]
    assert psycopg_conn is not None and envoltura.connection is None
