"""Un sílabo de maestría se reconoce como posgrado en el pedido a la IA, el perfil y el plan de evaluación."""
import json

import pytest

from app.agentes.orquestador import procesar_uno
from app.agentes.mensajes import EstiloFacultad
from app.evaluacion.herramientas import herramientas_de
from app.evaluacion.norma import norma_de
from app.evaluacion.servicio import plan_actividades, sin_rotulo, solicitar_clasificacion
from app.fuentes.searchapi import bibliografia_silabo
from app.llm.cliente import ClienteSimulado
from app.llm.prompts import AVISO_POSGRADO, Sello, construir_prompt
from app.silabo.contexto import contexto_clase
from app.silabo.modelo import SilaboUTI
from app.silabo.nivel import es_posgrado
from tests.prueba_evaluacion_servicio import _asignatura, _ids


@pytest.fixture
def maestria(datos):
    datos["carrera"] = "MAESTRIA EN CIBERSEGURIDAD"
    datos["proyecto_formativo"].update(nivel=1)
    sesion = datos["momentos"][0]["sesiones"][0]
    sesion["docente"].update(texto="Taller guiado de diseño metodológico.", asincronica=None)
    sesion["practico"]["texto"] = "Taller de validación del protocolo con una lista de verificación."
    sesion["autonomo"]["texto"] = "Integrar y revisar el protocolo final. Incorporar retroalimentación."
    return SilaboUTI.model_validate(datos)


@pytest.mark.parametrize("carrera, codigo, esperado", [
    ("MAESTRIA EN CIBERSEGURIDAD", "", True), ("Maestría en Finanzas", "", True), ("Doctorado en Educación", "", True),
    ("CIBERSEGURIDAD", "B26-M-CIBER-1-54901-1766", True), ("INGENIERIA DE SOFTWARE", "B26-SOFT-2-56148-1727", False),
    ("PEDAGOGIA", "B26-PED-ACFD-2-56273-1747", False), ("Medicina", "B26-M-1-11111-1111", False), ("", "", False)])
def test_es_posgrado(carrera, codigo, esperado):
    assert es_posgrado(carrera, codigo) is esperado


def _system(silabo):
    ctx = contexto_clase(silabo, silabo.momentos[0].sesiones[0].id)
    return construir_prompt(sello=Sello(codigo_pf=ctx.codigo_pf, clase_id=ctx.clase_id, fecha=ctx.fecha),
                            instrucciones="Genera.", contexto=ctx,
                            estilo=EstiloFacultad(tipos_de_caso=[], software_habitual=[], vocabulario=""),
                            ya_generado=[], pedido="Uno.", salida_max=500, contar=lambda m: 10)[0]["content"]


def test_la_ia_sabe_que_es_posgrado_y_el_grado_no_cambia(maestria, datos):
    assert AVISO_POSGRADO in _system(maestria)
    assert AVISO_POSGRADO not in _system(SilaboUTI.model_validate({**datos, "carrera": "INGENIERIA DE SOFTWARE"}))


def test_bibliografia_vacia_del_sga_no_es_una_fuente(datos):
    datos["bibliografia"] = {"basica": ["Sin bibliografía básica registrada."],
                             "complementaria": ["Sin bibliografía complementaria registrada.", "Sin bibliografía: ensayo. Pérez (2020)."]}
    assert [b["texto"] for b in bibliografia_silabo(SilaboUTI.model_validate(datos))] == [
        "Sin bibliografía: ensayo. Pérez (2020)."]


def test_avance_de_posgrado_recibe_la_herramienta_de_su_columna():
    de = lambda c, **k: [h["herramienta"] for h in herramientas_de("avance", "M1-S1", columna=c, **k)]  # noqa: E731
    assert [de(c, posgrado=True) for c in ("docente", "practico", "autonomo")] == [
        ["guion_clase"], ["practica_guiada"], ["guia_autonoma"]]
    assert de("autonomo") == ["practica_guiada", "tarjetas", "guion_clase"]


def test_la_prosa_de_posgrado_la_clasifica_la_ia_y_se_completa_lo_que_falte(conn, maestria):
    aid, sid = _asignatura(conn, maestria), maestria.momentos[0].sesiones[0].id
    claves = {f"{sid}/{c}" for c in ("docente", "practico", "autonomo")}
    assert claves <= sin_rotulo(maestria, norma_de(maestria.proyecto_formativo.modalidad)).keys()
    pedidos = []

    def responder(mensajes):
        pedidos.append(str(mensajes))
        return json.dumps({"actividades": [{"id": i, "tipo": "proyecto_final" if i == f"{sid}/autonomo" else "avance"}
                                           for i in _ids(mensajes)]})

    def clasificar():
        assert solicitar_clasificacion(conn, aid, "general", maestria) == "en_curso"
        assert procesar_uno(conn, ClienteSimulado({"clasificador": responder}), {}, "w1", 360) is True
        assert solicitar_clasificacion(conn, aid, "general", maestria) == "lista"

    clasificar()
    assert "programa de POSGRADO" in pedidos[0]
    actividades, estado = plan_actividades(conn, aid, maestria)
    assert estado == "lista" and any(a.tipo == "proyecto_final" and a.sesion == sid for a in actividades)
    # Una lectura guardada con reglas anteriores, a la que le faltan columnas, se vuelve a pedir.
    conn.execute("update clasificacion_silabo set tipos = tipos - %s", (f"{sid}/autonomo",))
    assert plan_actividades(conn, aid, maestria)[1] == "pendiente"
    clasificar()
