"""Contenedor de servicios: la configuración que antes fijaba `crear_app`, ahora compartida con Django."""
import os
from pathlib import Path
import subprocess
import sys
import threading

import httpx
import pytest
from pydantic import ValidationError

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
    # `desarrollo`: el contenedor del proceso valida la configuración, y la de producción exige los secretos.
    return Ajustes(**dict(_env_file=None, database_url="postgresql://no-usar", llm_base_url="http://modelo/v1",
                          llm_model="modelo-prueba", api_origen="https://materiales.example",
                          entorno="desarrollo") | extra)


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
    monkeypatch.setattr(contenedor, "ajustes", lambda: config())
    monkeypatch.setattr(contenedor, "conectar", fabrica_prohibida)
    primero = obtener()
    assert obtener() is primero and primero.config.llm_model == "modelo-prueba"


def test_obtener_propaga_el_error_de_configuracion(contenedor_override, monkeypatch):
    def sin_entorno():
        raise RuntimeError("falta configuración")

    monkeypatch.setattr(contenedor, "ajustes", sin_entorno)
    with pytest.raises(RuntimeError, match="falta configuración"):
        obtener()


def test_obtener_inicia_el_contenedor_y_enlaza_la_auth(contenedor_override, monkeypatch):
    monkeypatch.setattr(contenedor, "ajustes", lambda: config(auth_secreto=SECRETO))
    monkeypatch.setattr(contenedor, "conectar", fabrica_prohibida)
    c = obtener()
    assert "asignaturas" in c._servicios and "momentos" in c._servicios
    assert c.auth.asignaturas is c.asignaturas


def test_iniciar_es_idempotente():
    c = construir(config(auth_secreto=SECRETO), conexion=fabrica_prohibida)
    c.iniciar()
    asignaturas, momentos = c.asignaturas, c.momentos
    c.iniciar()
    assert c.asignaturas is asignaturas and c.momentos is momentos


def en_hilos(n, funcion):
    barrera = threading.Barrier(n)
    resultados = []

    def correr():
        barrera.wait()
        resultados.append(funcion())

    hilos = [threading.Thread(target=correr) for _ in range(n)]
    for h in hilos:
        h.start()
    for h in hilos:
        h.join(30)
    assert len(resultados) == n
    return resultados


def test_hilos_concurrentes_ven_los_mismos_servicios_de_un_contenedor_nuevo():
    c = construir(config(auth_secreto=SECRETO), conexion=fabrica_prohibida)
    vistos = en_hilos(12, lambda: (c.perfiles, c.asignaturas, c.recursos, c.momentos))
    assert all(v[i] is vistos[0][i] for v in vistos for i in range(4))
    assert c.auth.asignaturas is vistos[0][1]


def test_obtener_concurrente_arma_un_solo_contenedor(contenedor_override, monkeypatch):
    armados = []
    original = contenedor.construir

    def contado(*a, **k):
        armados.append(1)
        return original(*a, **k)

    monkeypatch.setattr(contenedor, "construir", contado)
    monkeypatch.setattr(contenedor, "ajustes", lambda: config(auth_secreto=SECRETO))
    monkeypatch.setattr(contenedor, "conectar", fabrica_prohibida)
    vistos = en_hilos(12, obtener)
    assert len(armados) == 1 and all(v is vistos[0] for v in vistos)
    assert all(v.asignaturas is vistos[0].asignaturas for v in vistos)


def test_obtener_no_se_cuelga_si_django_arma_el_contenedor_en_ready(contenedor_override, monkeypatch):
    """Fuera de pytest, `asegurar_django()` ejecuta `ready()`, que toma el mismo candado que `obtener()`."""
    armados = []
    original = contenedor.construir

    def contado(*a, **k):
        armados.append(1)
        return original(*a, **k)

    def setup_simulado():
        NucleoConfig.create("app.nucleo").ready()

    monkeypatch.setattr(contenedor, "construir", contado)
    monkeypatch.setattr(contenedor, "ajustes", lambda: config(auth_secreto=SECRETO))
    monkeypatch.setattr(contenedor, "conectar", fabrica_prohibida)
    monkeypatch.setattr(contenedor, "asegurar_django", setup_simulado)
    monkeypatch.setattr("app.nucleo.apps._bajo_pruebas", lambda: False)
    resultado = []
    hilo = threading.Thread(target=lambda: resultado.append(obtener()), daemon=True)
    hilo.start()
    hilo.join(10)
    assert not hilo.is_alive(), "obtener() quedó colgado"
    assert len(armados) == 1 and resultado[0] is contenedor._actual
    assert resultado[0].auth.asignaturas is resultado[0].asignaturas


