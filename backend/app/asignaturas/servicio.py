"""Permisos por UUID de asignatura, comprobados dentro de la transacción.

Todo va por el ORM de Django (conexión por hilo, `transaction.atomic()`). `exigir_acceso` exige un `atomic()`
abierto: su `for share` vive en la misma transacción que la operación que protege.
"""
from contextlib import contextmanager

from django.db import OperationalError, connection, transaction
from psycopg.errors import LockNotAvailable
from django.db.models import Case, F, FilteredRelation, Q, TextField, Value, When
from django.db.models.fields.json import KT

from app.errores import ErrorDominio

from app.agentes.orquestador import crear_asignatura
from app.silabo.menu import clases_cambiadas, construir_menu
from app.silabo.modelo import SilaboUTI


def exigir_acceso(aid, correo, *, editar=False):
    """Requiere un `transaction.atomic()` abierto; devuelve la `Asignatura` y el rol.

    La asignatura queda retenida (`for share`) hasta el fin del `atomic()`. Una cuya materia el SGA ya no lista
    (`activa_sga` falso) se trata como inexistente.
    """
    from app.nucleo.models import Asignatura, AsignaturaAcceso
    if not connection.in_atomic_block:
        raise RuntimeError("exigir_acceso requiere transaction.atomic()")
    # `select_for_update()` solo emite FOR UPDATE / FOR NO KEY UPDATE: el ORM no expresa FOR SHARE, que
    # deja leer y retener la fila a varios a la vez. Se usa `raw()` con el SQL literal.
    fila = next(iter(Asignatura.objects.raw("select * from asignatura where id=%s for share", [aid])), None)
    if fila is None or not fila.activa_sga:
        raise ErrorDominio(404, "Proyecto Formativo inexistente")
    # Nueva sentencia, nueva instantánea READ COMMITTED DESPUÉS de obtener el lock.
    # Un JOIN en la sentencia anterior podía conservar un permiso ya revocado.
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

    Lleva `set local lock_timeout to '2s'` (salvo `lock_timeout=False`) y `exigir_acceso`: el FOR
    SHARE y la relectura del permiso quedan en la misma transacción que la operación que protegen.
    """
    with transaction.atomic():
        if lock_timeout:
            _lock_timeout()
        try:
            fila, rol = exigir_acceso(aid, correo, editar=editar)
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
            aid = crear_asignatura(dueno=correo, silabo=silabo, catalogo=self.catalogo, perfiles=self.perfiles)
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
            fila, rol = exigir_acceso(aid, correo)
            silabo = SilaboUTI.model_validate(fila.silabo)
            return {"id": str(aid), "rol": rol, "version_silabo": fila.version_silabo, "menu": _menu(silabo)}
