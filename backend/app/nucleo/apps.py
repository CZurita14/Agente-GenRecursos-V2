from django.apps import AppConfig


class NucleoConfig(AppConfig):
    """App de Django del sistema: modelos y comandos de gestión (etiqueta `nucleo`)."""
    name = "app.nucleo"
    label = "nucleo"
    default_auto_field = "django.db.models.BigAutoField"
