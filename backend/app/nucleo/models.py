"""Modelos del sistema: el esquema que crean los 23 SQL de `app/nucleo/sql/`, descrito para Django.

La base no la crea este archivo: la migración 0001 ejecuta los 23 SQL literales y su estado de Django es
el de estos modelos. Cada modelo conserva el `db_table`, las columnas (tipo, nulabilidad y default de
base de datos con `db_default`), las FK con su `on delete` de base de datos y los nombres de las
restricciones e índices del SQL.

Reglas de fidelidad:
- Las FK sin `ON DELETE` (NO ACTION) usan `DO_NOTHING`: Django no actúa y la base rechaza el borrado.
  Las `ON DELETE CASCADE` y `ON DELETE SET NULL` usan `DB_CASCADE` y `DB_SET_NULL` (Django 6.1).
- Ninguna FK lleva `db_index`: el SQL no crea índices por FK, salvo los que se declaran con nombre.
- Las FK compuestas (`recurso_edicion` y `chat_pedido` → `recurso(id, asignatura_id)`) no tienen
  equivalente en el ORM: sus columnas son campos simples y la restricción vive solo en la base.
"""
from django.db import models
from django.db.models import Q
from django.db.models.functions import UUID4, Length
from django.db.models.lookups import Exact, GreaterThanOrEqual, LessThanOrEqual

from app.nucleo.expresiones import Ahora, ArregloTexto, Indice, RelojActual, SiguienteValor


def _check(nombre: str, condicion) -> models.CheckConstraint:
    return models.CheckConstraint(condition=condicion, name=nombre)


def _unico(nombre: str, *campos: str, **extra) -> models.UniqueConstraint:
    return models.UniqueConstraint(fields=list(campos), name=nombre, **extra)


def _largo_max(campo: str, maximo: int) -> Q:
    return Q(LessThanOrEqual(Length(campo), maximo))


# --- 000_catalogo -------------------------------------------------------------

class Facultad(models.Model):
    id = models.AutoField(primary_key=True)
    sigla = models.TextField()
    nombre = models.TextField()
    nombres_alt = ArregloTexto(models.TextField(), db_default=[])

    class Meta:
        db_table = "facultad"
        constraints = [
            _unico("facultad_sigla_key", "sigla"),
            _unico("facultad_nombre_key", "nombre"),
        ]


class Carrera(models.Model):
    id = models.AutoField(primary_key=True)
    facultad = models.ForeignKey(Facultad, models.DO_NOTHING, db_index=False)
    nombre = models.TextField()
    nombres_alt = ArregloTexto(models.TextField(), db_default=[])
    nivel = models.TextField()

    class Meta:
        db_table = "carrera"
        constraints = [
            _unico("carrera_facultad_id_nombre_key", "facultad", "nombre"),
            _check("carrera_nivel_check", Q(nivel__in=["grado", "posgrado"])),
        ]


# --- 001_nucleo y sus ALTER -----------------------------------------------------

class Asignatura(models.Model):
    id = models.UUIDField(primary_key=True, db_default=UUID4())
    dueno = models.TextField()
    codigo_pf = models.TextField()
    version_silabo = models.TextField()
    agente = models.TextField()
    silabo = models.JSONField()
    creado = models.DateTimeField(null=True, db_default=Ahora())
    activa_sga = models.BooleanField(db_default=True)

    class Meta:
        db_table = "asignatura"
        constraints = [_unico("asignatura_dueno_codigo_pf_key", "dueno", "codigo_pf")]


_ESTADOS_TRABAJO = ["en_cola", "generando", "verificando", "revisando",
                    "listo", "requiere_revision", "error", "en_espera"]


