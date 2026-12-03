## V3 · Plan de evaluación implícito en el sílabo (no fusionar todavía)

**Este PR se mantiene abierto como rama separada.** Se fusionará con `main` al final, cuando todo esté confirmado como funcional.

### Qué trae
- **V3-1 · Lector del PDF:** filas partidas entre páginas y aviso de celdas cortadas desde el SGA.
- **V3-2 · Norma RRA por modalidad:**
  - presencial: 2 parciales por fecha, cada uno sobre 100;
  - en línea y distancia: 1 bloque;
  - semipresencial (híbrida): pendiente.
- **V3-3 · Clasificador:** reglas con los rótulos del prompt institucional, más IA solo para las columnas sin rótulo, una vez por versión del sílabo.
- **V3-4 · Pesos y auditor:** reparto de cada calificación y alertas de lo que falta.
- **V3-5 · API y pantalla:** `GET /asignaturas/{aid}/plan-evaluacion` y la vista del plan en los momentos.
- **V3-6 · Herramientas nuevas:**
  - guía de la práctica con guía de observación;
  - ficha del foro con rúbrica;
  - guía de la tarea autónoma;
  - prueba diagnóstica;
  - guía de la entrega con lista de cotejo;
  - insumo de respaldo;
  - simulacro acumulativo del parcial (ámbito `M1-M2`).
- **V3-7 · Verificación:** los 4 sílabos piloto con DeepSeek, costo medido y [docs/plan-evaluacion.md](docs/plan-evaluacion.md).

Incluye también el trabajo previo de la V2 que aún no está en `main`: cuentas locales de prueba, guía de estudio con fuentes, panel de consumo y contrato 2.0.

### Validación
Hecha en una copia limpia de `origin/V3-SilabosPesos`, commit `066eed7`:
- **Backend:** 1 544 pruebas pasan (21 omitidas, 4 deseleccionadas).
- **Frontend:** 37 unitarias y 42 de navegador, tipos y build.
- **Punta a punta local:** con el worker real y DeepSeek, las 7 herramientas nuevas se encolan desde el plan, quedan «listo», se validan y se descargan en Word y HTML.
- **Pilotos:** las 19 muestras de las herramientas nuevas pasan el verificador.

### Pendiente antes de fusionar
- [ ] Confirmar el promedio 50/50 de los parciales presenciales.
- [ ] Definir la norma semipresencial (híbrida).
- [ ] Revisión del área académica del formato de las herramientas nuevas.
- [ ] Rotar las claves de DeepSeek, SearchAPI y Elsevier, y activar TLS estricto en producción.

🤖 Generated with [Claude Code](https://claude.com/claude-code)
