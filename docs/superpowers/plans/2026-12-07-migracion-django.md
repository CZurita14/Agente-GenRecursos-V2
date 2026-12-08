# Migración de la V2 a Django + DRF: plan de implementación (rev. 2)

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Pasar el backend de la V2 (`Agente-GenRecursos-V2`) de FastAPI y psycopg directo al stack institucional (Python 3.14, uv, Django 6.1.2, DRF, simplejwt, ORM de Django) sin que cambie nada de lo que ven el docente, el frontend, el worker ni el Monitor de Agentes.

**Architecture:** El trabajo avanza en cinco etapas:

1. **Congelar el contrato.** Las pruebas de contrato HTTP fijan el comportamiento actual y pasan contra FastAPI.
2. **Django sobre el mismo SQL.** Un puente de conexión hace que el código SQL actual corra sobre la conexión de Django. Así FastAPI y Django comparten base y transacciones mientras conviven.
3. **Capa web en Django.** Contenedor de servicios, sesión JWT, middlewares, vistas, servidor del Monitor y worker.
4. **ORM.** Recién con Django sirviendo el contrato completo, el acceso a datos pasa al ORM, módulo por módulo.
5. **Corte y retiro de FastAPI.**

El dominio (agentes, herramientas, llm, exportar, sílabo, SGA, evaluación, momentos) no cambia, salvo cómo obtiene la base de datos.

**Tech Stack:** Python 3.14, uv, Django 6.1.2, djangorestframework 3.18.3, djangorestframework-simplejwt 5.5.1, django-cors-headers, django-environ, drf-spectacular, psycopg 3 (`binary` y `pool`), uvicorn (ASGI), pytest, pytest-django, factory-boy, PostgreSQL 18 y React 18 (sin cambios). `redis`, `msal`, `django-filter` y `whitenoise` se instalan y no se usan.

**Spec:** El comportamiento de la V2 en `6853b25` (rama `V3-SilabosPesos`), más estas decisiones del usuario del 2026-12-07:
- El stack del `pyproject.toml` del SGI es obligatorio, con `django==6.1.2` exacto.
- La sesión es JWT en cookie httponly.
- Se usan el ORM y las migraciones de Django.
- `redis` y `msal` se instalan sin uso.
- El trabajo va en la rama `migracion-django`.

La revisión del plan completo (rev. 1 → rev. 2) está en `.superpowers/sdd/2026-12-07-migracion-django/revision-plan-rev1.md`.

## Global Constraints

- **Cero cambios en `frontend/`.** Si una tarea necesita tocarlo, se detiene y se pregunta.
- **Contrato HTTP idéntico:**
  - Las 46 rutas (más HEAD en `/salud/vivo` y `/salud/listo`), sin barra final.
  - Los mismos códigos: 200, 201, 202, 204, 400, 401, 403, 404, 405, 408, 409, 413, 415, 422, 429, 500 y 503.
  - Los errores salen como `{"detail": "<texto>"}`, con los mismos textos y sin eco de lo recibido. 429 lleva `Retry-After`.
  - El JSON se codifica como `jsonable_encoder`: fechas con `isoformat()` (`+00:00`, nunca `Z`), un `Decimal` entero sale como `int` y un UUID como `str`.
- **Mismas cookies:** `sesion` y `consumo`, con `httponly`, `secure`, `samesite=lax`, `path=/` y el mismo `max_age`. Al borrarlas también se emiten `Secure` y `HttpOnly`. Solo cambia el contenido de `sesion`, que pasa a ser un JWT.
- **Cambios aceptados y documentados** (las únicas diferencias permitidas, fijadas por el contrato):
  - `LimiteJSON` pasa a correr antes de autenticar. Sus 408 y 413 llevan CORS.
  - Una ruta con barra final da 404 JSON en lugar de la redirección 307 de Starlette.
  - Después del corte, cada docente ingresa una vez más.
- **Dependencias:** las del pyproject del SGI, más las del sistema: `pydantic>=2.12`, `pydantic-settings>=2.11`, `openai>=1.100`, `httpx>=0.28`, `PyYAML`, `python-docx`, `python-pptx`, `reportlab`, `matplotlib`, `numpy`, `scikit-learn`, `onnxruntime`, `tokenizers` y `psycopg[pool]`. El grupo `ciencia` sigue opcional. El grupo dev agrega `pdfplumber` y `starlette` (para el `TestClient` del contrato).
- **`requirements.lock` sale de `uv export`.** Una prueba exige que coincida con `uv.lock`.
- **Pruebas:**
  - Se llaman `prueba_*.py`.
  - La línea base es 1 689 aprobadas y 21 omitidas, medida sobre `6853b25`.
  - El conteo nunca baja, salvo las pruebas que una tarea retire de forma explícita con su justificación en `progress.md`.