class Trabajo(models.Model):
    id = models.UUIDField(primary_key=True, db_default=UUID4())
    asignatura = models.ForeignKey(Asignatura, models.DO_NOTHING, db_index=False)
    agente = models.TextField()
    ambito_tipo = models.TextField()
    ambito_id = models.TextField()
    herramienta = models.TextField()
    parametros = models.JSONField(db_default={})
    estado = models.TextField(db_default="en_cola")
    lotes_total = models.IntegerField(null=True, db_default=0)
    lotes_hechos = models.IntegerField(null=True, db_default=0)
    rondas_revision = models.IntegerField(null=True, db_default=0)
    intentos = models.IntegerField(null=True, db_default=0)
    worker_id = models.TextField(null=True)
    lease_hasta = models.DateTimeField(null=True)
    disponible_desde = models.DateTimeField(db_default=Ahora())
    tokens_entrada = models.IntegerField(null=True, db_default=0)
    tokens_salida = models.IntegerField(null=True, db_default=0)
    error = models.TextField(null=True)
    creado = models.DateTimeField(null=True, db_default=Ahora())
    actualizado = models.DateTimeField(null=True, db_default=Ahora())
    lease_version = models.BigIntegerField(db_default=0)
    tipo = models.TextField(db_default="generacion")

    class Meta:
        db_table = "trabajo"
        constraints = [
            _check("trabajo_ambito_tipo_check", Q(ambito_tipo__in=["clase", "momento", "asignatura"])),
            _check("trabajo_estado_check", Q(estado__in=_ESTADOS_TRABAJO)),
            _check("trabajo_tipo_check", Q(tipo__in=["generacion", "chat", "clasificacion"])),
            # Carril por asignatura: a lo sumo un trabajo activo.
            _unico("trabajo_carril", "asignatura",
                   condition=Q(estado__in=["generando", "verificando", "revisando"])),
        ]
        indexes = [
            Indice(fields=["creado"], name="trabajo_pendiente",
                   condition=Q(estado__in=["en_cola", "en_espera", "generando", "verificando", "revisando"])),
        ]


class Mensaje(models.Model):
    id = models.BigAutoField(primary_key=True)
    trabajo = models.ForeignKey(Trabajo, models.DO_NOTHING, db_index=False)
    asignatura_id = models.UUIDField()
    tipo = models.TextField()
    cuerpo = models.JSONField()
    creado = models.DateTimeField(null=True, db_default=Ahora())

    class Meta:
        db_table = "mensaje"


class LlamadaLlm(models.Model):
    id = models.BigAutoField(primary_key=True)
    trabajo_id = models.UUIDField(null=True)
    asignatura_id = models.UUIDField(null=True)
    rol = models.TextField()
    tokens_entrada = models.IntegerField()
    tokens_salida = models.IntegerField()
    # `real` (4 bytes) en la base; FloatField es `double precision`, el campo más cercano.
    segundos = models.FloatField()
    ok = models.BooleanField()
    creado = models.DateTimeField(null=True, db_default=Ahora())
    modelo = models.TextField(null=True)
    tokens_cache = models.IntegerField(db_default=0)
    costo_usd = models.DecimalField(max_digits=14, decimal_places=8, null=True)

    class Meta:
        db_table = "llamada_llm"
        constraints = [
            _check("llamada_llm_tokens_cache_check", Q(tokens_cache__gte=0)),
            _check("llamada_llm_costo_usd_check", Q(costo_usd__gte=0)),
        ]


class Recurso(models.Model):
    id = models.UUIDField(primary_key=True, db_default=UUID4())
    trabajo = models.ForeignKey(Trabajo, models.DO_NOTHING, db_index=False)
    asignatura_id = models.UUIDField()
    ambito_id = models.TextField()
    herramienta = models.TextField()
    version_silabo = models.TextField()
    version_esquema = models.IntegerField(db_default=1)
    contenido = models.JSONField()
    evidencia = models.JSONField()
    estado = models.TextField()
    creado = models.DateTimeField(null=True, db_default=Ahora())
    revision = models.IntegerField(db_default=0)
    actualizado = models.DateTimeField(db_default=Ahora())
    verificacion_edicion = models.JSONField(null=True)
    validado_por = models.TextField(null=True)
    validado_en = models.DateTimeField(null=True)

    class Meta:
        db_table = "recurso"
        constraints = [
            _unico("recurso_trabajo_id_key", "trabajo"),
            _check("recurso_estado_check", Q(estado__in=["listo", "requiere_revision"])),
            _check("recurso_revision_check", Q(revision__gte=0)),
            _unico("recurso_id_asignatura", "id", "asignatura_id"),
        ]


