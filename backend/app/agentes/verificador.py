"""Verificador determinista (spec §10.1), sin IA.

Revisa cada ítem entregado por un worker y devuelve sus fallos en español. La regla 1
(esquema) ya la garantizan la salida guiada y la validación Pydantic; la regla 8
(autoevaluación idéntica a la rúbrica) llega con su herramienta (P3).
"""
import math
import re
from collections import Counter
from difflib import SequenceMatcher
from uuid import UUID

from app.agentes.facultades import normalizar
from app.agentes.mensajes import PlanItem
from app.herramientas.esquemas import ItemCuestionario
from app.silabo.contexto import ContextoClase

PROHIBIDAS = re.compile(
    r"\b(todas|ninguna) (de )?las anteriores\b|\btodas son correctas\b|\bninguna es correcta\b", re.I
)
UMBRAL_DUPLICADO = 0.8  # §10.1.6
MIN_PALABRAS_CONTEXTO = 15  # medido en la prueba de calidad v2
NIVELES_CON_CONTEXTO = {"resolutivo", "reflexivo", "critico"}
NIVELES_CON_PASOS = {"reflexivo", "critico"}
TOLERANCIA_DISTRIBUCION = 1  # §10.1.4

OTRA_ASIGNATURA = "entrega de otro Proyecto Formativo"

# Coherencia entre la clave y las justificaciones: el modelo a veces marca una opción y explica
# como correcta otra. Es una señal, no una prueba: el docente decide.
JUSTIFICA_ERROR = re.compile(
    r"\b(confunde|incorrect[ao]s?|ignora|invierte|sobregeneraliza|es un error)\b", re.I)
JUSTIFICA_ACIERTO = re.compile(
    r"(?<!no )\b(interpreta|identifica|describe|refleja) (correctamente|claramente)\b"
    r"|(?<!no )\bes (la )?(opción |respuesta )?correcta\b", re.I)
PLANTILLA = re.compile(r"\berror que representa\b", re.I)
CLAVE_CONTRADICHA = "la explicación de la respuesta marcada como correcta dice que está equivocada; revisa la clave"
OTRA_PARECE_CLAVE = "la explicación de una opción marcada como incorrecta la presenta como correcta; revisa la clave"
EXPLICACION_PLANTILLA = "las explicaciones son texto de plantilla y no explican la opción"


def _normal(texto: str) -> str:
    return " ".join(texto.lower().split())


def _parecidas(a: str, b: str) -> bool:
    return SequenceMatcher(None, _normal(a), _normal(b)).ratio() >= UMBRAL_DUPLICADO


def fallos_justificacion(correcta: int, justificaciones: list[str]) -> list[str]:
    """Clave que contradice sus propias explicaciones, o explicaciones de plantilla."""
    f = []
    if 0 <= correcta < len(justificaciones) and JUSTIFICA_ERROR.search(justificaciones[correcta]):
        f.append(CLAVE_CONTRADICHA)
    if any(JUSTIFICA_ACIERTO.search(j) for k, j in enumerate(justificaciones) if k != correcta):
        f.append(OTRA_PARECE_CLAVE)
    if any(PLANTILLA.search(j) for j in justificaciones):
        f.append(EXPLICACION_PLANTILLA)
    return f


def revision_claves(contenido) -> dict[str, list[str]]:
    """La misma comprobación sobre un cuestionario ya guardado; los que no lo son no tienen hallazgos."""
    if not isinstance(contenido, list):
        return {}
    salida = {}
    for item in contenido:
        try:
            f = fallos_justificacion(item["correcta"], [str(o.get("justificacion", "")) for o in item["opciones"]])
        except (KeyError, TypeError, AttributeError):
            continue  # Forma no prevista: no hay nada que comprobar.
        if f:
            salida[str(item.get("item_id"))] = f
    return salida


