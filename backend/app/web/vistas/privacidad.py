"""`GET /privacidad`: vista autenticada del borrador técnico; no lo presenta como aviso aprobado."""
from __future__ import annotations

from rest_framework.response import Response
from rest_framework.views import APIView

from app.config import RAIZ


class Privacidad(APIView):
    http_method_names = ["get"]

    def get(self, request):
        return Response({"estado": "borrador", "version": "2026-11-10",
                         "texto": (RAIZ / "docs/privacidad-borrador.md").read_text(encoding="utf-8")})