# --- 004_auth, 005, 006, 007 ----------------------------------------------------

class AuthSesion(models.Model):
    token_hash = models.TextField(primary_key=True)
    correo = models.TextField()
    creada = models.DateTimeField()
    actividad = models.DateTimeField()
    vence = models.DateTimeField()

    class Meta:
        db_table = "auth_sesion"
        indexes = [Indice(fields=["vence"], name="auth_sesion_vence")]


class AsignaturaAcceso(models.Model):
    pk = models.CompositePrimaryKey("asignatura_id", "correo")
    asignatura = models.ForeignKey(Asignatura, models.DB_CASCADE, db_index=False)
    correo = models.TextField()
    rol = models.TextField()

    class Meta:
        db_table = "asignatura_acceso"
        constraints = [_check("asignatura_acceso_rol_check", Q(rol__in=["editor", "lector"]))]
        indexes = [Indice(fields=["correo"], name="asignatura_acceso_correo")]


class RecursoEdicion(models.Model):
    id = models.BigAutoField(primary_key=True)
    # FK compuesta (recurso_id, asignatura_id) → recurso(id, asignatura_id) ON DELETE CASCADE, solo en la base.
    recurso_id = models.UUIDField()
    asignatura_id = models.UUIDField()
    usuario = models.TextField()
    revision = models.IntegerField()
    contenido_anterior = models.JSONField()
    contenido_nuevo = models.JSONField()
    estado_anterior = models.TextField()
    verificaciones = models.JSONField()
    uso_mejora = models.BooleanField(db_default=False)
    creado = models.DateTimeField(db_default=Ahora())
    revision_ia = models.JSONField(null=True)

    class Meta:
        db_table = "recurso_edicion"
        constraints = [
            _check("recurso_edicion_revision_check", Q(revision__gt=0)),
            _unico("recurso_edicion_recurso_id_revision_key", "recurso_id", "revision"),
        ]


class ChatPedido(models.Model):
    id = models.UUIDField(primary_key=True, db_default=UUID4())
    orden = models.BigIntegerField(db_default=SiguienteValor("chat_pedido_orden_seq"))
    asignatura = models.ForeignKey(Asignatura, models.DB_CASCADE, db_index=False)
    usuario = models.TextField()
    peticion_id = models.UUIDField()
    mensaje = models.TextField()
    # FK compuesta (recurso_id, asignatura_id) → recurso(id, asignatura_id) ON DELETE CASCADE, solo en la base.
    recurso_id = models.UUIDField(null=True)
    revision = models.IntegerField(null=True)
    trabajo = models.ForeignKey(Trabajo, models.DO_NOTHING, null=True, db_index=False)
    estado = models.TextField(db_default="en_cola")
    respuesta = models.TextField(null=True)
    accion = models.JSONField(null=True)
    entrada_accion = models.JSONField(null=True)
    silabo = models.JSONField()
    revision_resultado = models.IntegerField(null=True)
    trabajos = models.JSONField(db_default=[])
    creado = models.DateTimeField(db_default=Ahora())
    uso_mejora = models.BooleanField(db_default=False)

    class Meta:
        db_table = "chat_pedido"
        constraints = [
            _unico("chat_pedido_orden_key", "orden"),
            _check("chat_pedido_mensaje_check",
                   Q(GreaterThanOrEqual(Length("mensaje"), 1)) & _largo_max("mensaje", 2000)),
            _check("chat_pedido_revision_check", Q(revision__gte=0)),
            _unico("chat_pedido_trabajo_id_key", "trabajo"),
            _check("chat_pedido_estado_check",
                   Q(estado__in=["en_cola", "procesando", "completado", "conflicto", "error"])),
            _check("chat_pedido_uso_mejora_check", Q(uso_mejora=False)),
            _unico("chat_pedido_asignatura_id_usuario_peticion_id_key", "asignatura", "usuario", "peticion_id"),
            # En la base: (recurso_id IS NULL) = (revision IS NULL). Misma regla, escrita con Q.
            _check("chat_pedido_check",
                   Q(recurso_id__isnull=True, revision__isnull=True)
                   | Q(recurso_id__isnull=False, revision__isnull=False)),
        ]
        indexes = [
            Indice(fields=["asignatura", "usuario", "-orden"], name="chat_historial"),
            Indice(fields=["usuario"], name="chat_pendiente", condition=Q(estado__in=["en_cola", "procesando"])),
        ]


