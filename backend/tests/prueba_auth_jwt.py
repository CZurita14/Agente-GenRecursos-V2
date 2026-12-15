"""Sesión JWT en la cookie `sesion`: `auth_sesion` sigue siendo la fuente de verdad (revocación inmediata)."""
from contextlib import closing
import hashlib
import importlib
import importlib.util
from datetime import datetime, timedelta, timezone
from pathlib import Path

import jwt as pyjwt
import pytest
from django.conf import settings
from django.db import migrations

from app.agentes.facultades import cargar_catalogo, cargar_perfiles
from app.asignaturas.servicio import ServicioAsignaturas
from app.auth import jwt as sesion_jwt
from app.auth.cuentas import ServicioCuentas
from app.auth.servicio import AuthError, ServicioAuth
from app.config import RAIZ
from app.sga.simulado import ProveedorSimulado

CORREO = "docente@uti.edu.ec"
LOCAL = "local.uno@uti.edu.ec"
CLAVE_LOCAL, CLAVE_NUEVA = "clave-inicial-123", "clave-nueva-4567"
SGA = Path(__file__).parent / "fixtures" / "sga"
ANTERIOR = Path(__file__).parent / "datos" / "servicio_auth_6853b25.py"


@pytest.fixture
def reloj():
    return [datetime(2026, 10, 27, 15, tzinfo=timezone.utc)]


@pytest.fixture
def auth(nueva_conexion, reloj):
    asignaturas = ServicioAsignaturas(cargar_catalogo(RAIZ / "kb/catalogo.yaml"),
                                      cargar_perfiles(RAIZ / "agentes"))
    return ServicioAuth("s" * 48, ProveedorSimulado(SGA), asignaturas,
                        ahora=lambda: reloj[0], cuentas_locales=True, bitacora=lambda: closing(nueva_conexion()))


def _carga(token: str) -> dict:
    return pyjwt.decode(token, options={"verify_signature": False})


def _firmar(carga: dict, clave=None, algoritmo="HS256") -> str:
    return pyjwt.encode(carga, settings.SIMPLE_JWT["SIGNING_KEY"] if clave is None else clave, algorithm=algoritmo)


def _filas(conn) -> int:
    return conn.execute("select count(*) n from auth_sesion").fetchone()["n"]


def _servicio_anterior():
    """`ServicioAuth` de 6853b25 (antes del JWT), tal cual: la imagen anterior sobre el esquema nuevo."""
    spec = importlib.util.spec_from_file_location("servicio_auth_6853b25", ANTERIOR)
    modulo = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(modulo)
    return modulo.ServicioAuth


# --- El token ---

def test_la_cookie_es_un_jwt_hs256_con_sub_y_jti(auth, conn, reloj):
    token = auth.sesion_directa(CORREO)
    assert len(token) <= sesion_jwt.LONGITUD_MAX and token.count(".") == 2
    assert pyjwt.get_unverified_header(token)["alg"] == "HS256"
    carga = _carga(token)
    assert carga["sub"] == CORREO and carga["token_type"] == "access"
    assert carga["exp"] == int((reloj[0] + timedelta(days=7)).timestamp())
    # La base guarda sha256(jti), nunca el token.
    fila = conn.execute("select token_hash from auth_sesion").fetchone()
    assert fila["token_hash"] == hashlib.sha256(carga["jti"].encode()).hexdigest()
    assert sesion_jwt.jti_de(token, ahora=reloj[0]) == carga["jti"]
    assert auth.identificar(token) == CORREO


def test_cada_sesion_tiene_su_jti(auth):
    a, b = auth.sesion_directa(CORREO), auth.sesion_directa(CORREO)
    assert _carga(a)["jti"] != _carga(b)["jti"]
    assert auth.identificar(a) == auth.identificar(b) == CORREO


def test_cookie_opaca_vieja_da_none(auth, nueva_conexion, reloj):
    anterior = _servicio_anterior()(nueva_conexion, "s" * 48, ahora=lambda: reloj[0])
    opaca = anterior.sesion_directa(CORREO)  # Fila válida con sha256(token opaco).
    assert auth.identificar(opaca) is None


def test_cookie_demasiado_larga_da_none(auth):
    carga = _carga(auth.sesion_directa(CORREO))
    corta = _firmar({**carga, "relleno": "x" * 100})
    assert auth.identificar(corta) == CORREO  # Control: firma y jti válidos.
    larga = _firmar({**carga, "relleno": "x" * sesion_jwt.LONGITUD_MAX})
    assert len(larga) > sesion_jwt.LONGITUD_MAX
    assert auth.identificar(larga) is None


