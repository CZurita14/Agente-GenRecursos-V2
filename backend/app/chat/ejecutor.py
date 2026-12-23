"""Despacho de pedidos privados con fencing y publicación atómica de ajustes.

Va por el ORM en el hilo del worker. Cada `atomic()` mezcla el permiso y el recurso (`exigir_acceso`, `_recurso`,
`_generar_sin_ia`) con la cola (`renovar_lease`, `terminar`, `crear_trabajos`): se confirma entero o nada. No hay
ninguna transacción abierta mientras responde el modelo, y el permiso se espera sin `lock_timeout`, como siempre.
"""
from django.db import transaction

from app.errores import ErrorDominio

from app.agentes.coordinador import LeasePerdido, _ClienteConLease
from app.agentes.orquestador import crear_trabajos, SolicitudGeneracion
from app.agentes.workers.definiciones import DEFINICIONES
from app.asignaturas.servicio import como_fila, exigir_acceso
from app.cola.trabajos import Ambito, renovar_lease, terminar, registrar_avance
from app.herramientas.sin_ia import HERRAMIENTAS_SIN_IA
from app.nucleo.expresiones import RelojActual
from app.recursos.servicio import _contexto, _generar_sin_ia, _recurso, _restriccion
from app.silabo.modelo import SilaboUTI


def _seleccion(p):
    asignatura, _ = exigir_acceso(p['asignatura_id'], p['usuario'], editar=True)
    a = como_fila(asignatura)
    r = None
    if p['recurso_id']:
        r = _recurso(p['asignatura_id'], p['recurso_id'], editar=True)
        if r['revision'] != p['revision']:
            raise ErrorDominio(409, 'El recurso cambió durante el ajuste. No se sobrescribieron los cambios.')
        if r['herramienta'] in HERRAMIENTAS_SIN_IA:
            raise ErrorDominio(422, 'Esta herramienta reproduce el sílabo')
        tipo = 'asignatura' if r['ambito_id']=='asignatura' else ('clase' if '-S' in r['ambito_id'] else 'momento')
        for datos in (a['silabo'], r['snapshot']['silabo']):
            if _restriccion(SilaboUTI.model_validate(datos), tipo, r['ambito_id']):
                raise ErrorDominio(422, 'La política de IA no permite este ajuste')
    return a, r