- **Pydantic sigue en el dominio y en la validación de las entradas HTTP.** Los 23 prompts de las pasadas tienen que salir idénticos.
- **La cola sigue en PostgreSQL.** `_TOMAR` queda en SQL literal.
- **Privacidad:**
  - Nunca leer ni imprimir `Silabos/`, `.env`, claves ni tokens.
  - Los registros no guardan prompts.
  - `django.request` y `django.server` van silenciados, porque las rutas llevan correos.
- **Vocabulario:** «Proyecto Formativo» en textos y mensajes. Los identificadores internos quedan como están.
- **Git:**
  - Nunca `git add -A`.
  - Push solo con aprobación del usuario.
  - Trailer: `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`.
  - Cada tarea agrega una entrada a `progress.md`.
- **Comandos de prueba:**
  - Backend: `cd backend && uv run pytest -q -m "not servidor and not modelo"`.
  - Contrato contra Django: `API_IMPL=django uv run pytest tests/contrato -q`.
  - Frontend: `npm --prefix frontend test`.

## Review Focus

1. **Cuotas por IP bajo Django.** Dos clientes con IP distinta no comparten cuota, y `X-Forwarded-For` solo cuenta si viene de un proxy confiable. Prueba en la Tarea 9.
2. **`statement_timeout` y candados de sesión.** No se filtran de una solicitud a la siguiente sobre conexiones reutilizadas. Prueba en la Tarea 6.
3. **Bitácoras.** La llamada LLM, el ingreso y el registro de acceso sobreviven aunque falle la transacción del llamador. Prueba en la Tarea 6.
4. **Base de producción existente.** Se adopta sin alterar ninguna columna, índice ni dato, y se puede volver a la imagen FastAPI. Pruebas en las Tareas 5 y 8.
5. **Cookie opaca vieja, cuenta desactivada y salir.** Dan 401 en la siguiente solicitud, nunca 500. Prueba en la Tarea 8.

---

### Task 0: Python 3.14, uv y lock sobre FastAPI

**Files:**
- Modify: `backend/pyproject.toml` (`requires-python = ">=3.14"` y `[tool.uv]`; dependencias sin cambios)
- Create: `backend/uv.lock`
- Modify: `backend/requirements.lock` (regenerado con `uv export --no-dev --no-hashes --frozen`)
- Modify: `infra/Dockerfile.backend` (`python:3.14-slim` fijado por digest)
- Create: `backend/tests/test_lock.py` (`requirements.lock` es igual a la salida de `uv export`)

- [ ] **Step 1:** Medir la línea base con el venv actual: 1 689 aprobadas y 21 omitidas; `npm --prefix frontend test`, anotar el número.
- [ ] **Step 2:** `uv venv --python 3.14` y `uv sync --extra dev`. Si una dependencia no tiene wheel cp314, se detiene y se informa.
- [ ] **Step 3:** Escribir `test_lock.py` → FAIL. Regenerar el lock → PASS. `test_infra_config.py` en verde.
- [ ] **Step 4:** Suite completa en 3.14 → la línea base. `docker compose -f infra/compose.yaml build` sin errores.
- [ ] **Step 5:** Commit `chore: Python 3.14, uv y lock exportado`.

### Task 1: Pruebas de contrato HTTP

**Files:**
- Create: `backend/tests/contrato/conftest.py`, `backend/tests/contrato/escenario.py`
- Create: `backend/tests/contrato/test_contrato_rutas.py`, `test_contrato_seguridad.py`, `test_contrato_formato.py`
- Create: `backend/tests/contrato/golden/*.json`

**Interfaces:**
- Produces: fixture `cliente_api`, que es un `starlette.testclient.TestClient` sobre la app ASGI que elige `API_IMPL` (`fastapi`, por omisión, o `django`), con `base_url="https://api.test"` y `Origin` igual a `config.api_origen`. Para `fastapi`, la app se construye con `crear_app(config, transporte=…, conexion=…)` sobre la misma base que la prueba.
- Produces: `escenario_completo(conn) -> Escenario`. Siembra un Proyecto Formativo importado del SGA simulado, recursos generados y validados con el cliente LLM falso de `test_generacion_api.py`, un chat, un plan de evaluación con pesos, una cuenta local y un token del monitor. Hay dos configuraciones: `config_sga` y `config_cuentas_locales`.
- Produces: `rutas_de(app) -> list[tuple[str, str]]`, que en FastAPI se genera desde `crear_app().routes`.