@pytest.fixture
def anterior_del_proceso():
    """Va antes que `contenedor_override`, así que se desmonta después: comprueba allí la restitución."""
    previo = object()
    contenedor.fijar(previo)
    yield previo
    assert contenedor._actual is previo, "contenedor_override no restituyó el contenedor anterior"
    contenedor.fijar(None)


def test_contenedor_override_instala_y_restituye(anterior_del_proceso, contenedor_override):
    assert contenedor._actual is None  # Al empezar deja el proceso sin contenedor.
    instalado = contenedor_override(config(), conexion=fabrica_prohibida)
    assert obtener() is instalado and instalado.conexion._fabrica is fabrica_prohibida


def test_ready_no_arma_el_contenedor_bajo_pruebas(contenedor_override):
    NucleoConfig.create("app.nucleo").ready()
    assert contenedor._actual is None


def test_ready_arma_e_inicia_el_contenedor_fuera_de_pruebas(contenedor_override, monkeypatch):
    monkeypatch.setattr("app.nucleo.apps._bajo_pruebas", lambda: False)
    monkeypatch.setattr(contenedor, "ajustes", lambda: config(auth_secreto=SECRETO))
    monkeypatch.setattr(contenedor, "conectar", fabrica_prohibida)
    NucleoConfig.create("app.nucleo").ready()
    c = contenedor._actual
    assert c is not None and c.auth.asignaturas is c.asignaturas
    NucleoConfig.create("app.nucleo").ready()  # Una segunda llamada reutiliza el contenedor.
    assert contenedor._actual is c


def error_de_configuracion() -> ValidationError:
    with pytest.raises(ValidationError) as excepcion:
        Ajustes(_env_file=None, database_url="postgresql://no-usar", llm_base_url="http://modelo/v1",
                llm_model="m", api_origen="https://materiales.example", sga_sincronizacion_max_s="valor-secreto-xyz")
    return excepcion.value


def test_ready_tolera_la_configuracion_incompleta_sin_registrar_valores(contenedor_override, monkeypatch, caplog):
    monkeypatch.setattr("app.nucleo.apps._bajo_pruebas", lambda: False)
    error = error_de_configuracion()

    def sin_entorno():
        raise error

    monkeypatch.setattr(contenedor, "ajustes", sin_entorno)
    with caplog.at_level("WARNING"):
        NucleoConfig.create("app.nucleo").ready()  # No lanza: `check` y `adoptar_esquema` siguen funcionando.
    assert contenedor._actual is None
    assert "sga_sincronizacion_max_s" in caplog.text and "valor-secreto-xyz" not in caplog.text


def test_arrancar_valida_la_configuracion_de_produccion(contenedor_override, monkeypatch, caplog):
    """`config.asgi` y `config.asgi_monitor` llaman a `obtener()` al importarse: el proceso no llega a servir."""
    monkeypatch.setattr(contenedor, "ajustes", lambda: config(entorno="produccion", auth_secreto=SECRETO))
    monkeypatch.setattr(contenedor, "construir", lambda *a, **k: pytest.fail("no debe armar el contenedor"))
    with pytest.raises(ValueError, match="incompleta"):
        obtener()
    # Los comandos de gestión (`check`, `adoptar_esquema`) siguen corriendo: `ready()` solo avisa.
    monkeypatch.setattr("app.nucleo.apps._bajo_pruebas", lambda: False)
    with caplog.at_level("WARNING"):
        NucleoConfig.create("app.nucleo").ready()
    assert contenedor._actual is None
    assert "incompleta" in caplog.text and SECRETO not in caplog.text


@pytest.mark.parametrize("modulo", ["config.asgi", "config.asgi_monitor"])
@pytest.mark.parametrize("caso,arranca", [("distintos", True), ("repetidos", False), ("desarrollo", False)])
def test_el_proceso_no_arranca_con_secretos_repetidos_o_de_desarrollo(modulo, caso, arranca):
    """De punta a punta, en un proceso aparte sin pytest: importar el módulo ASGI es lo que hace uvicorn."""
    from config.settings import _JWT_DESARROLLO
    secretos = {"AUTH_SECRETO": "s3guro-aleatorio-" * 4, "DJANGO_SECRET_KEY": "dj4ngo-aleatorio-xyz-" * 3,
                "JWT_CLAVE": "jw7-aleatoria-qrs-" * 2}
    if caso != "distintos":
        secretos["JWT_CLAVE"] = secretos["AUTH_SECRETO"] if caso == "repetidos" else _JWT_DESARROLLO
    r = _importar_en_produccion(modulo, secretos)
    assert (r.returncode == 0) is arranca, r.stderr
    if not arranca:
        assert "Configuración de producción incompleta" in r.stderr
    assert not any(valor in r.stdout + r.stderr for valor in secretos.values())


