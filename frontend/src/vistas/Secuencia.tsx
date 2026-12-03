import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { AlertTriangle, Check, Download, RefreshCw } from 'lucide-react';
import { Alert, Badge, Button, Card } from '../components';
import {
  ErrorApi, generar, guardarContexto, loteParcial, momentos as cargarMomentos, planEvaluacion, prepararParcial,
  recursos as cargarRecursos, resumenDescarga, trabajos as cargarTrabajos, urlDescarga,
} from '../api/cliente';
import { activo, bloquesDe, inicial, otraLista, piezasDe, siguiente, type DatosSecuencia, type Pieza } from '../api/secuencia';
import type { LoteParcial, MomentoDetalle, ResumenDescarga } from '../api/tipos';
import { nombreAmbito, nombreHerramienta } from '../api/herramientas';
import { ContextoDocente, SilaboMomento } from './Momentos';
import { NormaModalidad, dolares } from './PlanEvaluacion';
import { INTERVALO_MS } from './Progreso';
import { Recurso } from './Recurso';

interface SecuenciaProps {
  aid: string;
  nombre: string;
  onVolver: () => void;
  /** La pantalla por momentos: clases, más herramientas y edición detallada. */
  onMomentos: () => void;
  onTrabajos: (ids: string[]) => void;
  onSesionVencida: () => void;
}

type Datos = DatosSecuencia & { resumen: ResumenDescarga };
type Panel = '' | 'silabo' | 'norma' | 'ia';

const mensaje = (e: unknown) => e instanceof ErrorApi ? e.message : 'No hay conexión con el servidor.';
const nombrePieza = (p: Pieza) => p.esGuia ? 'Guía de estudio' : nombreHerramienta(p.herramienta);
const FACTOR_HORARIO_NORMAL = 1.81;  // El mismo del servidor (app/evaluacion/costos.py).

