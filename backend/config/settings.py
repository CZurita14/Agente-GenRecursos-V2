"""Settings de Django: el stack institucional de la API, el worker y el Monitor.

Lee con django-environ las mismas variables que `app/config.py` (el entorno del proceso y el `.env` de la
raíz, con prioridad del entorno) y dos nuevas: `DJANGO_SECRET_KEY` y `JWT_CLAVE`. Sin ellas solo arranca
con `DEBUG` (en desarrollo) o bajo pytest, con valores de desarrollo; en producción `validar_configuracion`
las exige.

`construir(entorno, pruebas=...)` arma los settings desde un diccionario: las pruebas lo llaman sin tocar
el `.env` ni el entorno del proceso.
"""
import os
import sys
from collections.abc import Mapping
from pathlib import Path

import environ
from django.core.exceptions import ImproperlyConfigured

from config.pool import comprobar

BASE_DIR = Path(__file__).resolve().parents[1]
RAIZ = BASE_DIR.parent

# Valores de desarrollo: solo con DEBUG o bajo pytest. Nunca sirven en producción.
_SECRETO_DESARROLLO = "django-inseguro-solo-desarrollo-y-pruebas-no-usar-en-produccion"
_JWT_DESARROLLO = "jwt-inseguro-solo-desarrollo-y-pruebas-no-usar-en-produccion"
_URL_DESARROLLO = "postgresql://localhost:5432/genrecursos"


def leer_entorno(archivo: Path) -> dict[str, str]:
    """Entorno del proceso más el `.env`, sin escribir en `os.environ` (el entorno gana)."""
    class _Lector(environ.Env):
        ENVIRON: dict[str, str] = {}

    _Lector.ENVIRON = dict(os.environ)
    if archivo.is_file():
        _Lector.read_env(archivo)
    return _Lector.ENVIRON


def _obligatorio(env: environ.Env, nombre: str, desarrollo: str, permitido: bool) -> str:
    valor = env.str(nombre, default="")
    if valor:
        return valor
    if permitido:
        return desarrollo
    raise ImproperlyConfigured(f"Configura {nombre}")


