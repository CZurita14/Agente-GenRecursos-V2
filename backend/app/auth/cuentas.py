"""Cuentas locales de la etapa de pruebas: las crea un administrador, sin verificar el correo.

Solo se aceptan correos @indoamerica.edu.ec y @uti.edu.ec (`normalizar_correo`). La clave se guarda
como hash PBKDF2; la inicial la cambia el docente en su primer ingreso. Restablecer la clave o
desactivar la cuenta cierra sus sesiones abiertas. Ningún mensaje lleva la clave.
"""
from django.db import transaction

from app.auth.servicio import AuthError, normalizar_correo
from app.control.clave import hashear, verificar
from app.db.crudo import filas
from app.nucleo.expresiones import Ahora

CLAVE_MIN, CLAVE_MAX = 10, 128


def validar_clave(clave: str) -> str:
    if not CLAVE_MIN <= len(clave) <= CLAVE_MAX or clave.strip() != clave:
        raise AuthError(422, f"La clave debe tener entre {CLAVE_MIN} y {CLAVE_MAX} caracteres, sin espacios al inicio ni al final")
    return clave


def correo_institucional(valor: str) -> str:
    try:
        return normalizar_correo(valor)
    except AuthError:
        raise AuthError(422, "Solo se permiten correos @indoamerica.edu.ec o @uti.edu.ec") from None


class ServicioCuentas:
    """Sobre la conexión del ORM del hilo. Cada escritura con más de una sentencia va en su `atomic()`."""

    def listar(self) -> list[dict]:
        # SQL literal: `docente` no tiene FK desde `cuenta_local` (el join es por correo) y el conteo de
        # `materia_sga` es una subconsulta correlacionada; el ORM no expresa ese join sin relación.
        return filas(
            "select c.correo,c.nombre,c.activa,c.cambiar_clave,c.creada,c.creada_por,d.ultimo_ingreso,"
            "(select count(*) from materia_sga m where m.correo=c.correo) materias "
            "from cuenta_local c left join docente d on d.correo=c.correo order by c.creada desc,c.correo")

    def crear(self, correo: str, nombre: str, clave: str, administrador: str) -> dict:
        correo = correo_institucional(correo)
        hash_ = hashear(validar_clave(clave))
        # SQL literal: `on conflict do nothing returning` dice en una sola sentencia si la fila era nueva;
        # `bulk_create(ignore_conflicts=True)` no lo informa.
        fila = filas(
            "insert into cuenta_local (correo,nombre,clave_hash,creada_por) values (%s,%s,%s,%s) "
            "on conflict (correo) do nothing returning correo",
            (correo, " ".join(nombre.split())[:200], hash_, administrador))
        if not fila:
            raise AuthError(422, "Ya existe una cuenta con ese correo")
        return {"correo": correo}

    def restablecer(self, correo: str, clave: str) -> None:
        """Nueva clave inicial: el docente deberá cambiarla al entrar. Cierra sus sesiones."""
        from app.nucleo.models import AuthSesion, CuentaLocal
        hash_ = hashear(validar_clave(clave))
        with transaction.atomic():
            if not CuentaLocal.objects.filter(correo=correo).update(clave_hash=hash_, cambiar_clave=True,
                                                                     actualizada=Ahora()):
                raise AuthError(404, "No existe esa cuenta")
            AuthSesion.objects.filter(correo=correo).delete()

    def activar(self, correo: str, activa: bool) -> None:
        from app.nucleo.models import AuthSesion, CuentaLocal
        with transaction.atomic():
            if not CuentaLocal.objects.filter(correo=correo).update(activa=activa, actualizada=Ahora()):
                raise AuthError(404, "No existe esa cuenta")
            if not activa:
                AuthSesion.objects.filter(correo=correo).delete()

    def estado(self, correo: str) -> dict | None:
        """None si el correo no tiene cuenta local activa."""
        from app.nucleo.models import CuentaLocal
        return next(iter(CuentaLocal.objects.filter(correo=correo, activa=True).values("cambiar_clave")), None)

    def cambiar_clave(self, correo: str, actual: str, nueva: str) -> None:
        from app.nucleo.models import CuentaLocal
        validar_clave(nueva)
        if nueva == actual:
            raise AuthError(422, "La clave nueva debe ser distinta de la actual")
        with transaction.atomic():
            fila = next(iter(CuentaLocal.objects.select_for_update().filter(correo=correo, activa=True)
                             .values("clave_hash")), None)
            if fila is None:
                raise AuthError(404, "Tu cuenta no usa clave local")
            if not verificar(actual, fila["clave_hash"]):
                raise AuthError(422, "La clave actual no es correcta")
            CuentaLocal.objects.filter(correo=correo).update(clave_hash=hashear(nueva), cambiar_clave=False,
                                                            actualizada=Ahora())