def verificar_items(
    items: list[ItemCuestionario],
    plan: list[PlanItem],
    contexto: ContextoClase,
    previos: list[str],
    asignatura_entrega: UUID,
    asignatura_trabajo: UUID,
) -> dict[str, list[str]]:
    """Fallos por `item_id` (lista vacía si el ítem pasa)."""
    if asignatura_entrega != asignatura_trabajo:  # A7: la entrega se descarta entera
        return {i.item_id: [OTRA_ASIGNATURA] for i in items}

    niveles_plan = {p.item_id: p.nivel for p in plan}
    ras = {r.id for r in contexto.ra}
    contenidos = {_normal(c) for c in contexto.contenidos}
    resultado: dict[str, list[str]] = {}
    vistas: list[str] = []  # preguntas anteriores dentro del lote

    for item in items:
        f: list[str] = []
        textos = [_normal(o.texto) for o in item.opciones]
        if len(item.opciones) != 4 or len(set(textos)) != len(textos):
            f.append("opciones duplicadas o distintas de cuatro")
        if item.ra not in ras:
            f.append(f"el resultado de aprendizaje {item.ra} no es de esta clase")
        if _normal(item.contenido) not in contenidos:
            f.append("el contenido no es de esta clase")
        if item.nivel in NIVELES_CON_CONTEXTO and len(item.contexto.split()) < MIN_PALABRAS_CONTEXTO:
            f.append(f"contexto profesional de menos de {MIN_PALABRAS_CONTEXTO} palabras")
        if item.nivel in NIVELES_CON_PASOS and len([p for p in item.razonamiento if p.strip()]) < 2:
            f.append("menos de dos pasos de razonamiento")
        if any(_parecidas(item.pregunta, otra) for otra in [*vistas, *previos]):
            f.append("enunciado casi duplicado de otro ya generado")
        if any(PROHIBIDAS.search(t) for t in [item.pregunta, *(o.texto for o in item.opciones)]):
            f.append("frase prohibida (todas/ninguna de las anteriores)")
        f.extend(fallos_justificacion(item.correcta, [o.justificacion for o in item.opciones]))
        esperado = niveles_plan.get(item.item_id)
        if esperado is not None and item.nivel != esperado:
            f.append(f"nivel {item.nivel} distinto del planificado ({esperado})")
        resultado[item.item_id] = f
        vistas.append(item.pregunta)
    return resultado


def verificar_distribucion(items: list[ItemCuestionario], tabla: dict[str, int]) -> list[str]:
    """Regla 4: cantidad por nivel dentro de la tabla de especificaciones (±1)."""
    reales = {nivel: 0 for nivel in tabla}
    for item in items:
        reales[item.nivel] = reales.get(item.nivel, 0) + 1
    return [
        f"nivel {nivel}: {reales.get(nivel, 0)} ítems frente a {esperado} planificados"
        for nivel, esperado in tabla.items()
        if abs(reales.get(nivel, 0) - esperado) > TOLERANCIA_DISTRIBUCION
    ]


def _textos(valor) -> list[str]:
    if isinstance(valor, str):
        return [valor]
    if isinstance(valor, dict):
        return [t for v in valor.values() for t in _textos(v)]
    if isinstance(valor, list):
        return [t for v in valor for t in _textos(v)]
    return []


def verificar_ficha(ficha: dict, contexto: ContextoClase) -> list[str]:
    """Frases prohibidas y campos de texto vacíos en una sección de la ficha."""
    textos = _textos(ficha)
    fallos = []
    if any(not t.strip() for t in textos):
        fallos.append("hay campos vacíos")
    if any(PROHIBIDAS.search(t) for t in textos):
        fallos.append("frase prohibida (todas/ninguna de las anteriores)")
    return fallos


# --- Herramientas de momento y asignatura (P3b) -----------------------------------

def _seccion(datos: dict, nombre: str) -> dict:
    """El coordinador verifica la sección suelta y, al cerrar, el recurso {nombre: sección}."""
    return datos[nombre] if set(datos) == {nombre} else datos


def _tokens(texto: str) -> list[str]:
    """Palabras normalizadas, sin puntuación: una coma no debe ocultar una copia."""
    return re.findall(r"\w+", normalizar(texto))


