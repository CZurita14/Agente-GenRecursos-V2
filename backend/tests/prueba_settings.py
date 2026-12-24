"""Esqueleto Django (Tarea 4): los settings que fijan las tareas siguientes, sin variables reales.

`construir(entorno, pruebas=...)` arma los settings desde un diccionario explícito: estas pruebas no
dependen del `.env` ni del entorno del proceso.
"""
import pytest
from django.core.exceptions import ImproperlyConfigured

from app.config import Ajustes
from app.operacion import validar_configuracion

URL = "postgresql://usuario:clave@base:5432/materiales"
SECRETOS = {"DJANGO_SECRET_KEY": "k" * 40 + "abcdefghij", "JWT_CLAVE": "j" * 24 + "abcdefgh"}


def _construir(entorno=None, *, pruebas=True):
    from config.settings import construir
    return construir({"DATABASE_URL": URL, **(entorno or {})}, pruebas=pruebas)


def test_valores_base_y_debug_falso_por_omision():
    s = _construir()
    assert s["APPEND_SLASH"] is False
    assert s["USE_TZ"] is True
    assert s["DEBUG"] is False
    assert s["DATA_UPLOAD_MAX_MEMORY_SIZE"] is None


def test_apps_instaladas_exactas():
    assert _construir()["INSTALLED_APPS"] == [
        "django.contrib.contenttypes", "django.contrib.auth", "rest_framework", "drf_spectacular",
        "corsheaders", "app.nucleo",
    ]
    from django.apps import apps
    assert apps.get_app_config("nucleo").name == "app.nucleo"
    assert not {"admin", "sessions", "token_blacklist"} & {a.label for a in apps.get_app_configs()}


def test_sin_csrf():
    assert not [m for m in _construir()["MIDDLEWARE"] if "Csrf" in m]


def test_hosts_permitidos():
    s = _construir({"DOMINIO": "recursos.uti.edu.ec"})
    assert {"recursos.uti.edu.ec", "127.0.0.1", "localhost", "api.test"} <= set(s["ALLOWED_HOSTS"])
    # Sin DOMINIO no se agrega una entrada vacía.
    assert _construir()["ALLOWED_HOSTS"] == ["127.0.0.1", "localhost", "api.test"]


def test_cors_igual_que_fastapi():
    origen = "https://recursos.uti.edu.ec"
    s = _construir({"API_ORIGEN": origen})
    assert s["CORS_ALLOWED_ORIGINS"] == [origen]
    assert s["CORS_ALLOW_CREDENTIALS"] is True
    assert s["CORS_ALLOW_METHODS"] == ["GET", "POST", "PUT", "DELETE"]
    assert s["CORS_ALLOW_HEADERS"] == ["Content-Type"]
    # Sin API_ORIGEN, el mismo valor por omisión que app/config.py.
    assert _construir()["CORS_ALLOWED_ORIGINS"] == [Ajustes.model_fields["api_origen"].default]
    # T9: el middleware de corsheaders con las cabeceras de Starlette, primero; después el control de acceso.
    from corsheaders.middleware import CorsMiddleware
    from django.utils.module_loading import import_string
    assert issubclass(import_string(s["MIDDLEWARE"][0]), CorsMiddleware)
    assert s["MIDDLEWARE"][-1] == "app.web.middleware.ControlAcceso"
    assert s["CORS_PREFLIGHT_MAX_AGE"] == 600


def test_rest_framework():
    rf = _construir()["REST_FRAMEWORK"]
    assert rf["DEFAULT_AUTHENTICATION_CLASSES"] == []
    assert rf["DEFAULT_PERMISSION_CLASSES"] == ["rest_framework.permissions.AllowAny"]
    assert rf["DEFAULT_METADATA_CLASS"] is None
    assert rf["DEFAULT_PARSER_CLASSES"] == ["app.web.codificacion.ParserJSON"]
    assert rf["DEFAULT_RENDERER_CLASSES"] == ["app.web.codificacion.RenderizadorJSON"]
    assert rf["EXCEPTION_HANDLER"] == "app.web.excepciones.manejador_drf"


