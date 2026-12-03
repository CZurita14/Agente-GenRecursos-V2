// Validación en secuencia en navegador real, con una API simulada que guarda estado: sin backend ni IA.
import { before, after, test } from 'node:test';
import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { chromium } from 'playwright';

let browser;
let server;
const origin = 'http://127.0.0.1:4189';
before(async () => {
  let salida = '';
  server = spawn(process.execPath, ['node_modules/vite/bin/vite.js', '--host', '127.0.0.1', '--port', '4189', '--strictPort'], { stdio: ['ignore', 'pipe', 'pipe'] });
  server.stdout.on('data', c => { salida += c; });
  server.stderr.on('data', c => { salida += c; });
  let listo = false;
  for (let i = 0; i < 100 && !listo; i++) {
    if (server.exitCode !== null) throw new Error(salida);
    try { listo = (await fetch(origin)).ok; } catch { /* Esperando Vite. */ }
    if (!listo) await new Promise(r => setTimeout(r, 100));
  }
  assert.ok(listo, salida || 'Vite no inició.');
  browser = await chromium.launch({ channel: process.env.PLAYWRIGHT_CHANNEL || undefined });
});
after(async () => { await browser?.close(); server?.kill(); });

const CORREO = 'docente@uti.edu.ec';
const h = (herramienta, tipo, id) => ({ herramienta, ambito: { tipo, id } });
const actividad = (sesion, peso, herramientas) => ({ sesion, momento: Number(sesion[1]), columna: 'docente', texto: 'x', tipo: 'foro',
  nombre_tipo: 'Foro', evaluable: true, calificacion: null, instrumento: null, finalidad: null, agente: null, origen: 'rotulo', bloque: 1,
  peso_bloque: peso, peso_final: peso, herramientas });
const ACTIVIDADES = [actividad('M1-S1', 2.5, [h('ficha_foro', 'clase', 'M1-S1')]),
  actividad('M1-S1', 10, [h('guia_practica', 'clase', 'M1-S1')]), actividad('M2-S1', 20, [h('simulacro', 'momento', 'M1-M2')])];
const momentoDe = id => Number(id.match(/M(\d+)(?:-S\d+)?$/)[1]);

