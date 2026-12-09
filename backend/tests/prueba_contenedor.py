"""Contenedor de servicios: la configuración que antes fijaba `crear_app`, ahora compartida con Django."""
import httpx
import pytest

from app.api.aplicacion import crear_app
from app.auth.cuentas import ServicioCuentas
from app.auth.servicio import ServicioAuth
from app.config import Ajustes
from app.control.servicio import ControlAcceso
from app.db.conexion import conectar
from app.db.crudo import candado, independiente
from app.momentos.servicio import ServicioMomentos
from app.nucleo.apps import NucleoConfig
from app.web import contenedor
from app.web.contenedor import construir, obtener

SECRETO = "s" * 48


def config(**extra) -> Ajustes:
    return Ajustes(_env_file=None, database_url="postgresql://no-usar", llm_base_url="http://modelo/v1",
                   llm_model="modelo-prueba", api_origen="https://materiales.example", **extra)


def fabrica_prohibida():
    raise AssertionError("construir no debe abrir conexiones")


def test_sin_secreto_no_hay_control_ni_auth():
    c = construir(config(), conexion=fabrica_prohibida)
    assert c.control is None and c.auth is None
    assert isinstance(c.cuentas, ServicioCuentas)


def test_con_secreto_crea_control_y_auth_sin_proveedor_sga():
    c = construir(config(auth_secreto=SECRETO), conexion=fabrica_prohibida)
    assert isinstance(c.control, ControlAcceso)
    assert isinstance(c.auth, ServicioAuth)
    assert c.auth.sincronizacion_max_s == c.config.sga_sincronizacion_max_s
    assert c.auth.bitacora is not independiente and c.control.bitacora is not independiente


def test_auth_inyectada_sin_secreto_da_value_error():
    with pytest.raises(ValueError, match="AUTH_SECRETO"):
        construir(config(), auth=object(), conexion=fabrica_prohibida)
    with pytest.raises(ValueError, match="AUTH_SECRETO"):
        crear_app(config(), auth=object(), conexion=fabrica_prohibida)


def test_auth_inyectada_con_secreto_se_conserva():
    inyectada = object()
    c = construir(config(auth_secreto=SECRETO), auth=inyectada, conexion=fabrica_prohibida)
    assert c.auth is inyectada and isinstance(c.control, ControlAcceso)


def test_produccion_usa_puente_y_bitacoras_independientes(monkeypatch):
    monkeypatch.setattr(contenedor, "conectar", fabrica_prohibida)  # No se abre nada al construir.
    c = construir(config(auth_secreto=SECRETO))
    assert c.conexion._max == 0  # Sin conexiones inactivas: el pool es el de Django.
    assert c.control.bitacora is independiente and c.auth.bitacora is independiente
    assert c._del_lote is candado
    assert c.conexion._fabrica is fabrica_prohibida


def test_fabrica_inyectada_va_por_un_pool_propio_sin_candado_aparte():
    c = construir(config(), conexion=fabrica_prohibida)
    assert c._del_lote is None and c.conexion._fabrica is fabrica_prohibida and c.conexion._max > 0


def test_servicios_diferidos_se_arman_al_primer_acceso_y_enlazan_la_auth():
    c = construir(config(auth_secreto=SECRETO), conexion=fabrica_prohibida)
    assert "perfiles" not in vars(c) and "asignaturas" not in vars(c)
    assert c.auth.asignaturas is None
    c.iniciar()
    assert "general" in c.perfiles
    assert c.auth.asignaturas is c.asignaturas
    assert isinstance(c.momentos, ServicioMomentos)
    assert c.recursos is c.recursos


def test_cliente_ia_lleva_la_clave_y_usa_el_transporte_inyectado():
    transporte = httpx.MockTransport(lambda r: httpx.Response(200, json={}))
    c = construir(config(llm_api_key="clave-de-prueba"), transporte=transporte, conexion=fabrica_prohibida)
    cliente = c.cliente_ia()
    assert cliente.headers["Authorization"] == "Bearer clave-de-prueba"
    assert cliente.timeout == httpx.Timeout(5)
    assert cliente._transport is transporte


def test_crear_app_toma_sus_servicios_del_contenedor():
    app = crear_app(config(auth_secreto=SECRETO), conexion=fabrica_prohibida)
    assert isinstance(app.state.control, ControlAcceso) and isinstance(app.state.auth, ServicioAuth)
    assert isinstance(app.state.cuentas, ServicioCuentas)
    assert app.state.conexion._fabrica is fabrica_prohibida


def test_obtener_arma_con_ajustes_la_primera_vez(contenedor_override, monkeypatch):
    contenedor.fijar(None)
    monkeypatch.setattr(contenedor, "ajustes", lambda: config())
    monkeypatch.setattr(contenedor, "conectar", fabrica_prohibida)
    primero = obtener()
    assert obtener() is primero and primero.config.llm_model == "modelo-prueba"


def test_obtener_propaga_el_error_de_configuracion(contenedor_override, monkeypatch):
    contenedor.fijar(None)

    def sin_entorno():
        raise RuntimeError("falta configuración")

    monkeypatch.setattr(contenedor, "ajustes", sin_entorno)
    with pytest.raises(RuntimeError, match="falta configuración"):
        obtener()


def test_contenedor_override_instala_y_restituye(contenedor_override):
    anterior = contenedor.fijar(None)
    contenedor.fijar(anterior)
    instalado = contenedor_override(config(), conexion=fabrica_prohibida)
    assert obtener() is instalado and instalado.conexion._fabrica is fabrica_prohibida


def test_contenedor_override_restituye_al_terminar(contenedor_override):
    # La prueba anterior dejó instalado un contenedor; el fixture lo retiró al cerrar.
    assert contenedor._actual is None


def test_ready_no_arma_el_contenedor_bajo_pruebas(contenedor_override):
    NucleoConfig.create("app.nucleo").ready()
    assert contenedor._actual is None


def test_ready_arma_el_contenedor_fuera_de_pruebas(contenedor_override, monkeypatch):
    monkeypatch.setattr("app.nucleo.apps._bajo_pruebas", lambda: False)
    monkeypatch.setattr("app.config.ajustes", lambda: config())
    monkeypatch.setattr(contenedor, "conectar", fabrica_prohibida)
    NucleoConfig.create("app.nucleo").ready()
    assert contenedor._actual is not None and contenedor._actual.config.llm_model == "modelo-prueba"


def test_ready_tolera_una_configuracion_incompleta(contenedor_override, monkeypatch, caplog):
    monkeypatch.setattr("app.nucleo.apps._bajo_pruebas", lambda: False)

    def sin_entorno():
        raise RuntimeError("valor-secreto-no-registrar")

    monkeypatch.setattr("app.config.ajustes", sin_entorno)
    NucleoConfig.create("app.nucleo").ready()  # No lanza: `check` y `adoptar_esquema` siguen funcionando.
    assert contenedor._actual is None
    assert "RuntimeError" in caplog.text and "valor-secreto" not in caplog.text
