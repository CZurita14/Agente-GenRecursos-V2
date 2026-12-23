"""API UTI v1 para el Monitor de Agentes de la UTI (contrato monitor-api-v1.json, versión 1.1.0), sin framework.

La usan el router de FastAPI (`app/api/monitor_uti.py`) y las vistas de Django (`app/web/vistas/monitor.py`):
el token, las capacidades, la salud y los eventos salen de aquí, con los mismos textos. Los errores son
`ErrorDominio` (503 sin token configurado, 401 con token inválido, 400 con cursor ilegible).

Solo lectura: capacidades, salud y registro de actividad. El Generador no expone pesos ni
entrenamiento desde el monitor (configuration=false, training=false), así que /v1/config,
/v1/config/apply, /v1/training-jobs y /v1/operations no existen.

Acceso: `Authorization: Bearer <token del monitor>`. En la configuración solo vive su SHA-256
(MONITOR_TOKEN_HASH); la sesión de los docentes no sirve aquí y este token no abre nada más.

Privacidad: los eventos salen de las tablas de trabajos y de sincronización, y solo llevan la
herramienta, el ámbito, el estado, duraciones, tokens y rutas de campos. Nunca correos, nombres,
texto del sílabo, contenido de recursos, conversaciones ni razonamiento del modelo.

Las dos consultas (el conteo con `filter` y `now()`, y la unión de eventos con `extract(epoch …)`, `md5` y la
comparación de filas `(ts, id) > (…)`) no salen igual del ORM: van literales por `crudo.filas`, sobre la conexión del
ORM del hilo y con 3 s por consulta (`crudo.lectura`).
"""
import base64
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json

from app.db.crudo import filas, lectura
from app.errores import ErrorDominio
from app.exportar.html import NOMBRES
from app.exportar.presentacion import nombre_ambito

INICIO_SERVICIO = datetime.now(timezone.utc)
_EPOCA = datetime(1970, 1, 1, tzinfo=timezone.utc)
VENTANA_ERRORES = timedelta(minutes=15)

try:  # Métricas del proceso solo si psutil está instalado; si no, se omiten (no se inventan ceros).
    import psutil
    _PROCESO = psutil.Process()
    _PROCESO.cpu_percent(interval=None)  # La primera lectura solo fija el punto de partida.
except Exception:  # noqa: BLE001
    _PROCESO = None


def autorizar(autorizacion: str, config) -> str:
    """`autorizacion`: la cabecera `Authorization` ("" si falta). Devuelve el id del agente."""
    if config.monitor_token_hash is None:
        raise ErrorDominio(503, "El acceso del monitor no está configurado")
    esquema, _, token = autorizacion.partition(" ")
    calculado = hashlib.sha256(token.strip().encode()).hexdigest()
    if esquema.lower() != "bearer" or not token.strip() or not hmac.compare_digest(
            calculado, config.monitor_token_hash.get_secret_value().strip().lower()):
        raise ErrorDominio(401, "Token del monitor inválido")
    return config.monitor_agent_id


def capacidades(agente: str) -> dict:
    return {"protocolVersion": "1", "agentId": agente, "configuration": False, "training": False,
            "weightRules": {}}


def salud() -> dict:
    metricas: dict = {}
    if _PROCESO is not None:
        try:
            metricas["cpuPercent"] = round(min(100.0, _PROCESO.cpu_percent(interval=None)), 1)
            metricas["memoryMb"] = round(_PROCESO.memory_info().rss / 2**20, 1)
        except Exception:  # noqa: BLE001
            metricas = {}
    try:
        with lectura():
            f = filas("select count(*) total, count(*) filter (where not ok) fallos from llamada_llm "
                      "where creado >= now() - %s", (VENTANA_ERRORES,))[0]
    except Exception:  # noqa: BLE001 - sin base de datos el Generador no puede atender
        return {"status": "not_ready", "metrics": metricas}
    estado = "ready"
    if f["total"]:
        metricas["errorRate"] = round(f["fallos"] / f["total"], 4)
        if f["total"] >= 3 and metricas["errorRate"] >= 0.5:
            estado = "degraded"
    return {"status": estado, "metrics": metricas}


# --- eventos -------------------------------------------------------------------------------------

def _cursor(ts: datetime, id_: str) -> str:
    return base64.urlsafe_b64encode(f"{ts.isoformat()}|{id_}".encode()).decode().rstrip("=")


def _leer_cursor(cursor: str | None) -> tuple[datetime, str]:
    if not cursor:
        return _EPOCA, ""
    try:
        crudo = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)).decode()
        ts, _, id_ = crudo.partition("|")
        momento = datetime.fromisoformat(ts)
        if momento.tzinfo is None or not id_:
            raise ValueError
        return momento, id_
    except ValueError:
        raise ErrorDominio(400, "Cursor inválido") from None


