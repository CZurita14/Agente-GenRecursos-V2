"""Escenario completo y configuraciones del contrato HTTP (independiente de la implementación de la API).

Todo lo que se siembra pasa por los servicios del dominio o por SQL sobre el esquema de la prueba,
nunca por la app HTTP: así el mismo escenario sirve para FastAPI hoy y para Django después.

Valores de prueba (no son datos de personas reales):
- Docente del SGA simulado: `docente.uno` / `clave-prueba-uno` (tests/fixtures/sga/usuarios.json).
- Administrador: `admin@uti.edu.ec`. Cuenta local: `cuenta.local@uti.edu.ec` con `CLAVE_LOCAL`.
- Token del monitor y clave del panel de consumo: constantes de este archivo.
"""
from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
import hashlib
import io
from pathlib import Path
from uuid import UUID, uuid4

import httpx
import psycopg
from psycopg.types.json import Jsonb

from app.agentes.facultades import cargar_catalogo, cargar_perfiles
from app.agentes.orquestador import procesar_uno
from app.agentes.workers import WORKERS
from app.asignaturas.servicio import ServicioAsignaturas
from app.auth.servicio import ServicioAuth
from app.chat.servicio import ServicioChat
from app.cola.trabajos import Ambito
from app.config import RAIZ, Ajustes
from app.control.clave import hashear
from app.db.conexion import conectar
from app.herramientas.imagenes import Imagen, guardar as guardar_imagen
from app.momentos.servicio import ServicioMomentos
from app.recursos.servicio import ServicioRecursos
from app.sga.simulado import ProveedorSimulado
from tests.prueba_coordinador import WorkerPrueba, cliente_revisor

SGA = Path(__file__).resolve().parent.parent / "fixtures" / "sga"
SECRETO = "s" * 48
MODELO = "modelo-prueba"
ORIGEN_SGA = "https://materiales.example"
ORIGEN_LOCAL = "http://localhost:5173"
BASE_URL = "https://api.test"

USUARIO_SGA, CLAVE_SGA = "docente.uno", "clave-prueba-uno"
DOCENTE = "docente.uno@uti.edu.ec"
ADMIN = "admin@uti.edu.ec"
CUENTA_LOCAL, CLAVE_LOCAL = "cuenta.local@uti.edu.ec", "clave-local-contrato-1"
TOKEN_MONITOR = "token-contrato-del-monitor-0123456789"
CLAVE_CONSUMO = "clave-contrato-del-panel"
AMBITO_CLASE = "M2-S1"
# Hashes con pocas iteraciones: el formato es el de producción; solo cambia el costo.
_HASH_CONSUMO = hashear(CLAVE_CONSUMO, iteraciones=1000)


def _png() -> bytes:
    from PIL import Image as PIL
    salida = io.BytesIO()
    PIL.new("RGB", (64, 40), (58, 20, 103)).save(salida, format="PNG")
    return salida.getvalue()


PNG = _png()
HASH_IMAGEN = hashlib.sha256(PNG).hexdigest()


# --- Configuraciones ----------------------------------------------------------------------------

def _comun(**extra) -> dict:
    return dict(_env_file=None, database_url="postgresql://no-usar", llm_base_url="http://ia.test/v1",
                llm_model=MODELO, auth_secreto=SECRETO, administradores=[ADMIN],
                sga_proveedor="simulado", sga_simulado_dir=SGA,
                monitor_token_hash=hashlib.sha256(TOKEN_MONITOR.encode()).hexdigest(),
                consumo_clave_hash=_HASH_CONSUMO) | extra


def config_sga(**extra) -> Ajustes:
    """Ingreso con el SGA (simulado), sin cuentas locales ni acceso de prueba.

    `entorno="desarrollo"` solo porque la configuración prohíbe el SGA simulado en producción; en la API
    el entorno no cambia ninguna respuesta (solo lo leen el worker y el razonador).
    """
    return Ajustes(**_comun(api_origen=ORIGEN_SGA, entorno="desarrollo", **extra))


def config_cuentas_locales(**extra) -> Ajustes:
    """Etapa de pruebas: cuentas locales y PDF del sílabo (solo en desarrollo)."""
    return Ajustes(**_comun(api_origen=ORIGEN_LOCAL, entorno="desarrollo", cuentas_locales=True, **extra))


# --- Conexiones e IA simuladas ------------------------------------------------------------------

