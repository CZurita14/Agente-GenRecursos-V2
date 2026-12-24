"""CORS con las mismas cabeceras que el `CORSMiddleware` de Starlette, que son las que fija el contrato HTTP.

Por qué no basta `corsheaders` tal cual: el contrato congela las respuestas de Starlette y `corsheaders`
difiere en varias (el preflight vacío en lugar de `OK`, sin 400 para un origen ajeno, `Vary: origin` en
minúsculas, otra lista de `Access-Control-Allow-Headers` y otro `max-age`). `Cors` hereda de su middleware
(sigue en `MIDDLEWARE` y en `INSTALLED_APPS`) y solo reemplaza esas dos decisiones.

El origen permitido es `config.api_origen` del contenedor (la misma variable `API_ORIGEN` de la que sale
`CORS_ALLOWED_ORIGINS` en los settings), el mismo con el que `ControlAcceso` valida el `Origin`.
`LimiteJSON`, que corre antes de Django, usa `cabeceras_simples` para sus 400, 408, 413 y 429.
"""
from __future__ import annotations

from corsheaders.middleware import CorsMiddleware
from django.http import HttpResponse

from app.web import contenedor

METODOS = ("GET", "POST", "PUT", "DELETE")
# Los de la lista segura de CORS más `Content-Type`, ordenados (así los arma Starlette).
CABECERAS_PERMITIDAS = ("Accept", "Accept-Language", "Content-Language", "Content-Type")
MAX_AGE = 600
VARY_PREFLIGHT = ("Origin, Access-Control-Request-Method, Access-Control-Request-Headers, "
                  "Access-Control-Request-Private-Network")


def cabeceras_simples(origen: str | None, permitido: str, vary: str | None = None) -> list[tuple[str, str]]:
    """Cabeceras que Starlette agrega a una respuesta que no es preflight.

    Con `Origin`, siempre `Access-Control-Allow-Credentials: true`; si coincide con el permitido, además
    `Access-Control-Allow-Origin`. `Vary: Origin` se agrega siempre (a continuación del `Vary` que hubiera).
    """
    salida = []
    if origen is not None:
        salida.append(("Access-Control-Allow-Credentials", "true"))
        if origen == permitido:
            salida.append(("Access-Control-Allow-Origin", origen))
    salida.append(("Vary", f"{vary}, Origin" if vary else "Origin"))
    return salida


def respuesta_preflight(origen: str, permitido: str, metodo: str, cabeceras: str | None,
                        red_privada: str | None) -> HttpResponse:
    encabezados = {"Vary": VARY_PREFLIGHT, "Access-Control-Allow-Methods": ", ".join(METODOS),
                   "Access-Control-Max-Age": str(MAX_AGE),
                   "Access-Control-Allow-Headers": ", ".join(CABECERAS_PERMITIDAS),
                   "Access-Control-Allow-Credentials": "true"}
    fallas = []
    if origen == permitido:
        encabezados["Access-Control-Allow-Origin"] = origen
    else:
        fallas.append("origin")
    if metodo not in METODOS:
        fallas.append("method")
    if cabeceras is not None:
        validas = {c.lower() for c in CABECERAS_PERMITIDAS}
        if any(c.strip() not in validas for c in cabeceras.lower().split(",")):
            fallas.append("headers")
    if red_privada is not None:
        fallas.append("private-network")
    texto, estado = ("Disallowed CORS " + ", ".join(fallas), 400) if fallas else ("OK", 200)
    respuesta = HttpResponse(texto, status=estado, content_type="text/plain; charset=utf-8")
    # Explícita: el preflight vuelve antes de CommonMiddleware, que es quien la agrega a las demás respuestas.
    encabezados["Content-Length"] = str(len(respuesta.content))
    for nombre, valor in encabezados.items():
        respuesta[nombre] = valor
    return respuesta


class Cors(CorsMiddleware):
    """`corsheaders` con las decisiones de Starlette (ver el docstring del módulo)."""

    def check_preflight(self, request):
        origen = request.headers.get("origin")
        request._cors_preflight = (origen is not None and request.method == "OPTIONS"
                                   and "access-control-request-method" in request.headers)
        if not request._cors_preflight:
            return None
        return respuesta_preflight(origen, contenedor.obtener().config.api_origen,
                                   request.headers["access-control-request-method"],
                                   request.headers.get("access-control-request-headers"),
                                   request.headers.get("access-control-request-private-network"))

    def add_response_headers(self, request, response):
        if getattr(request, "_cors_preflight", False):
            return response  # El preflight ya lleva sus cabeceras completas.
        if response.status_code == 204 and response.has_header("Content-Length"):
            # Como Starlette, un 204 va sin `Content-Length` (lo agregó `CommonMiddleware`, que corre por dentro).
            del response["Content-Length"]
        vary = response.get("Vary")
        for nombre, valor in cabeceras_simples(request.headers.get("origin"), contenedor.obtener().config.api_origen, vary):
            response[nombre] = valor
        return response
