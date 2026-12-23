from django.apps import AppConfig


class NucleoConfig(AppConfig):
    """App de Django del sistema: modelos y comandos de gestión (etiqueta `nucleo`)."""
    name = "app.nucleo"
    label = "nucleo"
    default_auto_field = "django.db.models.BigAutoField"

    def ready(self) -> None:
        """Arma e inicia el contenedor de servicios (`app.web.contenedor`), salvo bajo pruebas.

        Falla cerrado: solo se tolera la configuración incompleta (`ValidationError` de `ajustes()`) o
        inválida para producción (`ConfiguracionInvalida`), para que
        `manage.py check` y `adoptar_esquema` corran sin el entorno completo. Se registran únicamente los
        campos que fallan, nunca los valores; `obtener()` volverá a fallar donde de verdad se use el
        contenedor. Cualquier otro error (ImportError, TypeError, archivos de agentes) se propaga.
        """
        if _bajo_pruebas():
            return
        import logging

        from pydantic import ValidationError

        from app.operacion import ConfiguracionInvalida
        from app.web.contenedor import asegurar_contenedor
        try:
            asegurar_contenedor()
        except ValidationError as exc:
            campos = sorted({".".join(str(parte) for parte in e["loc"]) for e in exc.errors()})
            logging.getLogger(__name__).warning("Contenedor de servicios sin armar: configuración incompleta (%s)",
                                                ", ".join(campos))
        except ConfiguracionInvalida as exc:  # Mensaje fijo, sin valores.
            logging.getLogger(__name__).warning("Contenedor de servicios sin armar: %s", exc)


def _bajo_pruebas() -> bool:
    import sys
    return "pytest" in sys.modules
