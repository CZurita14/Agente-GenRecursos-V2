"""Encolado e historial privados. Ninguna llamada al modelo se realiza en HTTP.

Va por el ORM de Django: cada operación es un `transaction.atomic()` (`acceso_orm`, con `lock_timeout` de 2 s,
el FOR SHARE de la asignatura y la relectura del permiso de edición), como antes `ServicioRecursos._acceso`
sobre el puente.
"""
from datetime import timedelta

from django.db import connection
from django.db.models import F

from app.errores import ErrorDominio

from app.asignaturas.servicio import acceso_orm, como_fila
from app.cola.trabajos import Ambito, encolar
from app.herramientas.sin_ia import HERRAMIENTAS_SIN_IA
from app.nucleo.expresiones import Ahora
from app.recursos.servicio import _contexto, _recurso, _restriccion
from app.silabo.modelo import SilaboUTI

_ACTIVOS = ('en_cola', 'en_espera', 'generando', 'verificando', 'revisando')
SIN_COMPLETAR = 'No se pudo completar el pedido. Puedes volver a intentarlo.'


def publico(f):
    return {k: f[k] for k in ('id','orden','mensaje','estado','respuesta','recurso_id','revision_resultado','trabajos','creado')}


def _pedidos():
    """select p.*, t.estado estado_trabajo from chat_pedido p join trabajo t on t.id=p.trabajo_id.

    `trabajo_id` admite NULL: el filtro deja fuera esas filas, como el INNER JOIN (la FK garantiza el resto).
    """
    from app.nucleo.models import ChatPedido
    return ChatPedido.objects.filter(trabajo__isnull=False).annotate(estado_trabajo=F('trabajo__estado'))


def _historial(aid, usuario, limite, antes):
    """… where p.asignatura_id=%s and p.usuario=%s and (%s::bigint is null or orden<%s) order by orden desc limit %s."""
    qs = _pedidos().filter(asignatura_id=aid, usuario=usuario)
    if antes is not None:
        qs = qs.filter(orden__lt=antes)
    return list(qs.order_by('-orden').values()[:limite])


def _pedido(aid, usuario, pedido):
    """… where p.id=%s and p.asignatura_id=%s and p.usuario=%s."""
    return next(iter(_pedidos().filter(id=pedido, asignatura_id=aid, usuario=usuario).values()), None)


def _pendientes(usuario) -> int:
    """select count(*) n from chat_pedido p join trabajo t on t.id=p.trabajo_id where p.usuario=%s and t.estado in (…)."""
    from app.nucleo.models import ChatPedido
    return ChatPedido.objects.filter(usuario=usuario, trabajo__estado__in=_ACTIVOS).count()


def _recientes(usuario) -> int:
    """select count(*) n from chat_pedido where usuario=%s and creado > now()-interval '1 hour'."""
    from app.nucleo.models import ChatPedido
    return ChatPedido.objects.filter(usuario=usuario, creado__gt=Ahora() - timedelta(hours=1)).count()


