"""Enrutamiento y despacho deterministas; todo razonamiento usa el cliente local."""
import logging
from dataclasses import dataclass
from uuid import UUID

from django.db import transaction

from app.agentes.coordinador import Coordinador, LeasePerdido
from app.agentes.facultades import enrutar
from app.agentes.mensajes import Encargo
from app.agentes.planificador import PERFILES, perfil_por_nivel
from app.agentes.workers import WORKERS
from app.agentes.workers.definiciones import DEFINICIONES
from app.cola.trabajos import Ambito, encolar, poner_en_espera, renovar_lease, terminar, tomar_siguiente
from app.db.crudo import conexion_perdida
from app.llm.cliente import JsonInvalido, ServidorNoDisponible
from app.silabo.contexto import contexto_ambito
from app.silabo.modelo import SilaboUTI
from app.silabo.nivel import es_posgrado

registro = logging.getLogger(__name__)
MAX_INTENTOS_RECUPERACION = 5


def crear_asignatura(*, dueno: str, silabo: SilaboUTI, catalogo, perfiles) -> UUID:
    agente = enrutar(silabo.facultad, catalogo, perfiles)
    pf = silabo.proyecto_formativo
    from app.nucleo.models import Asignatura
    fila = Asignatura(dueno=dueno, codigo_pf=pf.codigo, version_silabo=pf.version, agente=agente,
                      silabo=silabo.model_dump(mode="json"))
    with transaction.atomic():
        # insert … on conflict (dueno,codigo_pf) do update set version_silabo, agente, silabo … returning id.
        Asignatura.objects.bulk_create([fila], update_conflicts=True, unique_fields=["dueno", "codigo_pf"],
                                       update_fields=["version_silabo", "agente", "silabo"])
    return fila.pk


@dataclass(frozen=True)
class SolicitudGeneracion:
    asignatura_id: UUID
    ambito: Ambito
    herramientas: list[str]
    cantidad: int = 12
    instrucciones: str = ""
    perfil_dificultad: str | None = None


def crear_trabajos(solicitud: SolicitudGeneracion) -> list[UUID]:
    """Valida la solicitud y encola un trabajo por herramienta, todos o ninguno.

    Abre su `atomic()`; dentro de la transacción de quien llama (`ServicioRecursos.generar`, el chat), un savepoint.
    """
    from app.nucleo.models import Asignatura
    if solicitud.perfil_dificultad is not None and solicitud.perfil_dificultad not in PERFILES:
        raise ValueError("perfil de dificultad desconocido")
    if not solicitud.herramientas or any(h not in WORKERS or h not in DEFINICIONES for h in solicitud.herramientas):
        raise ValueError("herramienta desconocida o selección vacía")
    if any(DEFINICIONES[h].ambito != solicitud.ambito.tipo for h in solicitud.herramientas):
        raise ValueError("herramienta de otro ámbito")
    if type(solicitud.cantidad) is not int or not 1 <= solicitud.cantidad <= 40:
        raise ValueError("cantidad debe ser un entero entre 1 y 40")
    if len(set(solicitud.herramientas)) != len(solicitud.herramientas):
        raise ValueError("herramientas duplicadas en la solicitud")
    with transaction.atomic():
        # FOR SHARE: `select_for_update()` no lo emite; `raw()` con el SQL literal (como `exigir_acceso`).
        asignatura = next(iter(Asignatura.objects.raw("select * from asignatura where id=%s for share",
                                                      [solicitud.asignatura_id])), None)
        if asignatura is None:
            raise ValueError("Proyecto Formativo inexistente")
        silabo = SilaboUTI.model_validate(asignatura.silabo)
        contexto = contexto_ambito(silabo, solicitud.ambito)  # Falla antes de encolar si el ámbito no existe.
        for h in solicitud.herramientas:
            # Sin lo que el esquema necesita (rúbrica, sesiones, RA) no se gasta GPU.
            if motivo := DEFINICIONES[h].requisitos(contexto):
                raise ValueError(motivo)
        # El trabajo conserva una instantánea: subir otro sílabo no cambia un trabajo en curso.
        parametros = dict(cantidad=solicitud.cantidad, instrucciones=solicitud.instrucciones,
                          silabo=asignatura.silabo, version_silabo=asignatura.version_silabo)
        if solicitud.perfil_dificultad is not None:
            parametros["perfil_dificultad"] = solicitud.perfil_dificultad
        from app.momentos.contexto import material_momento

        def con_material(h: str) -> dict:
            # Instantánea del contexto del docente y de la guía validada del momento.
            material = material_momento(solicitud.asignatura_id, solicitud.ambito.tipo, solicitud.ambito.id, h)
            return {**parametros, "material_momento": material} if material else parametros
        return [encolar(asignatura_id=solicitud.asignatura_id, agente=asignatura.agente,
                        ambito=solicitud.ambito, herramienta=h, parametros=con_material(h))
                for h in solicitud.herramientas]


