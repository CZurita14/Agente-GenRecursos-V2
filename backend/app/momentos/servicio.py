"""Momentos del Proyecto Formativo: trazabilidad, contexto del docente y descarga del perfil.

- `momentos`: cada momento con su fase de la cadena (M1 → M4), su RA, sesiones, evidencia,
  el contexto del docente, la guía de estudio y el estado de sus herramientas.
- `guardar_contexto`: el docente cambia el contexto de un momento; se valida, se guarda con
  historia y lo generado antes queda «por regenerar».
- `descarga`: ZIP «<docente>_<materia>» con lo validado, ordenado por momento.
"""
from contextlib import ExitStack, closing
import io
import re
import unicodedata
import zipfile

from django.db.models import BooleanField, Case, ExpressionWrapper, F, JSONField, Q, When
from psycopg_pool import PoolTimeout

from app.errores import ErrorDominio

from app.agentes.verificador import PALABRAS_POR_PAGINA, palabras_guia
from app.asignaturas.servicio import acceso_orm, exigir_acceso
from app.exportar.html import CON_RESPUESTAS, NOMBRES
from app.momentos.contexto import ContextoInvalido, validar_contexto
from app.momentos.trazabilidad import fase, numero_momento
from app.silabo.modelo import SilaboUTI
from app.silabo.nivel import es_posgrado

_NO_VALIDOS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def slug(texto: str, largo: int = 60) -> str:
    plano = unicodedata.normalize("NFKD", texto or "").encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "_", plano.lower()).strip("_")[:largo].strip("_") or "sin_nombre"


def carpeta(texto: str, largo: int = 70) -> str:
    """Nombre de carpeta o archivo legible y válido en Windows."""
    limpio = _NO_VALIDOS.sub("", texto or "").strip(" .")
    return " ".join(limpio.split())[:largo].strip(" .") or "Sin nombre"


# Windows no extrae rutas de más de 259 caracteres. «Extraer todo» ya crea una carpeta con el nombre del ZIP, así que
# dentro no se repite; se reservan 40 caracteres para la ubicación (C:\Users\nombre\Downloads\).
_RUTA_WINDOWS, _UBICACION = 259, 40


def _titulo_corto(titulo: str, largo: int = 30) -> str:
    """Título del momento para su carpeta, cortado en una palabra completa."""
    limpio = carpeta(titulo, 1000)
    corto = limpio if len(limpio) <= largo else limpio[:largo + 1].rpartition(" ")[0] or limpio[:largo]
    return corto.strip(" .,:;-")


def _ruta_zip(raiz: str, destino: str, nombre: str) -> str:
    """Ruta dentro del ZIP: si no cabe en Windows, acorta el final del nombre sin perder la extensión."""
    base, punto, ext = carpeta(nombre, 1000).rpartition(".")
    libre = _RUTA_WINDOWS - _UBICACION - len(raiz) - len(destino) - len(punto + ext) - 2
    return f"{destino}/{base[:libre].strip(' .')}{punto}{ext}"


def _iso(valor):
    return valor.isoformat() if valor is not None else None


_ACTIVOS = ("en_cola", "en_espera", "generando", "verificando", "revisando")


def _soltar_orm() -> None:
    """Devuelve al pool la conexión del ORM de este hilo. Solo fuera de un `atomic()`.

    Antes, cada paso cerraba su préstamo del puente antes del siguiente. La conexión del ORM, en cambio, queda
    con el hilo hasta el fin de la solicitud: si después se pide otra de `default` (el puente, o el lote con su
    candado tomado), un hilo ocuparía dos cupos y N «Preparar» a la vez podrían agotar el pool (Tarea 6). Con
    `CONN_MAX_AGE = 0`, `close()` la devuelve al pool; el ORM abre otra al volver a usarse.

    Dentro de un `atomic()` no se puede soltar (cerrarla descartaría lo escrito) y retenerla en silencio
    devolvería el agotamiento del pool: se rechaza.
    """
    from django.db import connection
    if connection.in_atomic_block:
        raise RuntimeError("_soltar_orm dentro de atomic(): la conexión del ORM no se puede devolver al pool")
    connection.close()


