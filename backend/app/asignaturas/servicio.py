"""Permisos por UUID de asignatura, comprobados dentro de la transacción.

Los servicios van por el ORM de Django (conexión por hilo, `transaction.atomic()`). `exigir_acceso(conn, …)`
conserva su versión SQL sobre la conexión del puente de quien llama: el `for share` tiene que vivir en la
transacción de esa conexión. Los servicios de este módulo usan `exigir_acceso_orm` dentro de su `atomic()`.
"""
from contextlib import contextmanager

from django.db import OperationalError, connection, transaction
from psycopg.errors import LockNotAvailable
from django.db.models import Case, F, FilteredRelation, Q, TextField, Value, When
from django.db.models.fields.json import KT

from app.errores import ErrorDominio

from app.agentes.facultades import enrutar
from app.silabo.menu import clases_cambiadas, construir_menu
from app.silabo.modelo import SilaboUTI


# TEMPORAL: la retira la 12e. Solo la llama `chat/ejecutor.procesar_chat` con el `conn` del puente del worker,
# en la misma transacción que `cola.trabajos.terminar`/`renovar_lease` (regla T12-4 b).
def exigir_acceso(conn, aid, correo, *, editar=False):
    """Requiere transacción externa; retiene a la asignatura hasta terminar la operación.

    Una asignatura cuya materia el SGA ya no lista (`activa_sga` falso) se trata como inexistente.
    """
    fila = conn.execute("select * from asignatura where id=%s for share", (aid,)).fetchone()
    if fila is None or not fila["activa_sga"]:
        raise ErrorDominio(404, "Proyecto Formativo inexistente")
    # Nueva sentencia, nueva instantánea READ COMMITTED DESPUÉS de obtener el lock.
    # Un JOIN en la sentencia anterior podía conservar un permiso ya revocado.
    permiso = conn.execute("select rol from asignatura_acceso where asignatura_id=%s and correo=%s",
                           (aid, correo)).fetchone()
    rol = "dueno" if fila["dueno"] == correo else (permiso["rol"] if permiso else None)
    if rol is None or (editar and rol == "lector"):
        raise ErrorDominio(403, "Sin permiso sobre el Proyecto Formativo")
    return fila, rol


def exigir_acceso_orm(aid, correo, *, editar=False):
    """`exigir_acceso` sobre la conexión del ORM: requiere un `transaction.atomic()` abierto.

    Devuelve la `Asignatura` (retenida con `for share` hasta el fin del `atomic()`) y el rol.
    """
    from app.nucleo.models import Asignatura, AsignaturaAcceso
    if not connection.in_atomic_block:
        raise RuntimeError("exigir_acceso_orm requiere transaction.atomic()")
    # `select_for_update()` solo emite FOR UPDATE / FOR NO KEY UPDATE: el ORM no expresa FOR SHARE, que
    # deja leer y retener la fila a varios a la vez. Se usa `raw()` con el SQL literal.
    fila = next(iter(Asignatura.objects.raw("select * from asignatura where id=%s for share", [aid])), None)
    if fila is None or not fila.activa_sga:
        raise ErrorDominio(404, "Proyecto Formativo inexistente")
    # Nueva sentencia, nueva instantánea READ COMMITTED DESPUÉS de obtener el lock.
    permiso = AsignaturaAcceso.objects.filter(asignatura_id=aid, correo=correo).values_list("rol", flat=True)
    permiso = next(iter(permiso), None)
    rol = "dueno" if fila.dueno == correo else permiso
    if rol is None or (editar and rol == "lector"):
        raise ErrorDominio(403, "Sin permiso sobre el Proyecto Formativo")
    return fila, rol


def como_fila(asignatura) -> dict:
    """La `Asignatura` como la fila de `select *` que devolvía el puente (columna → valor)."""
    return {f.attname: getattr(asignatura, f.attname) for f in asignatura._meta.concrete_fields}


@contextmanager
def acceso_orm(aid, correo, *, editar=False, lock_timeout=True):
    """`transaction.atomic()` con el permiso comprobado: entrega (fila de la asignatura, rol).

    Reemplaza a `conn.transaction()` + `set local lock_timeout to '2s'` + `exigir_acceso(conn, …)`: el FOR
    SHARE y la relectura del permiso quedan en la misma transacción que la operación que protegen.
    """
    with transaction.atomic():
        if lock_timeout:
            _lock_timeout()
        try:
            fila, rol = exigir_acceso_orm(aid, correo, editar=editar)
        except OperationalError as error:
            # El ORM envuelve el error de psycopg. El `lock_timeout` del permiso se entrega como antes
            # (`psycopg.errors.LockNotAvailable`), que FastAPI y las vistas responden con 503. Solo el del permiso:
            # es la excepción pública de `exigir_acceso` desde la Tarea 6, y todos los servicios (también el chat)
            # pasan por aquí. Las demás consultas del ORM dan `django.db.OperationalError` (el mismo 503).
            if isinstance(error.__cause__, LockNotAvailable):
                raise error.__cause__ from None
            raise
        yield como_fila(fila), rol


