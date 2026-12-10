"""Valor de la cookie `sesion`: un `AccessToken` de simplejwt sin `User`, firmado con HS256 y `JWT_CLAVE`.

El JWT solo nombra la sesión (`sub` = correo, `jti` al azar). La fuente de verdad sigue siendo `auth_sesion`,
donde `token_hash` guarda `sha256(jti)`: `salir`, `restablecer` y `activar(False)` borran la fila y la sesión
deja de valer al instante. No se usa la lista negra de simplejwt.

- El algoritmo queda fijo en HS256: `alg=none`, otro algoritmo o una firma ajena no decodifican.
- La vigencia (`exp`) la juzga el reloj inyectado del servicio, no el del proceso: PyJWT no la mira.
- `jti_de` no levanta ante una entrada mala: lo que no sea un token propio y vigente da `None`. Un fallo de
  configuración o de importación sí se propaga.

simplejwt se importa al primer uso: necesita Django listo, y la API FastAPI importa este módulo antes de
`django.setup()`.
"""
from __future__ import annotations

import functools
from datetime import datetime, timedelta, timezone

from app.db.conexion import asegurar_django

LONGITUD_MAX = 1024  # Un token propio mide unos 450 caracteres con el correo más largo (254).
VIGENCIA = timedelta(days=7)
ALGORITMO = "HS256"
_EXIGIDOS = ["exp", "jti", "sub", "token_type"]


@functools.cache
def _tipos():
    asegurar_django()
    import jwt as pyjwt
    from rest_framework_simplejwt.backends import TokenBackend
    from rest_framework_simplejwt.exceptions import TokenBackendError
    from rest_framework_simplejwt.tokens import AccessToken

    class Firma(TokenBackend):
        """HS256 fijo y firma siempre verificada; `exp` lo comprueba `Sesion` con el reloj inyectado."""

        def decode(self, token, verify=True):
            try:
                return pyjwt.decode(token, self.get_verifying_key(token), algorithms=[ALGORITMO],
                                    options={"verify_exp": False, "verify_iat": False, "verify_nbf": False,
                                             "require": _EXIGIDOS})
            except pyjwt.InvalidTokenError as exc:
                raise TokenBackendError("Token inválido") from exc

    class Sesion(AccessToken):
        lifetime = VIGENCIA

        def __init__(self, token=None, *, ahora: datetime):
            self._ahora = ahora
            super().__init__(token)
            if token is None:
                self.set_exp(from_time=ahora)
                self.set_iat(at_time=ahora)

        @property
        def token_backend(self):
            return _firma()

        def check_exp(self, claim="exp", current_time=None):
            super().check_exp(claim, current_time or self._ahora)

    return Firma, Sesion


@functools.cache
def _firma_con(clave: str):
    return _tipos()[0](ALGORITMO, signing_key=clave)


def _firma():
    from django.conf import settings
    return _firma_con(settings.SIMPLE_JWT["SIGNING_KEY"])


def _ahora(ahora: datetime | None) -> datetime:
    return ahora or datetime.now(timezone.utc)


def emitir(correo: str, *, ahora: datetime | None = None) -> str:
    return nuevo(correo, ahora=ahora)[0]


def nuevo(correo: str, *, ahora: datetime | None = None) -> tuple[str, str]:
    """(token, jti) de una sesión nueva que vence a los 7 días de `ahora`."""
    token = _tipos()[1](ahora=_ahora(ahora))
    token["sub"] = correo
    return str(token), token["jti"]


def jti_de(token, *, ahora: datetime | None = None) -> str | None:
    """`jti` de un token propio con `exp` posterior a `ahora`; `None` ante cualquier otra entrada."""
    if not isinstance(token, str) or not token or len(token) > LONGITUD_MAX:
        return None
    # Fuera del try: un fallo de importación o de configuración no debe volverse «sin sesión» en silencio.
    Sesion = _tipos()[1]
    _firma()
    from rest_framework_simplejwt.exceptions import TokenError
    try:
        sesion = Sesion(token, ahora=_ahora(ahora))
        jti, sub = sesion["jti"], sesion["sub"]
    except (TokenError, ValueError, TypeError, OverflowError, OSError):
        # Firma, algoritmo, `exp`, tipo o claims faltantes (TokenError); texto con sustitutos (ValueError);
        # `exp` no numérico (TypeError) o fuera de rango (OverflowError, OSError en Windows).
        return None
    if not (isinstance(jti, str) and 0 < len(jti) <= 64 and isinstance(sub, str) and sub):
        return None
    return jti