class ServicioMomentos:
    # TEMPORAL: `conexion` (fábrica del puente) la retira la 12c. La usan los helpers de `evaluacion.servicio`
    # (`plan_evaluacion`, `guardar_pesos`, `restaurar_pesos`) y el candado por omisión.
    def __init__(self, recursos, *, conexion=None, candado=None):
        if conexion is None:
            from app.db.conexion import conectar as conexion
        self.conexion, self.recursos = conexion, recursos
        # Conexión del candado de sesión del lote. En producción, `crudo.candado` (alias `candados`): quien
        # retiene el candado no ocupa cupos del pool que el propio lote necesita, así N «Preparar» a la vez no
        # se bloquean entre sí. Sin ella (pruebas con una fábrica inyectada), un préstamo aparte de la fábrica.
        self.candado = candado or (lambda: closing(self.conexion()))

    def momentos(self, aid, correo):
        with acceso_orm(aid, correo) as (a, rol):
            return {"rol": rol, "momentos": self._momentos(aid, a)}

    def _momentos(self, aid, a):
        from app.nucleo.models import MomentoContexto, Recurso
        silabo = SilaboUTI.model_validate(a["silabo"])
        contextos = {f["momento"]: f for f in MomentoContexto.objects.filter(asignatura_id=aid).values(
            "momento", "texto", "revision", "actualizado", "verificaciones")}
        # select distinct on (herramienta,ambito_id) … order by herramienta,ambito_id,creado desc. La columna
        # `contenido` (solo de la guía) se anota como `guia`: una anotación no puede llamarse como un campo.
        recursos = [{**{k: v for k, v in f.items() if k != "guia"}, "contenido": f["guia"]} for f in (
            Recurso.objects.filter(asignatura_id=aid)
            .annotate(validado=ExpressionWrapper(Q(validado_por__isnull=False), output_field=BooleanField()),
                      guia=Case(When(herramienta="guia_estudio", then=F("contenido")), default=None,
                                output_field=JSONField()))
            .order_by("herramienta", "ambito_id", "-creado").distinct("herramienta", "ambito_id")
            .values("id", "herramienta", "ambito_id", "estado", "creado", "validado_en", "validado", "guia"))]
        salida = []
        for m in sorted(silabo.momentos, key=lambda x: x.numero):
            n, mid = m.numero, f"M{m.numero}"
            ctx = contextos.get(n)
            propios = [r for r in recursos if numero_momento(r["ambito_id"]) == n]
            guia = next((r for r in propios if r["herramienta"] == "guia_estudio" and r["ambito_id"] == mid), None)
            guia_validada = guia["validado_en"] if guia is not None and guia["validado"] else None

            def por_regenerar(r, ctx=ctx, guia_validada=guia_validada):
                # Lo generado antes del último contexto, o (salvo la guía) antes de validar la guía.
                return bool((ctx is not None and r["creado"] < ctx["actualizado"]) or
                            (guia_validada is not None and r["herramienta"] != "guia_estudio"
                             and r["creado"] < guia_validada))
            lista = [{"id": str(r["id"]), "herramienta": r["herramienta"],
                      "nombre": NOMBRES.get(r["herramienta"], r["herramienta"]),
                      "ambito_id": r["ambito_id"], "estado": r["estado"], "validado": r["validado"],
                      "por_regenerar": por_regenerar(r)} for r in propios]
            nombre_fase, proposito = fase(n)
            salida.append({
                "numero": n, "id": mid, "titulo": m.titulo,
                "fase": {"nombre": nombre_fase, "proposito": proposito},
                "fecha_inicio": _iso(m.fecha_inicio), "fecha_fin": _iso(m.fecha_fin),
                "ra": [{"id": r.id, "texto": r.texto} for r in silabo.resultados_aprendizaje if r.id in m.ra],
                "evidencia": m.evidencia, "politica_ia": m.politica_ia,
                "sesiones": [{"id": s.id, "numero": s.numero, "fecha": _iso(s.fecha), "contenidos": list(s.contenidos)}
                             for s in m.sesiones],
                "contexto_docente": None if ctx is None else {
                    "texto": ctx["texto"], "revision": ctx["revision"], "actualizado": _iso(ctx["actualizado"]),
                    "verificaciones": ctx["verificaciones"]},
                "guia": None if guia is None else {
                    "recurso_id": str(guia["id"]), "estado": guia["estado"], "validado": guia["validado"],
                    "paginas": round(palabras_guia(guia["contenido"] or {}) / PALABRAS_POR_PAGINA, 1),
                    "fuentes": {k: len(((guia["contenido"] or {}).get("aplicacion") or {}).get("bibliografia", {}).get(k, [])
                                       if isinstance(((guia["contenido"] or {}).get("aplicacion") or {}).get("bibliografia"), dict) else [])
                                for k in ("silabo", "web")},
                    "por_regenerar": por_regenerar(guia)},
                "recursos": lista,
                "resumen": {"total": len(lista), "validados": sum(r["validado"] for r in lista),
                            "por_regenerar": sum(r["por_regenerar"] for r in lista)},
            })
        return salida

    def plan_evaluacion(self, aid, correo):
        """Plan de evaluación implícito en el sílabo: norma, bloques, actividades con su peso y alertas.

        Si faltan columnas por clasificar con IA y quien consulta puede editar, se encola la clasificación
        (una vez por versión del sílabo); mientras tanto se devuelve lo que leen las reglas.
        """
        from app.evaluacion.clasificador import textos_de
        from app.evaluacion.dependencias import alertas_dependencias, dependencias, legible
        from app.evaluacion.herramientas import NOMBRE_TIPO, disponibles, herramientas_de, rangos_acumulados
        from app.evaluacion.norma import bloques as bloques_de
        from app.evaluacion.norma import norma_de
        from app.evaluacion.pesos import calcular, clave, grupos, validar_ajustes
        from app.evaluacion.servicio import huella, pesos_confirmados, plan_actividades, solicitar_clasificacion
        from app.recursos.servicio import _restriccion

        # Antes, `exigir_acceso` en autocommit: su FOR SHARE se soltaba al terminar la sentencia. Aquí va en un
        # `atomic()` corto (sin lock_timeout, como antes) y los helpers de la 12c siguen después por el puente.
        with acceso_orm(aid, correo, lock_timeout=False) as (a, rol):
            pass
        _soltar_orm()  # Un solo cupo de `default` a la vez, como antes: el puente pide el suyo enseguida.
        # TEMPORAL: la retira la 12c (los helpers de `evaluacion.servicio` reciben el `conn` del puente).
        with closing(self.conexion()) as conn:
            conn.autocommit = True
            silabo = SilaboUTI.model_validate(a["silabo"])
            actividades, estado_ia = plan_actividades(conn, aid, silabo)
            if estado_ia in ("pendiente", "error") and rol != "lector":
                estado_ia = solicitar_clasificacion(conn, aid, a["agente"], silabo)
            confirmados, desactualizados = pesos_confirmados(conn, aid, huella(silabo))
        norma = norma_de(silabo.proyecto_formativo.modalidad)
        bloques = bloques_de(silabo, norma, [x.sesion for x in actividades if x.tipo == "prueba_sumativa"])
        textos = textos_de(silabo)
        # Los pesos del docente valen solo si siguen cuadrando con el plan actual (p. ej. tras clasificar con IA).
        ajustes = confirmados["pesos"] if confirmados and not validar_ajustes(
            actividades, norma, bloques, confirmados["pesos"]) else None
        plan = calcular(actividades, norma, bloques, textos, ajustes)
        pesadas = {(p.actividad.sesion, p.actividad.columna, p.actividad.tipo): p for p in plan.actividades}
        bloque_de = {s: b.numero for b in bloques for s in b.sesiones}
        acumulado = rangos_acumulados([x.sesion for x in actividades if x.tipo == "prueba_sumativa" and x.evaluable])

        cache: dict = {}
        posgrado = es_posgrado(silabo.carrera, silabo.proyecto_formativo.codigo)
        deps = dependencias(silabo)
        sugerencias = dict(plan.sugerencias)
        alertas = plan.alertas + alertas_dependencias(silabo, deps, sugerencias)
        dep_de = {(d.sesion, d.columna): d for d in deps}

        def dependencia(d):
            if d is None or d.tipo != "complementaria":
                return None
            return {"insumo": d.insumo, "origen": d.origen, "origen_legible": legible(d.origen) if d.origen else None,
                    "roto": d.roto, "revisar": d.revisar}

        def fila(act):
            p = pesadas.get((act.sesion, act.columna, act.tipo))
            d = dep_de.get((act.sesion, act.columna))
            return {"clave": clave(act), "sesion": act.sesion, "momento": int(act.sesion.split("-")[0][1:]),
                    "columna": act.columna,
                    "texto": textos.get(f"{act.sesion}/{act.columna}", ""), "tipo": act.tipo,
                    "nombre_tipo": NOMBRE_TIPO.get(act.tipo, act.tipo), "evaluable": act.evaluable,
                    "calificacion": act.calificacion, "instrumento": act.instrumento, "finalidad": act.finalidad,
                    "agente": act.agente, "origen": act.origen, "bloque": bloque_de.get(act.sesion),
                    "peso_bloque": p.peso_bloque if p else 0, "peso_final": p.peso_final if p else 0,
                    "dependencia": dependencia(d),
                    "herramientas": disponibles(silabo, herramientas_de(act.tipo, act.sesion, acumulado.get(act.sesion), d,
                                                                  columna=act.columna, posgrado=posgrado),
                                                 cache)}

        return {
            "rol": rol, "modalidad": silabo.proyecto_formativo.modalidad,
            "norma": None if norma is None else {
                "modalidad": norma.modalidad, "estado": norma.estado, "bloques": norma.bloques, "pesos": norma.pesos,
                "componentes": norma.componentes, "c5": norma.c5, "c4": norma.c4},
            "bloques": [{"numero": b.numero, "nombre": b.nombre, "inicio": _iso(b.inicio), "fin": _iso(b.fin),
                         "sesiones": b.sesiones} for b in bloques],
            "clasificacion_ia": estado_ia, "por_bloque": plan.por_bloque, "por_momento": plan.por_momento,
            "alertas": alertas, "avisos": [{"texto": a, "sugerencia": sugerencias.get(a)} for a in alertas],
            "actividades": [fila(x) for x in actividades],
            # V4-4: de dónde salen los pesos y qué puede repartir el docente (dentro de cada calificación).
            "pesos": {"origen": "docente" if ajustes else "sugeridos",
                      "confirmado_por": confirmados["confirmado_por"] if ajustes else None,
                      "confirmado_en": confirmados["confirmado_en"].isoformat() if ajustes else None,
                      "desactualizados": desactualizados or bool(confirmados and not ajustes)},
            "grupos": grupos(actividades, norma, bloques) if norma is not None and norma.estado == "definida" else [],
            # §9.4: momentos cuya política de IA excluye la IA en una evaluación; ahí solo hay herramientas sin IA.
            "ia_restringida": {str(m.numero): motivo for m in silabo.momentos
                               if (motivo := _restriccion(silabo, "momento", f"M{m.numero}"))},
        }

    # Tope de herramientas por parcial: un pedido no puede encolar más que esto (costo y abuso acotados).
    MAX_LOTE = 40

    def lote_parcial(self, aid, correo, bloque: int, momento: int | None = None):
        """V5-1: lo que «Preparar el parcial» encolaría: las herramientas de las evaluaciones del bloque que aún
        no existen ni están en curso, con su costo estimado. Sale del mismo plan, así que respeta §9.4, los
        requisitos del sílabo y las dependencias; nunca confía en una lista enviada por el navegador.

        Con `momento`, solo las de las evaluaciones de ese momento: la validación en secuencia las encola al validar
        su guía. Se filtra después de quitar repetidos, así los momentos suman exactamente el lote del bloque."""
        from app.evaluacion.costos import FACTOR_HORARIO_NORMAL, costo_estimado
        from app.exportar.html import NOMBRES as NOMBRES_HERRAMIENTA

        plan = self.plan_evaluacion(aid, correo)
        numeros = [b["numero"] for b in plan["bloques"]] or [1]
        if bloque not in numeros:
            raise ErrorDominio(404, "Bloque inexistente en el plan de este Proyecto Formativo")
        nombre = next((b["nombre"] for b in plan["bloques"] if b["numero"] == bloque), "Todo el periodo")
        actividades = [a for a in plan["actividades"] if a["evaluable"]
                       and (a["bloque"] == bloque or not plan["bloques"])]
        from app.nucleo.models import Recurso, Trabajo
        # select herramienta, ambito_id from recurso … union select … from trabajo …, en autocommit como antes.
        existentes = set(Recurso.objects.filter(asignatura_id=aid).values_list("herramienta", "ambito_id").union(
            Trabajo.objects.filter(asignatura_id=aid, tipo="generacion", estado__in=_ACTIVOS)
            .values_list("herramienta", "ambito_id")))
        pedidos, vistos, ya = [], set(), 0
        for a in actividades:
            for h in a["herramientas"]:
                clave = (h["herramienta"], h["ambito"]["id"])
                if clave in vistos:
                    continue
                vistos.add(clave)
                if momento is not None and a["momento"] != momento:
                    continue
                if clave in existentes:
                    ya += 1
                    continue
                pedidos.append({**h, "nombre": NOMBRES_HERRAMIENTA.get(h["herramienta"], h["herramienta"]),
                                "sesion": a["sesion"], "costo_usd": costo_estimado(h["herramienta"])})
        fuera = len(pedidos) - self.MAX_LOTE
        pedidos = pedidos[:self.MAX_LOTE]
        costo = round(sum(p["costo_usd"] for p in pedidos), 3)
        return {"bloque": bloque, "nombre": nombre, "herramientas": pedidos, "ya_generadas": ya,
                "fuera_del_tope": max(fuera, 0), "costo_usd": costo,
                "costo_usd_horario_normal": round(costo * FACTOR_HORARIO_NORMAL, 3),
                "con_ia": sum(p["costo_usd"] > 0 for p in pedidos),
                "costo_guia_usd": costo_estimado("guia_estudio")}

    def preparar_parcial(self, aid, correo, bloque: int, momento: int | None = None):
        """Encola el lote del bloque por la misma vía que cada botón: permisos de edición, §9.4 y deduplicación de lo
        que ya está en curso. Agrupa por ámbito e indicaciones; las herramientas sin IA salen al instante."""
        from app.cola.trabajos import Ambito
        from app.herramientas.sin_ia import HERRAMIENTAS_SIN_IA

        # Un solo «Preparar» a la vez por asignatura: dos pedidos simultáneos (doble clic, dos pestañas) calcularían el
        # mismo lote y duplicarían lo que lleva indicaciones (no pasa por la deduplicación de `generar`).
        ocupado = ErrorDominio(409, "Ya se está preparando un parcial de este Proyecto Formativo; espera un momento.")
        # El permiso de edición se comprueba antes del candado: quien no puede encolar (un lector, o sin acceso)
        # no ocupa una conexión del pool de candados ni toma el candado del lote.
        with acceso_orm(aid, correo, editar=True):
            pass
        _soltar_orm()  # Como antes: la conexión del permiso vuelve al pool antes de tomar el candado.
        with ExitStack() as pila:
            try:
                candado = pila.enter_context(self.candado())
            except PoolTimeout:
                raise ocupado from None  # Sin conexión libre para candados: ocupado, nunca esperar.
            candado.autocommit = True
            if not candado.execute("select pg_try_advisory_lock(hashtextextended(%s, 0)) as ok",
                                   (f"lote:{aid}",)).fetchone()["ok"]:
                raise ocupado
            try:
                lote = self.lote_parcial(aid, correo, bloque, momento)
                grupos: dict[tuple, list[str]] = {}
                for h in lote["herramientas"]:
                    sin_ia = h["herramienta"] in HERRAMIENTAS_SIN_IA
                    clave = (h["ambito"]["tipo"], h["ambito"]["id"], h.get("instrucciones", ""), sin_ia)
                    grupos.setdefault(clave, []).append(h["herramienta"])
                trabajos = []
                for (tipo, ambito_id, instrucciones, _), herramientas in grupos.items():
                    r = self.recursos.generar(aid, correo, Ambito(tipo, ambito_id), herramientas, 12, instrucciones, None)
                    trabajos += r["trabajos"]
            finally:
                candado.execute("select pg_advisory_unlock(hashtextextended(%s, 0))", (f"lote:{aid}",))
        return {"trabajos": trabajos, "costo_usd": lote["costo_usd"]}

    def guardar_pesos(self, aid, correo, pesos: dict):
        """V4-4: el docente confirma o ajusta los pesos; cada calificación de cada bloque conserva su % de la norma."""
        from app.evaluacion.norma import bloques as bloques_de
        from app.evaluacion.norma import norma_de
        from app.evaluacion.pesos import validar_ajustes
        from app.evaluacion.servicio import guardar_pesos, huella, plan_actividades

        # TEMPORAL: la retira la 12c. Sigue entero en el puente: el permiso y los helpers de `evaluacion.servicio`
        # van en una sola transacción (regla T12-4 b).
        with closing(self.conexion()) as conn:
            with conn.transaction():
                a, _ = exigir_acceso(conn, aid, correo, editar=True)
                silabo = SilaboUTI.model_validate(a["silabo"])
                actividades, estado_ia = plan_actividades(conn, aid, silabo)
                if estado_ia in ("pendiente", "en_curso"):
                    raise ErrorDominio(409, "Espera a que termine la clasificación con IA antes de confirmar los pesos.")
                norma = norma_de(silabo.proyecto_formativo.modalidad)
                bloques = bloques_de(silabo, norma, [x.sesion for x in actividades if x.tipo == "prueba_sumativa"])
                pesos = {k: round(float(v), 2) for k, v in pesos.items()}
                if errores := validar_ajustes(actividades, norma, bloques, pesos):
                    raise ErrorDominio(422, " ".join(errores))
                guardar_pesos(conn, aid, huella(silabo), pesos, correo)
        return self.plan_evaluacion(aid, correo)

    def restaurar_pesos(self, aid, correo):
        """Vuelve a los pesos sugeridos para la versión actual del sílabo."""
        from app.evaluacion.servicio import borrar_pesos, huella

        # TEMPORAL: la retira la 12c. Sigue en el puente: el permiso y `borrar_pesos` van en una transacción.
        with closing(self.conexion()) as conn:
            with conn.transaction():
                a, _ = exigir_acceso(conn, aid, correo, editar=True)
                borrar_pesos(conn, aid, huella(SilaboUTI.model_validate(a["silabo"])))
        return self.plan_evaluacion(aid, correo)

    def guardar_contexto(self, aid, correo, numero, revision, texto):
        try:
            limpio, controles = validar_contexto(texto)
        except ContextoInvalido as e:
            raise ErrorDominio(422, "El contexto no pasó la validación: " + " ".join(e.motivos)) from None
        from app.nucleo.models import MomentoContexto, MomentoContextoHistorial
        with acceso_orm(aid, correo, editar=True) as (a, _):
            silabo = SilaboUTI.model_validate(a["silabo"])
            if not any(m.numero == numero for m in silabo.momentos):
                raise ErrorDominio(404, "Momento inexistente en este Proyecto Formativo")
            # select texto,revision from momento_contexto where … for update
            actual = next(iter(MomentoContexto.objects.select_for_update()
                               .filter(asignatura_id=aid, momento=numero).values("texto", "revision")), None)
            if (actual["revision"] if actual else 0) != revision:
                raise ErrorDominio(409, "El contexto cambió; recárguelo antes de guardar")
            if actual is not None and actual["texto"] == limpio:
                return self._uno(aid, a, numero)
            nueva = revision + 1
            # insert … on conflict (asignatura_id,momento) do update set texto, revision, actualizado_por,
            # actualizado, verificaciones = excluded.…; `actualizado` no se envía y toma su DEFAULT
            # clock_timestamp(), así que excluded.actualizado es clock_timestamp() de esta misma sentencia.
            MomentoContexto.objects.bulk_create(
                [MomentoContexto(asignatura_id=aid, momento=numero, texto=limpio, revision=nueva,
                                 actualizado_por=correo, verificaciones=controles)],
                update_conflicts=True, unique_fields=["asignatura_id", "momento"],
                update_fields=["texto", "revision", "actualizado_por", "actualizado", "verificaciones"])
            MomentoContextoHistorial.objects.create(asignatura_id=aid, momento=numero, revision=nueva,
                                                    texto_anterior=actual["texto"] if actual else "",
                                                    texto_nuevo=limpio, usuario=correo)
            return self._uno(aid, a, numero)

    def _uno(self, aid, a, numero):
        return next(m for m in self._momentos(aid, a) if m["numero"] == numero)

    # --- Descarga del perfil docente ------------------------------------------------

    def _validados(self, aid, correo):
        from app.nucleo.models import Docente, Recurso
        with acceso_orm(aid, correo, lock_timeout=False) as (a, rol):
            # select distinct on (herramienta,ambito_id) … order by herramienta,ambito_id,validado_en desc
            filas = list(Recurso.objects.filter(asignatura_id=aid, validado_por__isnull=False)
                         .order_by("herramienta", "ambito_id", "-validado_en").distinct("herramienta", "ambito_id")
                         .values("id", "herramienta", "ambito_id"))
            docente = next(iter(Docente.objects.filter(correo=a["dueno"]).values("nombre")), None)
            momentos = self._momentos(aid, a)
        nombre = docente["nombre"] if docente and docente["nombre"].strip() else a["dueno"].split("@")[0]
        silabo = SilaboUTI.model_validate(a["silabo"])
        raiz = f"{slug(nombre, 30)}_{slug(silabo.proyecto_formativo.nombre, 30)}"
        return silabo, rol, filas, raiz, momentos

    def resumen_descarga(self, aid, correo):
        _, _, filas, raiz, momentos = self._validados(aid, correo)
        return {"carpeta": raiz, "validados": len(filas),
                "asignatura": sum(1 for f in filas if f["ambito_id"] == "asignatura"),
                "momentos": [{"numero": m["numero"], "titulo": m["titulo"], "fase": m["fase"]["nombre"],
                              **m["resumen"], "guia_validada": bool(m["guia"] and m["guia"]["validado"])}
                             for m in momentos]}

    def descarga(self, aid, correo, momento=None):
        """ZIP con lo validado: todo el Proyecto Formativo o, con `momento`, solo ese momento."""
        _, rol, filas, raiz, momentos = self._validados(aid, correo)
        if momento is not None:
            momentos = [m for m in momentos if m["numero"] == momento]
            if not momentos:
                raise ErrorDominio(404, "Momento inexistente en este Proyecto Formativo")
            filas = [f for f in filas if numero_momento(f["ambito_id"]) == momento]
            raiz = f"{raiz}_momento_{momento}"
        if not filas:
            raise ErrorDominio(409, "No hay herramientas validadas para descargar"
                                + (f" en el momento {momento}" if momento is not None else ""))
        titulos = {m["numero"]: m for m in momentos}
        buffer, fallidos = io.BytesIO(), []
        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as z:
            for f in sorted(filas, key=lambda x: (x["ambito_id"], x["herramienta"] != "guia_estudio", x["herramienta"])):
                n = numero_momento(f["ambito_id"])
                if n is None:
                    destino = "00 Proyecto formativo"
                else:
                    m = titulos.get(n)
                    destino = f"{n:02d} Momento {n} - {_titulo_corto(m['titulo'] if m else '')}"
                    if f["ambito_id"] != f"M{n}":
                        destino += "/Clases"
                versiones = [("pptx" if f["herramienta"] == "presentacion" else "docx", "estudiante")]
                if f["herramienta"] in CON_RESPUESTAS and rol != "lector":
                    versiones.append(("docx", "docente"))
                for formato, version in versiones:
                    try:
                        nombre, contenido = self.recursos.exportar(aid, f["id"], correo, formato, version)
                    except ErrorDominio:
                        fallidos.append(f"{NOMBRES.get(f['herramienta'], f['herramienta'])} ({f['ambito_id']})")
                        continue
                    sub = "/Respuestas del docente" if version == "docente" else ""
                    z.writestr(_ruta_zip(raiz, f"{destino}{sub}", nombre), contenido)
            # Sin LEEME: el docente ya sabe qué generó. Solo se avisa si algo no se pudo exportar.
            if fallidos:
                lineas = ["No se pudieron exportar (revíselas en el sistema):", *[f"- {x}" for x in fallidos]]
                z.writestr("NO_EXPORTADOS.txt", "\r\n".join(lineas) + "\r\n")
        return f"{raiz}.zip", buffer.getvalue()
