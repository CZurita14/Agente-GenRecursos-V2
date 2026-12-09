"""Adopción del esquema heredado: los 23 SQL de `app/nucleo/sql/` como estado inicial de Django.

`database_operations` ejecuta los 23 SQL literales, en orden, cada uno en su propio `RunSQL` (en forma de
lista, así Django no los reformatea ni los parte), y después crea la tabla `migracion` del migrador
heredado con el mismo DDL de `app/db/migrar.py` y registra los 23 nombres: una base creada con `migrate`
queda «preparada» para `migraciones_preparadas` (worker y `/salud/listo`).

`state_operations` describe los 26 modelos de `app/nucleo/models.py`.

Los SQL están incrustados para que esta migración no cambie si alguien edita un archivo después;
`tests/prueba_paridad_esquema.py` comprueba que coinciden con los archivos. En una base existente no se
ejecuta: `manage.py adoptar_esquema` compara la firma del esquema y la marca como aplicada (`--fake`).
"""
import app.nucleo.expresiones
import django.db.models.deletion
import django.db.models.functions.text
import django.db.models.functions.uuid
import django.db.models.lookups
from django.db import migrations, models

# (archivo, contenido) de los 23 SQL, en el orden en que los aplica `app/db/migrar.py`.
SQL = [
    ("000_catalogo.sql", """-- Catálogo de facultades y carreras: lo usa el orquestador para enrutar cada
-- sílabo al agente de su facultad (spec §3.3 y §4.3).
-- La base de conocimiento completa (fragmentos y elementos curriculares) se
-- retiró el 2026-10-20 porque las herramientas se generan solo con el sílabo;
-- su diseño y código quedan en kb/archivo/.

CREATE TABLE IF NOT EXISTS facultad (
  id            serial PRIMARY KEY,
  sigla         text NOT NULL UNIQUE,
  nombre        text NOT NULL UNIQUE,
  nombres_alt   text[] NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS carrera (
  id            serial PRIMARY KEY,
  facultad_id   int NOT NULL REFERENCES facultad(id),
  nombre        text NOT NULL,
  nombres_alt   text[] NOT NULL DEFAULT '{}',
  nivel         text NOT NULL CHECK (nivel IN ('grado', 'posgrado')),
  UNIQUE (facultad_id, nombre)
);
"""),
    ("001_nucleo.sql", """-- Núcleo multiagente: asignaturas, cola de trabajos con carril por asignatura,
-- mensajes tipados entre agentes, bitácora de llamadas al LLM y recursos.

CREATE TABLE asignatura (
  id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  dueno           text NOT NULL,
  codigo_pf       text NOT NULL,
  version_silabo  text NOT NULL,
  agente          text NOT NULL,
  silabo          jsonb NOT NULL,
  creado          timestamptz DEFAULT now(),
  UNIQUE (dueno, codigo_pf)
);

CREATE TABLE trabajo (
  id                uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  asignatura_id     uuid NOT NULL REFERENCES asignatura(id),
  agente            text NOT NULL,
  ambito_tipo       text NOT NULL CHECK (ambito_tipo IN ('clase', 'momento', 'asignatura')),
  ambito_id         text NOT NULL,
  herramienta       text NOT NULL,
  parametros        jsonb NOT NULL DEFAULT '{}',
  estado            text NOT NULL DEFAULT 'en_cola' CHECK (estado IN (
    'en_cola', 'generando', 'verificando', 'revisando',
    'listo', 'requiere_revision', 'error', 'en_espera')),
  lotes_total       int DEFAULT 0,
  lotes_hechos      int DEFAULT 0,
  rondas_revision   int DEFAULT 0,
  intentos          int DEFAULT 0,
  worker_id         text,
  lease_hasta       timestamptz,
  disponible_desde  timestamptz NOT NULL DEFAULT now(),
  tokens_entrada    int DEFAULT 0,
  tokens_salida     int DEFAULT 0,
  error             text,
  creado            timestamptz DEFAULT now(),
  actualizado       timestamptz DEFAULT now()
);

-- Carril por asignatura: a lo sumo un trabajo activo, aunque dos workers compitan.
CREATE UNIQUE INDEX trabajo_carril ON trabajo (asignatura_id)
  WHERE estado IN ('generando', 'verificando', 'revisando');

CREATE TABLE mensaje (
  id             bigserial PRIMARY KEY,
  trabajo_id     uuid NOT NULL REFERENCES trabajo(id),
  asignatura_id  uuid NOT NULL,
  tipo           text NOT NULL,
  cuerpo         jsonb NOT NULL,
  creado         timestamptz DEFAULT now()
);

CREATE TABLE llamada_llm (
  id             bigserial PRIMARY KEY,
  trabajo_id     uuid,
  asignatura_id  uuid,
  rol            text NOT NULL,
  tokens_entrada int NOT NULL,
  tokens_salida  int NOT NULL,
  segundos       real NOT NULL,
  ok             boolean NOT NULL,
  creado         timestamptz DEFAULT now()
);

CREATE TABLE recurso (
  id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  trabajo_id       uuid NOT NULL UNIQUE REFERENCES trabajo(id),
  asignatura_id    uuid NOT NULL,
  ambito_id        text NOT NULL,
  herramienta      text NOT NULL,
  version_silabo   text NOT NULL,
  version_esquema  int NOT NULL DEFAULT 1,
  contenido        jsonb NOT NULL,
  evidencia        jsonb NOT NULL,
  estado           text NOT NULL CHECK (estado IN ('listo', 'requiere_revision')),
  creado           timestamptz DEFAULT now()
);
"""),
    ("002_cola.sql", """-- Cola: índice parcial para tomar_siguiente. Solo cubre trabajos que aún pueden
-- tomarse (pendientes o activos), así los terminados no pesan en la búsqueda.
CREATE INDEX trabajo_pendiente ON trabajo (creado)
  WHERE estado IN ('en_cola', 'en_espera', 'generando', 'verificando', 'revisando');
"""),
    ("003_lease_version.sql", """-- Token de adquisición: distingue dos ejecuciones del mismo worker.
ALTER TABLE trabajo ADD COLUMN lease_version bigint NOT NULL DEFAULT 0;
"""),
    ("004_auth.sql", """-- Retos serializados por correo y sesiones revocables. Ningún token en claro.
CREATE TABLE auth_reto (
  correo text PRIMARY KEY,
  codigo_hash text,
  nonce text,
  emitido timestamptz,
  vence timestamptz,
  intentos integer NOT NULL DEFAULT 0 CHECK (intentos BETWEEN 0 AND 5),
  bloqueado_hasta timestamptz
);

CREATE TABLE auth_sesion (
  token_hash text PRIMARY KEY,
  correo text NOT NULL,
  creada timestamptz NOT NULL,
  actividad timestamptz NOT NULL,
  vence timestamptz NOT NULL
);
CREATE INDEX auth_sesion_vence ON auth_sesion(vence);
"""),
    ("005_asignatura_acceso.sql", """CREATE TABLE asignatura_acceso (
  asignatura_id uuid NOT NULL REFERENCES asignatura(id) ON DELETE CASCADE,
  correo text NOT NULL,
  rol text NOT NULL CHECK (rol IN ('editor', 'lector')),
  PRIMARY KEY (asignatura_id, correo)
);
CREATE INDEX asignatura_acceso_correo ON asignatura_acceso(correo);
"""),
    ("006_recurso_edicion.sql", """ALTER TABLE recurso ADD COLUMN revision integer NOT NULL DEFAULT 0 CHECK (revision >= 0);
ALTER TABLE recurso ADD COLUMN actualizado timestamptz NOT NULL DEFAULT now();
ALTER TABLE recurso ADD COLUMN verificacion_edicion jsonb;
ALTER TABLE recurso ADD CONSTRAINT recurso_id_asignatura UNIQUE (id, asignatura_id);

-- Historial operativo: no se activa su uso para mejora/entrenamiento.
CREATE TABLE recurso_edicion (
  id bigserial PRIMARY KEY,
  recurso_id uuid NOT NULL,
  asignatura_id uuid NOT NULL,
  usuario text NOT NULL,
  revision integer NOT NULL CHECK (revision > 0),
  contenido_anterior jsonb NOT NULL,
  contenido_nuevo jsonb NOT NULL,
  estado_anterior text NOT NULL,
  verificaciones jsonb NOT NULL,
  uso_mejora boolean NOT NULL DEFAULT false,
  creado timestamptz NOT NULL DEFAULT now(),
  UNIQUE (recurso_id, revision),
  FOREIGN KEY (recurso_id, asignatura_id) REFERENCES recurso(id, asignatura_id) ON DELETE CASCADE
);
"""),
    ("007_chat.sql", """-- Historial privado por asignatura y solicitante. La cola solo guarda el ID.
ALTER TABLE trabajo ADD COLUMN tipo text NOT NULL DEFAULT 'generacion'
  CHECK (tipo IN ('generacion', 'chat'));
CREATE TABLE chat_pedido (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  orden bigserial UNIQUE NOT NULL,
  asignatura_id uuid NOT NULL REFERENCES asignatura(id) ON DELETE CASCADE,
  usuario text NOT NULL,
  peticion_id uuid NOT NULL,
  mensaje text NOT NULL CHECK (length(mensaje) BETWEEN 1 AND 2000),
  recurso_id uuid,
  revision integer CHECK (revision >= 0),
  trabajo_id uuid UNIQUE REFERENCES trabajo(id),
  estado text NOT NULL DEFAULT 'en_cola' CHECK (estado IN ('en_cola','procesando','completado','conflicto','error')),
  respuesta text,
  accion jsonb,
  entrada_accion jsonb,
  silabo jsonb NOT NULL,
  revision_resultado integer,
  trabajos jsonb NOT NULL DEFAULT '[]',
  creado timestamptz NOT NULL DEFAULT now(),
  uso_mejora boolean NOT NULL DEFAULT false CHECK (uso_mejora = false),
  UNIQUE (asignatura_id,usuario,peticion_id),
  FOREIGN KEY (recurso_id,asignatura_id) REFERENCES recurso(id,asignatura_id) ON DELETE CASCADE,
  CHECK ((recurso_id IS NULL) = (revision IS NULL))
);
CREATE INDEX chat_historial ON chat_pedido (asignatura_id,usuario,orden DESC);
CREATE INDEX chat_pendiente ON chat_pedido (usuario) WHERE estado IN ('en_cola','procesando');
ALTER TABLE recurso_edicion ADD COLUMN revision_ia jsonb;
"""),
    ("007_control_acceso.sql", """CREATE TABLE control_limite (
  regla text NOT NULL,
  clave text NOT NULL,
  ventana timestamptz NOT NULL,
  contador integer NOT NULL CHECK (contador > 0),
  vence timestamptz NOT NULL,
  PRIMARY KEY (regla, clave)
);
CREATE INDEX control_limite_vence ON control_limite(vence);

CREATE TABLE acceso_api (
  id bigserial PRIMARY KEY,
  operacion text NOT NULL,
  metodo text NOT NULL,
  estado integer NOT NULL CHECK (estado BETWEEN 100 AND 599),
  duracion_ms integer NOT NULL CHECK (duracion_ms >= 0),
  ip_hash text NOT NULL,
  actor_hash text,
  creado timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE INDEX acceso_api_creado ON acceso_api(creado);
"""),
    ("008_recurso_validacion.sql", """-- P6b: validación del docente antes de exportar (spec §13). Una edición posterior la anula.
ALTER TABLE recurso ADD COLUMN validado_por text;
ALTER TABLE recurso ADD COLUMN validado_en timestamptz;
"""),
    ("009_sga.sql", """-- Materias que el SGA lista a cada docente y el resultado de importar su sílabo.
CREATE TABLE materia_sga (
  correo         text NOT NULL,
  id_sga         text NOT NULL,
  codigo_pf      text NOT NULL,
  paralelo       text NOT NULL,
  nombre         text NOT NULL,
  carrera        text NOT NULL,
  estado_sga     text NOT NULL,
  estado         text NOT NULL CHECK (estado IN ('importada', 'sin_cambios', 'no_disponible', 'invalida')),
  fallos         jsonb NOT NULL DEFAULT '[]'::jsonb,
  asignatura_id  uuid NULL REFERENCES asignatura(id),
  sincronizada   timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (correo, id_sga)
);
CREATE INDEX materia_sga_asignatura ON materia_sga(asignatura_id);

-- Una asignatura deja de ser accesible cuando el SGA ya no lista su materia; no se borra nada.
ALTER TABLE asignatura ADD COLUMN activa_sga boolean NOT NULL DEFAULT true;
"""),
    ("010_auth_sga.sql", """-- Ingreso con el SGA: ya no hay códigos por correo. Solo se cuentan los fallos de clave por usuario.
-- `usuario` guarda un seudónimo (HMAC) del nombre tecleado, nunca el texto: a veces se teclea la clave ahí.
-- `actualizado` permite limpiar contadores viejos sin conservar usuarios indefinidamente.
CREATE TABLE auth_bloqueo (
  usuario         text PRIMARY KEY,
  intentos        int NOT NULL DEFAULT 0,
  bloqueado_hasta timestamptz NULL,
  actualizado     timestamptz NOT NULL DEFAULT now()
);

DROP TABLE auth_reto;
"""),
    ("011_acceso_solo_sga.sql", """-- V2: se entra solo por el SGA y el acceso a cada asignatura lo define el SGA.
-- Las sesiones abiertas con el código por correo de V1 se cierran: el próximo ingreso pasa por el SGA.
DELETE FROM auth_sesion;
-- Los accesos compartidos de V1 dejan de valer. La tabla y sus roles se conservan para los
-- accesos que un administrador escriba directamente en la base de datos.
DELETE FROM asignatura_acceso;
"""),
    ("012_auth_registro.sql", """-- Registro de ingresos y salidas: quién entró, cuándo y desde qué IP.
-- El correo solo se guarda cuando el SGA confirmó la identidad; en un intento fallido se guarda el
-- seudónimo HMAC del usuario tecleado (el mismo de auth_bloqueo), porque ahí puede ir una clave por error.
-- La clave nunca se guarda. La limpieza borra las filas de más de 90 días.
CREATE TABLE auth_registro (
  id bigserial PRIMARY KEY,
  creado timestamptz NOT NULL DEFAULT clock_timestamp(),
  evento text NOT NULL CHECK (evento IN ('ingreso', 'fallido', 'bloqueado', 'sga_no_disponible',
                                         'dominio_no_permitido', 'salida')),
  correo text CHECK (correo IS NULL OR length(correo) <= 254),
  usuario_hash text CHECK (usuario_hash IS NULL OR length(usuario_hash) <= 128),
  ip text NOT NULL CHECK (length(ip) <= 64)
);
CREATE INDEX auth_registro_creado ON auth_registro(creado);
CREATE INDEX auth_registro_correo ON auth_registro(correo, creado) WHERE correo IS NOT NULL;
"""),
    ("013_docente.sql", """-- Cuenta del docente: se crea sola en su primer ingreso por el SGA y se actualiza en cada ingreso.
-- Es la base de la trazabilidad por docente (sus proyectos formativos por periodo vendrán después).
-- Solo guarda lo que el SGA confirma: correo y nombre. Nunca la clave.
CREATE TABLE docente (
  correo text PRIMARY KEY CHECK (length(correo) <= 254),
  nombre text NOT NULL DEFAULT '' CHECK (length(nombre) <= 200),
  primer_ingreso timestamptz NOT NULL,
  ultimo_ingreso timestamptz NOT NULL,
  ingresos integer NOT NULL DEFAULT 1 CHECK (ingresos >= 1)
);
"""),
    ("014_imagen.sql", """-- Imágenes de las diapositivas (Pexels u Openverse), guardadas por su SHA-256 al generar.
-- El recurso solo guarda el hash y el crédito (autor, licencia, fuente, enlace).
CREATE TABLE imagen (
  hash text PRIMARY KEY CHECK (hash ~ '^[0-9a-f]{64}$'),
  tipo text NOT NULL CHECK (tipo IN ('image/jpeg', 'image/png', 'image/webp', 'image/gif')),
  datos bytea NOT NULL CHECK (octet_length(datos) <= 5242880),
  creado timestamptz NOT NULL DEFAULT clock_timestamp()
);
"""),
    ("015_costo_llamada.sql", """-- Costo de cada llamada igual al que cobra DeepSeek: modelo, tokens de entrada en caché y costo
-- calculado con la tarifa vigente a la hora de la llamada (app/llm/precios.py). Las llamadas
-- anteriores quedan con modelo y costo nulos: el panel las estima y lo indica.
ALTER TABLE llamada_llm ADD COLUMN modelo text;
ALTER TABLE llamada_llm ADD COLUMN tokens_cache integer NOT NULL DEFAULT 0 CHECK (tokens_cache >= 0);
ALTER TABLE llamada_llm ADD COLUMN costo_usd numeric(14, 8) CHECK (costo_usd >= 0);
"""),
    ("016_momento_contexto.sql", """-- Contexto de cada momento que define el docente (P10): complementa al sílabo en la generación.
-- Se guarda solo si pasa la validación determinista (app/momentos/contexto.py); cada cambio deja
-- historia y vuelve «por regenerar» la guía de estudio y las herramientas del momento.
CREATE TABLE momento_contexto (
  asignatura_id uuid NOT NULL REFERENCES asignatura(id) ON DELETE CASCADE,
  momento smallint NOT NULL CHECK (momento BETWEEN 1 AND 20),
  texto text NOT NULL CHECK (length(texto) <= 6000),
  revision integer NOT NULL CHECK (revision >= 1),
  actualizado_por text NOT NULL CHECK (length(actualizado_por) <= 254),
  actualizado timestamptz NOT NULL DEFAULT clock_timestamp(),
  verificaciones jsonb NOT NULL DEFAULT '[]'::jsonb,
  PRIMARY KEY (asignatura_id, momento)
);

CREATE TABLE momento_contexto_historial (
  id bigserial PRIMARY KEY,
  asignatura_id uuid NOT NULL REFERENCES asignatura(id) ON DELETE CASCADE,
  momento smallint NOT NULL,
  revision integer NOT NULL,
  texto_anterior text NOT NULL DEFAULT '',
  texto_nuevo text NOT NULL,
  usuario text NOT NULL,
  creado timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE INDEX momento_contexto_historial_asig ON momento_contexto_historial (asignatura_id, momento, revision);
"""),
    ("017_fuente_momento.sql", """-- Fuentes web de la guía de estudio por momento (SearchAPI). Se guardan para no gastar créditos
-- al regenerar: cada fuente conserva su enlace real y el modelo solo la cita por su id (F1, F2, …).
-- `consultas` son los temas del sílabo que se buscaron (nunca datos del docente ni de estudiantes).
CREATE TABLE fuente_momento (
  asignatura_id uuid NOT NULL REFERENCES asignatura(id) ON DELETE CASCADE,
  momento smallint NOT NULL CHECK (momento BETWEEN 1 AND 20),
  fuentes jsonb NOT NULL DEFAULT '[]'::jsonb,
  consultas jsonb NOT NULL DEFAULT '[]'::jsonb,
  creditos integer NOT NULL DEFAULT 0 CHECK (creditos >= 0),
  error text,
  consultado timestamptz NOT NULL DEFAULT clock_timestamp(),
  PRIMARY KEY (asignatura_id, momento)
);
"""),
    ("018_busqueda_web.sql", """-- Cada consulta a SearchAPI (un crédito), también las que fallan: base del panel de consumo.
-- Guarda también cuánto tardó cada consulta. Solo guarda el motor, los temas buscados (del sílabo) y cuántos resultados volvieron.
CREATE TABLE busqueda_web (
  id bigserial PRIMARY KEY,
  asignatura_id uuid NOT NULL REFERENCES asignatura(id) ON DELETE CASCADE,
  momento smallint NOT NULL,
  proveedor text NOT NULL DEFAULT 'searchapi',
  motor text NOT NULL,
  consulta text NOT NULL CHECK (length(consulta) <= 300),
  ok boolean NOT NULL,
  resultados integer NOT NULL DEFAULT 0,
  error text,
  segundos numeric(10,3) NOT NULL DEFAULT 0 CHECK (segundos >= 0),
  creado timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE INDEX busqueda_web_asig_creado ON busqueda_web (asignatura_id, creado);
-- Las consultas hechas antes de este registro (solo constan como créditos por momento) entran como
-- consultas correctas sin tiempo medido, para que el total de créditos cuadre con la cuenta.
INSERT INTO busqueda_web (asignatura_id, momento, motor, consulta, ok, resultados, segundos, creado)
SELECT f.asignatura_id, f.momento, 'sin_registro', coalesce(f.consultas->>(g.n - 1), ''), true, 0, 0, f.consultado
FROM fuente_momento f CROSS JOIN LATERAL generate_series(1, f.creditos) AS g(n);
"""),
    ("019_cuenta_local.sql", """-- Cuentas locales para la etapa de pruebas (CUENTAS_LOCALES=true; prohibido en producción).
-- Las crea un administrador con un correo @indoamerica.edu.ec o @uti.edu.ec, sin verificar el correo.
-- Solo se guarda el hash PBKDF2 de la clave. El docente cambia la clave inicial en su primer ingreso
-- y sube el PDF de su sílabo (no tiene materias del SGA).
CREATE TABLE cuenta_local (
  correo        text PRIMARY KEY CHECK (length(correo) <= 254),
  nombre        text NOT NULL DEFAULT '' CHECK (length(nombre) <= 200),
  clave_hash    text NOT NULL,
  cambiar_clave boolean NOT NULL DEFAULT true,
  activa        boolean NOT NULL DEFAULT true,
  creada        timestamptz NOT NULL DEFAULT now(),
  creada_por    text NOT NULL,
  actualizada   timestamptz NOT NULL DEFAULT now()
);
"""),
    ("020_clasificacion.sql", """-- Clasificación de las actividades del sílabo según el plan de evaluación del RRA (V3-3).
-- El plan está implícito en el sílabo: las reglas leen los rótulos y la IA clasifica, una sola vez por
-- versión del sílabo (huella), las columnas que no traen rótulo. El docente confirma en la pantalla.
ALTER TABLE trabajo DROP CONSTRAINT trabajo_tipo_check;
ALTER TABLE trabajo ADD CONSTRAINT trabajo_tipo_check CHECK (tipo IN ('generacion', 'chat', 'clasificacion'));

CREATE TABLE clasificacion_silabo (
  asignatura_id uuid NOT NULL REFERENCES asignatura (id) ON DELETE CASCADE,
  huella        text NOT NULL CHECK (length(huella) = 64),
  estado        text NOT NULL CHECK (estado IN ('en_curso', 'lista', 'error')),
  -- {"M1-S3/docente": "avance", "M2-S1/autonomo": "portafolio", …}: solo las columnas sin rótulo.
  tipos         jsonb NOT NULL DEFAULT '{}'::jsonb,
  trabajo_id    uuid REFERENCES trabajo (id) ON DELETE SET NULL,
  creado        timestamptz NOT NULL DEFAULT now(),
  actualizado   timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (asignatura_id, huella)
);
"""),
    ("021_pesos_docente.sql", """-- Pesos del plan de evaluación confirmados o ajustados por el docente (V4-4).
-- Una fila por versión del sílabo (huella): si el sílabo cambia, vuelven los pesos sugeridos hasta que el docente
-- confirme de nuevo. El docente solo reparte el peso dentro de cada calificación del RRA; cada calificación conserva
-- el % de la norma (lo valida el backend antes de guardar).
CREATE TABLE pesos_docente (
  asignatura_id  uuid NOT NULL REFERENCES asignatura (id) ON DELETE CASCADE,
  huella         text NOT NULL CHECK (length(huella) = 64),
  -- {"M2-S3/practico/practica_experimental": 7.5, …}: % de cada actividad dentro de su bloque.
  pesos          jsonb NOT NULL,
  confirmado_por text NOT NULL,
  confirmado_en  timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (asignatura_id, huella)
);
"""),
]