def test_firma_ajena_da_none(auth):
    carga = _carga(auth.sesion_directa(CORREO))
    assert auth.identificar(_firmar(carga)) == CORREO  # Control: la misma carga con la clave propia entra.
    assert auth.identificar(_firmar(carga, clave="otra-clave-de-al-menos-treinta-y-dos-bytes")) is None


def test_alg_none_rechazado(auth):
    carga = _carga(auth.sesion_directa(CORREO))
    sin_firma = pyjwt.encode(carga, None, algorithm="none")
    assert sin_firma.endswith(".")
    assert auth.identificar(sin_firma) is None


@pytest.mark.parametrize("algoritmo", ["HS384", "HS512"])
def test_otro_algoritmo_rechazado(auth, algoritmo):
    carga = _carga(auth.sesion_directa(CORREO))
    assert auth.identificar(_firmar(carga, algoritmo=algoritmo)) is None


def test_exp_vencido_con_el_reloj_inyectado_da_none(auth, reloj):
    carga = _carga(auth.sesion_directa(CORREO))
    vencido = _firmar({**carga, "exp": int((reloj[0] - timedelta(seconds=1)).timestamp())})
    assert auth.identificar(vencido) is None


@pytest.mark.parametrize("cambio", [
    {"token_type": "refresh"}, {"jti": 12345}, {"jti": ""}, {"jti": None}, {"exp": "mañana"},
    {"exp": 10 ** 20}, {"exp": None}, {"sub": None},
])
def test_claims_malformados_dan_none(auth, cambio):
    carga = _carga(auth.sesion_directa(CORREO))
    assert auth.identificar(_firmar({**carga, **cambio})) is None


@pytest.mark.parametrize("quitar", ["jti", "exp", "token_type", "sub"])
def test_claim_faltante_da_none(auth, quitar):
    carga = _carga(auth.sesion_directa(CORREO))
    carga.pop(quitar)
    assert auth.identificar(_firmar(carga)) is None


@pytest.mark.parametrize("token", [
    None, "", "abc", "a.b.c", "..", "\ud800", "\ud800.\ud800.\ud800", "eyJhbGciOiJIUzI1NiJ9.e30.",
    "x" * 5000, 42, b"bytes",
])
def test_entrada_basura_da_none_sin_excepcion(auth, token):
    assert auth.identificar(token) is None
    assert sesion_jwt.jti_de(token) is None
    auth.salir(token)  # Tampoco levanta.


def test_carga_que_no_es_objeto_da_none(auth):
    # Firma válida sobre una carga JSON que no es un objeto.
    import base64
    import hmac
    cab = base64.urlsafe_b64encode(b'{"alg":"HS256","typ":"JWT"}').rstrip(b"=")
    cuerpo = base64.urlsafe_b64encode(b"[1,2,3]").rstrip(b"=")
    firma = hmac.new(settings.SIMPLE_JWT["SIGNING_KEY"].encode(), cab + b"." + cuerpo, hashlib.sha256).digest()
    token = (cab + b"." + cuerpo + b"." + base64.urlsafe_b64encode(firma).rstrip(b"=")).decode()
    assert auth.identificar(token) is None


# --- Revocación inmediata ---

def test_salir_revoca(auth, conn):
    token = auth.sesion_directa(CORREO)
    otra = auth.sesion_directa(CORREO)
    auth.salir(token, "10.0.0.1")
    assert auth.identificar(token) is None
    assert auth.identificar(otra) == CORREO  # Solo cierra esa sesión.
    assert _filas(conn) == 1
    assert conn.execute("select evento,correo from auth_registro").fetchall() == [
        {"evento": "salida", "correo": CORREO}]


def test_desactivar_revoca(auth, nueva_conexion):
    cuentas = ServicioCuentas()
    cuentas.crear(LOCAL, "Docente Local", CLAVE_LOCAL, "admin@uti.edu.ec")
    token = auth.ingresar(LOCAL, CLAVE_LOCAL)
    assert auth.identificar(token) == LOCAL
    cuentas.activar(LOCAL, False)
    assert auth.identificar(token) is None


def test_restablecer_revoca(auth, nueva_conexion):
    cuentas = ServicioCuentas()
    cuentas.crear(LOCAL, "Docente Local", CLAVE_LOCAL, "admin@uti.edu.ec")
    token = auth.ingresar(LOCAL, CLAVE_LOCAL)
    cuentas.restablecer(LOCAL, "clave-restablecida-89")
    assert auth.identificar(token) is None