class FabricaConexiones:
    """Conexiones nuevas sobre el esquema de la prueba. Con `caida=True` falla como una base caída."""

    def __init__(self, esquema: str):
        self.esquema, self.caida, self.abiertas = esquema, False, []

    def __call__(self) -> psycopg.Connection:
        if self.caida:
            raise psycopg.OperationalError("conexión rechazada (base caída en la prueba)")
        c = conectar()
        c.autocommit = True
        c.execute(f"set search_path to {self.esquema}")
        self.abiertas.append(c)
        return c

    def cerrar(self) -> None:
        for c in self.abiertas:
            c.close()
        self.abiertas.clear()


class TransporteIA(httpx.MockTransport):
    """Servidor de IA simulado para /salud: sirve el modelo configurado o, con `caido=True`, no responde."""

    def __init__(self):
        self.caido = False
        super().__init__(self._manejar)

    def _manejar(self, request: httpx.Request) -> httpx.Response:
        if self.caido:
            raise httpx.ConnectError("servidor de IA caído (prueba)", request=request)
        return httpx.Response(200, json={"data": [{"id": MODELO, "max_model_len": 8192}]})


# --- Escenario ----------------------------------------------------------------------------------

@dataclass
class Escenario:
    aid: str                 # Proyecto Formativo importado del SGA simulado (dueño: DOCENTE)
    rid: str                 # cuestionario generado con el cliente LLM falso, validado
    rid_sin_validar: str     # ficha de clase generada, sin validar
    rid_presentacion: str    # presentación validada con una imagen guardada
    trabajo_id: str
    pedido_id: str           # pedido del chat de ajustes (en cola)
    item_id: str             # primera pregunta del cuestionario
    sesion_docente: str
    sesion_admin: str
    sesion_local: str
    sesion_otro: str         # docente sin acceso al Proyecto Formativo


def _fila(conn, sql, params=()):
    return conn.execute(sql, params).fetchone()


