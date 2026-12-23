"""Operación interna: python -m app.operacion {migrar,preparado,salud-worker}.

Salida JSON mínima y código 0/1. No consulta IA. El contenedor usa
/tmp/worker-salud.json (WORKER_SALUD_ARCHIVO permite una ruta alternativa).
WORKER_GRACIA_S limita el cierre a 570 s por defecto, siempre menos de 600 s.

`migrar` ejecuta `manage.py adoptar_esquema` (base vacía → `migrate`; base con los 23 SQL → firma y
`migrate nucleo 0001 --fake` + `migrate`). «Preparado» es «sin migraciones pendientes según el
`MigrationExecutor` de Django»: la tabla `migracion` heredada no ve las migraciones 0002 en adelante.
"""
import argparse
import sys
import json
import math
import os
from pathlib import Path
import tempfile
import threading
import time

from app.agentes.facultades import cargar_perfiles
from app.config import RAIZ, ajustes
from app.db.conexion import asegurar_django

ALIAS_DEFAULT = "default"


class ConfiguracionInvalida(ValueError):
    """Configuración que no debe arrancar. El mensaje es fijo: nunca lleva rutas ni valores."""


# Parte común de los secretos de desarrollo de config/settings.py: son públicos y nunca sirven en producción.
_MARCA_DESARROLLO = 'inseguro-solo-desarrollo'


def validar_configuracion(config):
    """Validación técnica de producción, sin banderas de aprobación humana.

    La llaman el arranque de la API y del Monitor (`app.web.contenedor.asegurar_contenedor`), el worker y la CLI. Los
    secretos siguen las mismas reglas que `infra/operar.py validar`.
    """
    if config.razonador_ruta is not None and not _ruta_razonador(config).is_dir():
        raise ConfiguracionInvalida('RAZONADOR_RUTA no es una carpeta')
    if config.entorno != 'produccion':
        return
    def valor(campo):
        return campo.get_secret_value() if campo else ''

    secreto, django, jwt = valor(config.auth_secreto), valor(config.django_secret_key), valor(config.jwt_clave)
    if (len(secreto) < 32 or len(set(secreto)) < 8
            or len(django) < 50 or len(set(django)) < 8
            or len(jwt) < 32 or len(set(jwt)) < 8
            or len({secreto, django, jwt}) < 3  # Cada uno protege algo distinto: filtrar uno no debe abrir los otros.
            or any(_MARCA_DESARROLLO in s for s in (secreto, django, jwt))
            or not config.api_origen.startswith('https://')
            or not config.administradores):
        raise ConfiguracionInvalida('Configuración de producción incompleta')
    if config.sga_proveedor == 'simulado':
        raise ConfiguracionInvalida('SGA_PROVEEDOR=simulado no se permite en producción')


def _ruta_razonador(config) -> Path:
    ruta = config.razonador_ruta
    return ruta if ruta.is_absolute() else RAIZ / ruta


def cargar_razonador(config):
    """Modelo del worker, o None sin RAZONADOR_RUTA. Solo producción exige modelo aprobado."""
    if config.razonador_ruta is None:
        return None
    from app.razonador import Razonador  # Las sondas y la API no necesitan numpy.
    return Razonador.cargar(_ruta_razonador(config), exigir_aprobado=config.entorno == 'produccion')


def sin_migraciones_pendientes(database: str = ALIAS_DEFAULT) -> bool:
    """True si el `MigrationExecutor` de Django no tiene nada que aplicar para llegar a las hojas del grafo.

    Usa la conexión por hilo de `database` (el `MigrationRecorder` consulta `django_migrations` con el ORM,
    que siempre va por el registro por hilo, aunque se le pase otra conexión). Con `statement_timeout` de 5 s,
    que se restablece, y al terminar la devuelve al pool: ni la sonda de FastAPI (hilos del threadpool) ni el
    worker retienen un cupo. Dentro de un `atomic()` ajeno no toca la sesión ni la cierra. Los errores se
    propagan.
    """
    asegurar_django()
    from django.db import connections
    from django.db.migrations.executor import MigrationExecutor

    conexion = connections[database]
    propia = not conexion.in_atomic_block
    try:
        if propia:
            with conexion.cursor() as cursor:
                cursor.execute("set statement_timeout = '5s'")
        try:
            ejecutor = MigrationExecutor(conexion)
            return not ejecutor.migration_plan(ejecutor.loader.graph.leaf_nodes())
        finally:
            if propia:
                with conexion.cursor() as cursor:
                    cursor.execute("reset statement_timeout")
    finally:
        if propia:
            conexion.close()


