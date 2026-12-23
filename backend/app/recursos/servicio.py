"""Generación, seguimiento y recursos, con permisos y pertenencia transaccionales.

Los servicios van por el ORM de Django: cada operación es un `transaction.atomic()` (`acceso_orm`) con el
FOR SHARE de la asignatura, la relectura del permiso y la operación en la misma transacción. El ejecutor del
chat (`chat/ejecutor.procesar_chat`) usa `_recurso` y `_generar_sin_ia` dentro de su propio `atomic()`.
"""
import re

from django.db.models import (BooleanField, Case, ExpressionWrapper, F, FilteredRelation, IntegerField, OuterRef,
                              Q, Subquery, TextField, Value, When)

from app.errores import ErrorDominio

from app.agentes.orquestador import SolicitudGeneracion, crear_trabajos
from app.agentes.planificador import perfil_por_nivel
from app.agentes.workers import WORKERS
from app.agentes.verificador import revision_claves
from app.agentes.workers.definiciones import DEFINICIONES, DEL_PLAN
from app.asignaturas.servicio import acceso_orm
from app.nucleo.expresiones import RelojActual
from app.herramientas.sin_ia import HERRAMIENTAS_SIN_IA, generar_sin_ia
from app.recursos.validacion import EdicionInvalida, validar_contenido
from app.exportar.html import CON_RESPUESTAS, exportar_html, nombre_archivo
from app.exportar.presentacion import es_quiz, presentar, sin_respuestas
from app.herramientas.politica import excluye_ia_en_evaluacion
from app.silabo.contexto import contexto_por_id
from app.silabo.modelo import SilaboUTI
from app.silabo.nivel import es_posgrado


_ACTIVOS = ("en_cola", "en_espera", "generando", "verificando", "revisando")


def _recurso(aid, rid, *, editar=False):
    """El recurso con la instantánea de su trabajo; con `editar`, dentro de un `atomic()` (FOR UPDATE OF recurso)."""
    from app.nucleo.models import Recurso, RecursoEdicion
    # join trabajo t on t.id=r.trabajo_id and t.asignatura_id=r.asignatura_id: en un INNER JOIN la segunda
    # condición equivale en el WHERE. La subconsulta escalar no lleva LIMIT, igual que el SQL (la pareja
    # (recurso_id, revision) es única).
    qs = Recurso.objects.filter(id=rid, asignatura_id=aid, trabajo__asignatura_id=F("asignatura_id")).annotate(
        snapshot=F("trabajo__parametros"),
        revision_ia=Subquery(RecursoEdicion.objects.filter(recurso_id=OuterRef("id"), revision=OuterRef("revision"))
                             .values("revision_ia")))
    if editar:
        qs = qs.select_for_update(of=("self",))
    fila = next(iter(qs.values()), None)
    if fila is None:
        raise ErrorDominio(404, "Recurso inexistente en este Proyecto Formativo")
    return fila


def _contexto(recurso, asignatura):
    datos = recurso["snapshot"].get("silabo")
    if datos is None:
        # El número de versión no garantiza igualdad de contenido. No sustituir
        # una instantánea ausente por el sílabo actual para validar una edición.
        raise ErrorDominio(409, "El contexto original del recurso no está disponible")
    try:
        return contexto_por_id(SilaboUTI.model_validate(datos), recurso["ambito_id"])
    except (ValueError, KeyError):
        raise ErrorDominio(409, "El contexto original del recurso no está disponible") from None


def _restriccion(silabo: SilaboUTI, tipo: str, ambito_id: str | None) -> str | None:
    """§9.4 regla 2: motivo si el momento del ámbito excluye la IA en una evaluación."""
    numero = None
    if tipo in ("clase", "momento") and ambito_id:
        from app.momentos.trazabilidad import numero_momento
        numero = numero_momento(ambito_id)
    momento = next((x for x in silabo.momentos if x.numero == numero), None)
    if momento is not None and excluye_ia_en_evaluacion(momento.politica_ia):
        return ("La política de IA de este momento excluye la IA en una evaluación, así que aquí no se "
                "generan herramientas con IA (§9.4).")
    return None


