"""Contenedor de servicios: una sola fuente para FastAPI (`crear_app`) y las vistas de Django.

`construir(config, ...)` arma los servicios con la misma configuración que antes vivía en `crear_app`:

- Los servicios van por la conexión del ORM del hilo; las bitácoras, por `independiente`, y el candado del lote, por
  su alias `candados`. Con una fábrica inyectada (pruebas), las bitácoras van por esa fábrica.
- `Contenedor.conexion` (`PoolConexiones`) es lo que queda del puente: en producción ningún servicio lo pide y no
  abre nada. Lo retira la Tarea 13 junto con `app/db/pool.py`.
- `ControlAcceso` solo existe con `AUTH_SECRETO`. `ServicioAuth` usa el proveedor SGA o `None` (el ingreso
  responde 503). Inyectar `auth` sin secreto es un `ValueError`.

Pereza: `construir` no abre conexiones, ni lee archivos, ni crea clientes de red. Los perfiles, el catálogo y
los servicios que dependen de ellos se arman en el primer acceso (en FastAPI, al arrancar la aplicación), y el
cliente `httpx` de `/salud` lo crea `cliente_ia()` cuando se pide.

`obtener()` devuelve el contenedor del proceso; si nadie lo armó (`ready()` lo omite bajo pruebas o si la
configuración falla) lo arma entonces con `ajustes()`, y así el error de configuración aparece donde se usa.
"""
from __future__ import annotations

import threading
from contextlib import closing

import httpx

from app.agentes.facultades import cargar_catalogo, cargar_perfiles
from app.asignaturas.servicio import ServicioAsignaturas
from app.auth.cuentas import ServicioCuentas
from app.auth.servicio import ServicioAuth
from app.config import RAIZ, Ajustes, ajustes
from app.control.servicio import ControlAcceso
from app.db.conexion import asegurar_django, conectar
from app.db.crudo import candado, independiente
from app.db.pool import PoolConexiones
from app.llm.cliente import contexto_tls
from app.momentos.servicio import ServicioMomentos
from app.operacion import validar_configuracion
from app.recursos.servicio import ServicioRecursos
from app.sga import SGAError, crear_proveedor


class Contenedor:
    """Servicios de la aplicación. Los que leen archivos se arman al primer acceso."""

    def __init__(self, config: Ajustes, conexion: PoolConexiones, *, transporte, del_lote, control, auth, cuentas):
        self.config = config
        self.conexion = conexion
        self.transporte = transporte
        self.control = control
        self.auth = auth
        self.cuentas = cuentas
        self._del_lote = del_lote
        self._candado = threading.RLock()
        self._servicios: dict = {}

    def _diferido(self, nombre: str, fabrica):
        """Arma el servicio una sola vez, también con varios hilos (`cached_property` no lo garantiza)."""
        with self._candado:
            if nombre not in self._servicios:
                self._servicios[nombre] = fabrica()
            return self._servicios[nombre]

    @property
    def perfiles(self) -> dict:
        def fabrica():
            directorio = self.config.agentes_dir
            if not directorio.is_absolute():
                directorio = RAIZ / directorio
            return cargar_perfiles(directorio)
        return self._diferido("perfiles", fabrica)

    @property
    def asignaturas(self) -> ServicioAsignaturas:
        def fabrica():
            servicio = ServicioAsignaturas(cargar_catalogo(RAIZ / "kb/catalogo.yaml"), self.perfiles)
            if isinstance(self.auth, ServicioAuth) and self.auth.asignaturas is None:
                self.auth.asignaturas = servicio
            return servicio
        return self._diferido("asignaturas", fabrica)

    @property
    def recursos(self) -> ServicioRecursos:
        return self._diferido("recursos", lambda: ServicioRecursos(self.perfiles))

    @property
    def momentos(self) -> ServicioMomentos:
        return self._diferido("momentos",
                              lambda: ServicioMomentos(self.recursos, candado=self._del_lote))

    def iniciar(self) -> None:
        """Arma lo que se difiere (perfiles, catálogo y servicios) y enlaza la autenticación. Idempotente."""
        with self._candado:
            self.asignaturas, self.momentos  # noqa: B018  (el acceso los arma y enlaza la autenticación)

    def _opciones_ia(self) -> dict:
        # Un solo `SSLContext` por contenedor: armarlo carga los certificados del sistema en cada `/salud`.
        # Compartirlo entre clientes e hilos es seguro: httpcore llama `set_alpn_protocols(["http/1.1"])` en cada
        # conexión, pero siempre escribe el mismo valor; nada más lo modifica después de crearlo.
        verificar = (self._diferido("tls", lambda: contexto_tls(self.config.llm_tls_estricto))
                     if self.transporte is None else True)
        return {"timeout": 5, "transport": self.transporte, "verify": verificar,
                "headers": {"Authorization": f"Bearer {self.config.llm_api_key}"}}

    def cliente_ia(self) -> httpx.AsyncClient:
        """Cliente de `/salud` hacia el modelo (FastAPI); el llamador lo abre y lo cierra (`async with`)."""
        return httpx.AsyncClient(**self._opciones_ia())

    def cliente_ia_sincrono(self) -> httpx.Client:
        """El mismo cliente para las vistas síncronas de Django (`with`)."""
        return httpx.Client(**self._opciones_ia())

    def cerrar(self) -> None:
        self.conexion.cerrar()


