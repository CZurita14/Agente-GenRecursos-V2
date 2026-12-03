"""Word con el formato institucional (UTI): la misma estructura de tablas y colores que el HTML de Canvas.

Cada sección es una tabla propia: banda con el título y, debajo, su contenido. Reglas para no dejar hojas en blanco:
el contenido siempre puede partirse entre páginas, y solo la banda o el subtítulo queda unido a lo que sigue.
"""
import re
from io import BytesIO

from docx import Document
from docx.enum.table import WD_TABLE_ALIGNMENT
from docx.enum.text import WD_ALIGN_PARAGRAPH, WD_TAB_ALIGNMENT
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Cm, Pt, RGBColor

from app.exportar.html import PIE, PROPOSITO
from app.exportar.presentacion import legible, nombre_ambito

MORADO, NARANJA, TEXTO, SUAVE = "3A1467", "F37121", "252525", "6E5987"
BANDA, CUERPO, CABECERA, LINEA, LINEA_TABLA = "F7F3FB", "FCFAFE", "EEE7F6", "CBD5E0", "D9D0E6"
ANCHO = 17.4  # cm útiles en A4 con márgenes de 1,8.
CASILLAS = {"Logrado", "En proceso", "No logrado", "Sí", "No"}  # Columnas vacías que se marcan a mano.
_CODIGO = re.compile(r"`([^`]+)`")
_BLOQUE_CODIGO = re.compile(r"```[\w+-]*[ \t]*\n(.*?)```", re.S)
_NEGRITA = re.compile(r"\*\*(?=\S)(.+?)(?<=\S)\*\*")
_ORACION = re.compile(r"(?<!\bej\.)(?<!\bal\.)(?<=[.!?])\s+(?=[A-ZÁÉÍÓÚÑ¿¡])")
_ROTULO = re.compile(r"^([^:.$`\[]{3,45}:)(\s.+)$", re.S)
_OPCION = re.compile(r"^([A-Za-z]\))\s+(.+)$", re.S)


def _el(nombre, **atributos):
    e = OxmlElement(nombre)
    for k, v in atributos.items():
        e.set(qn("w:" + k), str(v))
    return e


def _celda(c, fondo, margen, **bordes):
    """Fondo, márgenes internos (arriba, izquierda, abajo, derecha) y bordes (grosor, color) de una celda."""
    pr = c._tc.get_or_add_tcPr()
    lados = ("top", "left", "bottom", "right")
    b, m = _el("w:tcBorders"), _el("w:tcMar")
    for lado in lados:
        if lado in bordes:
            b.append(_el(f"w:{lado}", val="single", sz=bordes[lado][0], space=0, color=bordes[lado][1]))
    for lado, v in zip(lados, margen):
        m.append(_el(f"w:{lado}", w=v, type="dxa"))
    pr.extend([b, _el("w:shd", val="clear", color="auto", fill=fondo), m])


def _tabla(donde, filas, anchos):
    t = donde.add_table(filas, len(anchos))
    t.alignment, t.autofit = WD_TABLE_ALIGNMENT.CENTER, False
    for g, a in zip(t._tbl.tblGrid.findall(qn("w:gridCol")), anchos):
        g.set(qn("w:w"), str(int(a * 567)))
    for f in t.rows:
        for c, a in zip(f.cells, anchos):
            c.width = Cm(a)
    return t


def _entera(fila, repetir=False):
    """La fila no se parte entre páginas; con `repetir`, es cabecera y vuelve a salir en la siguiente."""
    pr = fila._tr.get_or_add_trPr()
    pr.append(_el("w:cantSplit"))
    if repetir:
        pr.append(_el("w:tblHeader"))


def _run(p, texto, tam=None, negrita=False, color=None):
    r = p.add_run(texto)
    r.bold = negrita or None
    if tam:
        r.font.size = Pt(tam)
    if color:
        r.font.color.rgb = RGBColor.from_string(color)
    return r


def parrafos(texto, largo=480):
    """El mismo texto en párrafos legibles, cortado solo entre oraciones (no toca textos con fórmulas)."""
    for linea in str(texto).split("\n"):
        actual = ""
        for o in [linea] if re.search(r"\$|\\[(\[]", linea) else _ORACION.split(linea):
            if actual and len(actual) + len(o) > largo:
                yield actual
                actual = o
            else:
                actual = f"{actual} {o}" if actual else o
        if actual.strip():
            yield actual.rstrip()


