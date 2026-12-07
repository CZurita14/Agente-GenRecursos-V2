"""Reconoce los programas de posgrado a partir del sílabo.

El «nivel» de una maestría vuelve a empezar en 1, así que el número solo no distingue un primer semestre de grado
de un primer nivel de posgrado: lo dicen el nombre del programa y el prefijo del código (`B26-M-CIBER-…`).
"""
import re
import unicodedata

_PROGRAMA = re.compile(r"\s*(?:MAESTRIA|MAGISTER|DOCTORADO|ESPECIALIZACION|ESPECIALIDAD|POSGRADO|POSTGRADO)\b")
_CODIGO = re.compile(r"[A-Z]+\d+-M-[A-Z]+-")


def es_posgrado(carrera: str, codigo_pf: str = "") -> bool:
    plano = "".join(c for c in unicodedata.normalize("NFD", carrera) if unicodedata.category(c) != "Mn").upper()
    return bool(_PROGRAMA.match(plano) or _CODIGO.match(codigo_pf.upper()))
