"""Las funciones sueltas de los servicios que recibían `conn` en `99719a9`."""
from psycopg.types.json import Jsonb

from app.errores import ErrorDominio
from app.evaluacion.clasificador import clasificar
from app.evaluacion.ia import clasificar_con_ia
from app.evaluacion.norma import norma_de
from app.evaluacion.servicio import sin_rotulo
from app.fuentes.searchapi import buscar, consultas
from app.herramientas.imagenes import Imagen
from app.herramientas.sin_ia import HERRAMIENTAS_SIN_IA, generar_sin_ia
from app.llm.cliente import ServidorNoDisponible
from app.momentos.contexto import _numero, armar_material
from app.silabo.modelo import SilaboUTI
from app.silabo.nivel import es_posgrado
from tests.datos.sql_99719a9.trabajos import renovar_lease, terminar


def exigir_acceso(conn, aid, correo, *, editar=False):
    """Requiere transacción externa; retiene a la asignatura hasta terminar la operación.

    Una asignatura cuya materia el SGA ya no lista (`activa_sga` falso) se trata como inexistente.
    """
    fila = conn.execute("select * from asignatura where id=%s for share", (aid,)).fetchone()
    if fila is None or not fila["activa_sga"]:
        raise ErrorDominio(404, "Proyecto Formativo inexistente")
    # Nueva sentencia, nueva instantánea READ COMMITTED DESPUÉS de obtener el lock.
    # Un JOIN en la sentencia anterior podía conservar un permiso ya revocado.
    permiso = conn.execute("select rol from asignatura_acceso where asignatura_id=%s and correo=%s",
                           (aid, correo)).fetchone()
    rol = "dueno" if fila["dueno"] == correo else (permiso["rol"] if permiso else None)
    if rol is None or (editar and rol == "lector"):
        raise ErrorDominio(403, "Sin permiso sobre el Proyecto Formativo")
    return fila, rol


def _recurso(conn, aid, rid, *, editar=False):
    fila = conn.execute("select r.*,t.parametros snapshot,(select e.revision_ia from recurso_edicion e where "
                        "e.recurso_id=r.id and e.revision=r.revision) revision_ia from recurso r join trabajo t "
                        "on t.id=r.trabajo_id and t.asignatura_id=r.asignatura_id "
                        "where r.id=%s and r.asignatura_id=%s" + (" for update of r" if editar else ""),
                        (rid, aid)).fetchone()
    if fila is None:
        raise ErrorDominio(404, "Recurso inexistente en este Proyecto Formativo")
    return fila


def _sin_ia(asignatura, ambito, herramientas):
    """Validación y contenidos de las herramientas sin IA (común a las versiones SQL y ORM)."""
    if len(set(herramientas)) != len(herramientas) or any(
            HERRAMIENTAS_SIN_IA.get(h) != ambito.tipo for h in herramientas):
        raise ErrorDominio(422, "Selección de generación no válida")
    silabo = SilaboUTI.model_validate(asignatura["silabo"])
    try:
        contenidos = [generar_sin_ia(h, silabo, ambito.id) for h in herramientas]
    except ValueError:
        raise ErrorDominio(422, "El sílabo no tiene lo necesario para esta herramienta") from None
    parametros = {"silabo": asignatura["silabo"], "version_silabo": asignatura["version_silabo"]}
    evidencia = {"origen": "silabo", "sin_ia": True, "ambito": {"tipo": ambito.tipo, "id": ambito.id}}
    return contenidos, parametros, evidencia


def _generar_sin_ia(conn, aid, asignatura, ambito, herramientas):
    """Al instante y en la transacción del pedido: trabajo ya `listo` + recurso, sin cola ni modelo."""
    contenidos, parametros, evidencia = _sin_ia(asignatura, ambito, herramientas)
    trabajos = []
    for herramienta, contenido in zip(herramientas, contenidos):
        tid = conn.execute(
            "insert into trabajo (asignatura_id,agente,ambito_tipo,ambito_id,herramienta,parametros,estado) "
            "values (%s,%s,%s,%s,%s,%s,'listo') returning id",
            (aid, asignatura["agente"], ambito.tipo, ambito.id, herramienta, Jsonb(parametros))).fetchone()["id"]
        rid = conn.execute(
            "insert into recurso (trabajo_id,asignatura_id,ambito_id,herramienta,version_silabo,contenido,"
            "evidencia,estado) values (%s,%s,%s,%s,%s,%s,%s,'listo') returning id",
            (tid, aid, ambito.id, herramienta, asignatura["version_silabo"], Jsonb(contenido),
             Jsonb(evidencia))).fetchone()["id"]
        trabajos.append({"id": str(tid), "herramienta": herramienta, "estado": "listo", "recurso_id": str(rid)})
    return {"trabajos": trabajos}


