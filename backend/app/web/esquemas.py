"""Modelos Pydantic de entrada de la API HTTP, compartidos por FastAPI (`app/api/*.py`) y las vistas de Django.

Se movieron sin cambios desde los routers de FastAPI: los mismos campos, límites y `extra`. Cada entrega de la
Tarea 10 agrega aquí los de su router. Este módulo no importa FastAPI ni Django.
"""
from typing import Annotated, Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StrictInt, StringConstraints, model_validator

# --- auth (app/api/auth.py) -----------------------------------------------------------------------


class Ingreso(BaseModel):
    usuario: str = Field(min_length=1, max_length=128)
    clave: str = Field(min_length=1, max_length=256)

    def __repr__(self):  # La clave no debe aparecer en trazas ni en mensajes de error.
        return "Ingreso(...)"


class AccesoPrueba(BaseModel):
    correo: str | None = Field(default=None, max_length=254)  # Sin correo: cuenta de invitado compartida.


# --- recursos, imágenes y exportar (app/api/recursos.py) ---------------------------------------------


class AmbitoSolicitud(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tipo: Literal["clase", "momento", "asignatura"]
    id: str = Field(min_length=1, max_length=100)


class Generacion(BaseModel):
    model_config = ConfigDict(extra="forbid")
    ambito: AmbitoSolicitud
    herramientas: list[str] = Field(min_length=1, max_length=20)
    cantidad: StrictInt = Field(default=12, ge=1, le=40)
    instrucciones: str = Field(default="", max_length=4000)
    perfil_dificultad: Literal["fundamentacion", "profesional", "avanzado"] | None = None


class Validacion(BaseModel):
    model_config = ConfigDict(extra="forbid")
    revision: StrictInt = Field(ge=0)


class Edicion(BaseModel):
    model_config = ConfigDict(extra="forbid")
    revision: StrictInt = Field(ge=0)
    contenido: list[dict[str, Any]] | dict[str, Any]


# --- momentos, plan de evaluación y descargas (app/api/momentos.py) ----------------------------------


class ContextoMomento(BaseModel):
    model_config = ConfigDict(extra="forbid")
    revision: StrictInt = Field(ge=0)
    texto: str = Field(max_length=8000)


class PesosDocente(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # {"M2-S3/practico/practica_experimental": 7.5, …}: % de cada actividad dentro de su bloque. Solo números
    # finitos (el JSON de Python acepta NaN e Infinity, que esquivarían las comparaciones) y claves acotadas.
    pesos: dict[Annotated[str, StringConstraints(max_length=120)],
                Annotated[float, Field(ge=0, le=100, allow_inf_nan=False)]] = Field(max_length=400)


class Parcial(BaseModel):
    model_config = ConfigDict(extra="forbid")
    bloque: StrictInt = Field(ge=1, le=10)
    momento: StrictInt | None = Field(default=None, ge=1, le=99)


# --- chat y regenerar (app/api/chat.py) ---------------------------------------------------------------


class Pedido(BaseModel):
    model_config = ConfigDict(extra='forbid')
    peticion_id: UUID
    mensaje: str = Field(min_length=1, max_length=2000)
    recurso_id: UUID | None = None
    revision: StrictInt | None = Field(default=None, ge=0)

    @model_validator(mode='after')
    def seleccion(self):
        if (self.recurso_id is None) != (self.revision is None):
            raise ValueError('Recurso y revisión se envían juntos')
        return self


class Regeneracion(BaseModel):
    model_config = ConfigDict(extra='forbid')
    peticion_id: UUID
    revision: StrictInt = Field(ge=0)
    motivo: str = Field(min_length=1, max_length=2000)


# --- cuentas locales (app/api/cuentas.py) ---------------------------------------------------------


class NuevaCuenta(BaseModel):
    correo: str = Field(min_length=3, max_length=254)
    nombre: str = Field(default="", max_length=200)
    clave: str = Field(min_length=1, max_length=256)

    def __repr__(self):
        return "NuevaCuenta(...)"


class Clave(BaseModel):
    clave: str = Field(min_length=1, max_length=256)

    def __repr__(self):
        return "Clave(...)"


class CambioClave(BaseModel):
    actual: str = Field(min_length=1, max_length=256)
    nueva: str = Field(min_length=1, max_length=256)

    def __repr__(self):
        return "CambioClave(...)"


class Estado(BaseModel):
    activa: bool


# --- panel de consumo (app/api/consumo.py) --------------------------------------------------------


class Desbloqueo(BaseModel):
    clave: str = Field(min_length=1, max_length=256)

    def __repr__(self):  # La clave no debe aparecer en trazas ni en mensajes de error.
        return "Desbloqueo(...)"