def _lock_timeout() -> None:
    with connection.cursor() as cur:
        cur.execute("set local lock_timeout to '2s'")


def _menu(silabo):
    return [s.model_dump(mode="json") for s in construir_menu(silabo)]


# TEMPORAL: la retira la 12e. Copia del upsert de `agentes.orquestador.crear_asignatura(conn)`, que corre
# sobre el puente y no puede entrar en el `atomic()` de `guardar`.
def _crear_asignatura(*, dueno: str, silabo: SilaboUTI, catalogo, perfiles):
    from app.nucleo.models import Asignatura
    agente = enrutar(silabo.facultad, catalogo, perfiles)
    pf = silabo.proyecto_formativo
    # insert … on conflict (dueno,codigo_pf) do update set version_silabo, agente, silabo … returning id.
    fila = Asignatura(dueno=dueno, codigo_pf=pf.codigo, version_silabo=pf.version, agente=agente,
                      silabo=silabo.model_dump(mode="json"))
    Asignatura.objects.bulk_create([fila], update_conflicts=True, unique_fields=["dueno", "codigo_pf"],
                                   update_fields=["version_silabo", "agente", "silabo"])
    return fila.pk


class ServicioAsignaturas:
    def __init__(self, catalogo, perfiles):
        self.catalogo, self.perfiles = catalogo, perfiles

    def guardar(self, correo, silabo):
        from app.nucleo.models import Asignatura
        with transaction.atomic():
            _lock_timeout()
            # FOR UPDATE no puede bloquear una fila que aún no existe.
            clave = f"{len(correo)}:{correo}{silabo.proyecto_formativo.codigo}"
            with connection.cursor() as cur:
                cur.execute("select pg_advisory_xact_lock(hashtextextended(%s,0))", (clave,))
            anterior = next(iter(Asignatura.objects.select_for_update()
                                 .filter(dueno=correo, codigo_pf=silabo.proyecto_formativo.codigo)
                                 .values_list("silabo", flat=True)), None)
            aid = _crear_asignatura(dueno=correo, silabo=silabo, catalogo=self.catalogo, perfiles=self.perfiles)
            cambios = (clases_cambiadas(SilaboUTI.model_validate(anterior), silabo)
                       if anterior is not None else {s.id for m in silabo.momentos for s in m.sesiones})
            agente = Asignatura.objects.filter(id=aid).values_list("agente", flat=True).get()
            return {"id": str(aid), "agente": agente, "menu": _menu(silabo),
                    "clases_cambiadas": sorted(cambios)}

    def materias(self, correo):
        """Las materias que el SGA lista al docente y el resultado de importar cada sílabo."""
        from app.nucleo.models import MateriaSga
        filas = (MateriaSga.objects.filter(correo=correo).order_by("codigo_pf", "paralelo", "id_sga")
                 .values("id_sga", "codigo_pf", "paralelo", "nombre", "carrera", "estado_sga", "estado",
                         "asignatura_id"))
        return [{**f, "asignatura_id": str(f["asignatura_id"]) if f["asignatura_id"] else None} for f in filas]

    def listar(self, correo):
        from app.nucleo.models import Asignatura
        # left join asignatura_acceso p on p.asignatura_id=a.id and p.correo=<correo>: la condición va en el
        # ON (FilteredRelation), así cada asignatura sale una vez aunque tenga otros accesos.
        filas = (Asignatura.objects
                 .alias(p=FilteredRelation("asignaturaacceso", condition=Q(asignaturaacceso__correo=correo)))
                 .filter(Q(dueno=correo) | Q(p__correo=correo), activa_sga=True)
                 .annotate(nombre=KT("silabo__proyecto_formativo__nombre"),
                           rol=Case(When(dueno=correo, then=Value("dueno")), default=F("p__rol"),
                                    output_field=TextField()))
                 .order_by("creado", "id")
                 .values("id", "dueno", "codigo_pf", "version_silabo", "agente", "nombre", "rol"))
        return list(filas)

    def menu(self, aid, correo):
        with transaction.atomic():
            _lock_timeout()
            fila, rol = exigir_acceso_orm(aid, correo)
            silabo = SilaboUTI.model_validate(fila.silabo)
            return {"id": str(aid), "rol": rol, "version_silabo": fila.version_silabo, "menu": _menu(silabo)}
