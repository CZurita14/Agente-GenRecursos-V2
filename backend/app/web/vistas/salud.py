"""`GET /salud`: estado público del servicio y del modelo; `/salud/vivo` y `/salud/listo` (GET y HEAD): sondas.

Mismo criterio que FastAPI: el modelo configurado debe aparecer en `/models` del servidor de IA y, salvo con
DeepSeek, servir el contexto de 8192 de los prompts. Sin el modelo responde 503 «degradado». La respuesta
nunca lleva la URL ni el nombre del modelo.
"""
from __future__ import annotations

import httpx
from rest_framework.response import Response
from rest_framework.views import APIView

from app.db.crudo import soltar_orm
from app.operacion import preparado
from app.web import contenedor


def _modelo_disponible(servicios) -> bool:
    config = servicios.config
    try:
        with servicios.cliente_ia_sincrono() as cliente:
            r = cliente.get(config.llm_base_url.rstrip("/") + "/models")
            r.raise_for_status()
            datos = r.json()
    except (httpx.HTTPError, ValueError):
        return False
    modelos = datos.get("data", []) if isinstance(datos, dict) else []
    return isinstance(modelos, list) and any(
        isinstance(m, dict) and m.get("id") == config.llm_model
        # vLLM debe servir el contexto de 8192 de los prompts; DeepSeek tiene más.
        and (config.llm_proveedor == "deepseek" or m.get("max_model_len") == 8192) for m in modelos)


class Salud(APIView):
    http_method_names = ["get"]  # Como FastAPI: solo GET (HEAD y OPTIONS dan 405).

    def get(self, request):
        servicios = contenedor.obtener()
        soltar_orm()  # La de la cuota: no se retiene mientras responde el servidor de IA (hasta 5 s).
        disponible = _modelo_disponible(servicios)
        return Response({"estado": "ok" if disponible else "degradado", "ia": disponible,
                         "agentes": sorted(servicios.perfiles)}, status=200 if disponible else 503)


SIN_CACHE = {"Cache-Control": "no-store"}


class Vivo(APIView):
    """Sonda de vida: responde mientras el proceso atienda. Sin cuotas, sesión ni bitácora (`ControlAcceso`)."""
    http_method_names = ["get", "head"]

    def get(self, request):
        return Response({"estado": "ok"}, headers=SIN_CACHE)


class Listo(APIView):
    """Sonda de preparación: perfiles cargados y base con las migraciones aplicadas; si no, 503 «no-listo».

    `preparado` atrapa cualquier fallo (`django.db.Error`, tiempo agotado…) y responde `False`.
    """
    http_method_names = ["get", "head"]

    def get(self, request):
        servicios = contenedor.obtener()
        try:
            perfiles = servicios.perfiles
        except Exception:  # noqa: BLE001 - agentes ilegibles: no está listo, sin detalle
            perfiles = {}
        ok = preparado(servicios.config, perfiles=perfiles)
        return Response({"estado": "ok" if ok else "no-listo"}, status=200 if ok else 503, headers=SIN_CACHE)