/** Validación en secuencia: una sola pantalla con la guía de cada momento, sus herramientas y el momento siguiente. */
export function Secuencia({ aid, nombre, onVolver, onMomentos, onTrabajos, onSesionVencida }: SecuenciaProps) {
  const [datos, setDatos] = useState<Datos | null>(null);
  const [bloque, setBloque] = useState<number | null>(null);
  const [actual, setActual] = useState<string | null>(null);
  const [panel, setPanel] = useState<Panel>('');
  const [error, setError] = useState('');
  const [ocupado, setOcupado] = useState(false);
  const editando = useRef(false);
  const vigente = useRef(true);
  const turno = useRef(0);
  const centro = useRef<HTMLDivElement>(null);

  const fallo = useCallback((e: unknown) => {
    if (!vigente.current) return;
    if (e instanceof ErrorApi && e.estado === 401) return onSesionVencida();
    setError(mensaje(e));
  }, [onSesionVencida]);

  /** Vuelve a leer todo; una respuesta atrasada no pisa a una más nueva. */
  const recargar = useCallback(async (): Promise<Datos | null> => {
    const mio = ++turno.current;
    // Los trabajos van primero: si uno figura terminado, su recurso ya existe cuando se lee el resto. Al revés, uno que
    // termina entre las dos lecturas quedaría sin trabajo en curso y sin recurso, y la pantalla dejaría de consultar.
    const trabajos = await cargarTrabajos(aid);
    const [m, plan, recursos, resumen] = await Promise.all([
      cargarMomentos(aid), planEvaluacion(aid), cargarRecursos(aid), resumenDescarga(aid)]);
    const nuevo = { momentos: m.momentos, plan, recursos, trabajos, resumen };
    if (!vigente.current) return null;
    if (mio === turno.current) setDatos(nuevo);
    return nuevo;
  }, [aid]);

  useEffect(() => {
    vigente.current = true;
    recargar().then(d => {
      if (!d) return;
      const bloques = bloquesDe(d.plan);
      const abierto = bloques.find(b => inicial(piezasDe(d, b.numero)) !== null) ?? bloques[0];
      setBloque(abierto.numero);
      setActual(inicial(piezasDe(d, abierto.numero)));
    }).catch(fallo);
    return () => { vigente.current = false; };
  }, [recargar, fallo]);

  // Mientras algo se genera o la IA clasifica el sílabo, se consulta cada 4 s; al cambiar, se vuelve a leer todo.
  const enCurso = datos ? datos.trabajos.filter(activo).map(t => t.id).sort().join() : '';
  const clasificando = datos?.plan.clasificacion_ia === 'en_curso';
  useEffect(() => {
    if (!enCurso && !clasificando) return;
    let consultando = false;
    const temporizador = setInterval(async () => {
      if (consultando) return;
      consultando = true;
      try {
        const lista = clasificando ? null : await cargarTrabajos(aid);
        if (!vigente.current) return;
        if (!lista || lista.filter(activo).map(t => t.id).sort().join() !== enCurso) await recargar();
      } catch (e) {
        if (e instanceof ErrorApi && e.estado === 401) fallo(e);  // Un corte de red pasajero se reintenta solo.
      } finally { consultando = false; }
    }, INTERVALO_MS);
    return () => clearInterval(temporizador);
  }, [aid, enCurso, clasificando, recargar, fallo]);

  const piezas = useMemo(() => datos && bloque !== null ? piezasDe(datos, bloque) : [], [datos, bloque]);
  const pieza = piezas.find(p => p.clave === actual) ?? null;
  const validadas = piezas.filter(p => p.estado === 'validada').length;

  const puedeSalir = () => !editando.current || window.confirm('Tienes cambios sin guardar en esta pieza. ¿Quieres descartarlos?');
  const ir = (clave: string | null) => {
    setError('');
    setPanel(p => p === 'ia' ? '' : p);
    setActual(clave);
    // El contenido nuevo empieza arriba y recibe el foco, también para quien navega con teclado o lector de pantalla.
    requestAnimationFrame(() => {
      window.scrollTo({ top: 0 });
      // En una sola columna la lista queda encima: se baja hasta la pieza.
      if (window.matchMedia('(max-width: 1023px)').matches) centro.current?.scrollIntoView({ block: 'start' });
      centro.current?.focus({ preventScroll: true });
    });
  };
  const elegir = (clave: string | null) => { if (clave !== actual && puedeSalir()) ir(clave); };
  const cambiarBloque = (numero: number) => {
    if (!datos || numero === bloque || !puedeSalir()) return;
    setBloque(numero);
    ir(inicial(piezasDe(datos, numero)));
  };
  const alternar = (p: Panel) => setPanel(x => x === p ? '' : p);

  /** Ejecuta una acción que encola trabajos y vuelve a leer el estado, haya fallado o no. */
  const ejecutar = async (accion: () => Promise<unknown>, despues?: (d: Datos) => void) => {
    setOcupado(true); setError('');
    let problema: unknown;
    try { await accion(); } catch (e) { problema = e; }
    try {
      const d = await recargar();
      if (d && despues) despues(d);
    } catch (e) { problema ??= e; }
    if (!vigente.current) return;
    setOcupado(false);
    if (problema) fallo(problema);
  };

  const seguir = (d: Datos, desde: string) => bloque !== null && ir(siguiente(piezasDe(d, bloque), desde));

  /** Al validar una guía se encolan las herramientas de su momento: las mismas que encola «Preparar de una vez». */
  const alValidar = (p: Pieza) => ejecutar(async () => {
    const faltan = piezas.some(x => x.momento === p.momento && !x.esGuia && ['espera', 'sin_generar', 'error'].includes(x.estado));
    if (p.esGuia && faltan && bloque !== null) await prepararParcial(aid, bloque, p.momento);
  }, d => seguir(d, p.clave));

  const regenerar = (p: Pieza) => ejecutar(() => generar(aid, p.ambito, [p.herramienta], p.instrucciones));
  const generarMomento = (p: Pieza) => bloque !== null && ejecutar(() => prepararParcial(aid, bloque, p.momento));

  if (!datos || bloque === null) return error ? <Alert tone="danger" role="alert">{error}</Alert>
    : <p className="text-muted" role="status">Cargando el Proyecto Formativo…</p>;

  const bloques = bloquesDe(datos.plan);
  const momento = datos.momentos.find(m => m.numero === pieza?.momento) ?? null;
  const otra = pieza && otraLista(piezas, pieza.clave);
  const total = datos.resumen.validados;
  const descarga = total > 0 && <a href={urlDescarga(aid)} download
    className={`inline-flex items-center gap-1.5 rounded-lg px-4 py-2 text-sm font-semibold ${validadas === piezas.length
      ? 'bg-action text-white hover:bg-action-hover' : 'border border-line bg-surface hover:bg-app-soft'}`}>
    <Download aria-hidden="true" className="w-4 h-4" />Descargar {total} {total === 1 ? 'validada' : 'validadas'} (ZIP)</a>;
  const lateral = panel === 'silabo' || panel === 'norma';

  const centroPieza = () => {
    if (!pieza) return <Card title={`${bloques.find(b => b.numero === bloque)?.nombre} terminado`}>
      <div className="space-y-4">
        <Alert tone="success">Las {piezas.length} piezas están validadas.</Alert>
        <p className="text-sm">La carpeta queda ordenada por momento, con su guía y sus herramientas.</p>
        {descarga}
      </div></Card>;
    const rotulo = `Momento ${pieza.momento} · Pieza ${piezas.indexOf(pieza) + 1} de ${piezas.length}`;
    if (pieza.esGuia && pieza.estado === 'sin_generar') return <Preparar key={bloque} aid={aid} bloque={bloque}
      nombre={bloques.find(b => b.numero === bloque)!.nombre} piezas={piezas} momentos={datos.momentos} ocupado={ocupado}
      onPreparar={accion => ejecutar(accion, d => setActual(inicial(piezasDe(d, bloque))))} onError={fallo} />;
    if (pieza.recursoId && pieza.estado !== 'generando') {
      const porGenerar = pieza.esGuia ? piezas.filter(x => x.momento === pieza.momento && x.estado === 'espera').length : 0;
      const hayMas = siguiente(piezas, pieza.clave);
      return <Recurso key={`${aid}:${pieza.recursoId}`} aid={aid} rid={pieza.recursoId} puedeValidar onVolver={onMomentos}
        onSesionVencida={onSesionVencida} onTrabajos={onTrabajos} secuencia={{
          rotulo, ocupado, conPanel: lateral, ia: panel === 'ia', onIa: () => alternar('ia'),
          textoValidar: alertas => `${porGenerar ? `Validar guía y generar ${porGenerar} ${porGenerar === 1 ? 'herramienta' : 'herramientas'}`
            : 'Validar y seguir'}${alertas ? ` (${alertas} ${alertas === 1 ? 'alerta' : 'alertas'})` : ''} →`,
          onValidado: () => { void alValidar(pieza); },
          onCambio: () => { recargar().catch(fallo); },
          onEditando: e => { editando.current = e; },
          onDespues: otra ? () => elegir(otra.clave) : undefined,
          onSiguiente: hayMas ? () => elegir(hayMas) : undefined,
          aviso: pieza.antesDeGuia ? <Alert tone="info">Se generó sin la guía del momento {pieza.momento}. Conviene validar primero la guía.</Alert>
            : pieza.porRegenerar && <Alert tone="warning"><span className="flex flex-wrap items-center justify-between gap-2">
            <span>{pieza.esGuia ? 'El contexto del momento cambió después de generar esta guía.'
              : 'Se generó antes de validar la guía o de cambiar el contexto del momento.'} Puedes regenerarla o validarla como está.</span>
            <Button size="sm" variant="secondary" loading={ocupado} icon={<RefreshCw aria-hidden="true" className="w-4 h-4" />}
              onClick={() => { if (puedeSalir()) void regenerar(pieza); }}>Regenerar</Button></span></Alert>,
        }} />;
    }
    const faltan = piezas.filter(x => x.momento === pieza.momento && !x.esGuia && (x.estado === 'sin_generar' || x.estado === 'error')).length;
    return <Card title={nombrePieza(pieza)} description={rotulo}>
      <div className="space-y-4">
        {pieza.estado === 'generando' && <>
          <Alert tone="info" role="status"><b>Se está generando.</b> Aparecerá aquí sola cuando esté lista. Las herramientas se
            generan una a la vez; un cuestionario o un simulacro tarda más.</Alert>
          {otra && <div className="flex flex-wrap items-center gap-3 text-sm">
            <span>Ya está lista <b>{nombrePieza(otra)}</b> del momento {otra.momento}.</span>
            <Button variant="secondary" onClick={() => elegir(otra.clave)}>Revisar mientras espero</Button></div>}
        </>}
        {pieza.estado === 'espera' && <p className="text-sm">Se genera cuando valides la guía de estudio del momento {pieza.momento}.</p>}
        {pieza.estado === 'error' && <>
          <Alert tone="danger">No se pudo generar esta pieza.</Alert>
          <Button loading={ocupado} onClick={() => regenerar(pieza)}>Generar de nuevo</Button></>}
        {pieza.estado === 'sin_generar' && <>
          <p className="text-sm">{faltan === 1 ? 'Falta generar esta herramienta' : `Faltan por generar ${faltan} herramientas`} del
            momento {pieza.momento}.</p>
          <Button loading={ocupado} onClick={() => generarMomento(pieza)}>{faltan === 1 ? 'Generar' : `Generar las ${faltan}`}</Button></>}
      </div>
    </Card>;
  };

  return <>
    <div className="flex flex-wrap items-end justify-between gap-x-8 gap-y-3">
      <div className="min-w-0">
        <button type="button" onClick={() => { if (puedeSalir()) onVolver(); }} className="text-sm text-muted hover:text-fg">← Mis Proyectos Formativos</button>
        <h1 className="text-2xl font-bold mt-1 break-words">{nombre}</h1>
        {bloques.length > 1 ? <div role="group" aria-label="Parcial" className="flex flex-wrap gap-2 mt-2">{bloques.map(b =>
          <button key={b.numero} type="button" aria-pressed={b.numero === bloque} onClick={() => cambiarBloque(b.numero)}
            className={`rounded-lg border px-3 py-1 text-sm ${b.numero === bloque ? 'border-highlight bg-highlight-soft font-bold' : 'border-line bg-surface'}`}>
            {b.nombre}</button>)}</div> : <p className="text-sm text-muted mt-1">{bloques[0].nombre}</p>}
      </div>
      <div className="min-w-[220px] max-w-md flex-1">
        <p className="text-sm" role="status"><b>{validadas} de {piezas.length}</b> piezas validadas</p>
        <div className="mt-1.5 h-2 overflow-hidden rounded-full bg-app-soft" aria-hidden="true">
          <div className="h-full bg-success transition-all" style={{ width: `${piezas.length ? validadas / piezas.length * 100 : 0}%` }} /></div>
      </div>
      <div className="flex flex-wrap gap-2">
        <Button variant="secondary" aria-expanded={panel === 'norma'} onClick={() => alternar('norma')}>Norma y pesos</Button>
        {momento && <Button variant="secondary" aria-expanded={panel === 'silabo'} onClick={() => alternar('silabo')}>Sílabo y contexto</Button>}
        <Button variant="secondary" onClick={() => { if (puedeSalir()) onMomentos(); }}>Vista por momentos</Button>
        {descarga}
      </div>
    </div>
    {error && <Alert tone="danger" role="alert">{error}</Alert>}
    <div className={`grid grid-cols-[minmax(0,1fr)] items-start gap-6 lg:grid-cols-[290px_minmax(0,1fr)] ${lateral
      ? 'xl:grid-cols-[290px_minmax(0,1fr)_360px]' : ''}`}>
      <Orden aid={aid} resumen={datos.resumen} piezas={piezas} momentos={datos.momentos} actual={actual} onElegir={elegir} />
      {lateral && <aside aria-label={panel === 'norma' ? 'Norma y pesos' : 'Sílabo y contexto'}
        className="min-w-0 space-y-4 lg:col-start-2 xl:col-start-3 xl:row-start-1 xl:sticky xl:top-4 xl:max-h-[calc(100vh-2rem)] xl:overflow-y-auto">
        {panel === 'norma' ? <NormaModalidad plan={datos.plan} aid={aid} lector={false} conPreparar={false} onError={fallo}
          onPlan={plan => setDatos(d => d && { ...d, plan })} />
          : momento && <section key={momento.numero} className="space-y-5 rounded-xl border border-line bg-surface p-5">
            <h2 className="font-bold">Momento {momento.numero} · {momento.titulo}</h2>
            <SilaboMomento momento={momento} />
            <ContextoDocente aid={aid} momento={momento} lector={false} onError={fallo}
              onCambio={() => { recargar().catch(fallo); }} />
          </section>}
      </aside>}
      <div ref={centro} tabIndex={-1} aria-label="Pieza en revisión" role="region"
        className="min-w-0 space-y-6 outline-none lg:col-start-2 xl:row-start-1">{centroPieza()}</div>
    </div>
  </>;
}

