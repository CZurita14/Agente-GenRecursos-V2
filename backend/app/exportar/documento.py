"""Documentos estáticos sin recursos externos ni interpretación de HTML recibido."""
from io import BytesIO
from pathlib import Path
import re
from threading import Lock
from xml.sax.saxutils import escape

from app.exportar.html import NOMBRES, PIE
from app.exportar.presentacion import es_quiz, legibles, nombre_ambito, presentar, sin_respuestas


class FormulaInvalida(ValueError):
    pass


_lock = Lock()  # Matplotlib y el registro de fuentes no son reentrantes.
_matematica = re.compile(r'(\$\$.*?\$\$|\$[^$\n]+\$|\\\(.*?\\\)|\\\[.*?\\\])', re.S)


def _fragmentos(texto):
    for parte in _matematica.split(str(texto)):
        if not parte:
            continue
        if _matematica.fullmatch(parte):
            expr = parte[2:-2] if parte.startswith(('$$', '\\(', '\\[')) else parte[1:-1]
            if len(expr) > 500 or expr.count('{') > 40 or re.search(r'\\(?:input|include|href|url|write|def)\b', expr):
                raise FormulaInvalida('Fórmula no admitida')
            try:
                from matplotlib.mathtext import math_to_image
                from matplotlib import rc_context
                from PIL import Image
                salida = BytesIO()
                with _lock, rc_context({'text.usetex': False}):
                    math_to_image('$' + expr + '$', salida, dpi=130, format='png')
                salida.seek(0)
                with Image.open(salida) as im:
                    ancho, alto = im.size
                if ancho > 4000 or alto > 1500:
                    raise FormulaInvalida('Fórmula demasiado grande')
                salida.seek(0)
                yield salida, (ancho, alto)
            except FormulaInvalida:
                raise
            except (ValueError, RuntimeError, RecursionError):
                raise FormulaInvalida('No se pudo representar una fórmula') from None
        else:
            yield parte, None


def bloques_documento(recurso, contexto, docente=False):
    """Los bloques del documento con nombres completos en lugar de códigos."""
    for bloque in _bloques_documento(recurso, contexto, docente):
        yield legibles(bloque)


def _bloques_documento(recurso, contexto, docente):
    """Proyección explícita: nunca exportar evidencia o razonamiento interno."""
    nombre = NOMBRES.get(recurso['herramienta'], recurso['herramienta'])
    yield {'tipo': 'texto', 'titulo': f'Respuestas: {nombre} (solo para el docente)' if docente else nombre,
           'texto': contexto.asignatura if contexto.momento_titulo == contexto.asignatura
           else contexto.asignatura + ' · ' + contexto.momento_titulo}
    contenido = recurso['contenido']
    if es_quiz(contenido) and docente:
        for n, item in enumerate(contenido, 1):
            o = item['opciones'][item['correcta']]
            yield {'tipo': 'grupo', 'titulo': '', 'mantener': True, 'bloques': [
                {'tipo': 'texto', 'titulo': f'Pregunta {n}', 'texto': item['pregunta']},
                {'tipo': 'texto', 'titulo': f'Respuesta correcta: {chr(65+item["correcta"])}',
                 'texto': o['texto'] + '\n' + o.get('justificacion', '')}]}
    elif es_quiz(contenido):
        for n, item in enumerate(contenido, 1):
            yield {'tipo': 'grupo', 'titulo': '', 'mantener': True, 'bloques': [
                {'tipo': 'texto', 'titulo': f'Pregunta {n}', 'texto': item.get('contexto', '') + '\n' + item['pregunta']},
                {'tipo': 'lista', 'titulo': '', 'items': [f'{chr(65+k)}) {o["texto"]}' for k, o in enumerate(item['opciones'])]}]}
    else:
        bloques = presentar(recurso['herramienta'], contenido)
        yield from (bloques if docente else [sin_respuestas(b) for b in bloques])
    yield {'tipo': 'texto', 'titulo': 'Datos del recurso', 'texto':
           f'{contexto.asignatura} · {nombre_ambito(contexto.clase_id)} · {contexto.fecha:%d/%m/%Y}\n'
           + 'Resultados de aprendizaje: ' + '; '.join(f'{r.id}: {r.texto}' for r in contexto.ra)
           + '\nPolítica de IA: ' + (contexto.politica_ia or 'No indicada en el sílabo') + '\n' + PIE}


def exportar_documento(recurso, contexto, formato, docente=False):
    if formato not in ('pdf', 'docx'):
        raise ValueError('Formato no soportado')
    bloques = list(bloques_documento(recurso, contexto, docente))
    if formato == 'docx':
        from app.exportar.word import exportar_word
        return exportar_word(bloques, contexto, recurso['herramienta'], docente, _fragmentos)
    return _pdf(bloques)


_MORADO, _LINEA, _FONDO = '#3a1467', '#e2d9ee', '#f4f0f9'  # Los del HTML institucional.
_ANCHO_PDF, _ALTO_FILA = 495, 640  # Útiles en A4: con márgenes de 50 pt y descontando la cabecera de la tabla.


def _anchos(filas, fuente, tam, total=_ANCHO_PDF):
    """Cada columna recibe al menos su palabra más larga; el resto se reparte según cuánto texto tiene."""
    from reportlab.pdfbase.pdfmetrics import stringWidth
    columnas = list(zip(*filas))
    minimos = [min(total / 2, 14 + max((stringWidth(p, fuente, tam) for x in c for p in str(x).split()), default=0)) for c in columnas]
    if sum(minimos) >= total:
        return [m * total / sum(minimos) for m in minimos]
    pesos = [max(len(str(x)) for x in c) ** .5 + 1 for c in columnas]
    return [m + (total - sum(minimos)) * p / sum(pesos) for m, p in zip(minimos, pesos)]