def procesar_chat(trabajo, cliente, perfiles, worker_id, lease_s):
    from app.chat.interprete import interpretar, limpiar_texto
    from app.chat.acciones import validar_accion
    from app.chat.ajustes import regenerar, rutas_editables
    from app.nucleo.models import ChatPedido, Recurso, RecursoEdicion, Trabajo
    cerco = dict(worker_id=worker_id, lease_version=trabajo.lease_version)

    def comprobar():
        if not renovar_lease(trabajo.id, worker_id, lease_s, lease_version=trabajo.lease_version):
            raise LeasePerdido()

    def cercar():
        # Se llama dentro de una transacción corta. El lock dura hasta publicar.
        list(Trabajo.objects.select_for_update().filter(id=trabajo.id).values_list('id'))
        comprobar()

    def uso(tokens):
        if not registrar_avance(trabajo.id, tokens=tokens, **cerco):
            raise LeasePerdido()

    cliente = _ClienteConLease(cliente, comprobar, uso)
    p = next(iter(ChatPedido.objects.filter(trabajo_id=trabajo.id, asignatura_id=trabajo.asignatura_id).values()), None)
    if not p:
        raise ValueError('pedido de chat inexistente')
    pedido = ChatPedido.objects.filter(id=p['id'])

    def cerrar(estado, respuesta, *, revision=None, trabajos=None):
        pedido.update(estado=estado, respuesta=respuesta, revision_resultado=revision, trabajos=trabajos or [])
        if not terminar(trabajo.id, 'listo', **cerco):
            raise LeasePerdido()

    try:
        with transaction.atomic():
            cercar()
            if p['estado'] in ('completado','conflicto','error'):
                terminar(trabajo.id, 'listo', **cerco)
                return
            a, r = _seleccion(p)
            pedido.update(estado='procesando')
            historial = list(ChatPedido.objects.filter(asignatura_id=p['asignatura_id'], usuario=p['usuario'],
                                                       orden__lt=p['orden'], estado='completado')
                             .order_by('-orden').values('mensaje', 'respuesta')[:6])
            contexto = {'facultad': trabajo.agente, 'catalogo': [*[{'id':h,'tipo':d.ambito} for h,d in DEFINICIONES.items()],
                        *[{'id':h,'tipo':tipo,'usa_ia':False} for h,tipo in HERRAMIENTAS_SIN_IA.items()]],
                        'ambitos': ['asignatura', *[f'M{m.numero}' for m in SilaboUTI.model_validate(a['silabo']).momentos],
                                    *[s.id for m in SilaboUTI.model_validate(a['silabo']).momentos for s in m.sesiones]]}
            if r:
                contexto['recurso'] = {'id':str(r['id']),'revision':r['revision'],'herramienta':r['herramienta']}
                if isinstance(r['contenido'], list):
                    contexto['recurso']['items'] = [{'numero':i+1,'item_id':x['item_id'],'nivel':x['nivel'],'pregunta':x['pregunta'][:300]} for i,x in enumerate(r['contenido'])]
                else:
                    contexto['recurso']['rutas'] = [list(x) for x in rutas_editables(r)]
            version = p['silabo']
        # No mantener transacciones mientras el modelo procesa.
        accion = (validar_accion(p['accion']) if p['accion'] else interpretar(cliente, mensaje=p['mensaje'],
                  contexto=contexto, historial=[mensaje for fila in reversed(historial) for mensaje in
                      ({'role':'user','content':fila['mensaje']}, {'role':'assistant','content':fila['respuesta'] or ''})],
                  trabajo_id=trabajo.id, asignatura_id=trabajo.asignatura_id))
        datos = accion.model_dump(mode='json')
        if 'instrucciones' in datos:
            datos['instrucciones'] = limpiar_texto(datos['instrucciones'])
        with transaction.atomic():
            cercar()
            _seleccion(p)
            pedido.update(accion=datos)
        if datos['accion'] in ('aclarar','fuera_de_alcance'):
            with transaction.atomic():
                cercar()
                _seleccion(p)
                cerrar('completado', datos['mensaje_al_docente'])
            return
        if datos['accion'] == 'generar':
            with transaction.atomic():
                cercar()
                actual, _ = _seleccion(p)
                if actual['silabo'] != version:
                    raise ErrorDominio(409, 'El sílabo cambió; vuelve a enviar tu pedido')
                ambito = Ambito(**datos['ambito'])
                hs = datos['herramientas']
                if any(h in HERRAMIENTAS_SIN_IA for h in hs):
                    salida = _generar_sin_ia(trabajo.asignatura_id, actual, ambito, hs)
                    ids = [x['id'] for x in salida['trabajos']]
                else:
                    if _restriccion(SilaboUTI.model_validate(actual['silabo']), ambito.tipo, ambito.id):
                        raise ErrorDominio(422, 'La política de IA no permite la generación solicitada')
                    ids = [str(x) for x in crear_trabajos(SolicitudGeneracion(trabajo.asignatura_id, ambito, hs,
                           cantidad=datos['cantidad'], instrucciones=datos['instrucciones']))]
                cerrar('completado', 'Se crearon los trabajos solicitados; revisa su avance.', trabajos=ids)
            return
        if not r or str(datos['recurso_id']) != str(p['recurso_id']):
            raise ErrorDominio(422, 'Selecciona el recurso que deseas ajustar')
        if len(datos['items']) != len(set(datos['items'])):
            raise ErrorDominio(422, 'Selección de preguntas duplicada')
        permitidas = set(rutas_editables(r)) if not isinstance(r['contenido'], list) else set()
        if (not datos['items'] and not datos['rutas']) or any(tuple(x) not in permitidas for x in datos['rutas']):
            raise ErrorDominio(422, 'Selecciona preguntas o textos editables del recurso')
        contenido, verificaciones, revision_ia = regenerar(cliente, recurso=r, contexto=_contexto(r,a),
                       perfil=perfiles[trabajo.agente], accion=datos, trabajo_id=trabajo.id, asignatura_id=trabajo.asignatura_id)
        with transaction.atomic():
            cercar()
            _, actual = _seleccion(p)
            if contenido == actual['contenido']:
                cerrar('completado', 'No se detectaron cambios en el recurso.', revision=actual['revision'])
                return
            revision = actual['revision'] + 1
            # Alertas de la revisión exacta realizada, sin atribuir revisión IA al resto.
            alertas = {k:list(v) for k,v in verificaciones.items()}
            for veredicto in revision_ia.get('veredictos', []):
                if veredicto['revisor'] != 'ok':
                    alertas.setdefault(veredicto['item_id'], []).append(veredicto.get('motivo') or 'El revisor requiere revisión docente.')
            RecursoEdicion.objects.create(
                recurso_id=actual['id'], asignatura_id=trabajo.asignatura_id, usuario=p['usuario'], revision=revision,
                contenido_anterior=actual['contenido'], contenido_nuevo=contenido, estado_anterior=actual['estado'],
                verificaciones=alertas, revision_ia=revision_ia)
            Recurso.objects.filter(id=actual['id'], asignatura_id=trabajo.asignatura_id).update(
                contenido=contenido, revision=revision, estado='requiere_revision', validado_por=None, validado_en=None,
                verificacion_edicion=alertas, actualizado=RelojActual())
            cerrar('completado', 'Ajuste guardado. Revisa las alertas y vuelve a validar el recurso.', revision=revision)
    except ErrorDominio as error:
        with transaction.atomic():
            cercar()
            cerrar('conflicto' if error.codigo==409 else 'error',
                   error.mensaje if error.codigo in (409,422) else 'El permiso de edición ya no está disponible.')