def migrar(database: str = ALIAS_DEFAULT) -> None:
    """`manage.py adoptar_esquema`: crea, adopta o pone al día el esquema; falla nombrando la diferencia.

    La salida de `migrate` no se imprime (la CLI responde solo su JSON). Al terminar se devuelve al pool la
    conexión por hilo que usó el comando.
    """
    asegurar_django()
    import io

    from django.core.management import call_command
    from django.db import connections

    try:
        call_command("adoptar_esquema", database=database, verbosity=0, stdout=io.StringIO(), stderr=io.StringIO())
    finally:
        connections[database].close()


def preparado(config, *, perfiles=None, database: str = ALIAS_DEFAULT) -> bool:
    """Perfiles cargados, base accesible y sin migraciones pendientes. Nunca lanza: cualquier fallo es False.

    La consulta de `sin_migraciones_pendientes` va por el pool `default`, el mismo que usa toda la API.
    """
    try:
        if perfiles is None:
            directorio = config.agentes_dir
            perfiles = cargar_perfiles(directorio if directorio.is_absolute() else RAIZ / directorio)
        if not perfiles or 'general' not in perfiles:
            return False
        return sin_migraciones_pendientes(database)
    except Exception:
        return False


def ruta_latido() -> Path:
    return Path(os.environ.get('WORKER_SALUD_ARCHIVO', '/tmp/worker-salud.json'))


def identidad_proceso(pid: int) -> str:
    """Identidad del arranque del SO y proceso; detecta PID reutilizados."""
    if pid <= 0:
        raise ValueError('PID inválido')
    if os.name == 'nt':
        import ctypes
        from ctypes import wintypes
        kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = kernel.OpenProcess(0x1000, False, pid)
        if not handle:
            raise OSError('Proceso no disponible')
        try:
            tiempos = [wintypes.FILETIME() for _ in range(4)]
            if not kernel.GetProcessTimes(handle, *(ctypes.byref(t) for t in tiempos)):
                raise OSError('Proceso no disponible')
            return str((tiempos[0].dwHighDateTime << 32) | tiempos[0].dwLowDateTime)
        finally:
            kernel.CloseHandle(handle)
    estado = Path(f'/proc/{pid}/stat').read_text().rsplit(')', 1)[1].split()
    if estado[0] in {'Z', 'X'}:
        raise OSError('Proceso terminado')
    arranque = Path('/proc/sys/kernel/random/boot_id').read_text().strip()
    return f'{arranque}:{estado[19]}'


def plazo_latido(config) -> float:
    plazo = 2 * max(config.llm_timeout_s, config.llm_timeout_revisor_s) + 60
    if not math.isfinite(plazo) or plazo <= 60:
        raise ValueError('Timeout inválido')
    return plazo


