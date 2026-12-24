"""Lo que respondía FastAPI, grabado antes de retirarla, como referencia de las pruebas de las vistas de Django.

`datos/respuestas_fastapi_1505b7f.json` guarda, por prueba, cada respuesta que dio el cliente de FastAPI cuando las
dos implementaciones convivían (commit `1505b7f`). Hoy ese puesto lo ocupa otra instancia de Django
(`ClienteReferencia`): hace las mismas solicitudes sobre la misma base y cada respuesta debe coincidir con la grabada
(estado, cabeceras y cuerpo). Así las pruebas «como FastAPI» siguen comparando con FastAPI y no con Django mismo.

- Los UUID, las fechas, las épocas en microsegundos y los valores de las cookies se normalizan, como en el contrato.
- Un cuerpo binario o largo se guarda por su SHA-256. Donde FastAPI cambiaba de una corrida a otra (opciones
  barajadas con el id del trabajo, archivos con su instante) quedó `variable`: solo se comparan estado y cabeceras.
- `Allow` de un 405: cambio aceptado, Django lista todos los métodos de la vista; el de FastAPI debe estar incluido.

No se regenera: FastAPI ya no está. Un cambio deseado de la API se refleja editando la entrada a mano.
"""
import hashlib
import json
import os
from pathlib import Path
import re

from starlette.testclient import TestClient

from tests.contrato.apoyo import _cookie, _texto

ARCHIVO = Path(__file__).parent / "datos" / "respuestas_fastapi_1505b7f.json"
GRABAR = os.environ.get("GRABAR_REFERENCIA")
_LARGO = 600
_VOLATILES = re.compile(r'"(nextCursor|cpuPercent|memoryMb|durationMs)":(?:"[^"]*"|[\d.]+)')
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
    return {"solicitud": _UUID_HEX.sub("<hex>", f"{metodo} {_texto(str(url))}")[:200], "estado": r.status_code, "cabeceras": cabeceras,
            "cuerpo": cuerpo}


class ClienteReferencia(TestClient):
    """`TestClient` que coteja cada respuesta, en orden, con la grabada de FastAPI (`clave` = prueba y cliente)."""

    def __init__(self, app, *, clave: str, **kwargs):
        super().__init__(app, **kwargs)
        self._clave, self._vistas = clave, []

    def request(self, method, url, **kwargs):
        r = super().request(method, url, **kwargs)
        self._vistas.append(_observar(method, url, r))
        if GRABAR:
            datos = json.loads(Path(GRABAR).read_text(encoding="utf-8")) if Path(GRABAR).exists() else {}
            datos[self._clave] = self._vistas
            Path(GRABAR).write_text(json.dumps(datos, ensure_ascii=False), encoding="utf-8")
        else:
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
