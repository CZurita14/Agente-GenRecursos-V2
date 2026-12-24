"""Plan de evaluación implícito en el sílabo: reglas + IA (una vez por versión del sílabo) (V3-3).

`plan_actividades` une lo que leen las reglas con lo que la IA clasificó para las columnas sin rótulo.
`solicitar_clasificacion` encola, como máximo una vez por huella del sílabo, el trabajo que hace el worker
(`procesar_clasificacion`). Si no hay columnas sin rótulo, no se llama a la IA.

Las consultas van por el ORM de Django (conexión por hilo): fuera de un `atomic()` en autocommit, como antes
sobre el puente; `solicitar_clasificacion` abre su propia transacción (o un savepoint dentro de la de quien
llama). `procesar_clasificacion` corre en el worker, sobre la conexión del ORM de su hilo.
"""
import hashlib
import logging

from django.db import connection, transaction

from app.cola.trabajos import Ambito, encolar, renovar_lease, terminar
from app.db.crudo import conexion_perdida
from app.evaluacion.clasificador import Actividad, actividad_de, clasificar, sin_duplicados, textos_de
from app.evaluacion.ia import clasificar_con_ia
from app.evaluacion.norma import Norma, norma_de
from app.llm.cliente import ServidorNoDisponible
from app.nucleo.expresiones import Ahora
from app.silabo.modelo import SilaboUTI
from app.silabo.nivel import es_posgrado

registro = logging.getLogger(__name__)
HERRAMIENTA = "clasificacion"


def huella(silabo: SilaboUTI) -> str:
    return hashlib.sha256(silabo.model_dump_json().encode("utf-8")).hexdigest()


def sin_rotulo(silabo: SilaboUTI, norma: Norma | None) -> dict[str, str]:
    """Texto de las columnas que las reglas no reconocen, por clave «M1-S4/autonomo»."""
    textos = textos_de(silabo)
    return {f"{a.sesion}/{a.columna}": textos[f"{a.sesion}/{a.columna}"]
            for a in clasificar(silabo, norma) if a.origen == "sin_rotulo"}


def _lectura_incompleta(silabo: SilaboUTI, por_clasificar: dict[str, str], tipos: dict[str, str]) -> bool:
    """Posgrado leído con las reglas de grado (solo unas columnas pasaron por la IA): hay que volver a pedirlo."""
    return (es_posgrado(silabo.carrera, silabo.proyecto_formativo.codigo)
            and bool(por_clasificar.keys() - tipos.keys()))


def _clasificacion(asignatura_id, h: str, *, bloquear: bool = False) -> dict | None:
    """select estado, tipos from clasificacion_silabo where asignatura_id=%s and huella=%s [for update]."""
    from app.nucleo.models import ClasificacionSilabo
    qs = ClasificacionSilabo.objects.filter(asignatura_id=asignatura_id, huella=h)
    if bloquear:
        qs = qs.select_for_update()
    return next(iter(qs.values("estado", "tipos")), None)


def plan_actividades(asignatura_id, silabo: SilaboUTI) -> tuple[list[Actividad], str]:
    """Actividades del sílabo y el estado de la IA: no_necesaria | pendiente | en_curso | lista | error."""
    norma = norma_de(silabo.proyecto_formativo.modalidad)
    actividades = clasificar(silabo, norma)
    if not any(a.origen == "sin_rotulo" for a in actividades):
        return actividades, "no_necesaria"
    fila = _clasificacion(asignatura_id, huella(silabo))
    if fila is None:
        return actividades, "pendiente"
    if fila["estado"] != "lista":
        return actividades, fila["estado"]
    textos = textos_de(silabo)
    tipos = fila["tipos"]
    if _lectura_incompleta(silabo, sin_rotulo(silabo, norma), tipos):
        return actividades, "pendiente"
    resultado = []
    for a in actividades:
        clave = f"{a.sesion}/{a.columna}"
        if a.origen == "sin_rotulo" and clave in tipos:
            resultado.append(actividad_de(a.sesion, a.columna, tipos[clave], textos[clave], norma, "ia"))
        else:
            resultado.append(a)
    return sin_duplicados(resultado), "lista"


