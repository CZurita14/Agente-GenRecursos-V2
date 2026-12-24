"""`manage.py adoptar_esquema`: Django toma el esquema de la base sin tocar una columna ni un dato.

Casos, según lo que encuentra en el esquema de la conexión (`--database`, por omisión `default`):

- **Ya adoptada** (la 0001 de `nucleo` consta en `django_migrations`): ejecuta `migrate`, que no hace
  nada si no hay migraciones nuevas. Es idempotente.
- **Base vacía** (ninguna tabla del sistema ni la tabla `migracion`): ejecuta `migrate`, que crea el
  esquema con los 23 SQL literales de la 0001.
- **Base heredada** (la tabla `migracion` registra exactamente los 23 SQL): compara la firma del esquema
  con la de un esquema de referencia creado con los mismos 23 SQL dentro de una transacción que se
  revierte. Si coinciden, `migrate nucleo 0001 --fake` y luego `migrate`. Si no, se detiene con un error
  que nombra cada diferencia (tabla, columna, restricción, índice o secuencia), nunca un valor de datos.
- **Estado intermedio** (faltan SQL en `migracion` o hay registros desconocidos) o tablas del sistema sin
  la tabla `migracion`: no adopta y explica por qué.

Toma el mismo candado que el migrador de la versión anterior (la imagen de la vuelta atrás), así no
compite con él.
"""
import importlib
import uuid

from django.core.management import call_command
from django.core.management.base import BaseCommand, CommandError
from django.db import DEFAULT_DB_ALIAS, connections, transaction
from django.db.migrations.recorder import MigrationRecorder
from psycopg.rows import tuple_row

from app.db.esquema import CANDADO_MIGRACIONES, TABLA_MIGRADOR, diferencias, firma, tablas

MIGRACION_INICIAL = ("nucleo", "0001_initial")


def sql_de_la_0001() -> list[tuple[str, str]]:
    """Los 23 (archivo, SQL) incrustados en la 0001: la referencia congelada del esquema heredado."""
    return importlib.import_module("app.nucleo.migrations.0001_initial").SQL


def _filas(raw, sql: str, params: tuple = ()) -> list[tuple]:
    with raw.cursor(row_factory=tuple_row) as cur:
        cur.execute(sql, params)
        return cur.fetchall()


class Command(BaseCommand):
    help = "Adopta con Django el esquema creado por los 23 SQL, tras comprobar su firma."

    def add_arguments(self, parser):
        parser.add_argument("--database", default=DEFAULT_DB_ALIAS,
                            help="Alias de la base que se adopta (por omisión, default).")

    def handle(self, *args, database: str, verbosity: int = 1, **opciones):
        conexion = connections[database]
        conexion.ensure_connection()
        raw = conexion.connection
        _filas(raw, "select pg_advisory_lock(%s)", (CANDADO_MIGRACIONES,))
        try:
            self._adoptar(conexion, raw, database, verbosity)
        finally:
            _filas(raw, "select pg_advisory_unlock(%s)", (CANDADO_MIGRACIONES,))

    def _migrar(self, database: str, verbosity: int, *args, **extra) -> None:
        call_command("migrate", *args, database=database, interactive=False, verbosity=verbosity,
                     stdout=self.stdout, stderr=self.stderr, **extra)

    def _adoptar(self, conexion, raw, database: str, verbosity: int) -> None:
        if MIGRACION_INICIAL in MigrationRecorder(conexion).applied_migrations():
            self.stdout.write("El esquema ya está adoptado por Django: se aplican las migraciones pendientes.")
            self._migrar(database, verbosity)
            return

        esquema = _filas(raw, "select current_schema()")[0][0]
        del_sistema = tablas(raw, esquema)
        hay_migrador = bool(_filas(raw, """
            select 1 from pg_class c join pg_namespace n on n.oid = c.relnamespace
            where n.nspname = %s and c.relname = %s and c.relkind in ('r', 'p')""", (esquema, TABLA_MIGRADOR)))

        if not hay_migrador:
            if del_sistema:
                raise CommandError(
                    f"No se adopta: el esquema «{esquema}» tiene {len(del_sistema)} tablas del sistema pero no la "
                    f"tabla «{TABLA_MIGRADOR}», así que no se sabe qué SQL se aplicaron. Revísalo a mano.")
            self.stdout.write(f"Base vacía: se crea el esquema «{esquema}» con migrate.")
            self._migrar(database, verbosity)
            return

        esperados = [nombre for nombre, _ in sql_de_la_0001()]
        hechos = {f[0] for f in _filas(raw, f"select nombre from {TABLA_MIGRADOR}")}
        faltan = [n for n in esperados if n not in hechos]
        sobran = sorted(hechos - set(esperados))
        if faltan or sobran:
            partes = [f"la tabla «{TABLA_MIGRADOR}» registra {len(hechos & set(esperados))} de "
                      f"{len(esperados)} SQL"]
            if faltan:
                partes.append("faltan: " + ", ".join(faltan))
            if sobran:
                partes.append("registros desconocidos: " + ", ".join(sobran))
            raise CommandError(
                "No se adopta: estado intermedio; " + "; ".join(partes) + ". La 0001 de Django describe el "
                "esquema con los 23 SQL aplicados: completa antes los que faltan con la versión anterior, commit "
                "6853b25 (o revisa los registros desconocidos) y vuelve a ejecutar adoptar_esquema.")

        esperada = self._firma_de_referencia(conexion, raw)
        actual = firma(raw, esquema)
        difs = diferencias(esperada, actual)
        if difs:
            raise CommandError(
                f"No se adopta: el esquema «{esquema}» no coincide con el de los 23 SQL "
                f"({len(difs)} diferencias):\n  - " + "\n  - ".join(difs))

        self.stdout.write(f"El esquema «{esquema}» coincide con el de los 23 SQL: se marca la 0001 como aplicada.")
        self._migrar(database, verbosity, *MIGRACION_INICIAL, fake=True)
        self._migrar(database, verbosity)

    def _firma_de_referencia(self, conexion, raw) -> dict:
        """Firma de un esquema creado con los 23 SQL de la 0001 en una transacción que se revierte.

        Se mide en el mismo servidor que la base adoptada, así no depende de la versión de PostgreSQL.
        No deja nada: ni el esquema ni sus objetos sobreviven al ROLLBACK.
        """
        referencia = f"adopcion_ref_{uuid.uuid4().hex[:12]}"
        with transaction.atomic(using=conexion.alias):
            with conexion.cursor() as cur:
                cur.execute(f'create schema "{referencia}"')
                cur.execute("select set_config('search_path', %s, true)", [f'"{referencia}"'])
                for _, sql in sql_de_la_0001():
                    cur.execute(sql)
            resultado = firma(raw, referencia)
            transaction.set_rollback(True, using=conexion.alias)
        return resultado