def _copia(fuentes: list[str], textos: list[str], n: int = 12, minimo: int = 5) -> bool:
    """¿Algún entregable (o 12 palabras seguidas de él) aparece literal en los textos?

    Con entregables cortos basta el entregable entero, si tiene al menos `minimo` palabras.
    """
    resto = " " + " ".join(" ".join(_tokens(t)) for t in textos) + " "
    for fuente in fuentes:
        palabras = _tokens(fuente)
        largo = min(n, len(palabras))
        if largo < minimo:
            continue
        if any(f" {' '.join(palabras[i:i + largo])} " in resto for i in range(len(palabras) - largo + 1)):
            return True
    return False


def _palabras(texto: str) -> set[str]:
    return set(re.findall(r"\w{6,}", normalizar(texto)))


def verificar_repaso(datos: dict, contexto: ContextoClase) -> list[str]:
    d = _seccion(datos, "repaso")
    fallos = verificar_ficha(d, contexto)
    sesiones = {a.split(":", 1)[0] for a in contexto.actividades}
    ids = [s.get("clase_id") for s in d.get("sesiones", [])]
    if any(i not in sesiones for i in ids) or len(ids) != len(set(ids)):
        fallos.append("sesiones ajenas al momento o repetidas")
    return fallos


def verificar_guia_evidencia(datos: dict, contexto: ContextoClase) -> list[str]:
    """§9.4: la guía explica la evidencia, no la resuelve ni la copia fuera de «qué se pide»."""
    d = _seccion(datos, "guia")
    fallos = verificar_ficha(d, contexto)
    indicadores = {f.indicador for f in contexto.rubrica}
    if any(c.get("indicador") not in indicadores for c in d.get("como_se_valora", [])):
        fallos.append("indicador ajeno a la rúbrica del momento")
    if _copia(contexto.entregables_momento, _textos({k: v for k, v in d.items() if k != "que_se_pide"})):
        fallos.append("copia el texto de la evidencia fuera de «qué se pide»")
    return fallos


def verificar_estudio_caso(datos: dict, contexto: ContextoClase) -> list[str]:
    """C9: el escenario lo asigna el código y el caso debe ambientarse en él."""
    d = _seccion(datos, "caso")
    fallos = verificar_ficha({k: v for k, v in d.items() if k != "escenario"}, contexto)
    if d.get("ra") not in {r.id for r in contexto.ra}:
        fallos.append("RA ajeno al momento")
    escenario = _palabras(d.get("escenario", ""))
    if not escenario:
        fallos.append("sin escenario asignado")
    else:
        vetadas = set().union(*(_palabras(e) for e in contexto.entregables_momento)) if contexto.entregables_momento else set()
        if escenario & vetadas:
            fallos.append("el escenario coincide con el de un entregable")
        if not escenario & _palabras(d.get("caso", "")):
            fallos.append("el caso no se ambienta en el escenario asignado")
    return fallos


def verificar_guia_producto_final(datos: dict, contexto: ContextoClase) -> list[str]:
    d = _seccion(datos, "guia_final")
    fallos = verificar_ficha(d, contexto)
    momentos = [a.split(":", 1)[0] for a in contexto.actividades]
    ruta = [p.get("momento") for p in d.get("ruta", [])]
    if sorted(ruta) != sorted(momentos):
        fallos.append("la ruta no tiene un paso por cada momento")
    indicadores = {f.indicador for f in contexto.rubrica}
    if any(c.get("indicador") not in indicadores for c in d.get("criterios", [])):
        fallos.append("indicador ajeno a la rúbrica del producto final")
    if _copia(contexto.entregables_momento, _textos(d)):
        fallos.append("copia el texto del producto final")
    return fallos


# --- Herramientas de clase de la V2 ---

def _sin_imagen(valor):
    """Quita la búsqueda y el crédito de la imagen: no son contenido que deba verificarse."""
    if isinstance(valor, dict):
        return {k: _sin_imagen(v) for k, v in valor.items() if k not in ("imagen", "imagen_busqueda")}
    if isinstance(valor, list):
        return [_sin_imagen(v) for v in valor]
    return valor


