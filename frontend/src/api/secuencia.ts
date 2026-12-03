/**
 * Orden de validación de un bloque: en cada momento, primero su guía y después las herramientas de sus evaluaciones.
 * Solo ordena y decide el estado de lo que ya devuelve la API; no genera nada ni cambia qué se genera.
 */
import type { Ambito, MomentoDetalle, PlanEvaluacion, RecursoResumen, Trabajo } from './tipos';

export type EstadoPieza =
  | 'validada'
  | 'lista'         // generada, por validar
  | 'generando'
  | 'error'         // falló y no hay una versión anterior
  | 'espera'        // se genera al validar la guía de su momento
  | 'sin_generar';  // se puede generar ya

export interface Pieza {
  clave: string;
  momento: number;
  esGuia: boolean;
  herramienta: string;
  ambito: Ambito;
  instrucciones?: string;
  /** % de la actividad dentro de su bloque; solo en la primera herramienta de cada actividad. */
  peso: number;
  estado: EstadoPieza;
  recursoId: string | null;
  conAlertas: boolean;
  porRegenerar: boolean;
  /** Se generó, pero la guía de su momento sigue sin validar: se puede abrir, no se propone todavía. */
  antesDeGuia: boolean;
}

export interface DatosSecuencia {
  plan: PlanEvaluacion;
  momentos: MomentoDetalle[];
  recursos: RecursoResumen[];
  trabajos: Trabajo[];
}

const ACTIVOS = new Set(['en_cola', 'en_espera', 'generando', 'verificando', 'revisando']);
export const activo = (t: Pick<Trabajo, 'estado'>) => ACTIVOS.has(t.estado);

export const clavePieza = (herramienta: string, ambitoId: string) => `${herramienta}@${ambitoId}`;

const ambitoDe = (id: string): Ambito =>
  ({ tipo: id === 'asignatura' ? 'asignatura' : /-S\d+$/.test(id) ? 'clase' : 'momento', id });

/** Los bloques del plan; sin norma definida, todo el periodo es uno solo. */
export const bloquesDe = (plan: PlanEvaluacion) => plan.bloques.length
  ? plan.bloques.map(b => ({ numero: b.numero, nombre: b.nombre })) : [{ numero: 1, nombre: 'Todo el periodo' }];