/** Servidor de juguete: genera lo que se le pide en la siguiente consulta, salvo que `pausado` lo retenga. */
async function abrir({ inicial = [], viewport = { width: 1440, height: 900 }, rol = 'dueno', fallos = {} } = {}) {
  const context = await browser.newContext({ viewport });
  const page = await context.newPage();
  const errores = [];
  page.on('pageerror', e => errores.push(String(e)));
  const e = { recursos: [], trabajos: [], contextos: {}, escrituras: [], pausado: false, fallos, n: 0 };
  const crear = (herramienta, ambito_id, extra = {}) => {
    e.n += 1;
    const r = { id: `r${e.n}`, trabajo_id: `t${e.n}`, ambito_id, herramienta, version_silabo: '1', estado: 'listo', revision: 0,
      creado: String(e.n), validado: false, ...extra };
    e.recursos.unshift(r);
    return r;
  };
  inicial.forEach(x => crear(...x));
  const encolar = (herramienta, ambito) => {
    e.n += 1;
    const t = { id: `t${e.n}`, herramienta, ambito_tipo: ambito.tipo, ambito_id: ambito.id, estado: 'en_cola', lotes_total: 1, lotes_hechos: 0, recurso_id: null, error: null };
    e.trabajos.unshift(t);
    return { id: t.id, herramienta, estado: 'en_cola' };
  };
  const avanzar = () => {
    if (e.pausado) return;
    for (const t of [...e.trabajos].reverse()) if (t.estado === 'en_cola') {
      if (t.falla) { t.estado = 'error'; continue; }
      t.recurso_id = crear(t.herramienta, t.ambito_id).id;
      t.estado = 'listo';
    }
  };
  const ultimo = (herramienta, id) => e.recursos.find(r => r.herramienta === herramienta && r.ambito_id === id);
  const momento = n => {
    const guia = ultimo('guia_estudio', `M${n}`);
    const propios = e.recursos.filter((r, i) => momentoDe(r.ambito_id) === n
      && e.recursos.findIndex(x => x.herramienta === r.herramienta && x.ambito_id === r.ambito_id) === i);
    return { numero: n, id: `M${n}`, titulo: `Título ${n}`, fase: { nombre: `Fase ${n}`, proposito: 'trabaja' }, fecha_inicio: null, fecha_fin: null,
      ra: [{ id: 'RA1', texto: 'Resultado.' }], evidencia: 'Informe', politica_ia: '', contexto_docente: e.contextos[n] ?? null,
      sesiones: [{ id: `M${n}-S1`, numero: 1, fecha: null, contenidos: ['Tema'] }],
      guia: guia ? { recurso_id: guia.id, estado: 'listo', validado: guia.validado, paginas: 12, por_regenerar: false } : null,
      recursos: propios.map(r => ({ id: r.id, herramienta: r.herramienta, nombre: r.herramienta, ambito_id: r.ambito_id, estado: r.estado,
        validado: r.validado, por_regenerar: !!guia?.validado && r.herramienta !== 'guia_estudio' && Number(r.creado) < guia.validadoEn })),
      resumen: { total: propios.length, validados: 0, por_regenerar: 0 } };
  };
  const detalle = r => ({ ...r, contenido: { seccion: { texto: `Contenido de ${r.herramienta} ${r.ambito_id}` } },
    presentacion: [{ tipo: 'texto', titulo: 'Desarrollo', texto: `Contenido de ${r.herramienta} ${r.ambito_id} v${r.revision}`, ruta: ['seccion', 'texto'] }],
    evidencia: { verificaciones: r.estado === 'requiere_revision' ? { seccion: ['Revisa la duración.'] } : {} }, evidencia_vigente: true,
    silabo_actualizado: false, verificacion_edicion: null, validado_por: r.validado ? CORREO : null, validado_en: null });
  const lote = momento => ACTIVIDADES.filter(a => !momento || a.momento === momento).flatMap(a => a.herramientas)
    .filter(x => !ultimo(x.herramienta, x.ambito.id) && !e.trabajos.some(t => t.estado === 'en_cola' && t.herramienta === x.herramienta && t.ambito_id === x.ambito.id));

  await page.route(url => url.pathname.startsWith('/api/'), async route => {
    const url = new URL(route.request().url());
    const ruta = url.pathname.replace(/^\/api/, '');
    const metodo = route.request().method();
    const cuerpo = route.request().postDataJSON();
    const json = (status, body) => route.fulfill({ status, contentType: 'application/json', body: JSON.stringify(body) });
    if (metodo !== 'GET') e.escrituras.push({ ruta: ruta.replace('/asignaturas/a1', ''), cuerpo });
    if (e.fallos[`${metodo} ${ruta}`]) return json(e.fallos[`${metodo} ${ruta}`], { detail: 'El contexto trae datos personales.' });
    if (ruta === '/auth/yo') return json(200, { correo: CORREO, rol: 'docente' });
    if (ruta === '/asignaturas') return json(200, [{ id: 'a1', nombre: 'ELECTIVA II', codigo_pf: 'X', version_silabo: '1', agente: 'general', rol, dueno: CORREO }]);
    const b = ruta.replace('/asignaturas/a1', '');
    if (b === '/menu') return json(200, { id: 'a1', rol, version_silabo: '1', menu: [] });
    if (b === '/momentos') return json(200, { rol, momentos: [momento(1), momento(2)] });
    if (b === '/descarga/resumen') return json(200, { carpeta: 'c', validados: e.recursos.filter(r => r.validado).length, asignatura: 0,
      momentos: [1, 2].map(n => ({ numero: n, validados: e.recursos.filter(r => r.validado && r.ambito_id.endsWith(`M${n}`) || r.validado && r.ambito_id.startsWith(`M${n}-S`)).length })) });
    if (b === '/plan-evaluacion') return json(200, { rol, modalidad: 'EN LINEA', norma: null, clasificacion_ia: 'no_necesaria', por_bloque: {}, por_momento: {}, alertas: [],
      bloques: [{ numero: 1, nombre: 'Bloque único', inicio: '2027-01-28', fin: '2027-02-17', sesiones: ['M1-S1', 'M2-S1'] }], actividades: ACTIVIDADES });
    if (b === '/plan-evaluacion/lote' && metodo === 'GET') return json(200, { bloque: 1, nombre: 'Bloque único', ya_generadas: 0, fuera_del_tope: 0, con_ia: 3,
      costo_usd: 0.1, costo_usd_horario_normal: 0.181, costo_guia_usd: 0.04, herramientas: lote().map(x => ({ ...x, nombre: x.herramienta, sesion: 'M1-S1', costo_usd: 0.01 })) });
    if (b === '/plan-evaluacion/lote') return json(202, { trabajos: lote(cuerpo.momento).map(x => encolar(x.herramienta, x.ambito)), costo_usd: 0 });
    if (b === '/generar') return json(202, { trabajos: cuerpo.herramientas.map(x => encolar(x, cuerpo.ambito)) });
    if (b === '/trabajos') { avanzar(); return json(200, e.trabajos); }
    if (b === '/recursos') return json(200, e.recursos);
    if (b === '/chat') return json(200, { pedidos: [], siguiente: null });
    const ctx = b.match(/^\/momentos\/(\d)\/contexto$/);
    if (ctx) { e.contextos[ctx[1]] = { texto: cuerpo.texto, revision: cuerpo.revision + 1, actualizado: null, verificaciones: [] }; return json(200, momento(Number(ctx[1]))); }
    const rec = b.match(/^\/recursos\/(r\d+)(\/validar)?$/);
    const r = rec && e.recursos.find(x => x.id === rec[1]);
    if (r) {
      if (rec[2]) { r.validado = true; e.n += 1; r.validadoEn = e.n; }
      if (metodo === 'PUT') { r.revision += 1; r.validado = false; }
      return json(200, detalle(r));
    }
    return json(404, { detail: 'no simulada' });
  });
  await page.goto(origin);
  await page.getByRole('navigation', { name: 'Navegación principal' }).or(page.getByRole('button', { name: 'Abrir navegación' })).first().waitFor();
  const movil = page.getByRole('button', { name: 'Abrir navegación' });
  if (await movil.isVisible()) await movil.click();
  await page.getByRole('navigation').getByRole('button', { name: 'Proyecto Formativo', exact: true }).click();
  await page.getByRole('button', { name: 'Abrir ELECTIVA II' }).click();
  return { context, page, e, errores, orden: page.getByRole('navigation', { name: 'Orden de validación' }) };
}

