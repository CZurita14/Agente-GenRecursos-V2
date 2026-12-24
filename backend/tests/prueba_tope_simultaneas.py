"""`TopeSimultaneas`: la API atiende un número fijo de solicitudes a la vez y las demás esperan su turno."""
import asyncio
import importlib
import sys

import pytest

from app.web import contenedor
from app.web.cuerpo import LimiteJSON
from app.web.tope import SIMULTANEAS, TopeSimultaneas


def _http(ruta="/asignaturas", metodo="GET"):
    return {"type": "http", "method": metodo, "path": ruta}


class _App:
    """Cuenta cuántas solicitudes hay dentro; cada una espera hasta que la prueba abre la puerta."""

    def __init__(self):
        self.puerta, self.dentro, self.maximo, self.atendidas = asyncio.Event(), 0, 0, []

    async def __call__(self, scope, receive, send):
        self.dentro += 1
        self.maximo = max(self.maximo, self.dentro)
        try:
            if scope["path"] == "/falla":
                raise RuntimeError("fallo de la vista")
            await self.puerta.wait()
            self.atendidas.append(scope["path"])
        finally:
            self.dentro -= 1


async def _girar():
    for _ in range(20):
        await asyncio.sleep(0)


def test_las_que_pasan_del_tope_esperan_y_se_atienden_todas():
    async def caso():
        app = _App()
        tope = TopeSimultaneas(app, 3)
        tareas = [asyncio.create_task(tope(_http(), None, None)) for _ in range(10)]
        await _girar()
        assert app.dentro == 3
        app.puerta.set()
        await asyncio.gather(*tareas)
        assert (app.maximo, len(app.atendidas)) == (3, 10)
    asyncio.run(caso())


@pytest.mark.parametrize("ruta", ["/salud/vivo", "/salud/listo"])
def test_las_sondas_no_hacen_fila(ruta):
    """Con la API llena, la sonda debe seguir respondiendo: si no, el contenedor parece caído."""
    async def caso():
        app = _App()
        tope = TopeSimultaneas(app, 1)
        tareas = [asyncio.create_task(tope(_http(), None, None)) for _ in range(2)]
        await _girar()
        tareas.append(asyncio.create_task(tope(_http(ruta), None, None)))
        await _girar()
        assert app.dentro == 2  # La que ocupa el único cupo y la sonda; la otra sigue en la fila.
        app.puerta.set()
        await asyncio.gather(*tareas)
    asyncio.run(caso())


def test_un_fallo_o_una_cancelacion_devuelven_el_cupo():
    async def caso():
        app = _App()
        tope = TopeSimultaneas(app, 1)
        with pytest.raises(RuntimeError, match="fallo de la vista"):
            await tope(_http("/falla"), None, None)
        dentro = asyncio.create_task(tope(_http(), None, None))
        en_fila = asyncio.create_task(tope(_http(), None, None))
        await _girar()
        for tarea in (en_fila, dentro):
            tarea.cancel()
        await asyncio.gather(dentro, en_fila, return_exceptions=True)
        app.puerta.set()
        await asyncio.wait_for(tope(_http("/despues"), None, None), 1)
        assert app.atendidas == ["/despues"]
    asyncio.run(caso())


def test_la_api_lleva_el_tope_despues_de_leer_el_cuerpo(monkeypatch):
    """Dentro de `LimiteJSON`: un cliente que envía su cuerpo gota a gota no ocupa un cupo."""
    monkeypatch.setattr(contenedor, "obtener", lambda: None)
    monkeypatch.delitem(sys.modules, "config.asgi", raising=False)
    api = importlib.import_module("config.asgi")._api
    assert isinstance(api, LimiteJSON) and isinstance(api.app, TopeSimultaneas)
    assert SIMULTANEAS == 40