def verificar_herramienta_clase(nombre: str):
    """Campos vacíos, frases prohibidas y copia literal de un entregable del momento (§9.4)."""
    def verificar(datos: dict, contexto: ContextoClase) -> list[str]:
        d = _sin_imagen(_seccion(datos, nombre))
        fallos = verificar_ficha({k: v for k, v in d.items() if k != "conexion_pis"}, contexto)
        if contexto.entregables_momento and _copia(list(contexto.entregables_momento), _textos(d)):
            fallos.append("copia un entregable del momento")
        if nombre == "mazo" and contexto.contenidos:
            validos = {normalizar(c) for c in contexto.contenidos}
            if any(normalizar(t.get("contenido", "")) not in validos for t in d.get("tarjetas", [])):
                fallos.append("tarjeta con un contenido ajeno a la sesión")
        return fallos
    return verificar


# --- Guía de estudio del momento --------------------------------------------------
# Unas 480 palabras por página en el Word exportado: 10 a 15 páginas ≈ 4 800 a 7 200 palabras.
PALABRAS_POR_PAGINA = 480
MIN_PALABRAS_GUIA = {"introduccion": 600, "desarrollo_1": 1600, "desarrollo_2": 1600, "aplicacion": 1000}
MIN_PALABRAS_GUIA_TOTAL = 10 * PALABRAS_POR_PAGINA


def palabras_guia(datos) -> int:
    return sum(len(t.split()) for t in _textos(datos))


# Coseno entre los vectores de palabras de dos apartados. Medido en las 4 guías reales: los temas repetidos dan
# de 0,64 a 0,72 y los distintos, 0,56 como máximo. Coincide con un modelo semántico (0,96 o más frente a 0,86).
UMBRAL_TEMA_REPETIDO = 0.60
_VACIAS = frozenset(
    "PARA COMO ESTE ESTA ESTOS ESTAS ENTRE SOBRE CUANDO DONDE DESDE HASTA CADA TODO TODA TODOS TODAS TAMBIEN PERO "
    "PORQUE PUEDE PUEDEN DEBE DEBEN EJEMPLO PERMITE PERMITEN MEDIANTE DENTRO FORMA MISMA MISMO OTROS OTRAS ANTE SINO "
    "SEGUN TIENE TIENEN HACER SERA UNOS UNAS".split())


def _vector(texto: str) -> dict[str, float]:
    """Peso de cada raíz (6 letras) en el texto: 1 + ln(veces que aparece)."""
    palabras = re.findall(r"[A-Z]{4,}", normalizar(_CITA.sub("", texto)))
    return {r: 1 + math.log(n) for r, n in Counter(p[:6] for p in palabras if p not in _VACIAS).items()}


def _coseno(a: dict[str, float], b: dict[str, float]) -> float:
    norma = math.hypot(*a.values()) * math.hypot(*b.values())
    return sum(v * b[k] for k, v in a.items() if k in b) / norma if norma else 0.0


def temas_repetidos(datos: dict) -> list[tuple[int, int, float]]:
    """Pares de temas de la guía que dicen casi lo mismo, con su parecido; numerados como en el documento."""
    vectores = [_vector(" ".join(_textos(a))) for s in ("desarrollo_1", "desarrollo_2")
                for a in (datos.get(s) or {}).get("apartados", [])]
    pares = ((i + 1, j + 1, _coseno(vectores[i], vectores[j]))
             for j in range(len(vectores)) for i in range(j))
    return [p for p in pares if p[2] >= UMBRAL_TEMA_REPETIDO]


_CITA = re.compile(r"\[([BF]\d+)\]")
_ENLACE = re.compile(r"https?://|www\.", re.I)


def _sin_bibliografia(datos: dict) -> dict:
    if "bibliografia" in datos:
        return {k: v for k, v in datos.items() if k != "bibliografia"}
    return {k: _sin_bibliografia(v) if isinstance(v, dict) else v for k, v in datos.items()}