def test_rutas_declaradas_importables():
    from django.utils.module_loading import import_string
    rf = _construir()["REST_FRAMEWORK"]
    for ruta in rf["DEFAULT_PARSER_CLASSES"] + rf["DEFAULT_RENDERER_CLASSES"] + [rf["EXCEPTION_HANDLER"]]:
        import_string(ruta)


def test_bases_de_datos():
    from config.pool import comprobar
    # `reconnect_timeout` corto: tras una caída larga la API vuelve en segundos, no en minutos (T13b).
    comunes = {"reconnect_timeout": 5, "check": comprobar}
    bases = _construir()["DATABASES"]
    default, independiente = bases["default"], bases["independiente"]
    assert set(bases) == {"default", "independiente", "candados"}
    assert default["ENGINE"] == "django.db.backends.postgresql"
    assert (default["NAME"], default["HOST"], default["PORT"], default["USER"]) == ("materiales", "base", 5432, "usuario")
    assert default["CONN_MAX_AGE"] == 0
    # 5 s y no los 30 de psycopg_pool: con la base caída o el pool lleno se responde 503 pronto (T13a).
    assert default["OPTIONS"]["pool"] == {"min_size": 1, "max_size": 20, "timeout": 5, **comunes}
    # `comprobar`: cada pool prueba la conexión al entregarla; tras un corte no reparte conexiones muertas (T13a).
    # Misma base, en autocommit, con un pool propio y espejo de la base de pruebas.
    for otra in (independiente, bases["candados"]):
        for clave in ("ENGINE", "NAME", "HOST", "PORT", "USER", "PASSWORD"):
            assert otra[clave] == default[clave], clave
        assert otra["AUTOCOMMIT"] is True
        assert not otra.get("ATOMIC_REQUESTS")
        assert otra["CONN_MAX_AGE"] == 0
        assert otra["TEST"] == {"MIRROR": "default"}
    # Hallazgo de seguridad (T6): el candado del lote tiene su pool, con espera corta (409 en vez de colgarse).
    assert bases["candados"]["OPTIONS"]["pool"]["timeout"] <= 1
    # Hallazgo de seguridad (T6): bitácoras con su pool (inserciones cortas) y espera acotada; `DB_POOL_MAX`
    # dimensiona `default` por proceso.
    assert independiente["OPTIONS"]["pool"] == {"min_size": 1, "max_size": 10, "timeout": 5, **comunes}
    assert bases["candados"]["OPTIONS"]["pool"] == {"min_size": 0, "max_size": 4, "timeout": 1, **comunes}
    assert _construir({"DB_POOL_MAX": "35"})["DATABASES"]["default"]["OPTIONS"]["pool"]["max_size"] == 35
    with pytest.raises(ImproperlyConfigured):
        _construir({"DB_POOL_MAX": "1"})
    assert independiente["TEST"] == {"MIRROR": "default"}


def test_logging_silencia_request_y_server():
    s = _construir()
    nulos = {n for n, h in s["LOGGING"]["handlers"].items() if h["class"] == "logging.NullHandler"}
    for nombre in ("django.request", "django.server"):
        registro = s["LOGGING"]["loggers"][nombre]
        assert registro["propagate"] is False
        assert registro["handlers"] and set(registro["handlers"]) <= nulos, nombre


