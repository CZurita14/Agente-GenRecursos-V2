"""Errores de dominio independientes del framework web."""


class ErrorDominio(Exception):
    """Error con código HTTP, mensaje para el usuario y reintento opcional (segundos)."""

    def __init__(self, codigo: int, mensaje: str, reintentar: int | None = None):
        super().__init__(mensaje)
        self.codigo = codigo
        self.mensaje = mensaje
        self.reintentar = reintentar