def _pdf(bloques):
    from matplotlib import get_data_path
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.lib.pagesizes import A4
    from reportlab.platypus import SimpleDocTemplate, Paragraph, Image, Table, TableStyle, PageBreak, KeepTogether
    with _lock:
        if 'Recurso' not in pdfmetrics.getRegisteredFontNames():
            pdfmetrics.registerFont(TTFont('Recurso', str(Path(get_data_path()) / 'fonts/ttf/DejaVuSans.ttf')))
            pdfmetrics.registerFont(TTFont('Recurso-Negrita', str(Path(get_data_path()) / 'fonts/ttf/DejaVuSans-Bold.ttf')))
    estilos = getSampleStyleSheet()
    for estilo in estilos.byName.values():
        estilo.fontName = 'Recurso'
    estilos['BodyText'].fontSize, estilos['BodyText'].leading = 9.5, 14
    for n, tam in ((1, 13), (2, 11.5), (3, 10.5)):
        e = estilos[f'Heading{n}']
        e.fontName, e.fontSize, e.leading, e.textColor = 'Recurso-Negrita', tam, tam * 1.3, _MORADO
        e.spaceBefore, e.spaceAfter, e.keepWithNext = 12, 4, 1
    estilos.add(ParagraphStyle('Portada', parent=estilos['Heading1'], fontSize=18, leading=23, spaceBefore=0))
    for nombre, tam in (('Celda', 8.5), ('CeldaChica', 7)):
        estilos.add(ParagraphStyle(nombre, parent=estilos['BodyText'], fontSize=tam, leading=tam * 1.35, spaceBefore=0))
        estilos.add(ParagraphStyle(nombre + 'Titulo', parent=estilos[nombre], fontName='Recurso-Negrita', textColor='#ffffff'))
    historia = []
    def texto(valor, estilo='BodyText', ancho=_ANCHO_PDF):
        partes = []
        for parte, tam in _fragmentos(valor):
            if tam:
                escala = min(1, ancho/(tam[0]*72/130))
                partes.append(Image(parte, width=tam[0]*72/130*escala, height=tam[1]*72/130*escala))
            else:
                partes.append(Paragraph(escape(parte).replace('\n', '<br/>'), estilos[estilo]))
        return partes or [Paragraph('', estilos[estilo])]
    def bloque(b, nivel=1):
        if b['tipo'] == 'salto':
            historia.append(PageBreak())
            return
        if b.get('titulo'):
            historia.extend(texto(b['titulo'], f'Heading{min(nivel, 3)}' if historia else 'Portada'))
        if b['tipo'] == 'imagen':
            b = {'tipo': 'texto', 'titulo': '', 'texto': b['credito']}
        if b['tipo'] == 'texto':
            historia.extend(texto(b['texto']))
        elif b['tipo'] == 'lista':
            for i, x in enumerate(b['items'], 1):
                historia.extend(texto((f'{i}. ' if b.get('numerada') else '• ') + x))
        elif b['tipo'] == 'tabla':
            celda = 'CeldaChica' if len(b['columnas']) > 5 else 'Celda'  # Rúbrica de 5 niveles.
            crudas = [b['columnas'], *b['filas']]
            anchos = _anchos(crudas, 'Recurso-Negrita', estilos[celda].fontSize)
            filas = [[texto(x, celda + ('' if n else 'Titulo'), a - 12) for x, a in zip(f, anchos)] for n, f in enumerate(crudas)]
            t = Table(filas, colWidths=anchos, repeatRows=1)
            t.wrap(_ANCHO_PDF, _ALTO_FILA)
            # Las filas pasan enteras a la página siguiente; solo se parte la que no cabe en ninguna.
            t = Table(filas, colWidths=anchos, repeatRows=1, splitInRow=int(max(t._rowHeights) > _ALTO_FILA))
            t.setStyle(TableStyle([('GRID', (0,0), (-1,-1), .5, _LINEA), ('VALIGN', (0,0), (-1,-1), 'TOP'),
                                   ('BACKGROUND', (0,0), (-1,0), _MORADO), ('BACKGROUND', (0,1), (0,-1), _FONDO)]))
            historia.append(t)
        elif b['tipo'] == 'grupo':
            inicio = len(historia)
            for hijo in b['bloques']:
                bloque(hijo, nivel+1)
            if b.get('mantener'):
                grupo = historia[inicio:]
                historia[inicio:] = [KeepTogether(grupo)]
    for b in bloques:
        bloque(b)
    salida = BytesIO()
    def pagina(lienzo, doc):
        lienzo.saveState()
        lienzo.setFillColor(_MORADO)
        lienzo.rect(0, A4[1] - 8, A4[0], 8, stroke=0, fill=1)
        lienzo.setFont('Recurso', 8)
        lienzo.drawRightString(A4[0] - 50, 28, f'Página {doc.page}')
        lienzo.restoreState()
    SimpleDocTemplate(salida, pagesize=A4, leftMargin=44, rightMargin=44, topMargin=44, bottomMargin=50).build(
        historia, onFirstPage=pagina, onLaterPages=pagina)
    return salida.getvalue()