- [ ] **Step 1: Pruebas de rutas.**
  - `test_inventario_rutas`: `len(rutas_de(app)) == 46`.
  - Una prueba parametrizada por ruta compara el código de estado, el `Content-Type` y el JSON con el golden. Normaliza los UUID y las fechas **solo por su valor**: el texto de la fecha (`+00:00`) y los números (`1234`, no `1234.0`) se comparan tal cual.
  - Las descargas (`/exportar` en HTML, PDF, Word y PowerPoint, `/descarga`, `/descarga/resumen` e imágenes) comparan las cabeceras exactas: `Content-Type`, `Content-Disposition`, `Cache-Control` y `X-Content-Type-Options`.
- [ ] **Step 2: Pruebas de seguridad, con aserciones exactas.**
  - POST sin `Origin` → 403 «Origen no permitido».
  - Protegida sin cookie → 401 «Sesión requerida».
  - Rutas públicas (`/salud`, `/auth/modo`, `/v1/*` con Bearer, POST `/auth/ingresar` y `/auth/prueba`) → sin sesión.
  - `/v1/*` sin `MONITOR_TOKEN_HASH` → 503. Bearer incorrecto → 401.
  - `/salud/vivo` y `/salud/listo` con GET y HEAD → no consumen cuota.
  - Cuerpo inválido, campo extra, entero como texto, UUID mal formado en la ruta y `numero` fuera de 1–20 → 422 «Solicitud no válida».
  - JSON mayor que `api_json_max_bytes` → 413 con CORS. POST anónimo grande → 413. Carga lenta → 408 «Se agotó el tiempo de carga».
  - PDF que no es PDF → 415. Crear cuenta → 201.
  - Cuota excedida → 429 con `Retry-After`. 429 del chat con `Retry-After`.
  - Base caída (fixture que cierra la conexión y hace fallar `ensure_connection`) → 503 «Servicio temporalmente no disponible».
  - Servidor de IA caído → 503 «Servidor de IA no disponible».
  - Ruta desconocida → 404 JSON. Método no permitido → 405 JSON con texto fijo.
  - Preflight CORS de origen permitido → cabeceras iguales a las de hoy.
  - Cookies de ingreso y de salida → atributos exactos.
  - Salir y repetir → 401. Cuenta desactivada → 401 en la siguiente solicitud.
- [ ] **Step 3: `test_contrato_formato.py`.** Una fecha `datetime(…, tzinfo=UTC)` sale como `…+00:00`. `sum()` de un `bigint` sale como entero.
- [ ] **Step 4:** Generar el golden con `API_IMPL=fastapi`. Revisarlo a mano: sin datos personales.
- [ ] **Step 5:** `uv run pytest tests/contrato -q` → todo pasa contra FastAPI.
- [ ] **Step 6:** Commit `test(contrato): congelar el contrato HTTP de la V2`.

### Task 2: Errores de dominio sin FastAPI

**Files:**
- Create: `backend/app/errores.py`
- Modify: `backend/app/asignaturas/servicio.py`, `backend/app/chat/ejecutor.py`, `backend/app/chat/servicio.py`, `backend/app/momentos/servicio.py` y `backend/app/recursos/servicio.py`
- Modify: `backend/app/api/errores.py`
- Modify: `backend/tests/test_asignaturas_api.py`, `test_asignaturas_concurrencia.py`, `test_generacion_api.py` y `test_sga_sincronizar.py` (de `HTTPException` / `.status_code` a `ErrorDominio` / `.codigo`)

**Interfaces:**
- Produces: `class ErrorDominio(Exception)`, construida como `ErrorDominio(codigo: int, mensaje: str, reintentar: int | None = None)`, con los atributos `codigo`, `mensaje` y `reintentar`.

- [ ] **Step 1:** `test_errores_dominio.py::test_dominio_no_importa_fastapi_ni_starlette`. Recorre `app/` salvo `app/api/`, `app/monitor_servidor.py` y `app/servidor.py`. Debe dar FAIL en 5 archivos.
- [ ] **Step 2:** Reemplazar en los servicios. Los 429 de `chat/servicio.py:33,35` pasan `reintentar`. El manejador FastAPI mapea a `{"detail"}`, con `Retry-After` si hay `reintentar`.
- [ ] **Step 3:** Suite completa y contrato → verde.
- [ ] **Step 4:** Commit `refactor: errores de dominio independientes del framework`.

### Task 3: Pruebas con el nombre del estándar

**Files:**
- Rename: `backend/tests/**/test_*.py` → `prueba_*.py`, con `git mv`. `conftest.py` no cambia.
- Modify: `backend/pyproject.toml` (`python_files = ["prueba_*.py"]`)
- Modify: `infra/Dockerfile.backend:23` (`rm -f … prueba_cd_*.py`) y la prueba de infraestructura que fija ese texto

- [ ] **Step 1:** `git mv` de cada archivo.
- [ ] **Step 2:** `pytest --collect-only -q | tail -1` → el mismo conteo que antes, más el contrato. Si baja, se detiene.
- [ ] **Step 3:** Suite completa → verde.
- [ ] **Step 4:** Commit `test: nombres prueba_*.py del estándar institucional`.