def test_secretos_de_desarrollo_solo_con_debug_o_pruebas():
    from django.core.exceptions import ImproperlyConfigured
    with pytest.raises(ImproperlyConfigured, match="DJANGO_SECRET_KEY"):
        _construir(pruebas=False)
    with pytest.raises(ImproperlyConfigured, match="JWT_CLAVE"):
        _construir({"DJANGO_SECRET_KEY": SECRETOS["DJANGO_SECRET_KEY"]}, pruebas=False)
    s = _construir(SECRETOS, pruebas=False)
    assert s["SECRET_KEY"] == SECRETOS["DJANGO_SECRET_KEY"]
    assert s["SIMPLE_JWT"]["SIGNING_KEY"] == SECRETOS["JWT_CLAVE"]
    assert s["DEBUG"] is False
    # Con DEBUG (solo en desarrollo) o en pruebas, hay valores de desarrollo.
    assert _construir({"DEBUG": "true", "ENTORNO": "desarrollo"}, pruebas=False)["SECRET_KEY"]
    assert _construir()["SIMPLE_JWT"]["SIGNING_KEY"]


def test_debug_no_se_permite_en_produccion():
    from django.core.exceptions import ImproperlyConfigured
    with pytest.raises(ImproperlyConfigured, match="DEBUG"):
        _construir({"DEBUG": "true", **SECRETOS}, pruebas=False)


def test_validar_configuracion_exige_los_secretos_en_produccion():
    # Sin el `.env` de la raíz: si trae JWT_CLAVE o DJANGO_SECRET_KEY, la falta simulada no faltaría.
    base = dict(_env_file=None, database_url=URL, llm_base_url="http://llm", llm_model="m", entorno="produccion",
                api_origen="https://materiales.example", auth_secreto="abcdefgh" * 5,
                administradores=["admin@uti.edu.ec"])
    completos = dict(django_secret_key=SECRETOS["DJANGO_SECRET_KEY"], jwt_clave=SECRETOS["JWT_CLAVE"])
    validar_configuracion(Ajustes(**base, **completos))
    for falta in ("django_secret_key", "jwt_clave"):
        with pytest.raises(ValueError, match="incompleta"):
            validar_configuracion(Ajustes(**base, **{k: v for k, v in completos.items() if k != falta}))
    with pytest.raises(ValueError, match="incompleta"):
        validar_configuracion(Ajustes(**base, **completos | {"django_secret_key": "corta"}))
    with pytest.raises(ValueError, match="incompleta"):
        validar_configuracion(Ajustes(**base, **completos | {"jwt_clave": "a" * 40}))


def test_validar_configuracion_rechaza_los_valores_de_desarrollo_y_los_repetidos():
    """Los del repositorio son públicos: cumplen el largo, pero no protegen nada."""
    from config import settings
    base = dict(_env_file=None, database_url=URL, llm_base_url="http://llm", llm_model="m", entorno="produccion",
                api_origen="https://materiales.example", auth_secreto="abcdefgh" * 7,
                administradores=["admin@uti.edu.ec"])
    completos = dict(django_secret_key=SECRETOS["DJANGO_SECRET_KEY"], jwt_clave=SECRETOS["JWT_CLAVE"])
    for cambio in ({"django_secret_key": settings._SECRETO_DESARROLLO}, {"jwt_clave": settings._JWT_DESARROLLO},
                   {"jwt_clave": SECRETOS["DJANGO_SECRET_KEY"]}, {"jwt_clave": base["auth_secreto"]},
                   {"django_secret_key": base["auth_secreto"]}):
        with pytest.raises(ValueError, match="incompleta") as error:
            validar_configuracion(Ajustes(**base, **completos | cambio))
        assert not any(valor in str(error.value) for valor in cambio.values())


def test_django_carga_los_settings_del_proyecto():
    from django.conf import settings
    assert settings.SETTINGS_MODULE == "config.settings"
    assert settings.APPEND_SLASH is False
    assert settings.ROOT_URLCONF == "config.urls"


@pytest.mark.django_db
def test_base_de_pruebas_de_django():
    """pytest-django crea test_<NAME>: el usuario de la base necesita CREATEDB."""
    from django.db import connection
    with connection.cursor() as cursor:
        cursor.execute("select current_database()")
        assert cursor.fetchone()[0].startswith("test_")