class ServicioChat:
    # `recursos` se conserva por la firma que usan FastAPI y las vistas; el chat ya no pide su `_acceso`.
    def __init__(self, recursos):
        self.recursos = recursos

    def enviar(self, aid, usuario, peticion_id, mensaje, recurso_id=None, revision=None, accion=None):
        from app.nucleo.models import ChatPedido
        if not mensaje.strip() or len(mensaje) > 2000 or ((recurso_id is None) != (revision is None)):
            raise ErrorDominio(422, 'Pedido de ajustes no válido')
        with acceso_orm(aid, usuario, editar=True) as (a, _):
            # Serializa cuotas y deduplicación de este usuario incluso entre asignaturas.
            with connection.cursor() as cur:
                cur.execute('select pg_advisory_xact_lock(hashtextextended(%s, 4242))', (usuario,))
            # select * from chat_pedido where asignatura_id=%s and usuario=%s and peticion_id=%s
            previo = next(iter(ChatPedido.objects.filter(asignatura_id=aid, usuario=usuario, peticion_id=peticion_id)
                               .values()), None)
            if previo:
                if (previo['mensaje'], previo['recurso_id'], previo['revision'], previo['entrada_accion']) != (mensaje, recurso_id, revision, accion):
                    raise ErrorDominio(409, 'Este identificador ya corresponde a otro pedido')
                return publico(previo)
            if _pendientes(usuario) >= 3:
                raise ErrorDominio(429, 'Espera a que terminen tus ajustes pendientes', reintentar=30)
            if _recientes(usuario) >= 30:
                raise ErrorDominio(429, 'Límite de ajustes alcanzado', reintentar=60)
            if recurso_id:
                r = _recurso(aid, recurso_id)
                if r['revision'] != revision:
                    raise ErrorDominio(409, 'El recurso cambió; recárgalo antes de ajustar')
                if r['herramienta'] in HERRAMIENTAS_SIN_IA:
                    raise ErrorDominio(422, 'Esta herramienta reproduce el sílabo y no se ajusta con IA')
                _contexto(r, a)
                tipo = 'asignatura' if r['ambito_id'] == 'asignatura' else ('clase' if '-S' in r['ambito_id'] else 'momento')
                if motivo := _restriccion(SilaboUTI.model_validate(r['snapshot']['silabo']), tipo, r['ambito_id']):
                    raise ErrorDominio(422, motivo)
                if motivo := _restriccion(SilaboUTI.model_validate(a['silabo']), tipo, r['ambito_id']):
                    raise ErrorDominio(422, motivo)
            # insert into chat_pedido (…) values (…) returning *: las columnas con DEFAULT (id, orden, estado,
            # trabajos, creado, uso_mejora) vuelven por RETURNING, así que `como_fila` es la fila de `returning *`.
            # Un `None` en un JSONField es NULL de SQL, no el `null` de JSON.
            fila = como_fila(ChatPedido.objects.create(
                asignatura_id=aid, usuario=usuario, peticion_id=peticion_id, mensaje=mensaje, recurso_id=recurso_id,
                revision=revision, accion=accion if accion else None, entrada_accion=accion if accion else None,
                silabo=a['silabo']))
            tid = encolar(asignatura_id=aid, agente=a['agente'], ambito=Ambito('asignatura','asignatura'),
                          herramienta='chat', tipo='chat', parametros={'pedido_id': str(fila['id'])})
            ChatPedido.objects.filter(id=fila['id']).update(trabajo_id=tid)
            return publico(fila)

    def regenerar(self, aid, usuario, rid, item, peticion_id, revision, motivo):
        """Ajuste con IA de una pregunta: el ítem debe existir en el recurso (404) y se encola como pedido."""
        with acceso_orm(aid, usuario, editar=True):
            r = _recurso(aid, rid)
            if not isinstance(r['contenido'], list) or not any(i.get('item_id') == item for i in r['contenido']):
                raise ErrorDominio(404, 'Pregunta inexistente')
        accion = {'accion':'ajustar_recurso','mensaje_al_docente':'Ajuste de la pregunta solicitado.',
                  'recurso_id':str(rid),'items':[item],'rutas':[],'instrucciones':motivo}
        return self.enviar(aid, usuario, peticion_id, motivo, rid, revision, accion)

    def listar(self, aid, usuario, limite=20, antes=None):
        with acceso_orm(aid, usuario, editar=True):
            filas = _historial(aid, usuario, limite + 1, antes)
            return {'pedidos': [self._estado(f) for f in filas[:limite]],
                    'siguiente': filas[limite-1]['orden'] if len(filas)>limite else None}

    @staticmethod
    def _estado(f):
        resultado = publico(f)
        if f['estado'] in ('en_cola','procesando') and f['estado_trabajo'] == 'error':
            resultado.update(estado='error', respuesta=SIN_COMPLETAR)
        return resultado

    def obtener(self, aid, usuario, pedido):
        with acceso_orm(aid, usuario, editar=True):
            fila = _pedido(aid, usuario, pedido)
            if not fila:
                raise ErrorDominio(404, 'Pedido inexistente')
            return self._estado(fila)