### Task 4: Esqueleto Django que convive con FastAPI

**Files:**
- Create: `backend/manage.py`, `backend/config/{__init__,settings,urls,asgi}.py` y `backend/app/nucleo/{__init__,apps}.py` (etiqueta `nucleo`)
- Modify: `backend/pyproject.toml` (fusión de dependencias según Global Constraints; `DJANGO_SETTINGS_MODULE = "config.settings"`), `backend/uv.lock` y `backend/requirements.lock`
- Modify: `infra/Dockerfile.backend` (`COPY backend/config` y `backend/manage.py`; la etapa `pruebas` instala el grupo dev desde el lock)
- Create: `backend/tests/prueba_settings.py`
- Modify: `docs/desarrollo-api.md` (el usuario de la base de pruebas necesita `CREATEDB`)

**Interfaces:**
- Produces: `config.settings` lee con `django-environ` las mismas variables que `app/config.py`. Agrega dos nuevas, `DJANGO_SECRET_KEY` y `JWT_CLAVE`, también en `validar_configuracion`, `.env.example`, `infra/compose.yaml` y `docs/operacion.md`.

- [ ] **Step 1:** `prueba_settings.py` comprueba:
  - `APPEND_SLASH is False`, `USE_TZ is True` y `DEBUG` falso por omisión.
  - `INSTALLED_APPS` es exactamente `contenttypes`, `auth`, `rest_framework`, `drf_spectacular`, `corsheaders` y `nucleo` (sin admin, sessions ni `token_blacklist`).
  - Sin `CsrfViewMiddleware`.
  - `ALLOWED_HOSTS` incluye `DOMINIO`, `127.0.0.1`, `localhost` y `api.test`.
  - `DATA_UPLOAD_MAX_MEMORY_SIZE is None`.
  - CORS: origen `[config.api_origen]`, credenciales, métodos `GET/POST/PUT/DELETE` y cabecera `Content-Type`.
  - `REST_FRAMEWORK` con `DEFAULT_AUTHENTICATION_CLASSES = []`, `DEFAULT_PERMISSION_CLASSES = [AllowAny]`, `DEFAULT_METADATA_CLASS = None` y parser y renderer propios (los produce la Tarea 9; aquí, rutas declaradas).
  - `DATABASES`: `CONN_MAX_AGE = 0` y `OPTIONS["pool"] = {"min_size": 1, "max_size": 10}`. Hay un segundo alias, `independiente`, sobre la misma base con `autocommit`.
  - `LOGGING` silencia `django.request` y `django.server`.
- [ ] **Step 2:** La prueba falla. Crear el esqueleto. La prueba pasa.
- [ ] **Step 3:** `uv run python manage.py check` sin errores. Suite y contrato con FastAPI en verde. `docker compose build` sin errores.
- [ ] **Step 4:** Commit `feat(django): esqueleto con el stack institucional`.

### Task 5: Esquema adoptado por Django con paridad exacta

**Files:**
- Move: `backend/app/db/migraciones/*.sql` (23 archivos, sin cambios) → `backend/app/nucleo/sql/`. `app/db/migrar.py` lee la nueva ruta.
- Create: `backend/app/nucleo/models.py` (26 modelos con el mismo `db_table`)
- Create: `backend/app/nucleo/migrations/0001_initial.py`: `SeparateDatabaseAndState`, con `database_operations=[RunSQL(<los 23 SQL en orden>)]` y `state_operations=[CreateModel…]`
- Create: `backend/app/db/esquema.py`, `backend/app/nucleo/management/commands/adoptar_esquema.py`
- Create: `backend/tests/prueba_paridad_esquema.py`

**Interfaces:**
- Produces: `firma(conn, esquema: str) -> dict`. Normaliza desde `pg_catalog` las columnas, los defaults, las restricciones (FK con `on delete`), los índices (incluidos los parciales) y las secuencias. Ignora `migracion`, `django_*` y las tablas de `auth` de Django.
- Produces: `manage.py adoptar_esquema`. En una base con la tabla `migracion` y las 23 migraciones aplicadas, compara la `firma` con la esperada. Si coincide, ejecuta `migrate nucleo 0001 --fake` y luego `migrate`. Si no coincide, se detiene con un error que nombra la diferencia (sin datos). En una base vacía, ejecuta `migrate`.

- [ ] **Step 1:** Escribir las pruebas:
  - `test_migrate_igual_a_sql`: la `firma` del esquema creado con `aplicar_migraciones` es igual a la del creado con `migrate`.
  - `test_modelos_sin_cambios_pendientes`: `makemigrations --check --dry-run` termina con código 0.
  - `test_adoptar_base_existente`: siembra datos con el escenario, ejecuta `adoptar_esquema` y comprueba que la firma y el conteo de filas por tabla no cambian.
  - `test_adoptar_rechaza_esquema_distinto`.