def escenario_completo(conn) -> Escenario:
    """Siembra todo lo que las rutas necesitan para responder 2xx, en el esquema de `conn`."""
    fabrica = FabricaConexiones(conn._esquema)
    perfiles = cargar_perfiles(RAIZ / "agentes")
    asignaturas = ServicioAsignaturas(cargar_catalogo(RAIZ / "kb/catalogo.yaml"), perfiles)
    auth = ServicioAuth(SECRETO, ProveedorSimulado(SGA), asignaturas, bitacora=lambda: closing(fabrica()))
    recursos = ServicioRecursos(perfiles)
    momentos = ServicioMomentos(recursos)
    try:
        # Proyecto Formativo importado del SGA simulado (ingreso real con el proveedor simulado).
        sesion_docente = auth.ingresar(USUARIO_SGA, CLAVE_SGA, "127.0.0.1")
        aid = next(m["asignatura_id"] for m in asignaturas.materias(DOCENTE) if m["asignatura_id"])
        aid = str(aid)

        # Recursos con el worker y el revisor falsos de test_generacion_api / test_coordinador.
        previos = {h: WORKERS.get(h) for h in ("cuestionario", "ficha_clase")}
        WORKERS["cuestionario"], WORKERS["ficha_clase"] = WorkerPrueba(), WorkerPrueba("ficha_clase")
        try:
            trabajos = {}
            # Uno por transacción: con el mismo `creado` el orden de los listados dependería de los UUID.
            for herramienta in ("cuestionario", "ficha_clase"):
                r = recursos.generar(UUID(aid), DOCENTE, Ambito("clase", AMBITO_CLASE), [herramienta], 4, "", None)
                trabajos[herramienta] = r["trabajos"][0]["id"]
                assert procesar_uno(conn, cliente_revisor(), perfiles, "contrato", 360)
        finally:
            for h, w in previos.items():
                if w is None:
                    WORKERS.pop(h, None)
                else:
                    WORKERS[h] = w
        rid = str(_fila(conn, "select id from recurso where trabajo_id=%s", (trabajos["cuestionario"],))["id"])
        rid_ficha = str(_fila(conn, "select id from recurso where trabajo_id=%s", (trabajos["ficha_clase"],))["id"])
        recursos.validar(UUID(aid), UUID(rid), DOCENTE, 0)
        item_id = _fila(conn, "select contenido->0->>'item_id' i from recurso where id=%s", (rid,))["i"]

        # Presentación con una imagen guardada (el worker real busca imágenes en la red: se siembra por SQL).
        guardar_imagen(conn, Imagen(PNG, "image/png", "Autor de prueba", "Licencia de prueba", "Pruebas", ""))
        diapositiva = {"titulo": "Diapositiva", "puntos": ["Uno", "Dos"], "notas": "Notas suficientes para el docente.",
                       "imagen_busqueda": "computer code", "imagen": None}
        presentacion = {"titulo": "Presentación de prueba", "diapositivas": [dict(diapositiva) for _ in range(6)]}
        presentacion["diapositivas"][0]["imagen"] = Imagen(PNG, "image/png", "Autor de prueba", "Licencia de prueba",
                                                           "Pruebas", "").credito()
        t = _fila(conn, "select agente,parametros,version_silabo from trabajo t join recurso r on r.trabajo_id=t.id "
                        "where t.id=%s", (trabajos["cuestionario"],))
        tid = _fila(conn, "insert into trabajo (asignatura_id,agente,ambito_tipo,ambito_id,herramienta,parametros,estado) "
                          "values (%s,%s,'clase',%s,'presentacion',%s,'listo') returning id",
                    (aid, t["agente"], AMBITO_CLASE, Jsonb(t["parametros"])))["id"]
        rid_presentacion = str(_fila(
            conn, "insert into recurso (trabajo_id,asignatura_id,ambito_id,herramienta,version_silabo,contenido,evidencia,"
                  "estado,validado_por,validado_en) values (%s,%s,%s,'presentacion',%s,%s,%s,'listo',%s,"
                  "'2026-12-01T10:00:00+00:00') returning id",
            (tid, aid, AMBITO_CLASE, t["version_silabo"], Jsonb({"presentacion": presentacion}),
             Jsonb({"borrador": True}), DOCENTE))["id"])

        # Chat de ajustes: un pedido en cola sobre el cuestionario.
        pedido = ServicioChat(recursos).enviar(UUID(aid), DOCENTE, uuid4(), "Haz más precisa la pregunta 1",
                                               UUID(rid), 0)
        pedido_id = str(pedido["id"])

        # Plan de evaluación con pesos confirmados por el docente.
        momentos.plan_evaluacion(UUID(aid), DOCENTE)  # encola la clasificación con IA si hace falta
        conn.execute("update clasificacion_silabo set estado='lista', tipos='{}'::jsonb where asignatura_id=%s", (aid,))
        plan = momentos.plan_evaluacion(UUID(aid), DOCENTE)
        pesos = {a["clave"]: a["peso_bloque"] for a in plan["actividades"] if a["evaluable"] and a["calificacion"]}
        momentos.guardar_pesos(UUID(aid), DOCENTE, pesos)

        # Consumo de tokens: el cliente LLM falso no registra llamadas; se siembran dos (una fallida y reciente,
        # que el monitor cuenta en su ventana de 15 minutos).
        for rol, entrada, salida, ok, hace in (("worker", 12_000, 3_000, True, "1 hour"),
                                                ("revisor", 4_000, 500, False, "5 minutes")):
            conn.execute("insert into llamada_llm (trabajo_id,asignatura_id,rol,tokens_entrada,tokens_salida,segundos,ok,"
                         "creado,modelo,tokens_cache,costo_usd) values (%s,%s,%s,%s,%s,2.5,%s,now()-%s::interval,"
                         "'deepseek-v4-pro',1000,0.0125)", (trabajos["cuestionario"], aid, rol, entrada, salida, ok, hace))

        # Cuenta local (etapa de pruebas), con hash de pocas iteraciones.
        conn.execute("insert into cuenta_local (correo,nombre,clave_hash,creada_por) values (%s,%s,%s,%s)",
                     (CUENTA_LOCAL, "Cuenta Local de Prueba", hashear(CLAVE_LOCAL, iteraciones=1000), ADMIN))

        return Escenario(
            aid=aid, rid=rid, rid_sin_validar=rid_ficha, rid_presentacion=rid_presentacion,
            trabajo_id=str(trabajos["cuestionario"]), pedido_id=pedido_id, item_id=item_id,
            sesion_docente=sesion_docente, sesion_admin=auth.sesion_directa(ADMIN),
            sesion_local=auth.sesion_directa(CUENTA_LOCAL), sesion_otro=auth.sesion_directa("otro.docente@uti.edu.ec"))
    finally:
        fabrica.cerrar()
