"""Codificación del JSON: fechas con `+00:00` (nunca `Z`) y sumas de `bigint` como enteros."""
from datetime import UTC, datetime, timedelta
import json
import re

from tests.contrato.escenario import CLAVE_CONSUMO, config_cuentas_locales, config_sga

# Microsegundos completos (6 dígitos) u omitidos si valen cero, como `isoformat()`; nunca milisegundos.
FECHA_UTC = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{6})?\+00:00")


def _llamadas(conn, aid):
    """Dos llamadas cuyos tokens suman más que un `integer`: `sum()` devuelve `bigint` (o `numeric`)."""
    conn.execute("delete from llamada_llm")  # Solo estas dos: los totales quedan exactos.
    creado = datetime.now(UTC) - timedelta(hours=1)
    tid = conn.execute("select id from trabajo where asignatura_id=%s order by creado limit 1", (aid,)).fetchone()["id"]
    for e, s in ((2_000_000_000, 7), (2_000_000_001, 5)):
        conn.execute("insert into llamada_llm (trabajo_id,asignatura_id,rol,tokens_entrada,tokens_salida,segundos,ok,"
                     "creado,modelo,tokens_cache,costo_usd) values (%s,%s,'worker',%s,%s,1.5,true,%s,'m',0,0.01)",
                     (tid, aid, e, s, creado))


def test_fecha_utc_sale_con_mas_cero_cero(escenario, conn, abrir_cliente):
    fija = datetime(2026, 12, 8, 10, 0, 0, 123456, tzinfo=UTC)
    conn.execute("update recurso set creado=%s,actualizado=%s where id=%s", (fija, fija, escenario.rid))
    c = abrir_cliente(config_sga(), escenario.sesion_docente)
    r = c.get(f"/asignaturas/{escenario.aid}/recursos/{escenario.rid}")
    assert r.status_code == 200
    assert '"creado":"2026-12-08T10:00:00.123456+00:00"' in r.text
    assert r.json()["actualizado"] == "2026-12-08T10:00:00.123456+00:00"
    # Ninguna fecha de los listados sale con Z ni sin zona.
    for ruta in ("recursos", "trabajos", "chat"):
        texto = c.get(f"/asignaturas/{escenario.aid}/{ruta}").text
        fechas = re.findall(r"\d{4}-\d{2}-\d{2}T[0-9:.]+[^\"]*", texto)
        assert fechas and all(FECHA_UTC.fullmatch(f) for f in fechas), fechas


def test_fecha_sin_microsegundos(escenario, conn, abrir_cliente):
    fija = datetime(2026, 12, 8, 10, 0, tzinfo=UTC)
    conn.execute("update recurso set creado=%s where id=%s", (fija, escenario.rid))
    c = abrir_cliente(config_sga(), escenario.sesion_docente)
    assert c.get(f"/asignaturas/{escenario.aid}/recursos/{escenario.rid}").json()["creado"] == "2026-12-08T10:00:00+00:00"


def test_fecha_de_cuenta_local(escenario, abrir_cliente):
    c = abrir_cliente(config_cuentas_locales(), escenario.sesion_admin)
    [cuenta] = c.get("/admin/cuentas").json()
    assert FECHA_UTC.fullmatch(cuenta["creada"]), cuenta["creada"]


def test_suma_de_bigint_sale_como_entero(escenario, conn, abrir_cliente):
    _llamadas(conn, escenario.aid)
    c = abrir_cliente(config_sga(), escenario.sesion_admin)
    r = c.get("/admin/consumo")
    assert r.status_code == 200
    totales = r.json()["totales"]
    assert totales["tokens_entrada"] == 4_000_000_001 and type(totales["tokens_entrada"]) is int
    assert totales["tokens_salida"] == 12 and type(totales["tokens_salida"]) is int
    assert type(totales["llamadas"]) is int and type(totales["segundos"]) is float
    # Leído sin convertir números: el texto debe ser un entero, no `4000000001.0` ni `4.000000001E+9`.
    crudo = json.loads(r.text, parse_int=lambda n: ("int", n), parse_float=lambda n: ("float", n))
    assert crudo["totales"]["tokens_entrada"] == ("int", "4000000001")
    [fila] = r.json()["por_rol"]
    assert fila == {"rol": "worker", "llamadas": 2, "tokens_entrada": 4_000_000_001, "tokens_salida": 12,
                    "segundos": 3.0, "fallos": 0}
    assert type(fila["tokens_entrada"]) is int and type(fila["segundos"]) is float
    # Las fechas del intervalo salen como fecha ISO sin hora.
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", r.json()["desde"]) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", r.json()["hasta"])


def test_suma_de_bigint_en_el_panel_de_consumo(escenario, conn, abrir_cliente):
    _llamadas(conn, escenario.aid)
    c = abrir_cliente(config_sga(), escenario.sesion_docente)
    assert c.post("/consumo/desbloquear", json={"clave": CLAVE_CONSUMO}).status_code == 204
    r = c.get("/consumo", params={"asignatura": escenario.aid})
    assert r.status_code == 200
    numeros = []
    json.loads(r.text, parse_int=lambda n: numeros.append(("int", n)) or 0,
               parse_float=lambda n: numeros.append(("float", n)) or 0.0)
    assert ("int", "4000000001") in numeros and not any(n.startswith("4000000001") for t, n in numeros if t == "float")


def test_uuid_sale_como_texto(escenario, abrir_cliente):
    c = abrir_cliente(config_sga(), escenario.sesion_docente)
    cuerpo = c.get(f"/asignaturas/{escenario.aid}/recursos/{escenario.rid}").json()
    assert cuerpo["id"] == escenario.rid and isinstance(cuerpo["trabajo_id"], str)


def test_monitor_usa_z_a_proposito(cliente_api):
    """El contrato del Monitor de Agentes pide `Z`; es la única excepción a `+00:00`."""
    from tests.contrato.escenario import TOKEN_MONITOR
    eventos = cliente_api.get("/v1/events", headers={"Authorization": f"Bearer {TOKEN_MONITOR}"}).json()["events"]
    assert eventos and all(re.fullmatch(r"\d{4}-\d{2}-\d{2}T[0-9:.]+Z", e["timestamp"]) for e in eventos)
