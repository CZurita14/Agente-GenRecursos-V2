"""Rúbrica propia de cada guía práctica o de entrega: la del momento, adaptada a lo que pide esa guía.

Mismo criterio que las PAE del sistema de aulas (`AulasVirtuales-Silabos/sistema/core/pae.py`): los indicadores y
los 5 niveles son los del sílabo; la IA solo concreta cada descriptor con los pasos y el producto de la guía, en
su mismo nivel. El descriptor que no cumpla las reglas se queda con el texto del sílabo.
"""
import json
import re

from pydantic import BaseModel, ConfigDict

from app.agentes.facultades import normalizar
from app.agentes.mensajes import EntregaLote, TareaLote
from app.agentes.workers.base import REGLAS_COMUNES, pedir
from app.agentes.workers.momento import NO_RESOLVER, WorkerSeccion
from app.herramientas.esquemas import _cerrado
from app.herramientas.esquemas_evaluacion import NIVELES_RUBRICA_MOMENTO as NIVELES
from app.llm.cliente import ClienteLLM, JsonInvalido
from app.llm.prompts import ContextoExcedido

MAX_PALABRAS = 45

INSTRUCCIONES = REGLAS_COMUNES + (
    " Eres experto en evaluación por competencias (enfoque socioformativo) y adaptas la rúbrica del momento a una "
    "guía concreta. Cada descriptor adaptado conserva su nivel, su verbo inicial y su exigencia; solo cambias las "
    "expresiones generales por los elementos concretos de la guía que tengan relación con ese indicador "
    "(operaciones, herramientas, pasos, productos). Si la guía no dice nada relacionado, devuélvelo igual."
    + NO_RESOLVER
)


class _Fila(BaseModel):
    model_config = ConfigDict(extra="ignore")
    numero: int
    receptivo: str = ""
    resolutivo: str = ""
    reflexivo: str = ""
    critico: str = ""
    cocreativo: str = ""


class _Filas(BaseModel):
    model_config = ConfigDict(extra="ignore")
    filas: list[_Fila]


def _esquema(n: int) -> dict:
    fila = _cerrado({"numero": {"type": "integer", "minimum": 1, "maximum": n},
                     **{k: {"type": "string"} for k in NIVELES}})
    return _cerrado({"filas": {"type": "array", "items": fila, "minItems": n, "maxItems": n}})


def _palabras(texto: str) -> set[str]:
    return set(re.findall(r"\w{4,}", normalizar(texto)))


def _parecido(a: str, b: str) -> float:
    x, y = _palabras(a), _palabras(b)
    return len(x & y) / len(x | y) if x | y else 0.0


_PREFIJO = re.compile(r"^\s*(?:nivel\s+)?(?:receptivo|resolutivo|reflexivo|cr[ií]tico|cocreativo)\s*[:\-–—.]\s*", re.I)


def _limpio(texto: str) -> str:
    t = _PREFIJO.sub("", " ".join(texto.split()))
    return t[:1].upper() + t[1:]


def _sirve(nuevo: str, nivel: int, originales: list[str]) -> bool:
    """Trae algo de la guía, es breve y sigue en su nivel: se parece más a su original que a los otros niveles."""
    original = originales[nivel]
    if (not nuevo or len(nuevo.split()) > max(MAX_PALABRAS, len(original.split()) + 10)
            or re.search(r"[{}<>]", nuevo)):
        return False
    a, b = _palabras(nuevo), _palabras(original)
    if not a - b or len(a ^ b) < 3:
        return False
    parecidos = [_parecido(nuevo, o) for o in originales]
    return parecidos[nivel] > 0 and parecidos[nivel] == max(parecidos)


def rubrica_del_silabo(contexto) -> list[dict]:
    return [{"indicador": f.indicador, **{n: f.niveles.get(n, "") for n in NIVELES}} for f in contexto.rubrica]


def adaptar(guia: dict, tarea: TareaLote, cliente: ClienteLLM) -> tuple[list[dict], tuple[int, int]]:
    """La rúbrica del momento llevada a la guía. Sin respuesta válida queda la del sílabo y el verificador avisa."""
    base = rubrica_del_silabo(tarea.contexto)
    pedido = (
        "Adapta la rúbrica del momento a esta guía. Devuelve una fila por indicador, con su número y sus 5 "
        "descriptores. Cada descriptor: una sola oración en tercera persona, con verbo en presente, de máximo "
        f"{MAX_PALABRAS - 5} palabras y sin anteponer el nombre del nivel. No escribas «según la guía».\n\nGuía:\n"
        + json.dumps(guia, ensure_ascii=False) + "\n\nRúbrica del momento:\n"
        + json.dumps([{"numero": n, **f} for n, f in enumerate(base, 1)], ensure_ascii=False))
    # El material del momento ya se usó al redactar la guía: aquí la fuente es la guía.
    try:
        salida, tokens = pedir(tarea.model_copy(update={"material_momento": ""}), cliente,
                               instrucciones=INSTRUCCIONES, pedido=pedido, modelo=_Filas, esquema=_esquema(len(base)))
    except (JsonInvalido, ContextoExcedido):
        return base, (0, 0)
    for fila in salida.filas:
        if not 1 <= fila.numero <= len(base):
            continue
        destino = base[fila.numero - 1]
        originales = [tarea.contexto.rubrica[fila.numero - 1].niveles.get(n, "") for n in NIVELES]
        for k, nivel in enumerate(NIVELES):
            nuevo = _limpio(getattr(fila, nivel))
            if _sirve(nuevo, k, originales):
                destino[nivel] = nuevo
    return base, tokens


class WorkerConRubrica(WorkerSeccion):
    """Redacta la guía y, con ella ya escrita, su rúbrica. Si el momento no trae rúbrica, entrega solo la guía."""

    def generar(self, tarea: TareaLote, cliente: ClienteLLM) -> EntregaLote:
        entrega = super().generar(tarea, cliente)
        guia = {k: v for k, v in entrega.contenido[0].items() if k != "rubrica"}
        if not tarea.contexto.rubrica:
            return entrega.model_copy(update={"contenido": [guia]})
        rubrica, tokens = adaptar(guia, tarea, cliente)
        return entrega.model_copy(update={"contenido": [{**guia, "rubrica": rubrica}],
                                          "tokens": tuple(a + b for a, b in zip(entrega.tokens, tokens))})