export function piezasDe({ plan, momentos, recursos, trabajos }: DatosSecuencia, bloque: number): Pieza[] {
  const sesiones = plan.bloques.find(b => b.numero === bloque)?.sesiones;
  const enBloque = (sesion: string) => !sesiones || sesiones.includes(sesion);
  const restringido = (m: number) => !!plan.ia_restringida?.[String(m)];

  // `recursos` viene del más nuevo al más antiguo: vale el primero. Los del momento, además, saben si hay que regenerar.
  const generados = new Map<string, { id: string; validado: boolean; estado: string; porRegenerar: boolean }>();
  for (const r of recursos) {
    const k = clavePieza(r.herramienta, r.ambito_id);
    if (!generados.has(k)) generados.set(k, { id: r.id, validado: r.validado, estado: r.estado, porRegenerar: false });
  }
  for (const r of momentos.flatMap(m => m.recursos)) generados.set(clavePieza(r.herramienta, r.ambito_id),
    { id: r.id, validado: r.validado, estado: r.estado, porRegenerar: r.por_regenerar });

  const enCurso = new Set<string>();
  const fallidos = new Set<string>();
  for (const t of trabajos) {
    if (activo(t)) enCurso.add(clavePieza(t.herramienta, t.ambito_id));
    else if (t.estado === 'error') fallidos.add(clavePieza(t.herramienta, t.ambito_id));
  }

  const pieza = (momento: number, herramienta: string, ambito: Ambito, guiaLista: boolean, peso = 0,
    instrucciones?: string): Pieza => {
    const clave = clavePieza(herramienta, ambito.id);
    const r = generados.get(clave);
    const estado: EstadoPieza = enCurso.has(clave) ? 'generando' : r ? (r.validado ? 'validada' : 'lista')
      : !guiaLista ? 'espera' : fallidos.has(clave) ? 'error' : 'sin_generar';
    return { clave, momento, esGuia: herramienta === 'guia_estudio', herramienta, ambito, instrucciones, peso, estado,
      recursoId: r?.id ?? null, conAlertas: r?.estado === 'requiere_revision', porRegenerar: !!r?.porRegenerar, antesDeGuia: false };
  };

  // Igual que el lote del servidor: una herramienta compartida va con la primera actividad que la usa.
  const vistas = new Set<string>();
  const propias = new Map<number, { h: PlanEvaluacion['actividades'][number]['herramientas'][number]; peso: number }[]>();
  for (const a of plan.actividades) {
    if (!a.evaluable || (plan.bloques.length && a.bloque !== bloque)) continue;
    a.herramientas.forEach((h, i) => {
      const clave = clavePieza(h.herramienta, h.ambito.id);
      if (vistas.has(clave)) return;
      vistas.add(clave);
      propias.set(a.momento, [...(propias.get(a.momento) ?? []), { h, peso: i === 0 ? a.peso_bloque : 0 }]);
    });
  }
  const delPlan = new Set(plan.actividades.filter(a => a.evaluable)
    .flatMap(a => a.herramientas.map(h => clavePieza(h.herramienta, h.ambito.id))));

  return [...momentos].sort((a, b) => a.numero - b.numero).flatMap(m => {
    const suyas = propias.get(m.numero) ?? [];
    if (!m.sesiones.some(s => enBloque(s.id)) && !suyas.length) return [];
    const sinIa = restringido(m.numero);
    const guiaLista = sinIa || !!m.guia?.validado;
    const salida: Pieza[] = [];
    // Donde la política de IA excluye la IA no hay guía: solo herramientas que salen del sílabo.
    if (!sinIa || m.guia) salida.push(pieza(m.numero, 'guia_estudio', { tipo: 'momento', id: m.id }, true));
    for (const { h, peso } of suyas) {
      salida.push(pieza(m.numero, h.herramienta, h.ambito, guiaLista, peso, h.instrucciones));
    }
    // Lo que el docente generó aparte (p. ej. una ficha de clase) también se valida aquí, al final de su momento.
    const ultima = m.sesiones[m.sesiones.length - 1]?.id;
    for (const r of m.recursos) {
      const clave = clavePieza(r.herramienta, r.ambito_id);
      const sesion = m.sesiones.some(s => s.id === r.ambito_id) ? r.ambito_id : ultima;
      if (delPlan.has(clave) || r.herramienta === 'guia_estudio' || (sesion && !enBloque(sesion))) continue;
      salida.push(pieza(m.numero, r.herramienta, ambitoDe(r.ambito_id), true));
    }
    return guiaLista ? salida : salida.map(p => ({ ...p, antesDeGuia: !p.esGuia }));
  });
}

/** Se puede revisar ya sin saltarse la guía de su momento. */
const revisable = (p: Pieza) => p.estado === 'lista' && !p.antesDeGuia;

/** Por dónde seguir al abrir la pantalla: la primera sin validar; si aún no se puede revisar, la primera que sí. */
export function inicial(piezas: Pieza[]): string | null {
  const primera = piezas.find(p => p.estado !== 'validada');
  if (!primera) return null;
  if (primera.estado !== 'generando' && primera.estado !== 'espera') return primera.clave;
  return (piezas.find(revisable) ?? primera).clave;
}

const desde = (piezas: Pieza[], clave: string) => {
  const i = piezas.findIndex(p => p.clave === clave);
  return { momento: piezas[i]?.momento, orden: [...piezas.slice(i + 1), ...piezas.slice(0, Math.max(i, 0))] };
};

/** La siguiente al validar: las listas del mismo momento, luego lo que le falta, y recién después otro momento. */
export function siguiente(piezas: Pieza[], clave: string): string | null {
  const { momento, orden } = desde(piezas, clave);
  const pasos: EstadoPieza[][] = [['lista'], ['error', 'sin_generar'], ['generando']];
  for (const estados of pasos) {
    const p = orden.find(x => x.momento === momento && estados.includes(x.estado) && !x.antesDeGuia);
    if (p) return p.clave;
  }
  return inicial(piezas.filter(p => p.clave !== clave));
}

/** Otra pieza que ya se puede revisar (para dejar esta para después o mientras se genera). */
export function otraLista(piezas: Pieza[], clave: string): Pieza | null {
  const { momento, orden } = desde(piezas, clave);
  const listas = orden.filter(revisable);
  return listas.find(p => p.momento === momento) ?? listas[0] ?? null;
}