class ControlLimite(models.Model):
    pk = models.CompositePrimaryKey("regla", "clave")
    regla = models.TextField()
    clave = models.TextField()
    ventana = models.DateTimeField()
    contador = models.IntegerField()
    vence = models.DateTimeField()

    class Meta:
        db_table = "control_limite"
        constraints = [_check("control_limite_contador_check", Q(contador__gt=0))]
        indexes = [Indice(fields=["vence"], name="control_limite_vence")]


class AccesoApi(models.Model):
    id = models.BigAutoField(primary_key=True)
    operacion = models.TextField()
    metodo = models.TextField()
    estado = models.IntegerField()
    duracion_ms = models.IntegerField()
    ip_hash = models.TextField()
    actor_hash = models.TextField(null=True)
    creado = models.DateTimeField(db_default=RelojActual())

    class Meta:
        db_table = "acceso_api"
        constraints = [
            _check("acceso_api_estado_check", Q(estado__gte=100, estado__lte=599)),
            _check("acceso_api_duracion_ms_check", Q(duracion_ms__gte=0)),
        ]
        indexes = [Indice(fields=["creado"], name="acceso_api_creado")]


# --- 009 a 013: SGA y cuentas ---------------------------------------------------

class MateriaSga(models.Model):
    pk = models.CompositePrimaryKey("correo", "id_sga")
    correo = models.TextField()
    id_sga = models.TextField()
    codigo_pf = models.TextField()
    paralelo = models.TextField()
    nombre = models.TextField()
    carrera = models.TextField()
    estado_sga = models.TextField()
    estado = models.TextField()
    fallos = models.JSONField(db_default=[])
    asignatura = models.ForeignKey(Asignatura, models.DO_NOTHING, null=True, db_index=False)
    sincronizada = models.DateTimeField(db_default=Ahora())

    class Meta:
        db_table = "materia_sga"
        constraints = [
            _check("materia_sga_estado_check",
                   Q(estado__in=["importada", "sin_cambios", "no_disponible", "invalida"])),
        ]
        indexes = [Indice(fields=["asignatura"], name="materia_sga_asignatura")]


class AuthBloqueo(models.Model):
    usuario = models.TextField(primary_key=True)
    intentos = models.IntegerField(db_default=0)
    bloqueado_hasta = models.DateTimeField(null=True)
    actualizado = models.DateTimeField(db_default=Ahora())

    class Meta:
        db_table = "auth_bloqueo"