- [ ] **Step 2:** Correrlas → FAIL.
- [ ] **Step 3:** Escribir los modelos de modo que `makemigrations --check` no detecte diferencias con el estado de la 0001. La base solo se crea con el SQL literal, así que la paridad sale por construcción.
- [ ] **Step 4:** Las pruebas pasan. Suite y contrato en verde.
- [ ] **Step 5:** Commit `feat(django): esquema adoptado con paridad verificada`.

### Task 6: Puente de conexión (el SQL actual sobre la conexión de Django)

**Files:**
- Modify: `backend/app/db/conexion.py`. `conectar()` devuelve la conexión psycopg subyacente de Django para el alias `default`, con `row_factory=dict_row` y los loaders de `jsonb` de psycopg (no los de Django).
- Modify: `backend/app/db/pool.py`. `PoolConexiones` entrega esa conexión y, al devolverla, ejecuta `reset` (`statement_timeout`, `search_path`) como hoy.
- Create: `backend/app/db/crudo.py` (`filas(sql, params) -> list[dict]` y `independiente() -> ContextManager[psycopg.Connection]`, que usa el alias `independiente`)
- Modify: `worker.py:27-35` (`registrar_llamada`), `app/auth/servicio.py` (`_registrar`) y `app/control/servicio.py:45-60`, para que escriban con `independiente()`
- Modify: `control/servicio.py:55`, `api/admin.py:24`, `api/consumo.py:81` y `api/monitor_uti.py:53` (`set local statement_timeout` dentro de una transacción)
- Modify: `momentos/servicio.py:266-283` (el candado `pg_try_advisory_lock` usa el alias `independiente`, igual que hoy usa otra conexión)
- Modify: `backend/tests/conftest.py` (`conn` y `nueva_conexion` envuelven la conexión cruda de Django sobre la base de pruebas de pytest-django, con `transaction=True` y un esquema por prueba)

**Interfaces:**
- Produces: `conectar()` y `PoolConexiones` mantienen su firma. Todo el código existente funciona sin cambios sobre la base de Django.

- [ ] **Step 1:** Escribir las pruebas:
  - `test_timeout_no_se_filtra_a_la_siguiente_solicitud`.
  - `test_llamada_llm_queda_registrada_si_el_trabajo_falla`, con una falla dentro de una transacción.
  - `test_jsonb_llega_como_lista`.
  - `test_errores_de_base_conservan_psycopg`: una `UniqueViolation` sigue siendo un `psycopg.Error` con el puente.
- [ ] **Step 2:** Correrlas → FAIL.
- [ ] **Step 3:** Implementar el puente.
- [ ] **Step 4:** Suite completa (la línea base) y contrato con FastAPI en verde.
- [ ] **Step 5:** Commit `feat(db): el SQL actual corre sobre la conexión de Django`.

### Task 7: Contenedor de servicios

**Files:**
- Create: `backend/app/web/contenedor.py`
- Modify: `backend/app/nucleo/apps.py` (`ready()` llama a `construir(ajustes())`, salvo en pruebas)
- Modify: `backend/app/api/aplicacion.py` (`crear_app` obtiene sus servicios de `construir`, para que haya una sola fuente)
- Create: `backend/tests/prueba_contenedor.py`

**Interfaces:**
- Produces: `construir(config, *, transporte=None, auth=None, conexion=None) -> Contenedor`, que reproduce `aplicacion.py:42-96`:
  - perfiles y catálogo;
  - `ServicioAsignaturas`, `ServicioRecursos` y `ServicioMomentos`;
  - `ServicioAuth` con el proveedor SGA, o `None` (que da 503);
  - `ServicioCuentas`;
  - `ControlAcceso`, solo con `AUTH_SECRETO`;
  - el cliente `httpx` de `/salud`, con `contexto_tls`;
  - `ValueError` si se inyecta `auth` sin secreto.
- Produces: `obtener() -> Contenedor` y el fixture `contenedor_override(**inyecciones)`.

- [ ] **Step 1:** `prueba_contenedor.py`: el mismo comportamiento de configuración que hoy fijan `test_api.py` y `test_auth.py` (por ejemplo, `auth` sin secreto da `ValueError`).
- [ ] **Step 2:** Correrla → FAIL. Implementar. Correrla → PASS.
- [ ] **Step 3:** Suite y contrato con FastAPI en verde.
- [ ] **Step 4:** Commit `refactor: contenedor de servicios común a FastAPI y Django`.

### Task 8: Sesión JWT en cookie httponly