def _fuentes_guia(trabajo, silabo, ctx, config, perfil=None) -> dict:
    """Bibliografía del sílabo y fuentes web (SearchAPI) del momento: solo para la guía de estudio."""
    from app.agentes.mensajes import leer
    from app.fuentes.searchapi import bibliografia_silabo, fuentes_momento
    from app.momentos.trazabilidad import numero_momento
    previos = leer(trabajo.id, Encargo)
    if previos:
        return previos[0].fuentes  # Al reanudar, las mismas fuentes con las que empezó.
    web = []
    if config is not None and (n := numero_momento(ctx.clase_id)) is not None:
        fb = perfil.fuentes_bibliograficas if perfil is not None else None
        web = fuentes_momento(config, trabajo.asignatura_id, n, list(ctx.contenidos), ctx.carrera,
                              bases=tuple(fb.bases) if fb else ("google_scholar",), desde=fb.desde if fb else None)
    return {"silabo": bibliografia_silabo(silabo), "web": web}


def _agotar(trabajo, cerco) -> None:
    """Cierra en error el trabajo que agotó sus recuperaciones y, con él, lo que lo esperaba.

    Sin esto la clasificación quedaría «en_curso» (y `solicitar_clasificacion` no la volvería a encolar) y el pedido
    de chat, abierto. Todo en una transacción y solo si el trabajo sigue siendo de este worker.
    """
    from app.chat.servicio import SIN_COMPLETAR
    from app.nucleo.expresiones import Ahora
    from app.nucleo.models import ChatPedido, ClasificacionSilabo
    with transaction.atomic():
        if not terminar(trabajo.id, "error", "límite de recuperaciones agotado", **cerco):
            return
        if trabajo.tipo == "clasificacion":
            ClasificacionSilabo.objects.filter(trabajo_id=trabajo.id, estado="en_curso").update(
                estado="error", actualizado=Ahora())
        elif trabajo.tipo == "chat":
            ChatPedido.objects.filter(trabajo_id=trabajo.id, estado__in=("en_cola", "procesando")).update(
                estado="error", respuesta=SIN_COMPLETAR)


def procesar_uno(cliente, perfiles, worker_id: str, lease_s: int, razonador=None, config=None) -> bool:
    """Toma y procesa un trabajo sobre la conexión del ORM del hilo; False si no hay ninguno.

    Si la base se corta a mitad del trabajo, el error sube sin cerrarlo: Django reconectaría en la siguiente
    consulta y dejaría en 'error' un trabajo sano. Queda con su lease y se retoma cuando venza.
    """
    trabajo = tomar_siguiente(worker_id, lease_s)
    if trabajo is None:
        return False
    cerco = dict(worker_id=worker_id, lease_version=trabajo.lease_version)
    try:
        if trabajo.intentos >= MAX_INTENTOS_RECUPERACION:
            _agotar(trabajo, cerco)
            return True
        if trabajo.tipo == 'chat':
            from app.chat.ejecutor import procesar_chat
            procesar_chat(trabajo, cliente, perfiles, worker_id, lease_s)  # El chat no consulta el razonador.
            return True
        if trabajo.tipo == 'clasificacion':
            from app.evaluacion.servicio import procesar_clasificacion
            procesar_clasificacion(trabajo, cliente, worker_id, lease_s)  # Plan implícito en el sílabo.
            return True
        silabo = SilaboUTI.model_validate(trabajo.parametros["silabo"])
        ctx = contexto_ambito(silabo, trabajo.ambito)
        encargo = Encargo(
            trabajo_id=trabajo.id, asignatura_id=trabajo.asignatura_id,
            codigo_pf=ctx.codigo_pf, version_silabo=ctx.version_silabo,
            carrera=ctx.carrera, nivel=ctx.nivel, ambito=trabajo.ambito,
            herramienta=trabajo.herramienta, perfil_dificultad=trabajo.parametros.get("perfil_dificultad", perfil_por_nivel(
                ctx.nivel, es_posgrado(ctx.carrera, ctx.codigo_pf))),
            instrucciones=trabajo.parametros.get("instrucciones", ""),
            material_momento=trabajo.parametros.get("material_momento", ""),
            fuentes=_fuentes_guia(trabajo, silabo, ctx, config, perfiles.get(trabajo.agente)) if trabajo.herramienta == "guia_estudio" else {},
        )
        Coordinador(perfiles[trabajo.agente], WORKERS, cliente, razonador=razonador).ejecutar(
            trabajo, encargo, ctx,
            lambda: renovar_lease(trabajo.id, worker_id, lease_s, lease_version=trabajo.lease_version),
        )
    except LeasePerdido:
        registro.info("lease perdido: trabajo_id=%s", trabajo.id)
    except ServidorNoDisponible:
        poner_en_espera(trabajo.id, **cerco)
    except Exception as error:
        if conexion_perdida(error):
            raise
        # Se conserva solo el tipo en la BD: el texto de una excepción de un SDK
        # puede contener prompts o credenciales. El log tampoco imprime esos cuerpos.
        nombre = type(error).__name__
        detalle = "JSON inválido tras los reintentos" if isinstance(error, JsonInvalido) else f"{nombre}: no se pudo completar el trabajo"
        terminar(trabajo.id, "error", detalle, **cerco)
        registro.error("trabajo_id=%s error=%s", trabajo.id, nombre)
    return True