const GUIAS = [['guia_estudio', 'M1'], ['guia_estudio', 'M2']];
const escribe = (e, ruta) => e.escrituras.filter(x => x.ruta === ruta).map(x => x.cuerpo);

test('bloque completo: guía 1 → sus herramientas → guía 2 → sus herramientas → descarga, con un clic por pieza', async () => {
  const { context, page, e, errores, orden } = await abrir();
  await page.getByText('US$ 0,18').waitFor();   // 0,10 de herramientas + 2 guías de 0,04.
  assert.equal(await orden.getByRole('button', { name: /Ficha del foro/ }).isDisabled(), true);
  await page.getByRole('button', { name: 'Preparar el bloque' }).click();
  // Solo se piden las guías: ninguna herramienta antes de validar la suya.
  await page.getByRole('button', { name: 'Validar guía y generar 2 herramientas →' }).waitFor({ timeout: 15000 });
  assert.deepEqual(escribe(e, '/generar'), [1, 2].map(n => ({ ambito: { tipo: 'momento', id: `M${n}` }, herramientas: ['guia_estudio'] })));
  assert.deepEqual(escribe(e, '/plan-evaluacion/lote'), []);

  await page.getByRole('button', { name: 'Validar guía y generar 2 herramientas →' }).click();
  await page.getByText('Contenido de ficha_foro M1-S1 v0').waitFor({ timeout: 15000 });
  assert.deepEqual(escribe(e, '/plan-evaluacion/lote'), [{ bloque: 1, momento: 1 }]);
  assert.equal(await orden.getByRole('button', { name: /Simulacro/ }).isDisabled(), true);   // La del momento 2 sigue esperando.

  await page.getByRole('button', { name: 'Validar y seguir →' }).click();
  await page.getByText('Contenido de guia_practica M1-S1 v0').waitFor();
  await page.getByRole('button', { name: 'Validar y seguir →' }).click();
  await page.getByText('Contenido de guia_estudio M2 v0').waitFor();
  // Con el momento 1 completo ya se puede descargar solo, sin esperar al 2.
  assert.equal(await orden.getByRole('link', { name: 'Descargar momento 1 (ZIP)' }).getAttribute('href'), '/api/asignaturas/a1/descarga?momento=1');
  assert.equal(await orden.getByRole('link', { name: 'Descargar momento 2 (ZIP)' }).count(), 0);
  await page.getByRole('button', { name: 'Validar guía y generar 1 herramienta →' }).click();
  await page.getByText('Contenido de simulacro M1-M2 v0').waitFor({ timeout: 15000 });
  await page.getByRole('button', { name: 'Validar y seguir →' }).click();
  await page.getByText('Las 5 piezas están validadas.').waitFor();
  assert.equal(await page.getByRole('link', { name: 'Descargar 5 validadas (ZIP)' }).first().getAttribute('href'), '/api/asignaturas/a1/descarga');
  assert.equal(escribe(e, '/plan-evaluacion/lote').length, 2);
  assert.equal(e.escrituras.filter(x => x.ruta.endsWith('/validar')).length, 5);
  assert.ok(!/asignatura/i.test(await page.locator('body').innerText()));
  assert.deepEqual(errores, []);
  await context.close();
});