# Mismo DDL que `aplicar_migraciones` (app/db/migrar.py) y el registro de los 23 SQL recién aplicados.
REGISTRO_MIGRADOR = (
    "create table if not exists migracion ("
    "nombre text primary key, aplicada timestamptz not null default now()); "
    "insert into migracion (nombre) values ('000_catalogo.sql'), ('001_nucleo.sql'), ('002_cola.sql'), ('003_lease_version.sql'), ('004_auth.sql'), ('005_asignatura_acceso.sql'), ('006_recurso_edicion.sql'), ('007_chat.sql'), ('007_control_acceso.sql'), ('008_recurso_validacion.sql'), ('009_sga.sql'), ('010_auth_sga.sql'), ('011_acceso_solo_sga.sql'), ('012_auth_registro.sql'), ('013_docente.sql'), ('014_imagen.sql'), ('015_costo_llamada.sql'), ('016_momento_contexto.sql'), ('017_fuente_momento.sql'), ('018_busqueda_web.sql'), ('019_cuenta_local.sql'), ('020_clasificacion.sql'), ('021_pesos_docente.sql') "
    "on conflict (nombre) do nothing;"
)


class Migration(migrations.Migration):

    initial = True

    dependencies = [
    ]

    operations = [
        migrations.SeparateDatabaseAndState(
            database_operations=[
                *(migrations.RunSQL([sql], reverse_sql=migrations.RunSQL.noop) for _, sql in SQL),
                migrations.RunSQL([REGISTRO_MIGRADOR], reverse_sql=migrations.RunSQL.noop),
            ],
            state_operations=[
                migrations.CreateModel(
                    name='AuthBloqueo',
                    fields=[
                        ('usuario', models.TextField(primary_key=True, serialize=False)),
                        ('intentos', models.IntegerField(db_default=0)),
                        ('bloqueado_hasta', models.DateTimeField(null=True)),
                        ('actualizado', models.DateTimeField(db_default=app.nucleo.expresiones.Ahora())),
                    ],
                    options={
                        'db_table': 'auth_bloqueo',
                    },
                ),
                migrations.CreateModel(
                    name='Migracion',
                    fields=[
                        ('nombre', models.TextField(primary_key=True, serialize=False)),
                        ('aplicada', models.DateTimeField(db_default=app.nucleo.expresiones.Ahora())),
                    ],
                    options={
                        'db_table': 'migracion',
                    },
                ),
                migrations.CreateModel(
                    name='AccesoApi',
                    fields=[
                        ('id', models.BigAutoField(primary_key=True, serialize=False)),
                        ('operacion', models.TextField()),
                        ('metodo', models.TextField()),
                        ('estado', models.IntegerField()),
                        ('duracion_ms', models.IntegerField()),
                        ('ip_hash', models.TextField()),
                        ('actor_hash', models.TextField(null=True)),
                        ('creado', models.DateTimeField(db_default=app.nucleo.expresiones.RelojActual())),
                    ],
                    options={
                        'db_table': 'acceso_api',
                        'indexes': [app.nucleo.expresiones.Indice(fields=['creado'], name='acceso_api_creado')],
                        'constraints': [models.CheckConstraint(condition=models.Q(('estado__gte', 100), ('estado__lte', 599)), name='acceso_api_estado_check'), models.CheckConstraint(condition=models.Q(('duracion_ms__gte', 0)), name='acceso_api_duracion_ms_check')],
                    },
                ),
                migrations.CreateModel(
                    name='Asignatura',
                    fields=[
                        ('id', models.UUIDField(db_default=django.db.models.functions.uuid.UUID4(), primary_key=True, serialize=False)),
                        ('dueno', models.TextField()),
                        ('codigo_pf', models.TextField()),
                        ('version_silabo', models.TextField()),
                        ('agente', models.TextField()),
                        ('silabo', models.JSONField()),
                        ('creado', models.DateTimeField(db_default=app.nucleo.expresiones.Ahora(), null=True)),
                        ('activa_sga', models.BooleanField(db_default=True)),
                    ],
                    options={
                        'db_table': 'asignatura',
                        'constraints': [models.UniqueConstraint(fields=('dueno', 'codigo_pf'), name='asignatura_dueno_codigo_pf_key')],
                    },
                ),
                migrations.CreateModel(
                    name='AuthRegistro',
                    fields=[
                        ('id', models.BigAutoField(primary_key=True, serialize=False)),
                        ('creado', models.DateTimeField(db_default=app.nucleo.expresiones.RelojActual())),
                        ('evento', models.TextField()),
                        ('correo', models.TextField(null=True)),
                        ('usuario_hash', models.TextField(null=True)),
                        ('ip', models.TextField()),
                    ],
                    options={
                        'db_table': 'auth_registro',
                        'indexes': [app.nucleo.expresiones.Indice(fields=['creado'], name='auth_registro_creado'), app.nucleo.expresiones.Indice(condition=models.Q(('correo__isnull', False)), fields=['correo', 'creado'], name='auth_registro_correo')],
                        'constraints': [models.CheckConstraint(condition=models.Q(('evento__in', ['ingreso', 'fallido', 'bloqueado', 'sga_no_disponible', 'dominio_no_permitido', 'salida'])), name='auth_registro_evento_check'), models.CheckConstraint(condition=models.Q(('correo__isnull', True), django.db.models.lookups.LessThanOrEqual(django.db.models.functions.text.Length('correo'), 254), _connector='OR'), name='auth_registro_correo_check'), models.CheckConstraint(condition=models.Q(('usuario_hash__isnull', True), django.db.models.lookups.LessThanOrEqual(django.db.models.functions.text.Length('usuario_hash'), 128), _connector='OR'), name='auth_registro_usuario_hash_check'), models.CheckConstraint(condition=models.Q(django.db.models.lookups.LessThanOrEqual(django.db.models.functions.text.Length('ip'), 64)), name='auth_registro_ip_check')],
                    },
                ),
                migrations.CreateModel(
                    name='AuthSesion',
                    fields=[
                        ('token_hash', models.TextField(primary_key=True, serialize=False)),
                        ('correo', models.TextField()),
                        ('creada', models.DateTimeField()),
                        ('actividad', models.DateTimeField()),
                        ('vence', models.DateTimeField()),
                    ],
                    options={
                        'db_table': 'auth_sesion',
                        'indexes': [app.nucleo.expresiones.Indice(fields=['vence'], name='auth_sesion_vence')],
                    },
                ),
                migrations.CreateModel(
                    name='ControlLimite',
                    fields=[
                        ('pk', models.CompositePrimaryKey('regla', 'clave', blank=True, editable=False, primary_key=True, serialize=False)),
                        ('regla', models.TextField()),
                        ('clave', models.TextField()),
                        ('ventana', models.DateTimeField()),
                        ('contador', models.IntegerField()),
                        ('vence', models.DateTimeField()),
                    ],
                    options={
                        'db_table': 'control_limite',
                        'indexes': [app.nucleo.expresiones.Indice(fields=['vence'], name='control_limite_vence')],
                        'constraints': [models.CheckConstraint(condition=models.Q(('contador__gt', 0)), name='control_limite_contador_check')],
                    },
                ),
                migrations.CreateModel(
                    name='CuentaLocal',
                    fields=[
                        ('correo', models.TextField(primary_key=True, serialize=False)),
                        ('nombre', models.TextField(db_default='')),
                        ('clave_hash', models.TextField()),
                        ('cambiar_clave', models.BooleanField(db_default=True)),
                        ('activa', models.BooleanField(db_default=True)),
                        ('creada', models.DateTimeField(db_default=app.nucleo.expresiones.Ahora())),
                        ('creada_por', models.TextField()),
                        ('actualizada', models.DateTimeField(db_default=app.nucleo.expresiones.Ahora())),
                    ],
                    options={
                        'db_table': 'cuenta_local',
                        'constraints': [models.CheckConstraint(condition=models.Q(django.db.models.lookups.LessThanOrEqual(django.db.models.functions.text.Length('correo'), 254)), name='cuenta_local_correo_check'), models.CheckConstraint(condition=models.Q(django.db.models.lookups.LessThanOrEqual(django.db.models.functions.text.Length('nombre'), 200)), name='cuenta_local_nombre_check')],
                    },
                ),
                migrations.CreateModel(
                    name='Docente',
                    fields=[
                        ('correo', models.TextField(primary_key=True, serialize=False)),
                        ('nombre', models.TextField(db_default='')),
                        ('primer_ingreso', models.DateTimeField()),
                        ('ultimo_ingreso', models.DateTimeField()),
                        ('ingresos', models.IntegerField(db_default=1)),
                    ],
                    options={
                        'db_table': 'docente',
                        'constraints': [models.CheckConstraint(condition=models.Q(django.db.models.lookups.LessThanOrEqual(django.db.models.functions.text.Length('correo'), 254)), name='docente_correo_check'), models.CheckConstraint(condition=models.Q(django.db.models.lookups.LessThanOrEqual(django.db.models.functions.text.Length('nombre'), 200)), name='docente_nombre_check'), models.CheckConstraint(condition=models.Q(('ingresos__gte', 1)), name='docente_ingresos_check')],
                    },
                ),
                migrations.CreateModel(
                    name='Facultad',
                    fields=[
                        ('id', models.AutoField(primary_key=True, serialize=False)),
                        ('sigla', models.TextField()),
                        ('nombre', models.TextField()),
                        ('nombres_alt', app.nucleo.expresiones.ArregloTexto(base_field=models.TextField(), db_default=[])),
                    ],
                    options={
                        'db_table': 'facultad',
                        'constraints': [models.UniqueConstraint(fields=('sigla',), name='facultad_sigla_key'), models.UniqueConstraint(fields=('nombre',), name='facultad_nombre_key')],
                    },
                ),
                migrations.CreateModel(
                    name='Imagen',
                    fields=[
                        ('hash', models.TextField(primary_key=True, serialize=False)),
                        ('tipo', models.TextField()),
                        ('datos', models.BinaryField()),
                        ('creado', models.DateTimeField(db_default=app.nucleo.expresiones.RelojActual())),
                    ],
                    options={
                        'db_table': 'imagen',
                        'constraints': [models.CheckConstraint(condition=models.Q(('hash__regex', '^[0-9a-f]{64}$')), name='imagen_hash_check'), models.CheckConstraint(condition=models.Q(('tipo__in', ['image/jpeg', 'image/png', 'image/webp', 'image/gif'])), name='imagen_tipo_check'), models.CheckConstraint(condition=models.Q(django.db.models.lookups.LessThanOrEqual(models.Func('datos', function='octet_length', output_field=models.IntegerField()), 5242880)), name='imagen_datos_check')],
                    },
                ),
                migrations.CreateModel(
                    name='LlamadaLlm',
                    fields=[
                        ('id', models.BigAutoField(primary_key=True, serialize=False)),
                        ('trabajo_id', models.UUIDField(null=True)),
                        ('asignatura_id', models.UUIDField(null=True)),
                        ('rol', models.TextField()),
                        ('tokens_entrada', models.IntegerField()),
                        ('tokens_salida', models.IntegerField()),
                        ('segundos', models.FloatField()),
                        ('ok', models.BooleanField()),
                        ('creado', models.DateTimeField(db_default=app.nucleo.expresiones.Ahora(), null=True)),
                        ('modelo', models.TextField(null=True)),
                        ('tokens_cache', models.IntegerField(db_default=0)),
                        ('costo_usd', models.DecimalField(decimal_places=8, max_digits=14, null=True)),
                    ],
                    options={
                        'db_table': 'llamada_llm',
                        'constraints': [models.CheckConstraint(condition=models.Q(('tokens_cache__gte', 0)), name='llamada_llm_tokens_cache_check'), models.CheckConstraint(condition=models.Q(('costo_usd__gte', 0)), name='llamada_llm_costo_usd_check')],
                    },
                ),
                migrations.CreateModel(
                    name='RecursoEdicion',
                    fields=[
                        ('id', models.BigAutoField(primary_key=True, serialize=False)),
                        ('recurso_id', models.UUIDField()),
                        ('asignatura_id', models.UUIDField()),
                        ('usuario', models.TextField()),
                        ('revision', models.IntegerField()),
                        ('contenido_anterior', models.JSONField()),
                        ('contenido_nuevo', models.JSONField()),
                        ('estado_anterior', models.TextField()),
                        ('verificaciones', models.JSONField()),
                        ('uso_mejora', models.BooleanField(db_default=False)),
                        ('creado', models.DateTimeField(db_default=app.nucleo.expresiones.Ahora())),
                        ('revision_ia', models.JSONField(null=True)),
                    ],
                    options={
                        'db_table': 'recurso_edicion',
                        'constraints': [models.CheckConstraint(condition=models.Q(('revision__gt', 0)), name='recurso_edicion_revision_check'), models.UniqueConstraint(fields=('recurso_id', 'revision'), name='recurso_edicion_recurso_id_revision_key')],
                    },
                ),
                migrations.CreateModel(
                    name='Trabajo',
                    fields=[
                        ('id', models.UUIDField(db_default=django.db.models.functions.uuid.UUID4(), primary_key=True, serialize=False)),
                        ('agente', models.TextField()),
                        ('ambito_tipo', models.TextField()),
                        ('ambito_id', models.TextField()),
                        ('herramienta', models.TextField()),
                        ('parametros', models.JSONField(db_default={})),
                        ('estado', models.TextField(db_default='en_cola')),
                        ('lotes_total', models.IntegerField(db_default=0, null=True)),
                        ('lotes_hechos', models.IntegerField(db_default=0, null=True)),
                        ('rondas_revision', models.IntegerField(db_default=0, null=True)),
                        ('intentos', models.IntegerField(db_default=0, null=True)),
                        ('worker_id', models.TextField(null=True)),
                        ('lease_hasta', models.DateTimeField(null=True)),
                        ('disponible_desde', models.DateTimeField(db_default=app.nucleo.expresiones.Ahora())),
                        ('tokens_entrada', models.IntegerField(db_default=0, null=True)),
                        ('tokens_salida', models.IntegerField(db_default=0, null=True)),
                        ('error', models.TextField(null=True)),
                        ('creado', models.DateTimeField(db_default=app.nucleo.expresiones.Ahora(), null=True)),
                        ('actualizado', models.DateTimeField(db_default=app.nucleo.expresiones.Ahora(), null=True)),
                        ('lease_version', models.BigIntegerField(db_default=0)),
                        ('tipo', models.TextField(db_default='generacion')),
                        ('asignatura', models.ForeignKey(db_index=False, on_delete=django.db.models.deletion.DO_NOTHING, to='nucleo.asignatura')),
                    ],
                    options={
                        'db_table': 'trabajo',
                    },
                ),
                migrations.CreateModel(
                    name='Recurso',
                    fields=[
                        ('id', models.UUIDField(db_default=django.db.models.functions.uuid.UUID4(), primary_key=True, serialize=False)),
                        ('asignatura_id', models.UUIDField()),
                        ('ambito_id', models.TextField()),
                        ('herramienta', models.TextField()),
                        ('version_silabo', models.TextField()),
                        ('version_esquema', models.IntegerField(db_default=1)),
                        ('contenido', models.JSONField()),
                        ('evidencia', models.JSONField()),
                        ('estado', models.TextField()),
                        ('creado', models.DateTimeField(db_default=app.nucleo.expresiones.Ahora(), null=True)),
                        ('revision', models.IntegerField(db_default=0)),
                        ('actualizado', models.DateTimeField(db_default=app.nucleo.expresiones.Ahora())),
                        ('verificacion_edicion', models.JSONField(null=True)),
                        ('validado_por', models.TextField(null=True)),
                        ('validado_en', models.DateTimeField(null=True)),
                        ('trabajo', models.ForeignKey(db_index=False, on_delete=django.db.models.deletion.DO_NOTHING, to='nucleo.trabajo')),
                    ],
                    options={
                        'db_table': 'recurso',
                    },
                ),
                migrations.CreateModel(
                    name='Mensaje',
                    fields=[
                        ('id', models.BigAutoField(primary_key=True, serialize=False)),
                        ('asignatura_id', models.UUIDField()),
                        ('tipo', models.TextField()),
                        ('cuerpo', models.JSONField()),
                        ('creado', models.DateTimeField(db_default=app.nucleo.expresiones.Ahora(), null=True)),
                        ('trabajo', models.ForeignKey(db_index=False, on_delete=django.db.models.deletion.DO_NOTHING, to='nucleo.trabajo')),
                    ],
                    options={
                        'db_table': 'mensaje',
                    },
                ),
                migrations.CreateModel(
                    name='ClasificacionSilabo',
                    fields=[
                        ('pk', models.CompositePrimaryKey('asignatura_id', 'huella', blank=True, editable=False, primary_key=True, serialize=False)),
                        ('huella', models.TextField()),
                        ('estado', models.TextField()),
                        ('tipos', models.JSONField(db_default={})),
                        ('creado', models.DateTimeField(db_default=app.nucleo.expresiones.Ahora())),
                        ('actualizado', models.DateTimeField(db_default=app.nucleo.expresiones.Ahora())),
                        ('asignatura', models.ForeignKey(db_index=False, on_delete=django.db.models.deletion.DB_CASCADE, to='nucleo.asignatura')),
                        ('trabajo', models.ForeignKey(db_index=False, null=True, on_delete=django.db.models.deletion.DB_SET_NULL, to='nucleo.trabajo')),
                    ],
                    options={
                        'db_table': 'clasificacion_silabo',
                    },
                ),
                migrations.CreateModel(
                    name='ChatPedido',
                    fields=[
                        ('id', models.UUIDField(db_default=django.db.models.functions.uuid.UUID4(), primary_key=True, serialize=False)),
                        ('orden', models.BigIntegerField(db_default=app.nucleo.expresiones.SiguienteValor('chat_pedido_orden_seq'))),
                        ('usuario', models.TextField()),
                        ('peticion_id', models.UUIDField()),
                        ('mensaje', models.TextField()),
                        ('recurso_id', models.UUIDField(null=True)),
                        ('revision', models.IntegerField(null=True)),
                        ('estado', models.TextField(db_default='en_cola')),
                        ('respuesta', models.TextField(null=True)),
                        ('accion', models.JSONField(null=True)),
                        ('entrada_accion', models.JSONField(null=True)),
                        ('silabo', models.JSONField()),
                        ('revision_resultado', models.IntegerField(null=True)),
                        ('trabajos', models.JSONField(db_default=[])),
                        ('creado', models.DateTimeField(db_default=app.nucleo.expresiones.Ahora())),
                        ('uso_mejora', models.BooleanField(db_default=False)),
                        ('asignatura', models.ForeignKey(db_index=False, on_delete=django.db.models.deletion.DB_CASCADE, to='nucleo.asignatura')),
                        ('trabajo', models.ForeignKey(db_index=False, null=True, on_delete=django.db.models.deletion.DO_NOTHING, to='nucleo.trabajo')),
                    ],
                    options={
                        'db_table': 'chat_pedido',
                    },
                ),
                migrations.CreateModel(
                    name='AsignaturaAcceso',
                    fields=[
                        ('pk', models.CompositePrimaryKey('asignatura_id', 'correo', blank=True, editable=False, primary_key=True, serialize=False)),
                        ('correo', models.TextField()),
                        ('rol', models.TextField()),
                        ('asignatura', models.ForeignKey(db_index=False, on_delete=django.db.models.deletion.DB_CASCADE, to='nucleo.asignatura')),
                    ],
                    options={
                        'db_table': 'asignatura_acceso',
                        'indexes': [app.nucleo.expresiones.Indice(fields=['correo'], name='asignatura_acceso_correo')],
                        'constraints': [models.CheckConstraint(condition=models.Q(('rol__in', ['editor', 'lector'])), name='asignatura_acceso_rol_check')],
                    },
                ),
                migrations.CreateModel(
                    name='BusquedaWeb',
                    fields=[
                        ('id', models.BigAutoField(primary_key=True, serialize=False)),
                        ('momento', models.SmallIntegerField()),
                        ('proveedor', models.TextField(db_default='searchapi')),
                        ('motor', models.TextField()),
                        ('consulta', models.TextField()),
                        ('ok', models.BooleanField()),
                        ('resultados', models.IntegerField(db_default=0)),
                        ('error', models.TextField(null=True)),
                        ('segundos', models.DecimalField(db_default=0, decimal_places=3, max_digits=10)),
                        ('creado', models.DateTimeField(db_default=app.nucleo.expresiones.RelojActual())),
                        ('asignatura', models.ForeignKey(db_index=False, on_delete=django.db.models.deletion.DB_CASCADE, to='nucleo.asignatura')),
                    ],
                    options={
                        'db_table': 'busqueda_web',
                        'indexes': [app.nucleo.expresiones.Indice(fields=['asignatura', 'creado'], name='busqueda_web_asig_creado')],
                        'constraints': [models.CheckConstraint(condition=models.Q(django.db.models.lookups.LessThanOrEqual(django.db.models.functions.text.Length('consulta'), 300)), name='busqueda_web_consulta_check'), models.CheckConstraint(condition=models.Q(('segundos__gte', 0)), name='busqueda_web_segundos_check')],
                    },
                ),
                migrations.CreateModel(
                    name='Carrera',
                    fields=[
                        ('id', models.AutoField(primary_key=True, serialize=False)),
                        ('nombre', models.TextField()),
                        ('nombres_alt', app.nucleo.expresiones.ArregloTexto(base_field=models.TextField(), db_default=[])),
                        ('nivel', models.TextField()),
                        ('facultad', models.ForeignKey(db_index=False, on_delete=django.db.models.deletion.DO_NOTHING, to='nucleo.facultad')),
                    ],
                    options={
                        'db_table': 'carrera',
                        'constraints': [models.UniqueConstraint(fields=('facultad', 'nombre'), name='carrera_facultad_id_nombre_key'), models.CheckConstraint(condition=models.Q(('nivel__in', ['grado', 'posgrado'])), name='carrera_nivel_check')],
                    },
                ),
                migrations.CreateModel(
                    name='FuenteMomento',
                    fields=[
                        ('pk', models.CompositePrimaryKey('asignatura_id', 'momento', blank=True, editable=False, primary_key=True, serialize=False)),
                        ('momento', models.SmallIntegerField()),
                        ('fuentes', models.JSONField(db_default=[])),
                        ('consultas', models.JSONField(db_default=[])),
                        ('creditos', models.IntegerField(db_default=0)),
                        ('error', models.TextField(null=True)),
                        ('consultado', models.DateTimeField(db_default=app.nucleo.expresiones.RelojActual())),
                        ('asignatura', models.ForeignKey(db_index=False, on_delete=django.db.models.deletion.DB_CASCADE, to='nucleo.asignatura')),
                    ],
                    options={
                        'db_table': 'fuente_momento',
                        'constraints': [models.CheckConstraint(condition=models.Q(('momento__gte', 1), ('momento__lte', 20)), name='fuente_momento_momento_check'), models.CheckConstraint(condition=models.Q(('creditos__gte', 0)), name='fuente_momento_creditos_check')],
                    },
                ),
                migrations.CreateModel(
                    name='MateriaSga',
                    fields=[
                        ('pk', models.CompositePrimaryKey('correo', 'id_sga', blank=True, editable=False, primary_key=True, serialize=False)),
                        ('correo', models.TextField()),
                        ('id_sga', models.TextField()),
                        ('codigo_pf', models.TextField()),
                        ('paralelo', models.TextField()),
                        ('nombre', models.TextField()),
                        ('carrera', models.TextField()),
                        ('estado_sga', models.TextField()),
                        ('estado', models.TextField()),
                        ('fallos', models.JSONField(db_default=[])),
                        ('sincronizada', models.DateTimeField(db_default=app.nucleo.expresiones.Ahora())),
                        ('asignatura', models.ForeignKey(db_index=False, null=True, on_delete=django.db.models.deletion.DO_NOTHING, to='nucleo.asignatura')),
                    ],
                    options={
                        'db_table': 'materia_sga',
                        'indexes': [app.nucleo.expresiones.Indice(fields=['asignatura'], name='materia_sga_asignatura')],
                        'constraints': [models.CheckConstraint(condition=models.Q(('estado__in', ['importada', 'sin_cambios', 'no_disponible', 'invalida'])), name='materia_sga_estado_check')],
                    },
                ),
                migrations.CreateModel(
                    name='MomentoContexto',
                    fields=[
                        ('pk', models.CompositePrimaryKey('asignatura_id', 'momento', blank=True, editable=False, primary_key=True, serialize=False)),
                        ('momento', models.SmallIntegerField()),
                        ('texto', models.TextField()),
                        ('revision', models.IntegerField()),
                        ('actualizado_por', models.TextField()),
                        ('actualizado', models.DateTimeField(db_default=app.nucleo.expresiones.RelojActual())),
                        ('verificaciones', models.JSONField(db_default=[])),
                        ('asignatura', models.ForeignKey(db_index=False, on_delete=django.db.models.deletion.DB_CASCADE, to='nucleo.asignatura')),
                    ],
                    options={
                        'db_table': 'momento_contexto',
                        'constraints': [models.CheckConstraint(condition=models.Q(('momento__gte', 1), ('momento__lte', 20)), name='momento_contexto_momento_check'), models.CheckConstraint(condition=models.Q(django.db.models.lookups.LessThanOrEqual(django.db.models.functions.text.Length('texto'), 6000)), name='momento_contexto_texto_check'), models.CheckConstraint(condition=models.Q(('revision__gte', 1)), name='momento_contexto_revision_check'), models.CheckConstraint(condition=models.Q(django.db.models.lookups.LessThanOrEqual(django.db.models.functions.text.Length('actualizado_por'), 254)), name='momento_contexto_actualizado_por_check')],
                    },
                ),
                migrations.CreateModel(
                    name='MomentoContextoHistorial',
                    fields=[
                        ('id', models.BigAutoField(primary_key=True, serialize=False)),
                        ('momento', models.SmallIntegerField()),
                        ('revision', models.IntegerField()),
                        ('texto_anterior', models.TextField(db_default='')),
                        ('texto_nuevo', models.TextField()),
                        ('usuario', models.TextField()),
                        ('creado', models.DateTimeField(db_default=app.nucleo.expresiones.RelojActual())),
                        ('asignatura', models.ForeignKey(db_index=False, on_delete=django.db.models.deletion.DB_CASCADE, to='nucleo.asignatura')),
                    ],
                    options={
                        'db_table': 'momento_contexto_historial',
                        'indexes': [app.nucleo.expresiones.Indice(fields=['asignatura', 'momento', 'revision'], name='momento_contexto_historial_asig')],
                    },
                ),
                migrations.CreateModel(
                    name='PesosDocente',
                    fields=[
                        ('pk', models.CompositePrimaryKey('asignatura_id', 'huella', blank=True, editable=False, primary_key=True, serialize=False)),
                        ('huella', models.TextField()),
                        ('pesos', models.JSONField()),
                        ('confirmado_por', models.TextField()),
                        ('confirmado_en', models.DateTimeField(db_default=app.nucleo.expresiones.Ahora())),
                        ('asignatura', models.ForeignKey(db_index=False, on_delete=django.db.models.deletion.DB_CASCADE, to='nucleo.asignatura')),
                    ],
                    options={
                        'db_table': 'pesos_docente',
                        'constraints': [models.CheckConstraint(condition=models.Q(django.db.models.lookups.Exact(django.db.models.functions.text.Length('huella'), 64)), name='pesos_docente_huella_check')],
                    },
                ),
                migrations.AddIndex(
                    model_name='trabajo',
                    index=app.nucleo.expresiones.Indice(condition=models.Q(('estado__in', ['en_cola', 'en_espera', 'generando', 'verificando', 'revisando'])), fields=['creado'], name='trabajo_pendiente'),
                ),
                migrations.AddConstraint(
                    model_name='trabajo',
                    constraint=models.CheckConstraint(condition=models.Q(('ambito_tipo__in', ['clase', 'momento', 'asignatura'])), name='trabajo_ambito_tipo_check'),
                ),
                migrations.AddConstraint(
                    model_name='trabajo',
                    constraint=models.CheckConstraint(condition=models.Q(('estado__in', ['en_cola', 'generando', 'verificando', 'revisando', 'listo', 'requiere_revision', 'error', 'en_espera'])), name='trabajo_estado_check'),
                ),
                migrations.AddConstraint(
                    model_name='trabajo',
                    constraint=models.CheckConstraint(condition=models.Q(('tipo__in', ['generacion', 'chat', 'clasificacion'])), name='trabajo_tipo_check'),
                ),
                migrations.AddConstraint(
                    model_name='trabajo',
                    constraint=models.UniqueConstraint(condition=models.Q(('estado__in', ['generando', 'verificando', 'revisando'])), fields=('asignatura',), name='trabajo_carril'),
                ),
                migrations.AddConstraint(
                    model_name='recurso',
                    constraint=models.UniqueConstraint(fields=('trabajo',), name='recurso_trabajo_id_key'),
                ),
                migrations.AddConstraint(
                    model_name='recurso',
                    constraint=models.CheckConstraint(condition=models.Q(('estado__in', ['listo', 'requiere_revision'])), name='recurso_estado_check'),
                ),
                migrations.AddConstraint(
                    model_name='recurso',
                    constraint=models.CheckConstraint(condition=models.Q(('revision__gte', 0)), name='recurso_revision_check'),
                ),
                migrations.AddConstraint(
                    model_name='recurso',
                    constraint=models.UniqueConstraint(fields=('id', 'asignatura_id'), name='recurso_id_asignatura'),
                ),
                migrations.AddConstraint(
                    model_name='clasificacionsilabo',
                    constraint=models.CheckConstraint(condition=models.Q(django.db.models.lookups.Exact(django.db.models.functions.text.Length('huella'), 64)), name='clasificacion_silabo_huella_check'),
                ),
                migrations.AddConstraint(
                    model_name='clasificacionsilabo',
                    constraint=models.CheckConstraint(condition=models.Q(('estado__in', ['en_curso', 'lista', 'error'])), name='clasificacion_silabo_estado_check'),
                ),
                migrations.AddIndex(
                    model_name='chatpedido',
                    index=app.nucleo.expresiones.Indice(fields=['asignatura', 'usuario', '-orden'], name='chat_historial'),
                ),
                migrations.AddIndex(
                    model_name='chatpedido',
                    index=app.nucleo.expresiones.Indice(condition=models.Q(('estado__in', ['en_cola', 'procesando'])), fields=['usuario'], name='chat_pendiente'),
                ),
                migrations.AddConstraint(
                    model_name='chatpedido',
                    constraint=models.UniqueConstraint(fields=('orden',), name='chat_pedido_orden_key'),
                ),
                migrations.AddConstraint(
                    model_name='chatpedido',
                    constraint=models.CheckConstraint(condition=models.Q(django.db.models.lookups.GreaterThanOrEqual(django.db.models.functions.text.Length('mensaje'), 1), django.db.models.lookups.LessThanOrEqual(django.db.models.functions.text.Length('mensaje'), 2000)), name='chat_pedido_mensaje_check'),
                ),
                migrations.AddConstraint(
                    model_name='chatpedido',
                    constraint=models.CheckConstraint(condition=models.Q(('revision__gte', 0)), name='chat_pedido_revision_check'),
                ),
                migrations.AddConstraint(
                    model_name='chatpedido',
                    constraint=models.UniqueConstraint(fields=('trabajo',), name='chat_pedido_trabajo_id_key'),
                ),
                migrations.AddConstraint(
                    model_name='chatpedido',
                    constraint=models.CheckConstraint(condition=models.Q(('estado__in', ['en_cola', 'procesando', 'completado', 'conflicto', 'error'])), name='chat_pedido_estado_check'),
                ),
                migrations.AddConstraint(
                    model_name='chatpedido',
                    constraint=models.CheckConstraint(condition=models.Q(('uso_mejora', False)), name='chat_pedido_uso_mejora_check'),
                ),
                migrations.AddConstraint(
                    model_name='chatpedido',
                    constraint=models.UniqueConstraint(fields=('asignatura', 'usuario', 'peticion_id'), name='chat_pedido_asignatura_id_usuario_peticion_id_key'),
                ),
                migrations.AddConstraint(
                    model_name='chatpedido',
                    constraint=models.CheckConstraint(condition=models.Q(models.Q(('recurso_id__isnull', True), ('revision__isnull', True)), models.Q(('recurso_id__isnull', False), ('revision__isnull', False)), _connector='OR'), name='chat_pedido_check'),
                ),
            ],
        ),
    ]
