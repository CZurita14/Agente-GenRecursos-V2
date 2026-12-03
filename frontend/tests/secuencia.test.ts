// Orden de validación del bloque: guía del momento, sus herramientas y después el momento siguiente.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { bloquesDe, inicial, otraLista, piezasDe, siguiente, type DatosSecuencia } from '../src/api/secuencia.ts';

const h = (herramienta: string, tipo: 'clase' | 'momento' | 'asignatura', id: string) => ({ herramienta, ambito: { tipo, id } });
const actividad = (sesion: string, peso: number, herramientas: ReturnType<typeof h>[], bloque: number | null = 1, evaluable = true) => ({
  sesion, momento: Number(sesion[1]), columna: 'docente', texto: '', tipo: 'x', nombre_tipo: 'X', evaluable, calificacion: null,
  instrumento: null, finalidad: null, agente: null, origen: 'rotulo', bloque, peso_bloque: peso, peso_final: peso, herramientas });
const momento = (numero: number, sesiones: string[], extra = {}) => ({ numero, id: `M${numero}`, titulo: '', fase: { nombre: '', proposito: '' },
  fecha_inicio: null, fecha_fin: null, ra: [], evidencia: '', politica_ia: '', contexto_docente: null, guia: null, recursos: [],
  sesiones: sesiones.map((id, i) => ({ id, numero: i + 1, fecha: null, contenidos: [] })), resumen: { total: 0, validados: 0, por_regenerar: 0 }, ...extra });
const recurso = (id: string, herramienta: string, ambito_id: string, validado = false, por_regenerar = false, estado = 'listo') =>
  ({ id, herramienta, nombre: herramienta, ambito_id, estado, validado, por_regenerar });
const trabajo = (herramienta: string, ambito_id: string, estado: string) =>
  ({ id: herramienta, herramienta, ambito_tipo: 'clase', ambito_id, estado, lotes_total: 1, lotes_hechos: 0, recurso_id: null, error: null });
const guiaOk = { recurso_id: 'g1', estado: 'listo', validado: true, paginas: 12, por_regenerar: false };

/** Dos momentos en un bloque, con la estructura de un sílabo en línea. */
const datos = (cambios: { m1?: object; m2?: object; trabajos?: object[]; recursos?: object[]; plan?: object } = {}) => ({
  plan: { bloques: [{ numero: 1, nombre: 'Bloque único', inicio: '', fin: '', sesiones: ['M1-S1', 'M2-S1'] }], actividades: [
    actividad('M1-S1', 2.5, [h('ficha_foro', 'clase', 'M1-S1')]),
    actividad('M1-S1', 10, [h('guia_practica', 'clase', 'M1-S1'), h('practica_guiada', 'clase', 'M1-S1')]),
    actividad('M1-S1', 0, [h('tarjetas', 'clase', 'M1-S1')], 1, false),
    actividad('M2-S1', 20, [h('simulacro', 'momento', 'M1-M2'), h('ficha_foro', 'clase', 'M1-S1')])], ...cambios.plan },
  momentos: [momento(2, ['M2-S1'], cambios.m2), momento(1, ['M1-S1'], cambios.m1)],
  trabajos: cambios.trabajos ?? [], recursos: cambios.recursos ?? [],
}) as unknown as DatosSecuencia;
const ver = (d: DatosSecuencia, bloque = 1) => piezasDe(d, bloque).map(p => `${p.clave}:${p.estado}`);

test('cada momento va con su guía primero, sin repetir herramientas ni incluir actividades de avance', () => {
  assert.deepEqual(ver(datos()), ['guia_estudio@M1:sin_generar', 'ficha_foro@M1-S1:espera', 'guia_practica@M1-S1:espera',
    'practica_guiada@M1-S1:espera', 'guia_estudio@M2:sin_generar', 'simulacro@M1-M2:espera']);
  assert.deepEqual(piezasDe(datos(), 1).map(p => p.peso), [0, 2.5, 10, 0, 0, 20]);
});

test('validar la guía habilita solo las herramientas de su momento', () => {
  const d = datos({ m1: { guia: guiaOk, recursos: [recurso('g1', 'guia_estudio', 'M1', true)] }, trabajos: [trabajo('ficha_foro', 'M1-S1', 'en_cola'),
    trabajo('guia_practica', 'M1-S1', 'error')] });
  assert.deepEqual(ver(d), ['guia_estudio@M1:validada', 'ficha_foro@M1-S1:generando', 'guia_practica@M1-S1:error',
    'practica_guiada@M1-S1:sin_generar', 'guia_estudio@M2:sin_generar', 'simulacro@M1-M2:espera']);
});

test('lo ya generado se conserva aunque falte la guía, y avisa si quedó por regenerar o con alertas', () => {
  const d = datos({ m1: { recursos: [recurso('r1', 'ficha_foro', 'M1-S1', false, true, 'requiere_revision'), recurso('r9', 'ficha_clase', 'M1-S1')] },
    trabajos: [trabajo('ficha_foro', 'M1-S1', 'error')] });
  const [, foro] = piezasDe(d, 1);
  assert.equal(foro.estado, 'lista');
  assert.ok(foro.conAlertas && foro.porRegenerar);
  // Lo que el docente generó aparte va al final de su momento.
  assert.deepEqual(ver(d).slice(3, 5), ['practica_guiada@M1-S1:espera', 'ficha_clase@M1-S1:lista']);
});

