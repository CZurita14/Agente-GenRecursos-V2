"""El dominio no debe depender de FastAPI ni de Starlette."""
import ast
from pathlib import Path

RAIZ = Path(__file__).resolve().parents[1] / "app"
EXCLUIDOS = {RAIZ / "monitor_servidor.py", RAIZ / "servidor.py"}
PROHIBIDOS = ("fastapi", "starlette")


def _importados(arbol):
    for nodo in ast.walk(arbol):
        if isinstance(nodo, ast.Import):
            for alias in nodo.names:
                yield nodo.lineno, alias.name
        elif isinstance(nodo, ast.ImportFrom) and nodo.module and nodo.level == 0:
            yield nodo.lineno, nodo.module


def test_dominio_no_importa_fastapi_ni_starlette():
    infractores = []
    for ruta in sorted(RAIZ.rglob("*.py")):
        if ruta in EXCLUIDOS or RAIZ / "api" in ruta.parents:
            continue
        arbol = ast.parse(ruta.read_text(encoding="utf-8"), filename=str(ruta))
        for linea, modulo in _importados(arbol):
            if modulo.split(".")[0] in PROHIBIDOS:
                infractores.append(f"{ruta.relative_to(RAIZ.parent)}:{linea} importa {modulo}")
    assert not infractores, "El dominio importa el framework web:\n" + "\n".join(infractores)
