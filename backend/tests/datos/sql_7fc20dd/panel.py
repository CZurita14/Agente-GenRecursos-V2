"""Panel de consumo de tokens (`/consumo`) y su resumen global (`/admin/consumo`), sin framework.

Lo comparten los routers de FastAPI (`app/api/consumo.py`, `app/api/admin.py`) y las vistas de Django
(`app/web/vistas/consumo.py`): los intervalos, las consultas, la cookie firmada del desbloqueo y el saldo de
SearchAPI salen de aquí, con los mismos textos. Los errores son `ErrorDominio`.

La clave del panel nunca llega a logs ni a la bitácora (que no guarda cuerpos). El desbloqueo deja una cookie
HttpOnly firmada con AUTH_SECRETO, ligada al hash del token de sesión y válida 30 minutos.
"""
from contextlib import closing
from datetime import date, datetime, time, timedelta, timezone
import hashlib
import hmac

from tests.datos.sql_7fc20dd.consumo import resumen
from app.errores import ErrorDominio

DURACION = timedelta(minutes=30)
COOKIE = "consumo"


def firma(sesion: str, secreto: str, exp: int) -> str:
    """HMAC de la cookie: el hash del token de sesión (`sesion`, "" si falta) y el vencimiento `exp`."""
    huella = hashlib.sha256(sesion.encode()).hexdigest()
    return hmac.new(secreto.encode(), f"{huella}|{exp}".encode(), hashlib.sha256).hexdigest()


def desbloqueado(valor: str, sesion: str, secreto: str, ahora: datetime) -> bool:
    exp, _, recibida = valor.partition(".")
    if not exp.isdigit() or int(exp) <= ahora.timestamp():
        return False
    return hmac.compare_digest(recibida, firma(sesion, secreto, int(exp)))


def cookie_desbloqueo(sesion: str, secreto: str, ahora: datetime) -> str:
    exp = int((ahora + DURACION).timestamp())
    return f"{exp}.{firma(sesion, secreto, exp)}"


def _limites(desde: date, hasta: date) -> tuple[datetime, datetime]:
    return (datetime.combine(desde, time.min, tzinfo=timezone.utc),
            datetime.combine(hasta + timedelta(days=1), time.min, tzinfo=timezone.utc))


def consumo_admin(conexion, desde: date | None, hasta: date | None, hoy: date) -> dict:
    """Métricas agregadas por rol de todas las cuentas: solo administradores (lo comprueba el llamador)."""
    hasta = hasta or hoy
    if desde is None and hasta < date.min + timedelta(days=6):
        raise ErrorDominio(422, "Intervalo no válido")
    desde = desde or hasta - timedelta(days=6)
    if hasta < desde or (hasta - desde).days >= 31 or hasta == date.max:
        raise ErrorDominio(422, "Intervalo máximo de 31 días")
    inicio, fin = _limites(desde, hasta)
    with closing(conexion()) as conn:
        conn.autocommit = True
        # `set local`: el límite vale para esta consulta y muere con la transacción.
        with conn.transaction():
            conn.execute("set local statement_timeout to '3s'")
            filas = conn.execute("select case when rol in ('worker','revisor','coordinador') then rol else 'otro' end rol,"
                                 "count(*) llamadas,sum(tokens_entrada) tokens_entrada,sum(tokens_salida) tokens_salida,"
                                 "sum(segundos) segundos,count(*) filter (where not ok) fallos "
                                 "from llamada_llm where creado>=%s and creado<%s group by 1 order by 1",
                                 (inicio, fin)).fetchall()
    totales = {k: sum(f[k] for f in filas) for k in ("llamadas", "tokens_entrada", "tokens_salida", "segundos", "fallos")}
    return {"desde": desde, "hasta": hasta, "por_rol": filas, "totales": totales}


def consumo_cuenta(conexion, config, correo: str, desde: date | None, hasta: date | None, asignatura,
                   hoy: date) -> dict:
    """Consumo de los Proyectos Formativos de `correo` (propios o compartidos), o de uno solo (`asignatura`)."""
    hasta = hasta or hoy
    desde = desde or hasta - timedelta(days=6)
    if hasta < desde or (hasta - desde).days >= 31:
        raise ErrorDominio(422, "Intervalo máximo de 31 días")
    inicio, fin = _limites(desde, hasta)
    with closing(conexion()) as conn:
        conn.autocommit = True
        # `set local`: el límite vale para cada consulta del resumen y muere con la transacción.
        with conn.transaction():
            conn.execute("set local statement_timeout to '3s'")
            propias = [f["id"] for f in conn.execute(
                "select id from asignatura where dueno=%s or id in "
                "(select asignatura_id from asignatura_acceso where correo=%s)", (correo, correo))]
            if asignatura is not None:
                if asignatura not in propias:
                    raise ErrorDominio(404, "Proyecto Formativo inexistente")
                propias = [asignatura]
            datos = resumen(conn, propias, inicio, fin)
    datos["busqueda_web"]["saldo"] = saldo_searchapi(config)
    return {"desde": desde, "hasta": hasta, **datos}


_SALDO: dict = {}


def saldo_searchapi(config) -> int | None:
    """Créditos que le quedan a la cuenta de SearchAPI (consulta gratuita); 5 min en memoria, None si falla."""
    import time as reloj
    import httpx
    if getattr(config, "searchapi_key", None) is None:
        return None
    if _SALDO and reloj.monotonic() - _SALDO["en"] < 300:
        return _SALDO["valor"]
    try:
        r = httpx.get(config.searchapi_url.rsplit("/", 1)[0] + "/me", timeout=5, verify=config.llm_tls_estricto,
                      headers={"Authorization": f"Bearer {config.searchapi_key.get_secret_value()}"})
        r.raise_for_status()
        d = r.json()
        valor = (d.get("account") or d).get("remaining_credits")
    except (httpx.HTTPError, ValueError, AttributeError):
        return None
    _SALDO.update(valor=valor, en=reloj.monotonic())
    return valor
