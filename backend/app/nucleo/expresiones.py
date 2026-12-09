"""Expresiones e índices que el ORM no trae y que el esquema heredado de los 23 SQL usa.

Viven fuera de `models.py` porque la migración 0001 los importa: deben quedarse aquí aunque los
modelos cambien.
"""
from django.contrib.postgres.fields import ArrayField
from django.db import models


class Ahora(models.Func):
    """`now()` de PostgreSQL: la hora de inicio de la transacción.

    `django.db.models.functions.Now` compila a `STATEMENT_TIMESTAMP()`, que no es lo mismo.
    """
    template = "now()"
    arity = 0
    output_field = models.DateTimeField()


class RelojActual(models.Func):
    """`clock_timestamp()` de PostgreSQL: la hora real en el momento de evaluarla."""
    template = "clock_timestamp()"
    arity = 0
    output_field = models.DateTimeField()


class SiguienteValor(models.Func):
    """`nextval('<secuencia>'::regclass)`: el default de una columna `bigserial` que no es la PK."""
    arity = 0
    output_field = models.BigIntegerField()

    def __init__(self, secuencia: str):
        self.secuencia = secuencia
        super().__init__()

    def as_sql(self, compiler, connection, **extra_context):
        return "nextval(%s::regclass)", (self.secuencia,)


class Indice(models.Index):
    """Índice con el límite de nombres de PostgreSQL (63), no el de 30 de Django.

    El esquema heredado tiene índices con nombres de más de 30 caracteres y se conservan tal cual.
    """
    max_name_length = 63


class ArregloTexto(ArrayField):
    """`text[]` sin `django.contrib.postgres` en INSTALLED_APPS (las apps están fijadas desde la Tarea 4).

    Esa app solo registra lookups de búsqueda y los tipos hstore/citext; un `text[]` funciona sin ella.
    Se descarta únicamente su aviso postgres.E005; cualquier otro error de ArrayField se mantiene.
    """
    def check(self, **kwargs):
        return [e for e in super().check(**kwargs) if e.id != "postgres.E005"]