**Files:**
- Create: `backend/app/auth/jwt.py`
- Modify: `backend/app/auth/servicio.py` (`sesion_directa`, `identificar` y `salir`) y `backend/app/nucleo/migrations/0002_sesiones_opacas.py` (`RunSQL("delete from auth_sesion")`, con reverse no-op)
- Test: `backend/tests/prueba_auth_jwt.py`

**Diseño (decidido):**
- La fuente de verdad de la sesión es `auth_sesion`. Se conserva la estructura: `token_hash` guarda ahora `sha256(jti)`. No se usa la lista negra de simplejwt, porque `AccessToken` no la soporta.
- El token es un `rest_framework_simplejwt.tokens.AccessToken` creado sin `User`:
  - claims `sub` = correo y `jti`;
  - `exp` = 7 días;
  - `HS256` con `JWT_CLAVE`;
  - `TOKEN_TYPE_CLAIM = "token_type"`.
- `identificar(token)`:
  - Con longitud `> 1024` o no decodificable (`TokenError` o `InvalidToken`), devuelve `None`.
  - Si no, ejecuta el mismo `update auth_sesion set actividad=… where token_hash=sha256(jti) and vence>… and actividad>…-8h returning correo`.
- `salir` borra la fila. `restablecer` (admin) y `activar(False)` borran las filas del correo, como hoy. `cambiar_clave` del propio docente **no** cierra sesiones.

**Interfaces:**
- Produces: `emitir(correo: str) -> str`, `jti_de(token: str) -> str | None` y `LONGITUD_MAX = 1024`.

- [ ] **Step 1:** Escribir `prueba_auth_jwt.py`:
  - `test_cookie_opaca_vieja_da_none`.
  - `test_cookie_demasiado_larga_da_none`.
  - `test_firma_ajena_da_none` y `test_alg_none_rechazado`.
  - `test_salir_revoca`.
  - `test_desactivar_revoca` y `test_restablecer_revoca`.
  - `test_cambiar_clave_propia_no_cierra_sesion`.
  - `test_inactividad_8h` y `test_vence_7_dias`, con el reloj inyectado.
  - `test_bloqueo_tras_5_intentos_sigue_igual`.
  - `test_imagen_anterior_sobre_esquema_nuevo`: `ServicioAuth` de `6853b25` (copiado en `tests/datos/`) sobre el esquema después de la 0002 → `identificar` da `None` sin excepción y `sesion_directa` funciona.
- [ ] **Step 2:** Correrlas → FAIL. Implementar. Correrlas → PASS.
- [ ] **Step 3:** Contrato con FastAPI en verde: la cookie ahora contiene un JWT.
- [ ] **Step 4:** Commit `feat(auth): sesión JWT en cookie httponly con revocación inmediata`.

### Task 9: Middlewares, codificación y errores en Django

**Files:**
- Create: `backend/app/web/cuerpo.py` (`LimiteJSON` ASGI puro, sin starlette)
- Create: `backend/app/web/middleware.py` (`ControlAcceso`, el puerto de `aplicacion.py:102-155`)
- Create: `backend/app/web/identidad.py` (`ip_cliente_django(request, proxies)`)
- Create: `backend/app/web/excepciones.py` (`manejador_drf`), `backend/app/web/codificacion.py` (`RenderizadorJSON` y `ParserJSON`)
- Modify: `backend/config/asgi.py`, `backend/config/urls.py` (`handler404` y `handler500` en JSON) y `backend/config/settings.py`

**Reglas:**
- El orden ASGI es `LimiteJSON` (aplica la cuota por IP antes de leer y responde 408 y 413 con CORS si el `Origin` coincide) → Django (corsheaders → `ControlAcceso`) → vistas.
- `ControlAcceso` replica las reglas actuales:
  - las rutas públicas;
  - las sondas `/salud/vivo` y `/salud/listo` sin cuotas;
  - Origin para cualquier método que no sea GET, HEAD u OPTIONS;
  - sesión por la cookie `sesion` con `identificar`;
  - `control.usuario` y `control.registrar` siempre, también en los rechazos.
- Mapa de errores (en `ControlAcceso` y en `manejador_drf`):
  - `LimiteExcedido` → 429 con `Retry-After`; `ErrorDominio` → su código (y `Retry-After` si lo tiene); `AuthError` → su código.
  - `ServidorNoDisponible` → 503 «Servidor de IA no disponible».
  - `psycopg.Error` o `django.db.Error` → 503.
  - `pydantic.ValidationError`, `ParseError` y `UnsupportedMediaType` → 422 «Solicitud no válida».
  - `MethodNotAllowed` → 405 con texto fijo.
  - Cualquier otra → 500 «No se pudo completar la solicitud», registrando solo el tipo.