class AuthRegistro(models.Model):
    id = models.BigAutoField(primary_key=True)
    creado = models.DateTimeField(db_default=RelojActual())
    evento = models.TextField()
    correo = models.TextField(null=True)
    usuario_hash = models.TextField(null=True)
    ip = models.TextField()

    class Meta:
        db_table = "auth_registro"
        constraints = [
            _check("auth_registro_evento_check",
                   Q(evento__in=["ingreso", "fallido", "bloqueado", "sga_no_disponible",
                                 "dominio_no_permitido", "salida"])),
            _check("auth_registro_correo_check", Q(correo__isnull=True) | _largo_max("correo", 254)),
            _check("auth_registro_usuario_hash_check",
                   Q(usuario_hash__isnull=True) | _largo_max("usuario_hash", 128)),
            _check("auth_registro_ip_check", _largo_max("ip", 64)),
        ]
        indexes = [
            Indice(fields=["creado"], name="auth_registro_creado"),
            Indice(fields=["correo", "creado"], name="auth_registro_correo", condition=Q(correo__isnull=False)),
        ]


class Docente(models.Model):
    correo = models.TextField(primary_key=True)
    nombre = models.TextField(db_default="")
    primer_ingreso = models.DateTimeField()
    ultimo_ingreso = models.DateTimeField()
    ingresos = models.IntegerField(db_default=1)

    class Meta:
        db_table = "docente"
        constraints = [
            _check("docente_correo_check", _largo_max("correo", 254)),
            _check("docente_nombre_check", _largo_max("nombre", 200)),
            _check("docente_ingresos_check", Q(ingresos__gte=1)),
        ]


# --- 014 a 021 --------------------------------------------------------------------

class Imagen(models.Model):
    hash = models.TextField(primary_key=True)
    tipo = models.TextField()
    datos = models.BinaryField()
    creado = models.DateTimeField(db_default=RelojActual())

    class Meta:
        db_table = "imagen"
        constraints = [
            _check("imagen_hash_check", Q(hash__regex=r"^[0-9a-f]{64}$")),
            _check("imagen_tipo_check", Q(tipo__in=["image/jpeg", "image/png", "image/webp", "image/gif"])),
            _check("imagen_datos_check", Q(LessThanOrEqual(
                models.Func("datos", function="octet_length", output_field=models.IntegerField()), 5242880))),
        ]


class MomentoContexto(models.Model):
    pk = models.CompositePrimaryKey("asignatura_id", "momento")
    asignatura = models.ForeignKey(Asignatura, models.DB_CASCADE, db_index=False)
    momento = models.SmallIntegerField()
    texto = models.TextField()
    revision = models.IntegerField()
    actualizado_por = models.TextField()
    actualizado = models.DateTimeField(db_default=RelojActual())
    verificaciones = models.JSONField(db_default=[])

    class Meta:
        db_table = "momento_contexto"
        constraints = [
            _check("momento_contexto_momento_check", Q(momento__gte=1, momento__lte=20)),
            _check("momento_contexto_texto_check", _largo_max("texto", 6000)),
            _check("momento_contexto_revision_check", Q(revision__gte=1)),
            _check("momento_contexto_actualizado_por_check", _largo_max("actualizado_por", 254)),
        ]


class MomentoContextoHistorial(models.Model):
    id = models.BigAutoField(primary_key=True)
    asignatura = models.ForeignKey(Asignatura, models.DB_CASCADE, db_index=False)
    momento = models.SmallIntegerField()
    revision = models.IntegerField()
    texto_anterior = models.TextField(db_default="")
    texto_nuevo = models.TextField()
    usuario = models.TextField()
    creado = models.DateTimeField(db_default=RelojActual())

    class Meta:
        db_table = "momento_contexto_historial"
        indexes = [Indice(fields=["asignatura", "momento", "revision"], name="momento_contexto_historial_asig")]


class FuenteMomento(models.Model):
    pk = models.CompositePrimaryKey("asignatura_id", "momento")
    asignatura = models.ForeignKey(Asignatura, models.DB_CASCADE, db_index=False)
    momento = models.SmallIntegerField()
    fuentes = models.JSONField(db_default=[])
    consultas = models.JSONField(db_default=[])
    creditos = models.IntegerField(db_default=0)
    error = models.TextField(null=True)
    consultado = models.DateTimeField(db_default=RelojActual())

    class Meta:
        db_table = "fuente_momento"
        constraints = [
            _check("fuente_momento_momento_check", Q(momento__gte=1, momento__lte=20)),
            _check("fuente_momento_creditos_check", Q(creditos__gte=0)),
        ]