/** La lista en orden, con el estado de cada pieza. Lo que espera su guía no se puede abrir. */
function Orden({ aid, resumen, piezas, momentos, actual, onElegir }: { aid: string; resumen: ResumenDescarga; piezas: Pieza[]; momentos: MomentoDetalle[]; actual: string | null;
  onElegir: (clave: string) => void }) {
  const numeros = [...new Set(piezas.map(p => p.momento))];
  const nota: Partial<Record<Pieza['estado'], string>> = { generando: 'generando', espera: 'tras la guía', error: 'falló', sin_generar: 'sin generar' };
  return <nav aria-label="Orden de validación"
    className="min-w-0 max-h-60 space-y-3 overflow-y-auto rounded-xl border border-line bg-surface p-3 lg:sticky lg:top-4 lg:max-h-[calc(100vh-2rem)]">
    {numeros.map(n => {
      const suyas = piezas.filter(p => p.momento === n);
      const descargables = resumen.momentos.find(m => m.numero === n)?.validados ?? 0;
      return <section key={n} aria-labelledby={`orden-${n}`}>
        <div className="flex items-start justify-between gap-2 px-2 pb-1">
          <h2 id={`orden-${n}`} className="text-sm font-bold">Momento {n}
            <span className="block text-xs font-normal text-muted">{momentos.find(m => m.numero === n)?.fase.nombre}</span></h2>
          <span className="shrink-0 text-xs text-muted">{suyas.filter(p => p.estado === 'validada').length} de {suyas.length}</span>
        </div>
        <ol>{suyas.map(p => {
          const texto = nota[p.estado] ?? (p.porRegenerar ? 'por regenerar' : p.estado === 'lista' && p.conAlertas ? 'con alertas' : '');
          return <li key={p.clave}><button type="button" disabled={p.estado === 'espera'} aria-current={p.clave === actual ? 'step' : undefined}
            onClick={() => onElegir(p.clave)}
            className={`grid w-full grid-cols-[22px_minmax(0,1fr)_auto] items-center gap-2 rounded-lg border px-2 py-1.5 text-left text-sm disabled:cursor-default disabled:text-muted ${p.clave === actual
              ? 'border-highlight bg-highlight-soft font-semibold' : 'border-transparent enabled:hover:bg-app-soft'}`}>
            <Marca pieza={p} numero={piezas.indexOf(p) + 1} />
            <span className="min-w-0 leading-tight">{nombrePieza(p)}
              <span className="block text-xs font-normal text-muted">{nombreAmbito(p.ambito.id)}
                {p.peso > 0 && ` · ${p.peso.toLocaleString('es-EC', { maximumFractionDigits: 2 })} %`}</span></span>
            <span className={`text-xs font-normal ${p.estado === 'error' ? 'text-danger' : p.porRegenerar || texto === 'con alertas' ? 'text-warning' : 'text-muted'}`}>
              {texto}{p.estado === 'validada' && <span className="sr-only"> validada</span>}</span>
          </button></li>;
        })}</ol>
        {descargables > 0 && <a href={urlDescarga(aid, n)} download
          className="mt-2 flex items-center justify-center gap-1.5 rounded-lg border border-line px-2 py-1.5 text-sm font-semibold hover:bg-app-soft">
          <Download aria-hidden="true" className="h-4 w-4" />Descargar momento {n} (ZIP)</a>}
      </section>;
    })}
  </nav>;
}