class LatidoWorker:
    """El supervisor escribe, pero solo cada consumidor renueva su progreso.

    Usamos reloj monotónico del SO (compartido entre procesos) e identidad de
    inicio; los ajustes del reloj civil no ocultan un consumidor bloqueado.
    """
    def __init__(self, ruta, consumidores, *, reloj=time.monotonic, identidad=identidad_proceso):
        if consumidores < 1:
            raise ValueError('Consumidores inválidos')
        self.ruta, self.reloj = Path(ruta), reloj
        self.pid = os.getpid()
        self.inicio = identidad(self.pid)
        self.consumidores = {str(n): None for n in range(consumidores)}
        self.candado = threading.Lock()
        self.detenido = False

    def pulsar(self, numero):
        with self.candado:
            self.consumidores[str(numero)] = self.reloj()

    def escribir(self):
        with self.candado:
            datos = dict(pid=self.pid, inicio=self.inicio, actualizado=self.reloj(),
                         consumidores=dict(self.consumidores), detenido=self.detenido)
        # Reemplazo atómico y permisos 0600; no requiere escribir en el código.
        fd, temporal = tempfile.mkstemp(prefix='.worker-salud-', dir=self.ruta.parent)
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as archivo:
                json.dump(datos, archivo)
            os.replace(temporal, self.ruta)
        finally:
            if os.path.exists(temporal):
                os.unlink(temporal)

    def detener(self):
        with self.candado:
            self.detenido = True
        self.escribir()


def salud_worker(config, *, ruta=None, reloj=time.monotonic, identidad=identidad_proceso) -> bool:
    try:
        archivo = Path(ruta) if ruta is not None else ruta_latido()
        if archivo.stat().st_size > 65536:
            return False
        datos = json.loads(archivo.read_text(encoding='utf-8'))
        if datos['detenido'] is not False or identidad(datos['pid']) != datos['inicio']:
            return False
        consumidores = datos['consumidores']
        if set(consumidores) != {str(n) for n in range(config.llm_max_concurrencia)}:
            return False
        ahora, plazo = reloj(), plazo_latido(config)
        def reciente(valor, limite):
            return (isinstance(valor, (int, float)) and not isinstance(valor, bool)
                    and math.isfinite(valor) and 0 <= ahora - valor <= limite)
        return (reciente(datos['actualizado'], 10)
                and all(reciente(t, plazo) for t in consumidores.values()))
    except (OSError, ValueError, KeyError, TypeError, AttributeError, IndexError):
        return False


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('comando', choices=['migrar', 'preparado', 'salud-worker', 'health-worker', 'hash-clave',
                                            'token-monitor'])
    parser.add_argument('destino', nargs='?', help='token-monitor: archivo donde se escribe el token nuevo')
    argumentos = parser.parse_args(argv)
    comando = argumentos.comando
    if comando == 'token-monitor':
        # Token Bearer del Monitor de Agentes: se escribe solo en el archivo indicado (para entregarlo por un
        # canal seguro) y por pantalla sale únicamente su SHA-256, que va en MONITOR_TOKEN_HASH.
        import hashlib
        import secrets
        if not argumentos.destino:
            return 1
        token = secrets.token_urlsafe(32)
        try:  # Nunca sobrescribe un token anterior: se crea un archivo nuevo.
            archivo = open(argumentos.destino, 'x', encoding='utf-8')
        except OSError:
            return 1
        with archivo:
            archivo.write(token + chr(10))
        print(hashlib.sha256(token.encode()).hexdigest())
        return 0
    if comando == 'hash-clave':
        # Clave del panel de consumo por la entrada estándar (no queda en el historial de la consola).
        from app.control.clave import hashear
        clave = sys.stdin.readline().rstrip(chr(13) + chr(10))
        if not clave:
            return 1
        print(hashear(clave))
        return 0
    ok = False
    try:
        config = ajustes()
        if comando in {'migrar', 'preparado'}:
            validar_configuracion(config)
        if comando == 'migrar':
            from django.core.management.base import CommandError
            try:
                migrar()
            except CommandError as error:
                # Solo el diagnóstico de adoptar_esquema (tablas, columnas, SQL faltantes; nunca datos ni
                # credenciales), por stderr: stdout sigue siendo solo el JSON.
                print(str(error), file=sys.stderr)
                raise
            ok = True
        elif comando == 'preparado':
            ok = preparado(config)
        else:
            ok = salud_worker(config)
    except Exception:
        pass  # Nunca imprimir configuración, SQL ni excepciones con credenciales.
    print(json.dumps({'estado': 'ok' if ok else 'no-listo'}))
    return 0 if ok else 1


if __name__ == '__main__':
    raise SystemExit(main())