- Lo que fijan las vistas de ingreso y prueba se escribe en `request._request.usuario`.
- `/v1/*` usa una función `autorizar_monitor` con los mensajes de hoy (no una clase de DRF).
- `RenderizadorJSON` aplica la semántica de `jsonable_encoder`.

- [ ] **Step 1:** Escribir las pruebas:
  - `prueba_identidad_django.py`: `test_dos_ips_no_comparten_cuota`, `test_xff_desde_proxy_confiable` y `test_xff_desde_proxy_no_confiable_da_400`.
  - `prueba_codificacion.py`.
- [ ] **Step 2:** Correrlas → FAIL. `API_IMPL=django` contrato de seguridad → FAIL.
- [ ] **Step 3:** Implementar, con una vista `/salud` mínima.
- [ ] **Step 4:** Pasan las pruebas nuevas y el contrato de seguridad y formato con `API_IMPL=django`. Con FastAPI sigue en verde. El contrato de rutas con Django falla todavía, y eso es lo esperado.
- [ ] **Step 5:** Commit `feat(django): control de acceso, codificación y errores con el contrato actual`.

### Task 10: Vistas de las 46 rutas y servidor del Monitor

Se entrega por router, con un commit y una revisión cada uno:
- **10a:** auth, privacidad y salud (`/salud`, `/salud/vivo` y `/salud/listo`).
- **10b:** asignaturas, menú y materias.
- **10c:** recursos, imágenes y exportar.
- **10d:** momentos, plan de evaluación y descargas.
- **10e:** chat y regenerar.
- **10f:** admin, cuentas, subida de PDF, consumo, `/v1` y el servidor del Monitor.

**Files:**
- Move: los modelos Pydantic de entrada de `app/api/*.py` → `backend/app/web/esquemas.py`, sin cambios. FastAPI los importa de ahí.
- Create: `backend/app/web/vistas/<router>.py` y `backend/config/urls.py`
- Create (10f): `backend/config/urls_monitor.py` y `backend/config/asgi_monitor.py` (solo `/v1/*`)
- Modify (10f): `backend/app/monitor_servidor.py` y `backend/app/servidor.py` (`uvicorn.run("config.asgi…:application", proxy_headers=False, access_log=False)`, con el mismo host y puerto)

**Reglas:**
- Las vistas son síncronas: `APIView` o `@api_view`.
- Las rutas usan `<str:…>`, y los parámetros de ruta, query y cuerpo se validan con los modelos Pydantic de `esquemas.py` (`extra="forbid"`, `StrictInt`, `Literal` y los límites actuales).
- Las respuestas JSON van con `Response` de DRF y el renderer de la Tarea 9. Las descargas van con `django.http.HttpResponse` y las cabeceras exactas.
- El 201 de crear cuenta y los 202 del chat se conservan.
- La subida de PDF lee `request.body` con el tope `silabo_pdf_max_bytes`.
- `/salud` usa `httpx.Client` con el mismo criterio de modelo disponible.
- drf-spectacular expone `/esquema` solo si `DEBUG` está activo.

- [ ] **Step 1 (por entrega):** El contrato del router con `API_IMPL=django` falla.
- [ ] **Step 2:** Escribir las vistas.
- [ ] **Step 3:** El contrato del router pasa con `django` y con `fastapi`. En 10f, además, `prueba_monitor_uti.py` y el contrato `/v1/*` pasan contra `asgi_monitor`.
- [ ] **Step 4:** Commit `feat(django): rutas de <router>`.
- [ ] **Al cerrar la 10f:** `test_inventario_rutas` también da 46 con Django, y `test_sin_vistas_async` recorre `urlpatterns` sin encontrar corrutinas.

### Task 11: Worker, operación y sondas sobre Django

**Files:**
- Modify: `backend/worker.py` (`django.setup()`; `close_old_connections()` antes y después de cada trabajo; `except (psycopg.Error, django.db.Error)`; `MIGRAR_AL_INICIO` usa `adoptar_esquema`)
- Modify: `backend/app/operacion.py` (`migrar` llama a `adoptar_esquema`; `preparado` queda «sin migraciones pendientes según `MigrationExecutor`»)
- Modify: `infra/compose.yaml` (servicio de migración)

- [ ] **Step 1:** Escribir las pruebas:
  - `test_worker_retoma_trabajo_del_worker_anterior`: un trabajo `generando` con lease vencido termina una sola vez y genera un solo recurso.
  - `test_sigterm_drena`.
  - `test_salud_listo_503_con_migraciones_pendientes`.
  - `test_migrar_adopta_base_existente`.
- [ ] **Step 2:** Correrlas → FAIL. Implementar. Correrlas → PASS.
- [ ] **Step 3:** Suite completa y contrato con Django y FastAPI en verde.
- [ ] **Step 4:** Commit `feat(worker): worker y operación sobre Django`.