test('mientras se genera se puede adelantar otra pieza y volver', async () => {
  const { context, page, e, orden } = await abrir({ inicial: GUIAS });
  e.pausado = true;
  await page.getByRole('button', { name: 'Validar guía y generar 2 herramientas →' }).click();
  await page.getByText('Se está generando.').waitFor();
  await page.getByRole('button', { name: 'Revisar mientras espero' }).click();
  await page.getByText('Contenido de guia_estudio M2 v0').waitFor();
  e.pausado = false;
  await page.getByRole('button', { name: 'Dejar para después' }).click({ timeout: 15000 });
  await page.getByText('Contenido de ficha_foro M1-S1 v0').waitFor();
  assert.match(await orden.locator('[aria-current=step]').innerText(), /Ficha del foro/);
  await context.close();
});

test('valida con alertas a la vista y sin ventana extra', async () => {
  const { context, page, e } = await abrir({ inicial: [['guia_estudio', 'M1', { estado: 'requiere_revision' }]] });
  await page.getByText('Revisa la duración.').waitFor();
  await page.getByRole('button', { name: 'Validar guía y generar 2 herramientas (1 alerta) →' }).click();
  await page.getByText('Contenido de ficha_foro M1-S1 v0').waitFor({ timeout: 15000 });
  assert.equal(e.escrituras.filter(x => x.ruta.endsWith('/validar')).length, 1);
  await context.close();
});

test('editar: guarda, y salir con cambios sin guardar pide confirmación', async () => {
  const { context, page, e, orden } = await abrir({ inicial: GUIAS });
  await page.getByRole('button', { name: 'Editar' }).click();
  await page.getByLabel('Desarrollo').fill('Texto del docente');
  assert.equal(await page.getByRole('button', { name: /Validar guía/ }).count(), 0);
  let avisos = 0;
  page.on('dialog', d => { avisos += 1; void d.dismiss(); });
  await orden.getByRole('button', { name: /Guía de estudio/ }).nth(1).click();
  assert.equal(avisos, 1);
  assert.equal(await page.getByLabel('Desarrollo').inputValue(), 'Texto del docente');
  await page.getByRole('button', { name: 'Guardar cambios' }).click();
  await page.getByText('Cambios guardados.').waitFor();
  assert.deepEqual(escribe(e, '/recursos/r1'), [{ revision: 0, contenido: { seccion: { texto: 'Texto del docente' } } }]);
  await orden.getByRole('button', { name: /Guía de estudio/ }).nth(1).click();
  await page.getByText('Contenido de guia_estudio M2 v0').waitFor();
  assert.equal(avisos, 1);
  await context.close();
});

test('herramientas hechas antes de la guía se conservan y se pueden regenerar una a una', async () => {
  const { context, page, e, orden } = await abrir({ inicial: [['ficha_foro', 'M1-S1'], ['ficha_clase', 'M1-S1']] });
  await page.getByText('Ya hay 2 herramientas generadas sin la guía.').waitFor();
  await page.getByRole('button', { name: 'Preparar el bloque' }).click();
  await page.getByRole('button', { name: 'Validar guía y generar 1 herramienta →' }).click({ timeout: 15000 });
  await page.getByText('Se generó antes de validar la guía').waitFor();
  await orden.getByText('por regenerar').first().waitFor();
  await page.getByRole('button', { name: 'Regenerar', exact: true }).click();
  await page.getByText('Se generó antes de validar la guía').waitFor({ state: 'detached', timeout: 15000 });
  assert.deepEqual(escribe(e, '/generar').at(-1), { ambito: { tipo: 'clase', id: 'M1-S1' }, herramientas: ['ficha_foro'] });
  await context.close();
});