test('regenerar una pieza la muestra generándose sin perder la versión anterior', () => {
  const [guia] = piezasDe(datos({ m1: { guia: guiaOk, recursos: [recurso('g1', 'guia_estudio', 'M1', true)] },
    trabajos: [trabajo('guia_estudio', 'M1', 'revisando')] }), 1);
  assert.equal(guia.estado, 'generando');
  assert.equal(guia.recursoId, 'g1');
});

test('las herramientas del Proyecto Formativo usan la versión más nueva', () => {
  const d = datos({ plan: { bloques: [], actividades: [actividad('M2-S1', 20, [h('rubrica_final', 'asignatura', 'asignatura')], null)] },
    recursos: [{ ...recurso('nuevo', 'rubrica_final', 'asignatura', true) }, { ...recurso('viejo', 'rubrica_final', 'asignatura') }] });
  const p = piezasDe(d, 1).find(x => x.herramienta === 'rubrica_final')!;
  assert.deepEqual([p.recursoId, p.estado, p.momento], ['nuevo', 'validada', 2]);
  assert.deepEqual(bloquesDe(d.plan), [{ numero: 1, nombre: 'Todo el periodo' }]);
});

test('con dos parciales cada uno muestra solo sus momentos', () => {
  const plan = { bloques: [{ numero: 1, nombre: 'P1', sesiones: ['M1-S1'] }, { numero: 2, nombre: 'P2', sesiones: ['M2-S1'] }],
    actividades: [actividad('M1-S1', 5, [h('ficha_foro', 'clase', 'M1-S1')], 1), actividad('M2-S1', 5, [h('ensayo', 'clase', 'M2-S1')], 2)] };
  assert.deepEqual(ver(datos({ plan }), 1), ['guia_estudio@M1:sin_generar', 'ficha_foro@M1-S1:espera']);
  assert.deepEqual(ver(datos({ plan }), 2), ['guia_estudio@M2:sin_generar', 'ensayo@M2-S1:espera']);
});

test('un momento que excluye la IA no pide guía y sus herramientas no esperan', () => {
  assert.deepEqual(ver(datos({ plan: { ia_restringida: { 2: 'Sin IA' } } })).slice(-1), ['simulacro@M1-M2:sin_generar']);
});

test('con la guía sin validar no se propone ninguna herramienta hecha antes', () => {
  const previas = { recursos: [recurso('r1', 'ficha_foro', 'M1-S1'), recurso('r9', 'ficha_clase', 'M1-S1')] };
  const generando = piezasDe(datos({ m1: previas, trabajos: [trabajo('guia_estudio', 'M1', 'generando')] }), 1);
  assert.equal(inicial(generando), 'guia_estudio@M1');
  assert.equal(otraLista(generando, 'guia_estudio@M1'), null);
  assert.equal(siguiente(generando, 'ficha_foro@M1-S1'), 'guia_estudio@M1');
  const validada = piezasDe(datos({ m1: { guia: guiaOk, recursos: [recurso('g1', 'guia_estudio', 'M1', true), ...previas.recursos] } }), 1);
  assert.equal(siguiente(validada, 'guia_estudio@M1'), 'ficha_foro@M1-S1');
});

test('el recorrido: agota el momento antes de pasar al siguiente y termina en null', () => {
  const t = (m1: string[], m2: string[]) => [...m1, ...m2].map((estado, i) => ({ clave: String(i), momento: i < m1.length ? 1 : 2, estado })) as never;
  assert.equal(inicial(t(['sin_generar', 'espera'], ['sin_generar'])), '0');
  assert.equal(inicial(t(['validada', 'generando'], ['lista'])), '2');           // Mientras se genera, lo que ya se puede revisar.
  assert.equal(inicial(t(['generando', 'espera'], ['espera'])), '0');
  assert.equal(siguiente(t(['validada', 'lista', 'lista'], ['lista']), '1'), '2');
  assert.equal(siguiente(t(['validada', 'lista', 'validada'], ['lista']), '2'), '1'); // Vuelve a la que se dejó para después.
  assert.equal(siguiente(t(['validada', 'error', 'generando'], ['lista']), '0'), '1');
  assert.equal(siguiente(t(['validada', 'generando'], ['lista']), '0'), '1');    // Espera en su momento, no salta solo.
  assert.equal(siguiente(t(['validada', 'validada'], ['lista']), '1'), '2');
  assert.equal(siguiente(t(['validada'], ['validada']), '1'), null);
  assert.equal(otraLista(t(['generando', 'lista'], ['lista']), '0')?.clave, '1');
  assert.equal(otraLista(t(['lista'], ['espera']), '0'), null);
});