def construir(config: Ajustes, *, transporte=None, auth=None, conexion=None) -> Contenedor:
    if conexion is None:
        from django.apps import apps
        if not apps.apps_ready:  # Dentro de `ready()` Django ya está listo y no admite otro `setup()`.
            asegurar_django()
        pool, aparte, del_lote = PoolConexiones(conectar, max_inactivas=0), independiente, candado
    else:
        pool, del_lote = PoolConexiones(conexion), None
        # Con una fábrica inyectada (pruebas), las bitácoras escriben por ella (el esquema de la prueba).
        aparte = lambda: closing(pool())  # noqa: E731
    if auth is not None and config.auth_secreto is None:
        raise ValueError("La autenticación inyectada requiere AUTH_SECRETO para proteger cuotas y registros")
    control = ControlAcceso(config, bitacora=aparte) if config.auth_secreto else None
    if auth is None and config.auth_secreto is not None:
        try:
            proveedor = crear_proveedor(config)
        except SGAError:
            proveedor = None  # Sin SGA configurado el ingreso responde 503; /auth/prueba sigue disponible.
        auth = ServicioAuth(config.auth_secreto.get_secret_value(), proveedor,
                            sincronizacion_max_s=config.sga_sincronizacion_max_s,
                            cuentas_locales=config.cuentas_locales, bitacora=aparte)
    return Contenedor(config, pool, transporte=transporte, del_lote=del_lote, control=control, auth=auth,
                      cuentas=ServicioCuentas())


_actual: Contenedor | None = None
_candado_actual = threading.Lock()


def fijar(contenedor: Contenedor | None) -> Contenedor | None:
    """Reemplaza el contenedor del proceso y devuelve el anterior (para `contenedor_override`)."""
    global _actual
    with _candado_actual:
        anterior, _actual = _actual, contenedor
    return anterior


def asegurar_contenedor() -> Contenedor:
    """Arma e inicia el contenedor del proceso si falta; si ya lo armó `ready()` u otro hilo, lo reutiliza.

    No llama a `asegurar_django()`: `ready()` corre dentro de `django.setup()`, que no admite otro. Lo que
    sí lanza es `ValidationError` de `ajustes()` con la configuración incompleta y `ConfiguracionInvalida` si la de
    producción no pasa `validar_configuracion` (secretos ausentes, triviales o de desarrollo).
    """
    global _actual
    with _candado_actual:
        if _actual is None:
            config = ajustes()
            validar_configuracion(config)  # Antes de armar nada: un entorno inseguro no llega a servir.
            nuevo = construir(config)
            nuevo.iniciar()
            _actual = nuevo
        return _actual


def obtener() -> Contenedor:
    if _actual is not None:
        return _actual
    # Fuera del candado: `django.setup()` ejecuta `ready()`, que arma el contenedor y toma ese candado.
    asegurar_django()
    return asegurar_contenedor()
