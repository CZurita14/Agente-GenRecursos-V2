"""Limpieza explícita de datos de seguridad vencidos; no borra recursos académicos."""
from datetime import timedelta

from django.db import transaction
from django.db.models import Q

from app.config import ajustes
from app.db import crudo
from app.nucleo.expresiones import RelojActual


def limpiar(dias=30):
    """Una transacción con los mismos topes que antes. Los cortes se miden con `clock_timestamp()`, como antes.

    Cada `delete()` es un solo `DELETE … WHERE` (ninguna de estas tablas tiene relaciones ni señales) y devuelve
    las filas borradas, como `rowcount`.
    """
    from app.nucleo.models import AccesoApi, AuthBloqueo, AuthRegistro, AuthSesion, ControlLimite
    if type(dias) is not int or not 1 <= dias <= 365:
        raise ValueError("Retención inválida")
    with transaction.atomic():
        crudo.filas("set local lock_timeout to '2s'")
        crudo.filas("set local statement_timeout to '10s'")
        cuotas = ControlLimite.objects.filter(vence__lt=RelojActual()).delete()[0]
        # `clock_timestamp() - make_interval(days => dias)`: el `timedelta` viaja como `interval` de `dias` días.
        accesos = AccesoApi.objects.filter(creado__lt=RelojActual() - timedelta(days=dias)).delete()[0]
        sesiones = AuthSesion.objects.filter(Q(vence__lte=RelojActual())
                                             | Q(actividad__lte=RelojActual() - timedelta(hours=8))).delete()[0]
        # `coalesce(bloqueado_hasta, '-infinity') < clock_timestamp()`: sin bloqueo (NULL) o con el bloqueo vencido.
        bloqueos = AuthBloqueo.objects.filter(
            Q(actualizado__lt=RelojActual() - timedelta(days=1)),
            Q(bloqueado_hasta__isnull=True) | Q(bloqueado_hasta__lt=RelojActual())).delete()[0]
        # El registro de ingresos se conserva 90 días, más que la auditoría con hashes.
        ingresos = AuthRegistro.objects.filter(creado__lt=RelojActual() - timedelta(days=90)).delete()[0]
    return {"cuotas": cuotas, "accesos": accesos, "sesiones": sesiones, "bloqueos": bloqueos,
            "ingresos": ingresos}


def main():
    from app.db.conexion import asegurar_django
    asegurar_django()
    print(limpiar(ajustes().auditoria_retencion_dias))


if __name__ == "__main__":
    main()