def construir(entorno: Mapping[str, str], *, pruebas: bool) -> dict:
    env = environ.Env()
    env.ENVIRON = dict(entorno)

    debug = env.bool("DEBUG", default=False)
    if debug and env.str("ENTORNO", default="produccion") != "desarrollo":
        raise ImproperlyConfigured("DEBUG solo se permite con ENTORNO=desarrollo")
    permitido = debug or pruebas

    base = env.db_url_config(_obligatorio(env, "DATABASE_URL", _URL_DESARROLLO, permitido))
    opciones = base.pop("OPTIONS", {})
    # El pool de psycopg exige conexiones no persistentes (CONN_MAX_AGE = 0). `DB_POOL_MAX`: conexiones por
    # proceso para el ORM y el SQL literal (app/db/crudo.py). Cada solicitud ocupa una sola, y la suelta antes de
    # llamar a un servicio externo; el worker ocupa una por consumidor.
    # `timeout`: sin él rigen los 30 s de psycopg_pool. Con la base caída o el pool lleno se responde 503 en 5 s, y la
    # sonda `/salud/listo` no se queda colgada.
    # `check` (config/pool.py): cada conexión se prueba al entregarla y las muertas se descartan; sin eso, tras un
    # reinicio de la base cada una haría fallar una solicitud. Reemplaza a CONN_HEALTH_CHECKS, que no las vacía.
    # `reconnect_timeout`: con los 5 min de psycopg_pool, la espera entre intentos se duplica mientras dura la caída
    # (tras 60 s sin base, la API tardaba 22 s más en volver). Con 5 s el pool abandona pronto y la siguiente
    # solicitud empieza de nuevo por el intento inmediato.
    pool_max = env.int("DB_POOL_MAX", default=20)
    if pool_max < 2:
        raise ImproperlyConfigured("DB_POOL_MAX debe ser al menos 2")
    base = {**base, "CONN_MAX_AGE": 0}

    def pool(**tamano) -> dict:
        return {**opciones, "pool": {**tamano, "reconnect_timeout": 5, "check": comprobar}}

    default = {**base, "OPTIONS": pool(min_size=1, max_size=pool_max, timeout=5)}
    # Misma base en autocommit, fuera de la transacción del llamador (bitácoras). En pruebas, la misma
    # base de pruebas que `default`. Tantas conexiones como `default` (cada solicitud o hilo del worker puede
    # escribir su bitácora a la vez) y una espera corta: una bitácora nunca retiene una solicitud 30 s.
    independiente = {**base, "AUTOCOMMIT": True, "ATOMIC_REQUESTS": False,
                     "OPTIONS": pool(min_size=1, max_size=10, timeout=5),
                     "TEST": {"MIRROR": "default"}}
    # Candados de sesión de larga duración (el del lote de «Preparar el parcial»): su propio pool, para que
    # quien retiene un candado no ocupe cupos de `default` (que el propio lote necesita) ni de las bitácoras.
    # 4 lotes a la vez por proceso; si no hay conexión en 1 s, el lote responde 409 en vez de esperar.
    candados = {**base, "AUTOCOMMIT": True, "ATOMIC_REQUESTS": False,
                "OPTIONS": pool(min_size=0, max_size=4, timeout=1),
                "TEST": {"MIRROR": "default"}}

    dominio = env.str("DOMINIO", default="").strip()
    api_origen = env.str("API_ORIGEN", default="https://localhost:5173")
    nulo = {"class": "logging.NullHandler"}

    return {
        "BASE_DIR": BASE_DIR,
        "DEBUG": debug,
        "SECRET_KEY": _obligatorio(env, "DJANGO_SECRET_KEY", _SECRETO_DESARROLLO, permitido),
        "ALLOWED_HOSTS": [h for h in (dominio,) if h] + ["127.0.0.1", "localhost", "api.test"],
        "INSTALLED_APPS": [
            "django.contrib.contenttypes",
            "django.contrib.auth",
            "rest_framework",
            "drf_spectacular",
            "corsheaders",
            "app.nucleo",
        ],
        # Sin sesiones ni CSRF: la API valida el Origin y la cookie de sesión por su cuenta (`ControlAcceso`).
        # Antes de Django corre `LimiteJSON` (config/asgi.py). `Cors` es el middleware de corsheaders con las
        # cabeceras de Starlette, y va primero para que los rechazos de `ControlAcceso` también lleven CORS.
        "MIDDLEWARE": [
            "app.web.cors.Cors",
            "django.middleware.security.SecurityMiddleware",
            "django.middleware.common.CommonMiddleware",
            "app.web.middleware.ControlAcceso",
        ],
        # El contrato congela las cabeceras de la API: SecurityMiddleware no agrega `X-Content-Type-Options`,
        # `Referrer-Policy` ni `Cross-Origin-Opener-Policy` (las descargas ponen `nosniff` ellas mismas).
        "SECURE_CONTENT_TYPE_NOSNIFF": False,
        "SECURE_REFERRER_POLICY": None,
        "SECURE_CROSS_ORIGIN_OPENER_POLICY": None,
        "ROOT_URLCONF": "config.urls",
        "ASGI_APPLICATION": "config.asgi.application",
        "APPEND_SLASH": False,
        "USE_TZ": True,
        "TIME_ZONE": "UTC",
        "LANGUAGE_CODE": "es",
        "DEFAULT_AUTO_FIELD": "django.db.models.BigAutoField",
        # El límite del cuerpo JSON lo aplica la API (API_JSON_MAX_BYTES), no Django.
        "DATA_UPLOAD_MAX_MEMORY_SIZE": None,
        "DATABASES": {"default": default, "independiente": independiente, "candados": candados},
        "CORS_ALLOWED_ORIGINS": [api_origen],
        "CORS_ALLOW_CREDENTIALS": True,
        "CORS_ALLOW_METHODS": ["GET", "POST", "PUT", "DELETE"],
        "CORS_ALLOW_HEADERS": ["Content-Type"],
        "CORS_PREFLIGHT_MAX_AGE": 600,
        "REST_FRAMEWORK": {
            "DEFAULT_AUTHENTICATION_CLASSES": [],
            "DEFAULT_PERMISSION_CLASSES": ["rest_framework.permissions.AllowAny"],
            "UNAUTHENTICATED_USER": None,
            "DEFAULT_METADATA_CLASS": None,
            "DEFAULT_PARSER_CLASSES": ["app.web.codificacion.ParserJSON"],
            "DEFAULT_RENDERER_CLASSES": ["app.web.codificacion.RenderizadorJSON"],
            "DEFAULT_CONTENT_NEGOTIATION_CLASS": "app.web.codificacion.NegociacionFija",
            "EXCEPTION_HANDLER": "app.web.excepciones.manejador_drf",
            "DEFAULT_SCHEMA_CLASS": "drf_spectacular.openapi.AutoSchema",
        },
        "SIMPLE_JWT": {
            "SIGNING_KEY": _obligatorio(env, "JWT_CLAVE", _JWT_DESARROLLO, permitido),
            "ALGORITHM": "HS256",
            # Fijos: app/auth/jwt.py exige estos nombres en `_EXIGIDOS`.
            "TOKEN_TYPE_CLAIM": "token_type",
            "JTI_CLAIM": "jti",
        },
        # Las rutas llevan correos: ni django.request ni django.server registran nada.
        "LOGGING": {
            "version": 1,
            "disable_existing_loggers": False,
            "handlers": {"nulo": nulo},
            "loggers": {
                "django.request": {"handlers": ["nulo"], "level": "CRITICAL", "propagate": False},
                "django.server": {"handlers": ["nulo"], "level": "CRITICAL", "propagate": False},
                # El rechazo de un `Host` no permitido registraría el host recibido (dato del cliente).
                "django.security.DisallowedHost": {"handlers": ["nulo"], "level": "CRITICAL", "propagate": False},
            },
        },
    }


globals().update(construir(leer_entorno(RAIZ / ".env"), pruebas="pytest" in sys.modules))
