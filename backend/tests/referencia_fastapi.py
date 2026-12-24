"""Lo que respondía FastAPI, grabado antes de retirarla, como referencia de las pruebas de las vistas de Django.

`datos/respuestas_fastapi_1505b7f.json` guarda, por prueba, cada respuesta que dio el cliente de FastAPI cuando las
dos implementaciones convivían (commit `1505b7f`). Hoy ese puesto lo ocupa otra instancia de Django
(`ClienteReferencia`): hace las mismas solicitudes sobre la misma base y cada respuesta debe coincidir con la grabada
(estado, cabeceras y cuerpo). Así las pruebas «como FastAPI» siguen comparando con FastAPI y no con Django mismo.

- Los UUID, las fechas, las épocas en microsegundos y los valores de las cookies se normalizan, y también lo que depende
  del reloj o del proceso (`_VOLATILES`), como en el contrato.
- Un cuerpo binario o largo se guarda por su SHA-256. En 14 respuestas (exportar y descargar archivos)
  FastAPI cambiaba de una corrida a otra (opciones barajadas con el id del trabajo, instante de la exportación): quedaron
  `variable` y solo se comparan estado y cabeceras.
- `Allow` de un 405: cambio aceptado, Django lista todos los métodos de la vista; el de FastAPI debe estar incluido.

Solo cubre respuestas HTTP: lo que una solicitud escribe en la base lo comprueba cada prueba con literales.

No se regenera: FastAPI ya no está (el grabador quedó en el commit `5c88f12`). Un cambio deseado de la API se refleja
editando la entrada a mano. Repetir la grabación en `5c88f12` no da el mismo archivo: el que se guardó junta dos corridas
(de ahí los `variable`) y tiene 6 entradas editadas a mano, los 422 de `monitor#token` (índices 22 a 25, 30 y 32). El
servidor del Monitor de FastAPI repetía lo recibido; aquí consta el «Solicitud no válida» sin eco, diferencia aceptada.
Después se normalizaron los segundos de 10 respuestas de consumo, comprobando antes que coincidían con las grabadas.
"""
import hashlib
import json
from pathlib import Path
import re

from starlette.testclient import TestClient

from tests.contrato.apoyo import _cookie, _texto

ARCHIVO = Path(__file__).parent / "datos" / "respuestas_fastapi_1505b7f.json"
_LARGO = 600
_VOLATILES = re.compile(r'"(nextCursor|cpuPercent|memoryMb|durationMs|segundos|segundos_promedio)":(?:"[^"]*"|[\d.]+|null)')
_UUID_HEX = re.compile(r"(?<![0-9a-f])[0-9a-f]{32}(?![0-9a-f])")


def _observar(metodo, url, r) -> dict:
    volatil = 0
    try:
        texto, volatil = _VOLATILES.subn(r'"\1":<volatil>', _texto(r.content.decode("utf-8")))
        cuerpo = texto if len(texto) <= _LARGO else "sha256:" + hashlib.sha256(texto.encode()).hexdigest()
    except UnicodeDecodeError:
        cuerpo = "sha256:" + hashlib.sha256(r.content).hexdigest()
    cabeceras = sorted([k, _cookie(v) if k == "set-cookie" else _texto(v)] for k, v in r.headers.multi_items())
    if volatil:  # El largo cambia con el valor.
        cabeceras = [c for c in cabeceras if c[0] != "content-length"]
    if cuerpo == '{"detail":"Demasiadas solicitudes"}':  # Cuota por ventana: los segundos que faltan.
        cabeceras = [[k, "<segundos>"] if k == "retry-after" else [k, v] for k, v in cabeceras]
    return {"solicitud": _UUID_HEX.sub("<hex>", f"{metodo} {_texto(str(url))}")[:200], "estado": r.status_code,
            "cabeceras": cabeceras, "cuerpo": cuerpo}


class ClienteReferencia(TestClient):
    """`TestClient` que coteja cada respuesta, en orden, con la grabada de FastAPI (`clave` = prueba y cliente)."""

    def __init__(self, app, *, clave: str, **kwargs):
        super().__init__(app, **kwargs)
        self._clave, self._vistas = clave, []

    def request(self, method, url, **kwargs):
        r = super().request(method, url, **kwargs)
        self._vistas.append(_observar(method, url, r))
        cotejar(self._clave, len(self._vistas) - 1, self._vistas[-1])
        return r


_grabadas: dict = {}


def cotejar(clave: str, n: int, vista: dict) -> None:
    if not _grabadas:
        _grabadas.update(json.loads(ARCHIVO.read_text(encoding="utf-8")))
    assert clave in _grabadas and n < len(_grabadas[clave]), f"FastAPI no grabó la solicitud {n} de {clave}"
    esperada = dict(_grabadas[clave][n])
    vista = dict(vista)
    if esperada["cuerpo"] == "variable":
        vista["cuerpo"] = "variable"
        vista["cabeceras"] = [c for c in vista["cabeceras"] if c[0] != "content-length"]
    if esperada["estado"] == vista["estado"] == 405:
        permitidos = [{m for k, v in x["cabeceras"] if k == "allow" for m in v.split(", ")} for x in (esperada, vista)]
        assert permitidos[0] <= permitidos[1], (clave, n, permitidos)
        for x in (esperada, vista):
            x["cabeceras"] = [c for c in x["cabeceras"] if c[0] != "allow"]
    assert json.loads(json.dumps(vista)) == esperada, f"{clave}, solicitud {n}: distinta de FastAPI"