def _anchos(cols, filas, tam, total):
    """Cada columna recibe al menos su palabra más larga; el resto se reparte según cuánto texto tiene."""
    minimos, pesos = [], []
    for k, col in enumerate(cols):
        textos = [str(f[k]) for f in filas]
        palabras = [col] if len(col) < 12 else col.split()
        palabras += [p for x in textos for p in x.split()]
        minimos.append(min(total / 2, max(map(len, palabras), default=1) * tam * .0265 + .5))
        pesos.append(max(map(len, textos), default=0) ** .8 + .5)
    libre = total - sum(minimos)
    if libre <= 0:
        return [m * total / sum(minimos) for m in minimos]
    return [m + libre * p / sum(pesos) for m, p in zip(minimos, pesos)]


class _Word:
    def __init__(self, fragmentos):
        self.fragmentos = fragmentos
        self.marcas = 0
        self.libre = None  # Primer párrafo de la celda, que Word crea vacío.
        d = self.d = Document()
        s = d.sections[0]
        s.page_width, s.page_height = Cm(21), Cm(29.7)
        s.left_margin = s.right_margin = Cm(1.8)
        s.top_margin, s.bottom_margin = Cm(1.5), Cm(1.7)
        s.header_distance = s.footer_distance = Cm(0.8)
        for idioma in d.styles.element.iter(qn("w:lang")):
            idioma.set(qn("w:val"), "es-EC")
        for nombre, tam, color in (("Normal", 9.5, TEXTO), ("Heading 1", 17, "FFFFFF"), ("Heading 2", 11.5, MORADO),
                                   ("Heading 3", 10, MORADO)):
            e = d.styles[nombre]
            e.font.size, e.font.color.rgb = Pt(tam), RGBColor.from_string(color)
            fuentes = e.element.get_or_add_rPr().get_or_add_rFonts()
            fuentes.attrib.clear()
            for a in ("ascii", "hAnsi", "cs", "eastAsia"):
                fuentes.set(qn("w:" + a), "Verdana")
            f = e.paragraph_format
            f.space_before = f.space_after = Pt(0)
            if nombre == "Normal":
                f.line_spacing, f.widow_control = 1.2, True
            else:
                e.font.bold, f.keep_with_next = True, True

    # --- Piezas ---

    def separar(self, pt):
        """Word une dos tablas seguidas: entre ellas va un párrafo mínimo."""
        p = self.d.add_paragraph()
        p.paragraph_format.line_spacing = Pt(pt)
        _run(p, "", 1)
        return p

    def parrafo(self, c):
        p, self.libre = self.libre, None
        return p if p is not None else c.add_paragraph()

    def rico(self, p, texto, tam=None, negrita=False, ancho=14.0):
        """Texto con sus fórmulas como imagen y los `comandos` resaltados."""
        for parte, medida in self.fragmentos(texto):
            if medida:
                figura = p.add_run().add_picture(parte, width=Cm(min(medida[0] / 130 * 2.54, ancho)))
                figura._inline.docPr.set("descr", "Fórmula matemática: " + str(texto)[:200])
                continue
            if parte.count("`") % 2:  # Comilla sin cerrar: no se sabe qué es comando.
                parte = parte.replace("`", "")
            for k, x in enumerate(_CODIGO.split(parte)):
                if k % 2:
                    r = _run(p, x, tam, negrita, MORADO)
                    r.font.name = "Consolas"
                    r._r.get_or_add_rPr().append(_el("w:shd", val="clear", color="auto", fill=CABECERA))
                    continue
                for j, y in enumerate(_NEGRITA.split(x)):
                    if y:
                        _run(p, y, tam, negrita or bool(j % 2))

    def banda(self, c, titulo, ancla=None):
        _celda(c, BANDA, (95, 220, 95, 200), top=(8, "E2E8F0"), left=(48, MORADO), bottom=(4, "E4D9F0"), right=(4, LINEA))
        p = c.paragraphs[0]
        p.style = "Heading 2"
        if ancla:
            self.marcas += 1
            p._p.append(_el("w:bookmarkStart", id=self.marcas, name=ancla))
        self.rico(p, titulo)
        if ancla:
            p._p.append(_el("w:bookmarkEnd", id=self.marcas))

    # --- Contenido dentro de una celda ---

    def codigo(self, c, valor):
        """Bloque de código: una línea por párrafo, con su sangría intacta."""
        lineas = valor.rstrip().split("\n")
        for n, x in enumerate(lineas, 1):
            p = self.parrafo(c)
            f = p.paragraph_format
            f.line_spacing, f.space_after = 1.0, Pt(0 if n < len(lineas) else 8)
            sombra = _el("w:shd", val="clear", color="auto", fill=CABECERA)
            p._p.get_or_add_pPr().find(qn("w:spacing")).addprevious(sombra)
            _run(p, x.replace("\t", "    "), 8.5).font.name = "Consolas"

    def texto(self, c, valor):
        for k, x in enumerate(_BLOQUE_CODIGO.split(str(valor))):
            if k % 2:
                self.codigo(c, x)
            elif x.strip():
                self.prosa(c, x)

    def prosa(self, c, valor):
        ps = list(parrafos(valor))
        for n, x in enumerate(ps, 1):
            p = self.parrafo(c)
            p.paragraph_format.space_after = Pt(6 if n < len(ps) else 2)
            self.rico(p, x)

    def lista(self, c, items, numerada):
        for n, x in enumerate(map(str, items), 1):
            p = self.parrafo(c)
            f = p.paragraph_format
            f.left_indent, f.first_line_indent, f.space_after = Cm(.75), Cm(-.75), Pt(4)
            f.tab_stops.add_tab_stop(Cm(.75))
            opcion = None if numerada else _OPCION.match(x)
            if opcion:
                marca, x = opcion.groups()
            else:
                marca = f"{n}." if numerada else "•"
            _run(p, marca + "\t", None, True, MORADO if numerada or opcion else NARANJA)
            rotulo = None if numerada or opcion else _ROTULO.match(x)
            if rotulo:
                _run(p, rotulo[1], None, True)
                x = rotulo[2]
            self.rico(p, x)

    def contenido(self, c, b, ancho=ANCHO - 1):
        if b["tipo"] == "texto":
            self.texto(c, b["texto"])
        elif b["tipo"] == "imagen":
            self.texto(c, b["credito"])
        elif b["tipo"] == "lista":
            self.lista(c, b["items"], b.get("numerada"))
        elif b["tipo"] == "tabla":
            self.datos(c, b, ancho)
            self.libre = c.add_paragraph()  # Una celda de Word debe terminar en párrafo.
        elif b["tipo"] == "grupo":
            for h in b["bloques"]:
                if h.get("titulo"):
                    p = self.parrafo(c)
                    p.style = "Heading 3"
                    # Dentro de una celda, «conservar con el siguiente» arrastraría la fila entera.
                    p.paragraph_format.keep_with_next = False
                    p.paragraph_format.space_before, p.paragraph_format.space_after = Pt(6), Pt(3)
                    self.rico(p, h["titulo"])
                self.contenido(c, h, ancho)

    def datos(self, donde, b, ancho, titulo=None):
        """Tabla de datos. Con `titulo`, la banda y las columnas se repiten si continúa en otra página."""
        cols, filas = [str(x) for x in b["columnas"]], b["filas"]
        if len(cols) > 2 and filas and all(f[-1] == f[0] for f in filas):
            cols, filas = cols[:-1], [f[:-1] for f in filas]  # La última columna solo repetía la primera.
        n, tam, inicio = len(cols), 7.5 if len(cols) > 5 else 8.5, 2 if titulo else 1
        anchos = _anchos(cols, filas, tam, ancho)
        t = _tabla(donde, inicio + len(filas), anchos)
        for k, f in enumerate(t.rows):
            # Las filas pasan enteras a la página siguiente, salvo las muy altas: dejarían un hueco grande.
            alto = 0 if k < inicio else max(len(str(x)) * tam * .019 / (a - .35) for x, a in zip(filas[k - inicio], anchos))
            if alto < 18:
                _entera(f, repetir=k < inicio)
        if titulo:
            self.banda(t.cell(0, 0).merge(t.cell(0, n - 1)), titulo)
        borde = {x: (4, LINEA_TABLA) for x in ("top", "left", "bottom", "right")}
        for c, x in zip(t.rows[inicio - 1].cells, cols):
            _celda(c, CABECERA, (80, 100, 80, 80), **borde)
            c.paragraphs[0].paragraph_format.keep_with_next = True
            _run(c.paragraphs[0], x, tam, True, MORADO)
        casilla = [x in CASILLAS and not any(str(f[k]).strip() for f in filas) for k, x in enumerate(cols)]
        for fila, f in zip(t.rows[inicio:], filas):
            for k, (c, x) in enumerate(zip(fila.cells, f)):
                _celda(c, "FFFFFF" if k else CUERPO, (80, 100, 80, 80), **borde)
                for j, linea in enumerate(["☐"] if casilla[k] else str(x).split("\n")):
                    p = c.add_paragraph() if j else c.paragraphs[0]
                    p.paragraph_format.line_spacing = 1.1
                    if casilla[k]:
                        p.alignment = WD_ALIGN_PARAGRAPH.CENTER
                        _run(p, linea, 12, color=SUAVE)
                    else:
                        self.rico(p, linea, tam, k == 0, anchos[k] - .4)

    # --- Secciones ---

    def seccion(self, titulo, partes, ancla=None, junta=False):
        """Banda y contenido. `partes`: (subtítulo o '', función que escribe en la celda).

        Cada subtítulo va en su propia fila, unida a la de su texto. Con `junta` (una pregunta y sus opciones),
        toda la sección pasa a la página siguiente si no cabe.
        """
        filas = [("banda", titulo)] if titulo else []
        for sub, pintar in partes:
            filas += [("sub", sub)] * bool(sub) + [("cuerpo", pintar)]
        t = _tabla(self.d, len(filas), [ANCHO])
        for n, ((tipo, valor), fila) in enumerate(zip(filas, t.rows)):
            c = fila.cells[0]
            if tipo != "cuerpo" or junta:
                _entera(fila)
            if tipo == "banda":
                self.banda(c, valor, ancla)
                continue
            lados = {"left": (4, LINEA), "right": (4, LINEA)}
            if n == 0:
                lados["top"] = (4, LINEA)
            if n == len(filas) - 1:
                lados["bottom"] = (4, LINEA)
            if tipo == "sub":
                _celda(c, CUERPO, (70, 260, 0, 240), **lados)
                c.paragraphs[0].style = "Heading 3"
                self.rico(c.paragraphs[0], valor)
            else:
                _celda(c, CUERPO, (60 if n > 1 else 110, 260, 80, 240), **lados)
                self.libre = c.paragraphs[0]
                valor(c)
                self.libre = None
                if junta and n < len(filas) - 1:
                    for p in c.paragraphs:
                        p.paragraph_format.keep_with_next = True
        self.separar(6)

    def bloque(self, b, ancla=None):
        if b["tipo"] == "salto":
            self.d.add_page_break()
        elif b["tipo"] == "tabla" and b.get("titulo"):
            self.datos(self.d, b, ANCHO, b["titulo"])
            self.separar(6)
        elif b["tipo"] == "grupo":
            titulo, hijos = b.get("titulo"), b["bloques"]
            if not hijos:
                return
            primero = hijos[0].get("titulo", "")
            if not titulo:  # Pregunta de cuestionario: su número es el título.
                titulo, primero = primero, ""
            elif primero in ("Desarrollo", "Pregunta"):
                primero = ""
            self.seccion(titulo, [(h.get("titulo", "") if k else primero, lambda c, h=h: self.contenido(c, h))
                                  for k, h in enumerate(hijos)], ancla, junta=bool(b.get("mantener")) or titulo.startswith("Pregunta "))
        elif b["tipo"] != "lista" or b["items"]:
            self.seccion(b.get("titulo"), [("", lambda c: self.contenido(c, b))], ancla)

    def portada(self, titulo, momento, datos):
        c = _tabla(self.d, 1, [ANCHO]).cell(0, 0)
        _celda(c, MORADO, (260, 300, 240, 300), bottom=(40, NARANJA))
        c.paragraphs[0].style = "Heading 1"
        self.rico(c.paragraphs[0], titulo)
        p = c.add_paragraph()
        p.paragraph_format.space_before = Pt(5)
        _run(p, momento, color="E4D9F0")
        self.separar(1)
        fila = _tabla(self.d, 1, [ANCHO * .5, ANCHO * .3, ANCHO * .2]).rows[0]
        for c, (k, v) in zip(fila.cells, datos):
            _celda(c, "FFFFFF", (90, 160, 90, 120), **{x: (4, LINEA) for x in ("top", "left", "bottom", "right")})
            _run(c.paragraphs[0], k.upper(), 7, True, SUAVE)
            _run(c.add_paragraph(), v, 9, True, MORADO)
        self.separar(8)

    def pie(self, texto):
        p = self.d.sections[0].footer.paragraphs[0]
        p.style = "Normal"
        p.paragraph_format.tab_stops.add_tab_stop(Cm(ANCHO), WD_TAB_ALIGNMENT.RIGHT)
        borde = _el("w:pBdr")
        borde.append(_el("w:top", val="single", sz=6, space=5, color=NARANJA))
        p._p.pPr.find(qn("w:tabs")).addprevious(borde)
        _run(p, texto + "\tPágina ", 8, color=SUAVE)
        for campo, despues in (("PAGE", " de "), ("NUMPAGES", "")):
            for tipo in ("begin", "", "separate", "1", "end"):
                r = _run(p, "", 8, color=SUAVE)
                if tipo == "1":
                    r.text = "1"
                elif tipo:
                    r._r.append(_el("w:fldChar", fldCharType=tipo))
                else:
                    orden = _el("w:instrText")
                    orden.text = campo
                    r._r.append(orden)
            _run(p, despues, 8, color=SUAVE)

    def indice(self, c, temas):
        for ancla, titulo in temas:
            p = self.parrafo(c)
            p.paragraph_format.space_after = Pt(3)
            enlace = _el("w:hyperlink", anchor=ancla, history=1)
            enlace.append(_run(p, titulo, color=MORADO)._r)
            p._p.append(enlace)