def verificar_guia_estudio(datos: dict, contexto: ContextoClase) -> list[str]:
    """Una sección suelta (cada lote) o la guía completa (al cerrar): extensión, frases, integridad y citas."""
    completa = bool(datos) and set(datos) <= set(MIN_PALABRAS_GUIA)
    bibliografia = ((datos.get("aplicacion") or {}) if completa else datos).get("bibliografia") or {}
    datos = _sin_bibliografia(datos)
    fallos = verificar_ficha(datos, contexto)
    textos = _textos(datos)
    if any(_ENLACE.search(t) for t in textos):
        fallos.append("escribe enlaces: los enlaces solo van en la bibliografía que arma el sistema")
    if completa:
        validas = {e["id"] for e in bibliografia.get("silabo", [])} | {f["id"] for f in bibliografia.get("web", [])}
        citas = {c for t in textos for c in _CITA.findall(t)}
        if citas - validas:
            fallos.append(f"cita fuentes inexistentes: {', '.join(sorted(citas - validas))}")
        if validas and not citas & validas:
            fallos.append("la guía no cita la bibliografía ni las fuentes verificadas")
    # La introducción presenta el momento y puede citar su evidencia; el resto no la reproduce.
    sin_intro = {k: v for k, v in datos.items() if k != "introduccion"} if completa else (
        {} if "glosario" in datos else datos)
    if _copia(contexto.entregables_momento, _textos(sin_intro)):
        fallos.append("copia el texto de la evidencia del momento")
    if completa:
        total = palabras_guia(datos)
        if total < MIN_PALABRAS_GUIA_TOTAL:
            fallos.append(f"la guía tiene unas {total // PALABRAS_POR_PAGINA} páginas; se piden al menos 10")
        if repetidos := temas_repetidos(datos):
            pares = ", ".join(f"{i} y {j} ({p:.0%})" for i, j, p in repetidos)
            fallos.append(f"hay temas que repiten casi lo mismo: {pares}; une cada par y deja en el segundo solo lo nuevo")
    else:
        minimo = (MIN_PALABRAS_GUIA["introduccion"] if "glosario" in datos else
                  MIN_PALABRAS_GUIA["aplicacion"] if "ejemplos" in datos else MIN_PALABRAS_GUIA["desarrollo_1"])
        if (n := palabras_guia(datos)) < minimo:
            fallos.append(f"la sección tiene {n} palabras; amplía el desarrollo hasta al menos {minimo}")
    return fallos


# --- Herramientas del plan de evaluación (V3-6) -------------------------------------

def _indicadores_ajenos(filas: list[dict], contexto: ContextoClase) -> bool:
    from app.herramientas.esquemas_evaluacion import SIN_INDICADOR
    validos = {f.indicador for f in contexto.rubrica} | {SIN_INDICADOR}
    return any(f.get("indicador_momento") not in validos for f in filas)


# Campo que dice qué se entrega: puede citar la entrega del sílabo, como «qué se pide» en la guía de la evidencia.
CITA_ENTREGA = {"tarea": "producto", "entrega": "que_se_entrega", "insumo": "tarea"}


def _base_evaluacion(nombre: str, d: dict, contexto: ContextoClase) -> list[str]:
    """Campos vacíos, frases prohibidas, RA del momento y que no copie un entregable fuera del campo que lo cita."""
    cita = CITA_ENTREGA.get(nombre)
    fallos = verificar_herramienta_clase(nombre)({nombre: {k: v for k, v in d.items() if k != cita}}, contexto)
    if cita is not None and not str(d.get(cita, "")).strip():
        fallos.append("hay campos vacíos")
    if "ra" in d and d.get("ra") not in {r.id for r in contexto.ra}:
        fallos.append("RA ajeno al momento")
    return fallos