def _actualizado_sin_ia(recurso, asignatura) -> bool:
    """Sin IA: cambió si regenerar con el sílabo actual da otro contenido que con la instantánea."""
    try:
        original = generar_sin_ia(recurso["herramienta"], SilaboUTI.model_validate(recurso["snapshot"]["silabo"]),
                                  recurso["ambito_id"])
        actual = generar_sin_ia(recurso["herramienta"], SilaboUTI.model_validate(asignatura["silabo"]),
                                recurso["ambito_id"])
    except (ValueError, KeyError, TypeError):
        return True
    return original != actual


def _detalle(recurso, asignatura):
    campos = ("id", "trabajo_id", "asignatura_id", "ambito_id", "herramienta", "version_silabo",
              "version_esquema", "contenido", "evidencia", "estado", "revision", "creado",
              "actualizado", "verificacion_edicion", "validado_por", "validado_en")
    resultado = {k: recurso[k] for k in campos}
    resultado["validado"] = recurso["validado_por"] is not None
    resultado['revision_ia'] = recurso.get('revision_ia')
    resultado["presentacion"] = presentar(recurso["herramienta"], recurso["contenido"])
    # Sobre lo guardado: también cubre lo generado antes de esta comprobación y lo editado después.
    resultado["revision_claves"] = revision_claves(recurso["contenido"])
    resultado["evidencia_vigente"] = recurso["revision"] == 0
    if recurso["herramienta"] in HERRAMIENTAS_SIN_IA:
        resultado["silabo_actualizado"] = _actualizado_sin_ia(recurso, asignatura)
        return resultado
    actualizado = recurso["version_silabo"] != asignatura["version_silabo"]
    try:
        original = _contexto(recurso, asignatura)
        actual = contexto_por_id(SilaboUTI.model_validate(asignatura["silabo"]), recurso["ambito_id"])
        actualizado = actualizado or original.model_dump(exclude={"version_silabo"}) != actual.model_dump(exclude={"version_silabo"})
    except (ErrorDominio, ValueError, KeyError):
        actualizado = True
    resultado["silabo_actualizado"] = actualizado
    return resultado


def _sin_clave(contenido):
    """Lista de campos permitidos: lo que se agregue al esquema no se filtra por omisión."""
    if es_quiz(contenido):
        return [{"item_id": i.get("item_id"), "contexto": i.get("contexto"), "pregunta": i.get("pregunta"),
                 "opciones": [{"texto": o.get("texto")} for o in i.get("opciones", [])]} for i in contenido]
    try:
        caso = contenido["caso"]
        return {"caso": {"caso": caso["caso"], "ra": caso["ra"],
                         "preguntas": [{"nivel": p["nivel"], "pregunta": p["pregunta"]} for p in caso["preguntas"]]}}
    except (KeyError, TypeError):
        return {}  # Forma no prevista: mejor no mostrar nada que arriesgar una respuesta.


# Lo único que recibe quien solo lee: un campo nuevo del detalle no se expone por omisión.
CAMPOS_LECTOR = ("id", "trabajo_id", "asignatura_id", "ambito_id", "herramienta", "version_silabo", "version_esquema",
                 "estado", "revision", "creado", "actualizado", "validado", "validado_por", "validado_en",
                 "silabo_actualizado", "evidencia_vigente")


def _para_lector(detalle):
    """Quien solo lee recibe lo mismo que el estudiante: sin claves, explicaciones ni alertas sobre ellas."""
    if detalle["herramienta"] not in CON_RESPUESTAS:
        return detalle
    return {**{k: detalle[k] for k in CAMPOS_LECTOR if k in detalle},
            "contenido": _sin_clave(detalle["contenido"]), "evidencia": {}, "revision_claves": {},
            "verificacion_edicion": None, "revision_ia": None,
            "presentacion": [sin_respuestas(b) for b in detalle["presentacion"]]}


