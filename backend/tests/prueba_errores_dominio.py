"""La aplicación no depende de FastAPI ni de Starlette (que queda solo para el TestClient de las pruebas)."""
import ast
from pathlib import Path

RAIZ = Path(__file__).resolve().parents[1]
PROHIBIDOS = ("fastapi", "starlette")


def _importados(arbol):
    for nodo in ast.walk(arbol):
        if isinstance(nodo, ast.Import):
            for alias in nodo.names:
                yield nodo.lineno, alias.name
        elif isinstance(nodo, ast.ImportFrom) and nodo.module and nodo.level == 0:
            yield nodo.lineno, nodo.module


def test_dominio_no_importa_fastapi_ni_starlette():
    """Todo lo que lleva la imagen de producción, que no instala ninguna de las dos."""
    infractores = []
    rutas = [*sorted((RAIZ / "app").rglob("*.py")), *sorted((RAIZ / "config").rglob("*.py")), RAIZ / "worker.py",
             RAIZ / "manage.py"]
    for ruta in rutas:
        arbol = ast.parse(ruta.read_text(encoding="utf-8"), filename=str(ruta))
        for linea, modulo in _importados(arbol):
            if modulo.split(".")[0] in PROHIBIDOS:
                infractores.append(f"{ruta.relative_to(RAIZ)}:{linea} importa {modulo}")
    assert not infractores, "Hay importaciones del framework retirado:\n" + "\n".join(infractores)
