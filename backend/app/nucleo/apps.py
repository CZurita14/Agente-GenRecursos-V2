from django.apps import AppConfig


class NucleoConfig(AppConfig):
    """App de Django del sistema: modelos y comandos de gestión (etiqueta `nucleo`)."""
    name = "app.nucleo"
    label = "nucleo"
    default_auto_field = "django.db.models.BigAutoField"

    def ready(self) -> None:
        """Arma el contenedor de servicios (`app.web.contenedor`), salvo bajo pruebas.

        `construir` no abre conexiones, pero sí lee `ajustes()`, que falla sin el entorno completo (por
        ejemplo en `manage.py check` o `adoptar_esquema` desde un entorno mínimo). Ese fallo no debe impedir
        el comando: se registra solo el tipo de error (nunca valores) y `obtener()` lo vuelve a intentar,
        y a fallar, donde de verdad se necesite el contenedor.
        """
        if _bajo_pruebas():
            return
        import logging
        try:
            from app.config import ajustes
            from app.web.contenedor import construir, fijar
            fijar(construir(ajustes()))
        except Exception as exc:
            logging.getLogger(__name__).warning("Contenedor de servicios sin armar al iniciar (%s)",
                                                type(exc).__name__)


def _bajo_pruebas() -> bool:
    import sys
    return "pytest" in sys.modules