def material_momento(conn, asignatura_id, ambito_tipo: str, ambito_id: str, herramienta: str) -> str:
    """Material del momento del ámbito (momento o clase); vacío en el ámbito de asignatura."""
    n = _numero(ambito_tipo, ambito_id)
    if n is None:
        return ""
    fila = conn.execute("select texto from momento_contexto where asignatura_id=%s and momento=%s",
                        (asignatura_id, n)).fetchone()
    guia = None
    if herramienta != "guia_estudio":
        g = conn.execute("select contenido from recurso where asignatura_id=%s and ambito_id=%s and "
                         "herramienta='guia_estudio' and validado_por is not null order by validado_en desc limit 1",
                         (asignatura_id, f"M{n}")).fetchone()
        guia = g["contenido"] if g else None
    return armar_material(fila["texto"] if fila else "", guia)


def fuentes_momento(conn, config, asignatura_id, numero: int, contenidos: list[str], carrera: str,
                    *, bases=("google_scholar",), desde: int | None = None, http=None) -> list[dict]:
    """Fuentes web guardadas del momento; si no hay y SearchAPI está configurado, las busca una vez."""
    fila = conn.execute("select fuentes from fuente_momento where asignatura_id=%s and momento=%s",
                        (asignatura_id, numero)).fetchone()
    if fila is not None:
        return fila["fuentes"]
    if config.searchapi_key is None:
        return []
    pedidos = consultas(contenidos, carrera, config.searchapi_consultas_por_momento, bases=bases, desde=desde)
    if not pedidos:
        return []

    def anotar(motor, consulta, ok, resultados, error, segundos):
        conn.execute("insert into busqueda_web (asignatura_id,momento,motor,consulta,ok,resultados,error,segundos) "
                     "values (%s,%s,%s,%s,%s,%s,%s,%s)",
                     (asignatura_id, numero, motor, consulta[:300], ok, resultados, error, segundos))

    fuentes, gastados, error = buscar(config.searchapi_key.get_secret_value(), config.searchapi_url, pedidos,
                                      verificar_tls=config.llm_tls_estricto, http=http, anotar=anotar)
    if fuentes or not error:
        # Un fallo total no se guarda: el próximo intento vuelve a buscar.
        conn.execute("insert into fuente_momento (asignatura_id,momento,fuentes,consultas,creditos,error) "
                     "values (%s,%s,%s,%s,%s,%s) on conflict (asignatura_id,momento) do nothing",
                     (asignatura_id, numero, Jsonb(fuentes), Jsonb([p["q"] for p in pedidos]), gastados, error))
    return fuentes


def guardar_imagen(conn, imagen: Imagen) -> None:
    conn.execute("insert into imagen (hash,tipo,datos) values (%s,%s,%s) on conflict (hash) do nothing",
                 (imagen.hash, imagen.tipo, imagen.datos))


def procesar_clasificacion(conn, trabajo, cliente, worker_id: str, lease_s: int) -> None:
    """Trabajo del worker: la IA clasifica las columnas sin rótulo y se guarda su tipo."""
    cerco = dict(worker_id=worker_id, lease_version=trabajo.lease_version)
    silabo = SilaboUTI.model_validate(trabajo.parametros["silabo"])
    h = trabajo.parametros["huella"]
    try:
        norma = norma_de(silabo.proyecto_formativo.modalidad)
        items = sin_rotulo(silabo, norma)
        pf = silabo.proyecto_formativo
        tipos = clasificar_con_ia(
            cliente, pf.nombre, pf.modalidad, items, ya_reconocidas=sum(a.evaluable for a in clasificar(silabo, norma)),
            posgrado=es_posgrado(silabo.carrera, pf.codigo),
            trabajo_id=trabajo.id, asignatura_id=trabajo.asignatura_id,
            renovar=lambda: renovar_lease(conn, trabajo.id, worker_id, lease_s, lease_version=trabajo.lease_version))
    except ServidorNoDisponible:
        raise  # El orquestador lo pone en espera y se reintenta; sigue «en_curso».
    except Exception as error:
        conn.execute("update clasificacion_silabo set estado='error', actualizado=now() "
                     "where asignatura_id=%s and huella=%s", (trabajo.asignatura_id, h))
        raise error
    with conn.transaction():
        conn.execute("update clasificacion_silabo set estado='lista', tipos=%s, actualizado=now() "
                     "where asignatura_id=%s and huella=%s", (Jsonb(tipos), trabajo.asignatura_id, h))
        terminar(conn, trabajo.id, "listo", **cerco)
