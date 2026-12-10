"""Modelos Pydantic de entrada de la API HTTP, compartidos por FastAPI (`app/api/*.py`) y las vistas de Django.

Se movieron sin cambios desde los routers de FastAPI: los mismos campos, límites y `extra`. Cada entrega de la
Tarea 10 agrega aquí los de su router. Este módulo no importa FastAPI ni Django.
"""
from pydantic import BaseModel, Field

# --- auth (app/api/auth.py) -----------------------------------------------------------------------


class Ingreso(BaseModel):
    usuario: str = Field(min_length=1, max_length=128)
    clave: str = Field(min_length=1, max_length=256)

    def __repr__(self):  # La clave no debe aparecer en trazas ni en mensajes de error.
        return "Ingreso(...)"


class AccesoPrueba(BaseModel):
    correo: str | None = Field(default=None, max_length=254)  # Sin correo: cuenta de invitado compartida.