test('un contexto rechazado no encola nada; uno válido se guarda antes de la guía', async () => {
  const fallos = { 'PUT /asignaturas/a1/momentos/1/contexto': 422 };
  const { context, page, e } = await abrir({ fallos });
  await page.getByLabel('Contexto del docente (opcional)').first().fill('Usan GitHub');
  await page.getByRole('button', { name: 'Preparar el bloque' }).click();
  await page.getByRole('alert').getByText('El contexto trae datos personales.').waitFor();
  assert.deepEqual(escribe(e, '/generar'), []);
  delete fallos['PUT /asignaturas/a1/momentos/1/contexto'];
  assert.equal(await page.getByLabel('Contexto del docente (opcional)').first().inputValue(), 'Usan GitHub');
  await page.getByRole('button', { name: 'Preparar el bloque' }).click();
  await page.getByRole('button', { name: /Validar guía/ }).waitFor({ timeout: 15000 });
  assert.deepEqual(escribe(e, '/momentos/1/contexto').at(-1), { revision: 0, texto: 'Usan GitHub' });
  await context.close();
});

test('si las herramientas no se encolan tras validar la guía, se avisa y se pueden pedir otra vez', async () => {
  const fallos = { 'POST /asignaturas/a1/plan-evaluacion/lote': 503 };
  const { context, page, e } = await abrir({ inicial: GUIAS, fallos });
  await page.getByRole('button', { name: 'Validar guía y generar 2 herramientas →' }).click();
  await page.getByRole('alert').getByText('Servicio no disponible').waitFor();
  delete fallos['POST /asignaturas/a1/plan-evaluacion/lote'];
  await page.getByRole('button', { name: 'Generar las 2' }).click();
  await page.getByText('Contenido de ficha_foro M1-S1 v0').waitFor({ timeout: 15000 });
  assert.deepEqual(escribe(e, '/plan-evaluacion/lote').at(-1), { bloque: 1, momento: 1 });
  await context.close();
});

test('paneles, chat y vista por momentos desde la misma pantalla', async () => {
  const { context, page } = await abrir({ inicial: GUIAS });
  await page.getByRole('button', { name: 'Sílabo y contexto' }).click();
  await page.getByLabel('Contexto del momento 1').waitFor();
  await page.getByRole('button', { name: 'Norma y pesos' }).click();
  await page.getByRole('heading', { name: 'Norma de evaluación de la modalidad' }).waitFor();
  await page.getByRole('button', { name: 'Ajustar con IA' }).click();
  await page.getByLabel('Mensaje de ajuste').waitFor();
  await page.getByRole('button', { name: 'Vista por momentos' }).click();
  await page.getByRole('list', { name: 'Trazabilidad de momentos' }).waitFor();
  await page.getByRole('button', { name: 'Validar en orden' }).click();
  await page.getByRole('navigation', { name: 'Orden de validación' }).waitFor();
  await context.close();
});

test('el lector entra a los momentos, sin validación en secuencia', async () => {
  const { context, page } = await abrir({ inicial: GUIAS, rol: 'lector' });
  await page.getByText('Tienes acceso de lectura').waitFor();
  assert.equal(await page.getByRole('button', { name: 'Validar en orden' }).count(), 0);
  await context.close();
});

for (const [nombre, viewport] of [['teléfono', { width: 390, height: 844 }], ['laptop', { width: 1100, height: 760 }]]) {
  test(`${nombre}: sin desbordamiento y el botón de consumo no tapa «Validar»`, async () => {
    const { context, page } = await abrir({ inicial: GUIAS, viewport });
    const validar = page.getByRole('button', { name: /Validar guía/ });
    await validar.waitFor();
    assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth));
    await page.getByRole('region', { name: 'Pieza en revisión' }).evaluate(x => x.scrollIntoView());
    const a = await validar.boundingBox();
    assert.ok(a.y + a.height <= viewport.height, 'la acción principal queda a la vista');
    const b = await page.getByRole('button', { name: /Consumo|tokens/i }).last().boundingBox();
    assert.ok(a.x + a.width <= b.x || a.y + a.height <= b.y, JSON.stringify([a, b]));
    await context.close();
  });
}