### Task 12: Acceso a datos por el ORM, módulo por módulo

Son 148 `execute(` en 26 archivos. Se entrega por grupos, con un commit y una revisión cada uno. El worker, la cola y el coordinador van juntos.

| Entrega | Archivos |
|---|---|
| 12a | `asignaturas/*`, `sga/*`, `fuentes/searchapi.py`, `herramientas/imagenes.py` |
| 12b | `recursos/servicio.py`, `exportar/*`, `momentos/servicio.py`, `momentos/contexto.py` |
| 12c | `evaluacion/*`, `chat/*` |
| 12d | `auth/servicio.py`, `auth/cuentas.py`, `control/*` (`limites`, `servicio`, `consumo`, `mantenimiento`) |
| 12e | `cola/trabajos.py`, `agentes/coordinador.py`, `agentes/orquestador.py`, `agentes/mensajes.py`, `agentes/workers/clase.py`, `worker.py` |
| 12f | El SQL de `app/web/vistas/` (admin, consumo y monitor) y `operacion.py` |

**Reglas:**
- `transaction.atomic()` en lugar de `conn.transaction()`, y `select_for_update()` donde hoy hay `for update`.
- Lo que el ORM no expresa igual (`_TOMAR`, los agregados del monitor y del consumo) queda en `crudo.filas` con el SQL literal y un comentario que diga por qué.
- `IntegrityError` se filtra por `isinstance(exc.__cause__, UniqueViolation)`.
- `Jsonb` pasa a `JSONField`.
- Las bitácoras siguen en `independiente()`.
- Las firmas públicas de los servicios pierden `conexion`, y el contenedor y las pruebas se adaptan en la misma entrega.
- Las pruebas existentes conservan sus aserciones y su fixture `conn` (el puente). Las fábricas de factory-boy solo se usan en pruebas nuevas.
- Las pruebas de concurrencia de la cola se repiten 20 veces con un bucle de shell.

- [ ] **Step 1 (por entrega):** Convertir el grupo.
- [ ] **Step 2:** Suite completa y contrato con Django en verde. El conteo no baja.
- [ ] **Step 3:** Commit `refactor(orm): <grupo> sobre el ORM de Django`.
- [ ] **Al cerrar la 12f:** `test_sin_psycopg_directo`. `grep` de `import psycopg|conectar\(|Jsonb` en `app/` y `worker.py` solo encuentra `app/db/crudo.py` y `app/db/conexion.py`.

### Task 13: Corte y retiro de FastAPI

**Files:**
- Modify: `infra/Dockerfile.backend` (`CMD ["uvicorn", "config.asgi:application", "--host", "0.0.0.0", "--port", "8001", "--no-proxy-headers", "--no-access-log"]`), `infra/compose.yaml` e `infra/iniciar-monitor.ps1`
- Delete (después del Step 3): `backend/app/api/`, `fastapi` de las dependencias, `app/db/pool.py`, `app/db/migrar.py` y las pruebas que solo prueban esas piezas (`prueba_pool.py`, `prueba_migraciones.py`, `prueba_api.py` en sus casos de `crear_app`), con su conteo justificado en `progress.md`. El contrato pasa a correr solo contra Django. `starlette` queda solo en dev.
- Modify: `docs/operacion.md`, `docs/entrega-ti.md` y `README.md` (stack, comandos, variables nuevas y vuelta atrás)

- [ ] **Step 1:** `docker compose build` y `up` sobre una copia restaurada del respaldo de producción (`infra/operar.py respaldo` y su restauración). `adoptar_esquema` termina bien, y la firma y el conteo de filas no cambian.
- [ ] **Step 2:** Recorrido en el navegador con la interfaz sin cambios, comparando lado a lado con la imagen FastAPI:
  - Ingresar con el SGA simulado y con una cuenta local.
  - Ver los Proyectos Formativos y el menú.
  - Generar un cuestionario y un simulacro.
  - Editar, validar y regenerar un ítem.
  - Usar el chat.
  - Exportar a los cuatro formatos.
  - Plan de evaluación, lote y descarga.
  - Administración y consumo.
  - Monitor `/v1/events` en su IP.
  - Salir.

  Una sola diferencia detiene el corte.
- [ ] **Step 3:** Suite completa, contrato y `npm --prefix frontend test` en verde.
- [ ] **Step 4:** Retirar FastAPI y los módulos de la lista. Suite y contrato en verde, con el conteo justificado.
- [ ] **Step 5:** Documentar la vuelta atrás: la imagen FastAPI etiquetada funciona sobre el esquema adoptado (lo prueba la Tarea 8), y cada docente ingresa de nuevo.
- [ ] **Step 6:** Commit `feat: corte a Django; se retira FastAPI` y actualizar `progress.md`. Push solo con aprobación.
