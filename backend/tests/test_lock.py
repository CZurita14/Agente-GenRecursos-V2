"""requirements.lock sale de `uv export` sobre uv.lock: no se edita a mano."""
import shutil
import subprocess
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parents[1]
COMANDO = ['uv', 'export', '--no-dev', '--no-hashes', '--frozen', '--no-emit-project',
           '--no-emit-package', 'httpx2-jsfetch']  # solo emscripten (Pyodide): no existe en Linux ni Windows


def test_requirements_lock_es_la_exportacion_de_uv_lock():
    if shutil.which('uv') is None:
        pytest.skip('uv no está en PATH: no se puede regenerar la exportación para compararla')
    esperado = subprocess.run(COMANDO, cwd=BACKEND, capture_output=True, text=True, check=True, encoding='utf-8').stdout
    actual = (BACKEND/'requirements.lock').read_text(encoding='utf-8')
    assert actual.replace('\r\n', '\n') == esperado.replace('\r\n', '\n'), (
        'requirements.lock no coincide con uv.lock: regenerar con ' + ' '.join(COMANDO) + ' > requirements.lock')