def _generar_sin_ia(aid, asignatura, ambito, herramientas):
    """Al instante y en el `atomic()` del pedido: trabajo ya `listo` + recurso, sin cola ni modelo."""
    from app.nucleo.models import Recurso, Trabajo
    if len(set(herramientas)) != len(herramientas) or any(
            HERRAMIENTAS_SIN_IA.get(h) != ambito.tipo for h in herramientas):
        raise ErrorDominio(422, "Selección de generación no válida")
    silabo = SilaboUTI.model_validate(asignatura["silabo"])
    try:
        contenidos = [generar_sin_ia(h, silabo, ambito.id) for h in herramientas]
    except ValueError:
        raise ErrorDominio(422, "El sílabo no tiene lo necesario para esta herramienta") from None
    parametros = {"silabo": asignatura["silabo"], "version_silabo": asignatura["version_silabo"]}
    evidencia = {"origen": "silabo", "sin_ia": True, "ambito": {"tipo": ambito.tipo, "id": ambito.id}}
    trabajos = []
    for herramienta, contenido in zip(herramientas, contenidos):
        # insert into trabajo (…,estado) values (…,'listo') returning id
        tid = Trabajo.objects.create(asignatura_id=aid, agente=asignatura["agente"], ambito_tipo=ambito.tipo,
                                     ambito_id=ambito.id, herramienta=herramienta, parametros=parametros,
                                     estado="listo").pk
        # insert into recurso (…,estado) values (…,'listo') returning id
        rid = Recurso.objects.create(trabajo_id=tid, asignatura_id=aid, ambito_id=ambito.id, herramienta=herramienta,
                                     version_silabo=asignatura["version_silabo"], contenido=contenido,
                                     evidencia=evidencia, estado="listo").pk
        trabajos.append({"id": str(tid), "herramienta": herramienta, "estado": "listo", "recurso_id": str(rid)})
    return {"trabajos": trabajos}