class BusquedaWeb(models.Model):
    id = models.BigAutoField(primary_key=True)
    asignatura = models.ForeignKey(Asignatura, models.DB_CASCADE, db_index=False)
    momento = models.SmallIntegerField()
    proveedor = models.TextField(db_default="searchapi")
    motor = models.TextField()
    consulta = models.TextField()
    ok = models.BooleanField()
    resultados = models.IntegerField(db_default=0)
    error = models.TextField(null=True)
    segundos = models.DecimalField(max_digits=10, decimal_places=3, db_default=0)
    creado = models.DateTimeField(db_default=RelojActual())

    class Meta:
        db_table = "busqueda_web"
        constraints = [
            _check("busqueda_web_consulta_check", _largo_max("consulta", 300)),
            _check("busqueda_web_segundos_check", Q(segundos__gte=0)),
        ]
        indexes = [Indice(fields=["asignatura", "creado"], name="busqueda_web_asig_creado")]


class CuentaLocal(models.Model):
    correo = models.TextField(primary_key=True)
    nombre = models.TextField(db_default="")
    clave_hash = models.TextField()
    cambiar_clave = models.BooleanField(db_default=True)
    activa = models.BooleanField(db_default=True)
    creada = models.DateTimeField(db_default=Ahora())
    creada_por = models.TextField()
    actualizada = models.DateTimeField(db_default=Ahora())

    class Meta:
        db_table = "cuenta_local"
        constraints = [
            _check("cuenta_local_correo_check", _largo_max("correo", 254)),
            _check("cuenta_local_nombre_check", _largo_max("nombre", 200)),
        ]


class ClasificacionSilabo(models.Model):
    pk = models.CompositePrimaryKey("asignatura_id", "huella")
    asignatura = models.ForeignKey(Asignatura, models.DB_CASCADE, db_index=False)
    huella = models.TextField()
    estado = models.TextField()
    tipos = models.JSONField(db_default={})
    trabajo = models.ForeignKey(Trabajo, models.DB_SET_NULL, null=True, db_index=False)
    creado = models.DateTimeField(db_default=Ahora())
    actualizado = models.DateTimeField(db_default=Ahora())

    class Meta:
        db_table = "clasificacion_silabo"
        constraints = [
            _check("clasificacion_silabo_huella_check", Q(Exact(Length("huella"), 64))),
            _check("clasificacion_silabo_estado_check", Q(estado__in=["en_curso", "lista", "error"])),
        ]


class PesosDocente(models.Model):
    pk = models.CompositePrimaryKey("asignatura_id", "huella")
    asignatura = models.ForeignKey(Asignatura, models.DB_CASCADE, db_index=False)
    huella = models.TextField()
    pesos = models.JSONField()
    confirmado_por = models.TextField()
    confirmado_en = models.DateTimeField(db_default=Ahora())

    class Meta:
        db_table = "pesos_docente"
        constraints = [_check("pesos_docente_huella_check", Q(Exact(Length("huella"), 64)))]


# --- Registro del migrador SQL heredado ---------------------------------------------

class Migracion(models.Model):
    """Tabla `migracion` del migrador SQL heredado (`app/db/migrar.py`): un registro por SQL aplicado.

    La 0001 la crea con el mismo DDL que `migrar.py` y registra los 23 SQL, así una base creada con
    `migrate` queda «preparada» para `migraciones_preparadas` (el migrador heredado). El worker y
    `/salud/listo` ya no la miran: exigen «sin migraciones pendientes» según Django (`app/operacion.py`).
    """
    nombre = models.TextField(primary_key=True)
    aplicada = models.DateTimeField(db_default=Ahora())

    class Meta:
        db_table = "migracion"