@pytest.mark.parametrize("modulo", ["config.asgi", "config.asgi_monitor"])
@pytest.mark.parametrize("cambio,campo", [({"AUTH_SECRETO": "c0rto-zq"}, "auth_secreto"),
                                          ({"API_ORIGEN": "http://materiales.example"}, "API_ORIGEN requiere HTTPS")])
def test_un_error_de_pydantic_al_arrancar_no_muestra_valores(modulo, cambio, campo):
    """La traza va al log del contenedor. Sin `hide_input_in_errors`, un AUTH_SECRETO corto saldría entero, y un fallo
    de `model_validator` llevaría el comienzo de toda la configuración."""
    r = _importar_en_produccion(modulo, {"AUTH_SECRETO": "s3guro-aleatorio-" * 4,
                                         "DJANGO_SECRET_KEY": "dj4ngo-aleatorio-xyz-" * 3,
                                         "JWT_CLAVE": "jw7-aleatoria-qrs-" * 2, **cambio})
    salida = r.stdout + r.stderr
    assert r.returncode != 0 and "ValidationError" in salida and campo in salida
    for rastro in ("input_value", "c0rto-zq", "s3guro", "dj4ngo", "jw7-", "postgresql://"):
        assert rastro not in salida, rastro


def _importar_en_produccion(modulo, cambios):
    raiz = Path(__file__).resolve().parents[1]
    entorno = {**os.environ, "PYTHONPATH": str(raiz), "ENTORNO": "produccion", "DEBUG": "false",
               "DATABASE_URL": "postgresql://nadie@127.0.0.1:1/x", "LLM_BASE_URL": "http://127.0.0.1:1/v1",
               "LLM_MODEL": "m", "API_ORIGEN": "https://materiales.example", "SGA_PROVEEDOR": "real",
               "ADMINISTRADORES": '["admin@uti.edu.ec"]', "ACCESO_PRUEBA": "false", "CUENTAS_LOCALES": "false",
               "LLM_TLS_ESTRICTO": "true", "RAZONADOR_RUTA": "", "SGA_SIMULADO_DIR": "", **cambios}
    return subprocess.run([sys.executable, "-c", f"import {modulo}"], cwd=raiz, capture_output=True, text=True,
                          timeout=120, env=entorno)


def test_ready_propaga_cualquier_otro_error(contenedor_override, monkeypatch):
    monkeypatch.setattr("app.nucleo.apps._bajo_pruebas", lambda: False)
    monkeypatch.setattr(contenedor, "ajustes", lambda: config())

    def falla(*a, **k):
        raise TypeError("fallo de programación")

    monkeypatch.setattr(contenedor, "construir", falla)
    with pytest.raises(TypeError, match="fallo de programación"):
        NucleoConfig.create("app.nucleo").ready()
    assert contenedor._actual is None


def test_manage_check_corre_con_la_configuracion_incompleta():
    """Proceso aparte (sin pytest): `ready()` real con `ajustes()` fallando; `check` termina sin error."""
    guion = (
        "import os, sys\n"
        "os.environ.update(DEBUG='true', ENTORNO='desarrollo', DATABASE_URL='postgresql://localhost/x')\n"
        "import app.config as c\n"
        "def sin_entorno():\n"
        "    c.Ajustes(_env_file=None, database_url='x', llm_base_url='y', llm_model='z',\n"
        "              sga_sincronizacion_max_s='valor-secreto-xyz')\n"
        "c.ajustes = sin_entorno\n"
        "os.environ['DJANGO_SETTINGS_MODULE'] = 'config.settings'\n"
        "from django.core.management import execute_from_command_line\n"
        "execute_from_command_line(['manage.py', 'check'])\n"
        "from app.web import contenedor\n"
        "assert contenedor._actual is None and 'pytest' not in sys.modules\n")
    raiz = Path(__file__).resolve().parents[1]
    r = subprocess.run([sys.executable, "-c", guion], cwd=raiz, capture_output=True, text=True, timeout=120,
                       env={**os.environ, "PYTHONPATH": str(raiz)})
    assert r.returncode == 0, r.stderr
    assert "sga_sincronizacion_max_s" in r.stderr and "valor-secreto-xyz" not in r.stderr + r.stdout