class ServicioRecursos:
    def __init__(self, perfiles):
        self.perfiles = perfiles

    def catalogo(self, aid, correo, ambito, ambito_id=None):
        with acceso_orm(aid, correo) as (a, _):
            silabo = SilaboUTI.model_validate(a["silabo"])
            motivo = _restriccion(silabo, ambito, ambito_id)
            contexto = None
            if ambito_id is not None:
                try:
                    contexto = (contexto_por_id(silabo, ambito_id)
                                if ambito != "asignatura" or ambito_id == "asignatura" else None)
                except KeyError:
                    contexto = None
                if contexto is None:
                    raise ErrorDominio(404, "Ámbito inexistente en este Proyecto Formativo")
            recomendaciones = self.perfiles[a["agente"]].herramientas_recomendadas.get(ambito, [])
            con_ia = [] if motivo else [h for h in WORKERS if h in DEFINICIONES and DEFINICIONES[h].ambito == ambito
                                        and h not in DEL_PLAN and (contexto is None or DEFINICIONES[h].requisitos(contexto) is None)]
            disponibles = con_ia + [h for h, tipo in HERRAMIENTAS_SIN_IA.items() if tipo == ambito]
            orden = [h for h in recomendaciones if h in disponibles]
            orden += sorted(h for h in disponibles if h not in orden)
            return {"ambito": ambito, "restringido": motivo is not None, "motivo": motivo,
                    # La detección no es exhaustiva: el docente ve siempre la política para juzgar.
                    "politica_ia": contexto.politica_ia if contexto is not None else None,
                    "perfil_sugerido": perfil_por_nivel(
                        silabo.proyecto_formativo.nivel,
                        es_posgrado(silabo.carrera, silabo.proyecto_formativo.codigo)),
                    "herramientas": [{"id": h, "recomendada": h in recomendaciones} for h in orden]}

    def generar(self, aid, correo, ambito, herramientas, cantidad, instrucciones, perfil):
        from app.nucleo.models import Trabajo
        with acceso_orm(aid, correo, editar=True) as (a, _):
            if any(h in HERRAMIENTAS_SIN_IA for h in herramientas):
                return _generar_sin_ia(aid, a, ambito, herramientas)
            motivo = _restriccion(SilaboUTI.model_validate(a["silabo"]), ambito.tipo, ambito.id)
            if motivo:
                raise ErrorDominio(422, motivo)
            # Pedir otra vez lo que ya está en curso no gasta GPU: se sigue el trabajo existente.
            # select distinct on (herramienta) … order by herramienta,creado (`herramienta=any(%s)` → IN).
            activos = {} if instrucciones else {f["herramienta"]: f for f in (
                Trabajo.objects.filter(asignatura_id=aid, ambito_id=ambito.id, tipo="generacion",
                                       herramienta__in=herramientas, estado__in=_ACTIVOS)
                .order_by("herramienta", "creado").distinct("herramienta").values("id", "herramienta", "estado"))}
            nuevas = [h for h in herramientas if h not in activos]
            try:
                ids = crear_trabajos(SolicitudGeneracion(aid, ambito, nuevas, cantidad=cantidad,
                                      instrucciones=instrucciones, perfil_dificultad=perfil)) if nuevas else []
            except (ValueError, KeyError):
                raise ErrorDominio(422, "Selección de generación no válida") from None
            creados = dict(zip(nuevas, ids))
            return {"trabajos": [{"id": str(activos[h]["id"]), "herramienta": h, "estado": activos[h]["estado"]}
                                 if h in activos else {"id": str(creados[h]), "herramienta": h, "estado": "en_cola"}
                                 for h in herramientas]}

    def exportar(self, aid, rid, correo, formato="html", version="estudiante"):
        """Exportación validada (spec §13). La versión del docente trae las respuestas: lector no accede."""
        docente = version == "docente"
        with acceso_orm(aid, correo, editar=docente):
            r = _recurso(aid, rid)
            if r["validado_por"] is None:
                raise ErrorDominio(409, "Valida el recurso antes de descargarlo")
            contexto = _contexto(r, None)
            if formato not in ("html", "pdf", "docx", "pptx"):
                raise ErrorDominio(422, "Formato no soportado")
            if formato == "pptx" and (r["herramienta"] != "presentacion" or docente):
                raise ErrorDominio(422, "Solo la presentación se descarga en PowerPoint")
            if docente and (formato == "html" or r["herramienta"] not in CON_RESPUESTAS):
                raise ErrorDominio(422, "Esta versión no está disponible")
            nombre = nombre_archivo(r["herramienta"], r["ambito_id"], contexto.asignatura, formato, docente)
            imagenes = {}
            if formato == "pptx":
                from app.herramientas.imagenes import hashes, leer
                for h in hashes(r["contenido"]):
                    leida = leer(h)
                    if leida:
                        imagenes[h] = leida[0]
        if formato == "html":
            return nombre, exportar_html(r, contexto)
        if formato == "pptx":
            from app.exportar.pptx import exportar_pptx
            return nombre, exportar_pptx(r, contexto, imagenes)
        from app.exportar.documento import exportar_documento, FormulaInvalida
        try:
            return nombre, exportar_documento(r, contexto, formato, docente)
        except FormulaInvalida:
            raise ErrorDominio(422, "No se pudo representar una fórmula. Revisa su notación antes de exportar.") from None

    def imagen(self, aid, rid, correo, hash_):
        """Imagen de una diapositiva: solo si este recurso la referencia y el docente tiene acceso."""
        from app.herramientas.imagenes import hashes, leer
        with acceso_orm(aid, correo):
            r = _recurso(aid, rid)
            leida = leer(hash_) if hash_ in hashes(r["contenido"]) else None
        if leida is None:
            raise ErrorDominio(404, "Imagen inexistente en este recurso")
        return leida

    def validar(self, aid, rid, correo, revision):
        """El docente da por revisado el recurso (spec §13); exigido para exportar."""
        from app.nucleo.models import Recurso
        with acceso_orm(aid, correo, editar=True) as (a, _):
            r = _recurso(aid, rid, editar=True)
            if r["revision"] != revision:
                raise ErrorDominio(409, "El recurso cambió; recárguelo antes de validar")
            Recurso.objects.filter(id=rid, asignatura_id=aid).update(validado_por=correo, validado_en=RelojActual())
            return _detalle(_recurso(aid, rid), a)

    # Columnas de `trabajos` en el orden del SELECT original (`values()` pone las anotaciones al final).
    _COLUMNAS_TRABAJOS = ("id", "herramienta", "ambito_tipo", "ambito_id", "estado", "lotes_total", "lotes_hechos",
                          "rondas_revision", "tokens_entrada", "tokens_salida", "creado", "actualizado",
                          "recurso_id", "recurso_estado", "recurso_revision", "error")
    # `error` es también una columna de `trabajo`: la anotación se llama `error_publico` y sale como `error`.
    _ANOTACION = {"error": "error_publico"}
    _COLUMNAS_RECURSOS = ("id", "trabajo_id", "ambito_id", "herramienta", "version_silabo", "estado", "revision",
                          "creado", "actualizado", "validado")

    def trabajos(self, aid, correo, limite, desde, ids=None):
        from app.nucleo.models import Trabajo
        with acceso_orm(aid, correo):
            # left join recurso r on r.trabajo_id=t.id and r.asignatura_id=t.asignatura_id: las dos condiciones van
            # en el ON (FilteredRelation), así un trabajo sin recurso sale igual, con r.* en NULL.
            qs = (Trabajo.objects
                  .alias(r=FilteredRelation("recurso", condition=Q(recurso__asignatura_id=F("asignatura_id"))))
                  .filter(asignatura_id=aid, tipo="generacion"))
            if ids is not None:  # (%s::uuid[] is null or t.id=any(%s))
                qs = qs.filter(id__in=ids)
            qs = (qs.annotate(
                    recurso_id=F("r__id"), recurso_estado=F("r__estado"), recurso_revision=F("r__revision"),
                    error_publico=Case(When(estado="error", then=Value("No se pudo completar el trabajo")), default=None,
                               output_field=TextField()),
                    orden=Case(When(estado__in=["generando", "verificando", "revisando"], then=Value(0)),
                                When(estado__in=["en_cola", "en_espera"], then=Value(1)), default=Value(2),
                                output_field=IntegerField()))
                  # order by case … end, t.creado desc (NULLS FIRST, como el SQL), t.id
                  .order_by("orden", "-creado", "id")
                  .values(*(self._ANOTACION.get(k, k) for k in self._COLUMNAS_TRABAJOS)))[desde:desde + limite]
            return [{k: f[self._ANOTACION.get(k, k)] for k in self._COLUMNAS_TRABAJOS} for f in qs]

    def listar(self, aid, correo, limite, desde):
        from app.nucleo.models import Recurso
        with acceso_orm(aid, correo):
            qs = (Recurso.objects.filter(asignatura_id=aid)
                  .annotate(validado=ExpressionWrapper(Q(validado_por__isnull=False), output_field=BooleanField()))
                  .order_by("-creado", "id")  # order by creado desc,id
                  .values(*self._COLUMNAS_RECURSOS))[desde:desde + limite]
            return [{k: f[k] for k in self._COLUMNAS_RECURSOS} for f in qs]

    def obtener(self, aid, rid, correo):
        with acceso_orm(aid, correo) as (a, rol):
            detalle = _detalle(_recurso(aid, rid), a)
            return _para_lector(detalle) if rol == "lector" else detalle

    def editar(self, aid, rid, correo, revision, contenido):
        from app.nucleo.models import Recurso, RecursoEdicion
        with acceso_orm(aid, correo, editar=True) as (a, _):
            r = _recurso(aid, rid, editar=True)
            if r["herramienta"] in HERRAMIENTAS_SIN_IA:
                # Reproducen el sílabo: se cambian subiendo una versión nueva del sílabo.
                raise ErrorDominio(422, "Esta herramienta reproduce el sílabo y no se edita")
            if r["revision"] != revision:
                raise ErrorDominio(409, "El recurso cambió; recárguelo antes de editar")
            try:
                canonico, verificaciones = validar_contenido(r["herramienta"], contenido, r["contenido"],
                                                            _contexto(r, a), aid)
            except EdicionInvalida:
                raise ErrorDominio(422, "El contenido editado no es válido") from None
            if canonico == r["contenido"]:
                # Guardar sin cambios no crea historia ni invalida la revisión original.
                return _detalle(r, a)
            nueva_revision = revision + 1
            RecursoEdicion.objects.create(recurso_id=rid, asignatura_id=aid, usuario=correo, revision=nueva_revision,
                                          contenido_anterior=r["contenido"], contenido_nuevo=canonico,
                                          estado_anterior=r["estado"], verificaciones=verificaciones)
            # Una edición anula la validación: el docente debe volver a validar antes de exportar.
            Recurso.objects.filter(id=rid, asignatura_id=aid).update(
                contenido=canonico, revision=nueva_revision, estado="requiere_revision", validado_por=None,
                validado_en=None, verificacion_edicion=verificaciones, actualizado=RelojActual())
            return _detalle(_recurso(aid, rid), a)