function Marca({ pieza: p, numero }: { pieza: Pieza; numero: number }) {
  const base = 'grid h-[22px] w-[22px] place-items-center rounded-full border text-[11px] font-bold';
  if (p.estado === 'validada') return <span aria-hidden="true" className={`${base} border-transparent bg-success text-surface`}><Check className="h-3.5 w-3.5" /></span>;
  if (p.estado === 'generando') return <span aria-hidden="true" className={`${base} animate-spin border-2 border-info border-r-transparent`} />;
  if (p.estado === 'error') return <span aria-hidden="true" className={`${base} border-danger text-danger`}><AlertTriangle className="h-3 w-3" /></span>;
  return <span aria-hidden="true" className={`${base} ${p.estado === 'lista' ? 'border-highlight text-action-ink' : 'border-line text-muted'}`}>{numero}</span>;
}

/** Arranque del bloque: contexto opcional de cada momento, costo estimado y un botón que genera las guías que faltan. */
function Preparar({ aid, bloque, nombre, piezas, momentos, ocupado, onPreparar, onError }: { aid: string; bloque: number; nombre: string;
  piezas: Pieza[]; momentos: MomentoDetalle[]; ocupado: boolean; onPreparar: (accion: () => Promise<unknown>) => void;
  onError: (e: unknown) => void }) {
  const [lote, setLote] = useState<LoteParcial | null>(null);
  const [textos, setTextos] = useState<Record<number, string>>(() =>
    Object.fromEntries(momentos.map(m => [m.numero, m.contexto_docente?.texto ?? ''])));
  useEffect(() => {
    let vigente = true;
    loteParcial(aid, bloque).then(l => { if (vigente) setLote(l); }).catch(e => { if (vigente) onError(e); });
    return () => { vigente = false; };
  }, [aid, bloque, onError]);

  const guias = piezas.filter(p => p.esGuia && p.estado === 'sin_generar');
  const conGuia = new Set(guias.map(p => p.momento));
  // Momentos sin guía posible (la política excluye la IA): sus herramientas no esperan a nadie y salen ahora.
  const directos = [...new Set(piezas.filter(p => !piezas.some(x => x.esGuia && x.momento === p.momento) && p.estado === 'sin_generar').map(p => p.momento))];
  const herramientas = (n: number) => piezas.filter(p => p.momento === n && !p.esGuia);
  const yaHechas = piezas.filter(p => conGuia.has(p.momento) && !p.esGuia && p.recursoId).length;
  const costo = lote && lote.costo_usd + guias.length * (lote.costo_guia_usd ?? 0);

  const preparar = () => onPreparar(async () => {
    // Primero el contexto: la API lo valida y la guía se genera con él. Si algo no pasa, no se encola nada.
    for (const m of momentos.filter(x => conGuia.has(x.numero))) {
      const texto = textos[m.numero] ?? '';
      if (texto.trim() !== (m.contexto_docente?.texto ?? '')) await guardarContexto(aid, m.numero, m.contexto_docente?.revision ?? 0, texto);
    }
    for (const g of guias) await generar(aid, g.ambito, [g.herramienta]);
    for (const n of directos) await prepararParcial(aid, bloque, n);
  });

  return <Card title={`Preparar ${nombre}`} description={`${guias.length === 1 ? 'Primero se genera la guía de estudio'
    : `Primero se generan las ${guias.length} guías de estudio`}; al validar cada una, se generan las herramientas de su momento.`}>
    <div className="space-y-5">
      <div className="grid gap-4 md:grid-cols-2">{momentos.filter(m => conGuia.has(m.numero)).sort((a, b) => a.numero - b.numero).map(m =>
        <div key={m.numero} className="space-y-2 rounded-lg border border-line p-4">
          <h3 className="text-sm font-bold">Momento {m.numero} · {m.fase.nombre}</h3>
          <p className="text-sm text-muted">1 guía y {herramientas(m.numero).length} {herramientas(m.numero).length === 1 ? 'herramienta' : 'herramientas'}</p>
          <label className="block text-sm">Contexto del docente (opcional)
            <textarea value={textos[m.numero] ?? ''} maxLength={6000} rows={4} disabled={ocupado}
              onChange={e => setTextos(t => ({ ...t, [m.numero]: e.target.value }))}
              className="mt-1 w-full rounded-md border border-line bg-surface px-3 py-2 text-sm text-fg" /></label>
          <p className="text-xs text-muted">Sin datos personales y sin pedir que se resuelva la evidencia.</p>
        </div>)}</div>
      {yaHechas > 0 && <Alert tone="warning">Ya hay {yaHechas} {yaHechas === 1 ? 'herramienta generada' : 'herramientas generadas'} sin
        la guía. Se conservan; al validar la guía podrás regenerarlas o validarlas como están.</Alert>}
      <div className="flex flex-wrap items-center gap-3">
        <Button onClick={preparar} loading={ocupado} disabled={!lote}>{guias.length === 1 ? 'Generar la guía' : 'Preparar el bloque'}</Button>
        {costo !== null && <p className="text-sm text-muted">Costo estimado de todo lo que falta: <b className="text-fg">{dolares(costo)}</b> en
          horario de descuento, hasta {dolares(costo * FACTOR_HORARIO_NORMAL)} en horario normal.</p>}
        {lote && lote.fuera_del_tope > 0 && <Badge tone="info">y {lote.fuera_del_tope} herramientas más</Badge>}
      </div>
    </div>
  </Card>;
}
