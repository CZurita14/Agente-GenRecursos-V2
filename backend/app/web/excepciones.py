"""Manejador de excepciones de DRF declarado en REST_FRAMEWORK.

stub: la Tarea 9 lo reemplaza. Por ahora delega en el de DRF.
"""
from rest_framework.views import exception_handler


def manejador_drf(exc, context):
    """stub: la Tarea 9 lo reemplaza."""
    return exception_handler(exc, context)