def solicitar_clasificacion(asignatura_id, agente: str, silabo: SilaboUTI) -> str:
    """Encola la clasificación con IA si hace falta y no está hecha ni en curso; devuelve el estado."""
    from app.nucleo.models import ClasificacionSilabo
    faltan = sin_rotulo(silabo, norma_de(silabo.proyecto_formativo.modalidad))
    if not faltan:
        return "no_necesaria"
    h = huella(silabo)
    with transaction.atomic():  # Antes `conn.transaction()`: el FOR UPDATE, el encolado y el upsert juntos.
        # FOR UPDATE no puede bloquear una fila que aún no existe: sin este candado, dos solicitudes a la vez
        # encolaban dos clasificaciones. La que espera lee después la fila ya confirmada.
        with connection.cursor() as cur:
            cur.execute("select pg_advisory_xact_lock(hashtextextended(%s, 4243))", (f"{asignatura_id}:{h}",))
        fila = _clasificacion(asignatura_id, h, bloquear=True)
        if fila is not None and (fila["estado"] == "en_curso" or (
                fila["estado"] == "lista" and not _lectura_incompleta(silabo, faltan, fila["tipos"]))):
            return fila["estado"]
        trabajo_id = encolar(asignatura_id=asignatura_id, agente=agente, ambito=Ambito("asignatura", "asignatura"),
                             herramienta=HERRAMIENTA, parametros={"silabo": silabo.model_dump(mode="json"), "huella": h},
                             tipo="clasificacion")
        # insert … values (…,'en_curso',…) on conflict (asignatura_id, huella) do update set estado='en_curso',
        # trabajo_id=excluded.trabajo_id, actualizado=now(). `actualizado` no se envía: toma su DEFAULT now(), así que
        # excluded.actualizado es el mismo now() de la transacción. `creado` no se toca, como antes.
        ClasificacionSilabo.objects.bulk_create(
            [ClasificacionSilabo(asignatura_id=asignatura_id, huella=h, estado="en_curso", trabajo_id=trabajo_id)],
            update_conflicts=True, unique_fields=["asignatura_id", "huella"],
            update_fields=["estado", "trabajo_id", "actualizado"])
    return "en_curso"


def procesar_clasificacion(trabajo, cliente, worker_id: str, lease_s: int) -> None:
    """Trabajo del worker: la IA clasifica las columnas sin rótulo y se guarda su tipo."""
    from app.nucleo.models import ClasificacionSilabo
    cerco = dict(worker_id=worker_id, lease_version=trabajo.lease_version)
    silabo = SilaboUTI.model_validate(trabajo.parametros["silabo"])
    h = trabajo.parametros["huella"]
    fila = ClasificacionSilabo.objects.filter(asignatura_id=trabajo.asignatura_id, huella=h)
    try:
        norma = norma_de(silabo.proyecto_formativo.modalidad)
        items = sin_rotulo(silabo, norma)
        pf = silabo.proyecto_formativo
        tipos = clasificar_con_ia(
            cliente, pf.nombre, pf.modalidad, items, ya_reconocidas=sum(a.evaluable for a in clasificar(silabo, norma)),
            posgrado=es_posgrado(silabo.carrera, pf.codigo),
            trabajo_id=trabajo.id, asignatura_id=trabajo.asignatura_id,
            renovar=lambda: renovar_lease(trabajo.id, worker_id, lease_s, lease_version=trabajo.lease_version))
    except ServidorNoDisponible:
        raise  # El orquestador lo pone en espera y se reintenta; sigue «en_curso».
    except Exception as error:
        if not conexion_perdida(error):  # Con la base cortada sigue «en_curso»: el trabajo se retoma.
            fila.update(estado="error", actualizado=Ahora())
        raise error
    with transaction.atomic():
        fila.update(estado="lista", tipos=tipos, actualizado=Ahora())
        terminar(trabajo.id, "listo", **cerco)


# --- Pesos confirmados por el docente (V4-4) ----------------------------------------------------

def pesos_confirmados(asignatura_id, h: str) -> tuple[dict | None, bool]:
    """(fila de esta versión del sílabo o None, hay pesos confirmados de otra versión)."""
    from app.nucleo.models import PesosDocente
    # select pesos, confirmado_por, confirmado_en from pesos_docente where asignatura_id=%s and huella=%s
    fila = next(iter(PesosDocente.objects.filter(asignatura_id=asignatura_id, huella=h)
                     .values("pesos", "confirmado_por", "confirmado_en")), None)
    # select 1 from pesos_docente where asignatura_id=%s and huella<>%s limit 1 (`huella` es NOT NULL: el NOT
    # del ORM equivale a `<>`).
    otra = PesosDocente.objects.filter(asignatura_id=asignatura_id).exclude(huella=h).exists()
    return fila, fila is None and otra


def guardar_pesos(asignatura_id, h: str, pesos: dict[str, float], correo: str) -> None:
    from app.nucleo.models import PesosDocente
    # insert … on conflict (asignatura_id, huella) do update set pesos=excluded.pesos,
    # confirmado_por=excluded.confirmado_por, confirmado_en=now(). `confirmado_en` no se envía: toma su DEFAULT
    # now(), así que excluded.confirmado_en es el mismo now() de la transacción.
    PesosDocente.objects.bulk_create(
        [PesosDocente(asignatura_id=asignatura_id, huella=h, pesos=pesos, confirmado_por=correo)],
        update_conflicts=True, unique_fields=["asignatura_id", "huella"],
        update_fields=["pesos", "confirmado_por", "confirmado_en"])


def borrar_pesos(asignatura_id, h: str) -> None:
    from app.nucleo.models import PesosDocente
    # delete from pesos_docente where asignatura_id=%s and huella=%s (sin relaciones inversas ni señales: un
    # solo DELETE).
    PesosDocente.objects.filter(asignatura_id=asignatura_id, huella=h).delete()