def test_cambiar_clave_propia_no_cierra_sesion(auth, nueva_conexion):
    cuentas = ServicioCuentas()
    cuentas.crear(LOCAL, "Docente Local", CLAVE_LOCAL, "admin@uti.edu.ec")
    token = auth.ingresar(LOCAL, CLAVE_LOCAL)
    cuentas.cambiar_clave(LOCAL, CLAVE_LOCAL, CLAVE_NUEVA)
    assert auth.identificar(token) == LOCAL


# --- Vigencia con el reloj inyectado ---

def test_inactividad_8h(auth, reloj):
    token = auth.sesion_directa(CORREO)
    reloj[0] += timedelta(hours=7, minutes=59)
    assert auth.identificar(token) == CORREO  # Renueva la actividad.
    reloj[0] += timedelta(hours=7, minutes=59)
    assert auth.identificar(token) == CORREO
    reloj[0] += timedelta(hours=8, seconds=1)
    assert auth.identificar(token) is None


def test_vence_7_dias(auth, reloj):
    inicio = reloj[0]
    token = auth.sesion_directa(CORREO)
    while reloj[0] + timedelta(hours=7) < inicio + timedelta(days=7):
        reloj[0] += timedelta(hours=7)
        assert auth.identificar(token) == CORREO
    reloj[0] = inicio + timedelta(days=7)
    assert auth.identificar(token) is None


def test_fallo_de_configuracion_no_se_vuelve_anonimo(auth, monkeypatch):
    token = auth.sesion_directa(CORREO)

    def rota():
        raise RuntimeError("configuración rota")

    monkeypatch.setattr(sesion_jwt, "_firma", rota)
    with pytest.raises(RuntimeError):
        sesion_jwt.jti_de(token)


def test_vence_7_dias_lo_juzga_la_base(auth, reloj):
    """Aísla `vence>%s` del SQL: el mismo jti, refirmado con un `exp` lejano, deja de valer a los 7 días."""
    inicio = reloj[0]
    carga = _carga(auth.sesion_directa(CORREO))
    token = _firmar({**carga, "exp": carga["exp"] + int(timedelta(days=30).total_seconds())})
    while reloj[0] + timedelta(hours=7) < inicio + timedelta(days=7):
        reloj[0] += timedelta(hours=7)
        assert auth.identificar(token) == CORREO
    reloj[0] = inicio + timedelta(days=7)
    assert auth.identificar(token) is None


def test_bloqueo_tras_5_intentos_sigue_igual(auth, reloj):
    for i in range(5):
        with pytest.raises(AuthError) as exc:
            auth.ingresar("docente.uno", "mala")
        assert exc.value.codigo == (429 if i == 4 else 401)
    assert exc.value.reintentar == 900
    with pytest.raises(AuthError) as exc:
        auth.ingresar("docente.uno", "clave-prueba-uno")
    assert exc.value.codigo == 429
    reloj[0] += timedelta(minutes=15, seconds=1)
    assert auth.identificar(auth.ingresar("docente.uno", "clave-prueba-uno")) == "docente.uno@uti.edu.ec"


# --- Migración 0002 y convivencia con la imagen anterior ---

def _migracion_0002():
    return importlib.import_module("app.nucleo.migrations.0002_sesiones_opacas").Migration


def test_0002_solo_borra_sesiones_sin_cambiar_el_estado():
    operaciones = _migracion_0002().operations
    assert len(operaciones) == 1 and type(operaciones[0]) is migrations.RunSQL
    assert operaciones[0].sql.strip().lower() == "delete from auth_sesion"
    assert operaciones[0].reverse_sql == migrations.RunSQL.noop
    assert _migracion_0002().dependencies == [("nucleo", "0001_initial")]


def test_imagen_anterior_sobre_esquema_nuevo(auth, conn, nueva_conexion, reloj):
    anterior = _servicio_anterior()(nueva_conexion, "s" * 48, ahora=lambda: reloj[0])
    anterior.sesion_directa(CORREO)
    conn.execute(_migracion_0002().operations[0].sql)  # El esquema después de la 0002.
    assert _filas(conn) == 0
    jwt_nuevo = auth.sesion_directa(CORREO)
    # La imagen anterior no reconoce la cookie nueva y no levanta.
    assert anterior.identificar(jwt_nuevo) is None
    anterior.salir(jwt_nuevo)
    assert auth.identificar(jwt_nuevo) == CORREO
    # Y sigue abriendo sus sesiones opacas sobre el mismo esquema.
    opaca = anterior.sesion_directa(CORREO)
    assert anterior.identificar(opaca) == CORREO
    assert auth.identificar(opaca) is None
