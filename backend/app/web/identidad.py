"""Quién llama, en Django: la IP de las cuotas y el token del Monitor de Agentes.

`ip_cliente_django` (ControlAcceso) e `ip_de_scope` (LimiteJSON, en ASGI) aplican la misma regla que
`app.control.identidad.ip_cliente`: la IP del transporte, o la de `X-Forwarded-For` solo si el salto directo
es un proxy confiable (`PROXIES_CONFIABLES`). Ninguna confía en `X-Real-IP` ni en otras cabeceras.

Diferencia con Starlette, a propósito: con varias cabeceras `X-Forwarded-For`, Django las une con comas (y
`ip_de_scope` también); Starlette tomaba solo la primera, que puede ser la que escribió el cliente.
"""
from __future__ import annotations

import hashlib
import hmac

from app.control.identidad import ip_de
from app.errores import ErrorDominio


def ip_cliente_django(request, proxies) -> str:
    return ip_de(request.META.get("REMOTE_ADDR"), request.META.get("HTTP_X_FORWARDED_FOR", ""), proxies)


def ip_de_scope(scope, proxies) -> str:
    cliente = scope.get("client")
    xff = ",".join(v.decode("latin-1") for k, v in scope.get("headers", []) if k.lower() == b"x-forwarded-for")
    return ip_de(cliente[0] if cliente else None, xff, proxies)


def autorizar_monitor(request, config) -> str:
    """`/v1/*`: `Authorization: Bearer <token>` cuyo SHA-256 es `MONITOR_TOKEN_HASH`. Devuelve el id del agente.

    Mismos mensajes que FastAPI: 503 sin token configurado y 401 ante cualquier otra cosa (sin esquema
    Bearer, token vacío o distinto). La sesión de los docentes no sirve aquí.
    """
    if config.monitor_token_hash is None:
        raise ErrorDominio(503, "El acceso del monitor no está configurado")
    esquema, _, token = request.headers.get("authorization", "").partition(" ")
    calculado = hashlib.sha256(token.strip().encode()).hexdigest()
    if esquema.lower() != "bearer" or not token.strip() or not hmac.compare_digest(
            calculado, config.monitor_token_hash.get_secret_value().strip().lower()):
        raise ErrorDominio(401, "Token del monitor inválido")
    return config.monitor_agent_id