_SQL = """
with eventos as (
  select t.creado ts, 'trabajo:' || t.id || ':solicitado' id, 'solicitado' clase, t.tipo, t.herramienta,
         t.ambito_id, t.estado, null::text error, 0::bigint dur_ms, 0::bigint tokens, t.id::text ejecucion,
         null::jsonb fallos, null::text codigo
    from trabajo t where t.tipo = 'generacion'
  union all
  select t.actualizado, 'trabajo:' || t.id || ':' || t.estado, 'final', t.tipo, t.herramienta, t.ambito_id, t.estado,
         t.error, (extract(epoch from t.actualizado - t.creado) * 1000)::bigint,
         (t.tokens_entrada + t.tokens_salida)::bigint, t.id::text, null, null
    from trabajo t where t.estado in ('listo', 'requiere_revision', 'error')
  union all
  select m.sincronizada, 'silabo:' || md5(m.correo || '|' || m.id_sga) || ':' || (extract(epoch from m.sincronizada) * 1000000)::bigint,
         'silabo', null, null, null, m.estado, null, 0, 0, null, m.fallos, m.codigo_pf
    from materia_sga m where m.estado in ('importada', 'invalida', 'no_disponible')
)
select * from eventos where (ts, id) > (%s, %s) order by ts, id limit %s
"""


def _evento(agente: str, f: dict) -> dict:
    ts, herramienta = f["ts"], NOMBRES.get(f["herramienta"] or "", f["herramienta"])
    base = {"id": f["id"], "agentId": agente, "timestamp": ts.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")}
    if f["clase"] == "silabo":
        fallos = "; ".join(str(x) for x in (f["fallos"] or []))[:1500]
        tipo, estado, sev, msj = {
            "importada": ("silabo.importado", "ok", "info", f"Sílabo de la materia {f['codigo']} importado del SGA."),
            "invalida": ("silabo.invalido", "failed", "warning",
                         f"Sílabo de la materia {f['codigo']} rechazado: {fallos or 'no cumple el contrato'}."),
            "no_disponible": ("silabo.no_disponible", "unavailable", "warning",
                              f"El SGA no entregó el sílabo de la materia {f['codigo']}; se conserva la versión anterior."),
        }[f["estado"]]
        return {**base, "severity": sev, "type": tipo, "status": estado, "message": msj}
    ambito = nombre_ambito(f["ambito_id"]) if f["ambito_id"] else ""
    if f["clase"] == "solicitado":
        return {**base, "severity": "info", "type": "recurso.solicitado", "status": "queued",
                "message": f"Se solicitó {herramienta} ({ambito}).", "executionId": f["ejecucion"]}
    metadata = {"durationMs": int(f["dur_ms"]), "count": int(f["tokens"]), "success": f["estado"] != "error"}
    if f["tipo"] == "chat":
        ok = f["estado"] != "error"
        return {**base, "severity": "info" if ok else "error", "type": "chat.atendido" if ok else "chat.fallido",
                "status": "ok" if ok else "failed", "executionId": f["ejecucion"], "metadata": metadata,
                "message": "Pedido del chat de ajustes atendido." if ok else
                f"Pedido del chat de ajustes fallido: {f['error'] or 'sin detalle'}."}
    tipo, estado, sev, msj = {
        "listo": ("recurso.generado", "ok", "info", f"{herramienta} generado ({ambito})."),
        "requiere_revision": ("recurso.revision_requerida", "needs_review", "warning",
                              f"{herramienta} generado con observaciones del control de calidad ({ambito})."),
        "error": ("recurso.fallido", "failed", "error", f"{herramienta} no se pudo generar ({ambito}): {f['error'] or 'sin detalle'}."),
    }[f["estado"]]
    return {**base, "severity": sev, "type": tipo, "status": estado, "message": msj, "executionId": f["ejecucion"],
            "metadata": metadata}


def eventos(agente: str, limit: int, cursor: str | None) -> dict:
    desde, desde_id = _leer_cursor(cursor)
    with lectura():
        encontrados = filas(_SQL, (desde, desde_id, limit + 1))
    for f in encontrados:
        if f["fallos"] is not None:
            f["fallos"] = json.loads(f["fallos"])  # `crudo.filas` entrega `jsonb` como texto.
    inicio = {"ts": INICIO_SERVICIO, "id": f"servicio:{INICIO_SERVICIO.isoformat()}", "clase": "servicio"}
    if (inicio["ts"], inicio["id"]) > (desde, desde_id):
        encontrados.append(inicio)
        encontrados.sort(key=lambda f: (f["ts"], f["id"]))
    pagina, hay_mas = encontrados[:limit], len(encontrados) > limit
    salida = []
    for f in pagina:
        if f["clase"] == "servicio":
            salida.append({"id": f["id"], "agentId": agente, "severity": "info", "type": "servicio.iniciado", "status": "ok",
                           "timestamp": f["ts"].isoformat().replace("+00:00", "Z"),
                           "message": "Servicio del Generador de Recursos iniciado."})
        else:
            salida.append(_evento(agente, f))
    siguiente = _cursor(pagina[-1]["ts"], pagina[-1]["id"]) if pagina else (cursor or _cursor(_EPOCA, "inicio"))
    return {"agentId": agente, "events": salida, "nextCursor": siguiente, "hasMore": hay_mas}