def exportar_word(bloques, contexto, herramienta, docente, fragmentos) -> bytes:
    """`bloques`: los de `bloques_documento`; el primero es el título y el último, los datos del recurso."""
    w = _Word(fragmentos)
    portada, *medio, _ = bloques
    pf = contexto.asignatura
    w.portada(portada["titulo"], contexto.momento_titulo, [
        ("Proyecto Formativo", pf), ("Momento", nombre_ambito(contexto.clase_id)), ("Fecha", f"{contexto.fecha:%d/%m/%Y}")])
    w.pie("Universidad Tecnológica Indoamérica" + (f" · {pf}" if len(pf) <= 45 else ""))
    if contexto.ra:
        w.bloque({"tipo": "texto", "titulo": "Resultado de aprendizaje relacionado" if len(contexto.ra) == 1
                  else "Resultados de aprendizaje relacionados",
                  "texto": "\n".join(legible(f"{r.id}: {r.texto}") for r in contexto.ra)})

    def sacar(*titulos):
        b = next((b for b in medio if b["tipo"] == "texto" and b["titulo"] in titulos), None)
        if b:
            medio.remove(b)
        return b["texto"] if b else None

    if len(contexto.ra) == 1:  # Ya está arriba, con su texto completo.
        medio = [b for b in medio if not (b["tipo"] == "texto" and b["titulo"] == "Se relaciona con"
                                          and b["texto"].strip() == legible(contexto.ra[0].id))]
    if not docente:
        para = sacar("Para qué", "Objetivo") or PROPOSITO.get(
            herramienta, "Trabajar los contenidos del sílabo con esta herramienta.")
        modalidad = sacar("Modalidad")

        def para_que(c):
            w.texto(c, para)
            if modalidad:
                p = c.add_paragraph()
                _run(p, "Modalidad: ", None, True, MORADO)
                w.rico(p, modalidad)
        w.seccion("¿Para qué realizas esta actividad?", [("", para_que)])
        if not any(b.get("titulo", "").startswith(("Uso de IA", "Política de IA")) for b in medio):
            sitio = next((n for n, b in enumerate(medio) if b.get("titulo") == "Referencias"), len(medio))
            medio.insert(sitio, {"tipo": "texto", "titulo": "Uso de IA",
                                 "texto": legible(contexto.politica_ia or "No indicada en el sílabo")})
    temas = [(f"tema{n}", b["titulo"]) for n, b in enumerate(medio) if b["tipo"] == "grupo" and b.get("titulo")]
    if herramienta == "guia_estudio" and len(temas) > 2:
        w.seccion("Contenido de la guía", [("", lambda c: w.indice(c, temas))])
    anclas = dict(temas)
    for n, b in enumerate(medio):
        w.bloque(b, f"tema{n}" if f"tema{n}" in anclas else None)
    cierre = w.separar(12)
    cierre.paragraph_format.line_spacing = 1
    _run(cierre, PIE, 8, color=SUAVE)
    w.d.core_properties.title = f"{portada['titulo']} - {pf}"
    w.d.core_properties.author = "Universidad Tecnológica Indoamérica"
    salida = BytesIO()
    w.d.save(salida)
    return salida.getvalue()