def _sin_rubrica(d: dict, contexto: ContextoClase) -> tuple[dict, list[str]]:
    """La guía sin su rúbrica propia, y los fallos de esa rúbrica (las guías anteriores no la traen)."""
    from app.herramientas.esquemas_evaluacion import NIVELES_RUBRICA_MOMENTO
    filas, fallos = d.get("rubrica") or [], []
    if filas:
        textos = [[f.get(n, "") for n in NIVELES_RUBRICA_MOMENTO] for f in filas]
        if [f.get("indicador") for f in filas] != [f.indicador for f in contexto.rubrica]:
            fallos.append("la rúbrica no conserva los indicadores de la rúbrica del momento")
        elif textos == [[f.niveles.get(n, "") for n in NIVELES_RUBRICA_MOMENTO] for f in contexto.rubrica]:
            fallos.append("la rúbrica quedó igual a la del momento: falta adaptarla a esta guía")
        if any(PROHIBIDAS.search(t) for t in _textos(textos)):
            fallos.append("frase prohibida (todas/ninguna de las anteriores)")
    return {k: v for k, v in d.items() if k != "rubrica"}, fallos


def verificar_guia_practica(datos: dict, contexto: ContextoClase) -> list[str]:
    d, de_rubrica = _sin_rubrica(_seccion(datos, "guia_practica"), contexto)
    fallos = _base_evaluacion("guia_practica", d, contexto)
    criterios = [normalizar(c.get("criterio", "")) for c in d.get("observacion", [])]
    if len(criterios) != len(set(criterios)):
        fallos.append("la guía de observación repite criterios")
    return fallos + de_rubrica


def verificar_ficha_foro(datos: dict, contexto: ContextoClase) -> list[str]:
    """§5.4: la pregunta usa un contenido del momento y no se responde copiando una definición."""
    d = _seccion(datos, "foro")
    fallos = _base_evaluacion("foro", d, contexto)
    if contexto.contenidos and normalizar(d.get("contenido", "")) not in {normalizar(c) for c in contexto.contenidos}:
        fallos.append("el foro usa un contenido ajeno a la sesión")
    pregunta = d.get("pregunta_detonante", "")
    if "?" not in pregunta:
        fallos.append("la pregunta detonante no es una pregunta")
    elif re.match(r"\s*¿?\s*(QUE ES|QUE SON|DEFIN[AE])\b", normalizar(pregunta)):  # normalizar: mayúsculas
        fallos.append("la pregunta detonante se responde con una definición")
    if _indicadores_ajenos(d.get("rubrica", []), contexto):
        fallos.append("criterio alineado a un indicador ajeno a la rúbrica del momento")
    return fallos


def verificar_guia_tarea(datos: dict, contexto: ContextoClase) -> list[str]:
    d = _seccion(datos, "tarea")
    fallos = _base_evaluacion("tarea", d, contexto)
    if _indicadores_ajenos(d.get("criterios", []), contexto):
        fallos.append("criterio alineado a un indicador ajeno a la rúbrica del momento")
    return fallos


def verificar_prueba_diagnostica(datos: dict, contexto: ContextoClase) -> list[str]:
    d = _seccion(datos, "diagnostica")
    fallos = _base_evaluacion("diagnostica", d, contexto)
    n = len(d.get("prerrequisitos", []))
    usados = {p.get("prerrequisito") for p in d.get("preguntas", [])}
    if any(not isinstance(u, int) or not 1 <= u <= n for u in usados):
        fallos.append("pregunta de un prerrequisito que no está en la lista")
    elif len(usados) < n:
        fallos.append("hay prerrequisitos sin pregunta")
    for k, p in enumerate(d.get("preguntas", []), 1):
        opciones = [normalizar(o) for o in p.get("opciones", [])]
        if len(set(opciones)) != len(opciones):
            fallos.append(f"la pregunta {k} repite opciones")
    return fallos


def verificar_guia_entrega(datos: dict, contexto: ContextoClase) -> list[str]:
    d, de_rubrica = _sin_rubrica(_seccion(datos, "entrega"), contexto)
    fallos = _base_evaluacion("entrega", d, contexto)
    if _indicadores_ajenos(d.get("lista_cotejo", []), contexto):
        fallos.append("ítem alineado a un indicador ajeno a la rúbrica del momento")
    return fallos + de_rubrica


def verificar_insumo_respaldo(datos: dict, contexto: ContextoClase) -> list[str]:
    return _base_evaluacion("insumo", _seccion(datos, "insumo"), contexto)
