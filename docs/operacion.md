# Operación del despliegue P7

La herramienta `infra/operar.py` utiliza exclusivamente la biblioteca estándar de Python 3.12+ y Docker Compose v2. Funciona desde Windows y Linux y desde cualquier directorio de trabajo. No instala ni inicia servicios. Los servicios del despliegue son `db`, `migrar` (una ejecución), `api`, `worker`, `web` y `proxy`; el servidor de IA permanece externo.

`api`, `worker` y `migrar` usan la misma imagen (Python 3.14, Django 6.1 con DRF, servido por uvicorn) y cambian solo el comando:

| Servicio | Comando |
|---|---|
| `api` | `uvicorn config.asgi:application --host 0.0.0.0 --port 8001 --no-proxy-headers --no-access-log` |
| `worker` | `python worker.py` |
| `migrar` | `python -m app.operacion migrar` (ejecuta `manage.py adoptar_esquema`) |
| Monitor (fuera del Compose) | `python -m app.monitor_servidor` (sirve `config.asgi_monitor`); en Windows, `infra/iniciar-monitor.ps1` |

## Interfaz y aislamiento

Desde la raíz del repositorio, usando `python` o el intérprete del entorno virtual:

```text
python infra/operar.py --entorno /ruta/operacion.env --proyecto genrecursos-app validar
python infra/operar.py --entorno /ruta/operacion.env --proyecto genrecursos-app respaldo --salida /respaldo/archivo.dump
python infra/operar.py --entorno /ruta/operacion.env --proyecto genrecursos-app restaurar --archivo /respaldo/archivo.dump --base verificacion_20261028
```

En Windows sustituir las rutas por rutas locales, entre comillas si contienen espacios. `--entorno FILE` es obligatorio; `--proyecto NAME` tiene por defecto `genrecursos-app`. Las opciones globales preceden al subcomando. No hay flags de aprobación humana. Código de salida: 0 éxito, 1 error, 130 interrupción. `--help` describe los argumentos.

La CLI rechaza los nombres de proyecto `genrecursos`, `rootdev` y `genrecursos-db`, así como nombres incompatibles con Compose. Las pruebas reales deben usar otro proyecto explícito, por ejemplo `genrecursos-p7-prueba`, con volumen, puertos y datos sintéticos propios. No usar el Compose raíz, sus volúmenes ni el contenedor `genrecursos-db`.

Todos los comandos de base de datos usan este prefijo, con argumentos separados y sin shell en el host:

```text
docker compose --env-file <archivo-absoluto> --project-name <proyecto> -f <repo>/infra/compose.yaml exec -T db ...
```

Las contraseñas no se incluyen como argumentos. El shell del contenedor ejecuta programas literales fijos que leen `POSTGRES_DB`, `POSTGRES_USER` y `POSTGRES_PASSWORD` del contenedor; `PGPASSWORD` se establece internamente. Docker/PostgreSQL no imprimen stdout ni stderr en la terminal de la CLI; solo se muestran mensajes estáticos de operación. Un fallo exige diagnóstico restringido por el operador, sin copiar credenciales ni salidas completas a incidencias.

## Archivo de entorno y validación

Partir de `infra/.env.example`, guardar la copia fuera del repositorio y restringir su acceso. La CLI admite `KEY=value`, comentarios, `export KEY=value` y valores entre comillas simples o dobles en una sola línea. No ejecuta el archivo ni admite expansión de variables. Usar valores literales entre comillas simples para secretos que contengan `$`. No usar claves duplicadas ni valores multilínea. Las variables leídas prevalecen sobre variables homónimas heredadas por el proceso de Docker. `TLS_DIR` relativo se resuelve respecto del archivo de entorno; para los comandos manuales de Compose usar siempre una ruta absoluta, evitando diferencias de resolución.

`validar` no invoca Docker ni muestra valores. Comprueba:

- `ENTORNO`: `produccion` o `desarrollo`. Producción requiere `API_ORIGEN` HTTPS exacto, sin ruta, credenciales, query ni fragmento; desarrollo admite HTTP para integración local.
- `AUTH_SECRETO` (al menos 32 caracteres), `DJANGO_SECRET_KEY` (al menos 50) y `JWT_CLAVE` (al menos 32; firma el JWT de la sesión): cada uno con 8 caracteres distintos o más, sin marcadores de sustitución, sin los valores de desarrollo del código y **distintos entre sí**. Generar cada uno por separado con `secrets.token_urlsafe(48)` y conservarlos en el gestor de secretos institucional.
- `DB_POOL_MAX_API`, `DB_POOL_MAX_WORKER` y `LLM_MAX_CONCURRENCIA` (opcionales): el worker necesita `LLM_MAX_CONCURRENCIA + 2` conexiones, mínimo 4, y la suma debe caber en la base (ver «Conexiones a la base»).
- `POSTGRES_PASSWORD`: al menos 32 caracteres, sin marcadores y solo `[A-Za-z0-9_-]`. Generar con `secrets.token_urlsafe(32)` en una sesión privada. `POSTGRES_USER` y `POSTGRES_DB`: entre 1 y 63 caracteres, primero alfanumérico o `_`, resto alfanumérico, `_` o `-`. Compose construye `DATABASE_URL` directamente con estas variables: no admite caracteres que necesiten escape URI. No pegar una contraseña arbitraria con `@`, `:`, `/`, `%`, espacios o comillas.
- `SGA_PROVEEDOR`: en producción debe ser `real` (el simulado solo sirve en desarrollo: con `ENTORNO=produccion` la configuración lo rechaza al cargarse, de modo que ni la API ni el worker arrancan, y `validar` también lo rechaza). El adaptador real depende de TI (B-SGA1, [para-TI](sga/para-TI.md)); `SGA_TIMEOUT_S` (15 s por omisión) acota cada llamada al SGA. `validar` no comprueba el SGA: se verifica con un ingreso real durante la entrega.
- `ADMINISTRADORES`: lista JSON de direcciones de `uti.edu.ec` o `indoamerica.edu.ec`, no vacía en producción. En desarrollo puede estar vacía u omitirse. Se valida la sintaxis, no la autorización institucional de las personas.
- `RED_PROXY`: subred IPv4 canónica distinta de `/0`; `IP_PROXY`: dirección IPv4 exacta dentro de ella, distinta de red y broadcast. `RANGO_DINAMICO`: parte de `RED_PROXY` de la que Docker asigna direcciones a `api` y `web`; debe excluir `IP_PROXY` (por defecto la mitad alta del /28). Sin él, el servicio que se conecta primero puede tomar la IP del proxy y este no arranca. No ampliar proxies confiables a toda la institución. Revisar conflictos de red antes de arrancar.
- `LIMITE_*` y `AUDITORIA_RETENCION_DIAS` (opcionales): enteros entre 1 y 100000 (retención: 1 a 365), los mismos rangos que la API. Si faltan, se usan los valores por defecto de `app/config.py`. Con NAT institucional subir `LIMITE_IP_MINUTO`.
- `DOMINIO`: hostname sin esquema, puerto ni ruta. `TLS_DIR`: directorio con `fullchain.pem` y `privkey.pem`.

En producción, la API, el worker, `migrar` y el Monitor comprueban los tres secretos al arrancar. Si falta uno, es corto, se repite o es de desarrollo, el proceso no arranca y no muestra valores. La API y el Monitor dejan la causa en su registro: «Configuración de producción incompleta»; «Configura DJANGO_SECRET_KEY» o «Configura JWT_CLAVE» si faltan; o un `ValidationError` que nombra `auth_secreto` si tiene menos de 32 caracteres. `migrar` solo responde `{"estado": "no-listo"}` y, como en el Compose corre primero, `api` ni siquiera arranca ni deja registro: para saber qué secreto falla, ejecutar `python infra/operar.py … validar`, que nombra la variable sin mostrar su valor. **Un despliegue que hoy use el mismo valor en dos secretos dejará de arrancar:** corregirlo antes de actualizar. Los marcadores de ejemplo («cambiar…») solo los detecta `validar`, así que hay que ejecutarlo siempre antes de arrancar. Cambiar `JWT_CLAVE` cierra las sesiones abiertas.

`DOMINIO` también llega a la API: Django solo acepta ese `Host` (más `127.0.0.1` y `localhost` para la sonda interna).

Sin `ENTORNO` rige `produccion`. Para trabajar en desarrollo hay que escribir `ENTORNO=desarrollo` en el `.env`; si no, la API, el worker y el Monitor no arrancan con una configuración local.

La validación local no certifica fortaleza criptográfica, vigencia de certificados, conectividad con la IA ni con el SGA, DNS ni el ingreso de un docente real. Revisarlos durante la entrega a TI.

## Variables que el Compose no pasa

Escribir estas variables en el archivo de entorno **no tiene efecto**: `infra/compose.yaml` no las entrega a los contenedores y nada avisa.

| Variable | Qué ocurre sin ella |
|---|---|
| `LLM_PROVEEDOR` | Rige `vllm`. No se puede usar DeepSeek |
| `MONITOR_TOKEN_HASH` | `/v1` responde 503 en `api`. El Monitor que se lanza con `iniciar-monitor.ps1` sí la lee, del `.env` |
| `CONSUMO_CLAVE_HASH` | El panel de consumo solo lo abren los `ADMINISTRADORES` |
| `SEARCHAPI_KEY` | La guía de estudio usa solo la bibliografía del sílabo, sin fuentes web |

Hay que decidir antes del despliegue si se añaden. `LLM_PROVEEDOR=deepseek` necesita la aprobación de la institución: envía contenido académico fuera de la red de la universidad.

## Conexiones a la base

Cada proceso abre como máximo `DB_POOL_MAX` conexiones para su trabajo, más 10 para bitácoras y, solo la API, 4 para los candados de los lotes. PostgreSQL admite 100 (`max_connections`, sin cambiar en el Compose) y reserva 3: quedan 97.

| Proceso | `DB_POOL_MAX` | Variable | Máximo |
|---|---|---|---|
| `api` (un proceso) | 20 | `DB_POOL_MAX_API` | 20 + 10 + 4 = 34 |
| `worker` | 4 | `DB_POOL_MAX_WORKER` | 4 + 10 = 14 |
| Monitor | 4 | Fija en `iniciar-monitor.ps1` | 4 + 10 = 14 |
| `migrar` (transitorio) | 2 | Fija en el Compose | 2 + 10 = 12 |
| **Total** | | | **74 de 97** |

Es el peor caso calculado, no una medición bajo carga. `validar` exige que `DB_POOL_MAX_API + DB_POOL_MAX_WORKER` no pase de 47 y que el worker tenga `LLM_MAX_CONCURRENCIA + 2`. El cálculo supone un solo proceso de cada tipo: otra API suma 34 (108 en total) y otro worker, 14 (88). Antes de añadir réplicas de la API, bajar `DB_POOL_MAX_API` o subir `max_connections`. Los respaldos y las sesiones de `psql` también ocupan una conexión.

Con la base caída o el pool lleno, la API responde 503 a los 5 s. Cuando la base vuelve, la API y el worker se reconectan solos, sin reiniciarlos: en el ensayo, con caídas de 10, 60 y 120 s, la API volvió a estar lista menos de 5 s después de la base.

### Solicitudes simultáneas

La API atiende 40 solicitudes a la vez (`SIMULTANEAS`, en `backend/app/web/tope.py`); las demás esperan su turno y las sondas no hacen fila. Django usa un hilo por solicitud y el contenedor admite 128 procesos e hilos (`pids_limit`): si se sube un valor, revisar el otro.

Medido en el contenedor con un SGA simulado que tarda 8 s por ingreso:

| Ingresos a la vez | Sin tope | Con tope |
|---|---|---|
| 150 | 53 respuestas 500; la sonda falló 14 de 18 veces; 129 hilos | Ningún 500; la sonda respondió siempre; 73 hilos; el último esperó 33 s |
| 250 | No medido | Ningún 500; 85 hilos; el último esperó 60 s |

El proxy corta a los 65 s: con un SGA así de lento, unos 250 ingresos a la vez es el límite práctico. Una solicitud que ya empezó termina aunque el cliente se vaya.

## Monitor de Agentes

`infra/iniciar-monitor.ps1` publica solo `/v1` en la IP institucional, con `ENTORNO=produccion`. Usa el Python de `backend/.venv` (parámetro `-Python` para otro). Del `.env` toma la base, `ADMINISTRADORES` (obligatorio) y `MONITOR_TOKEN_HASH`. No recibe los secretos de la API: `/v1` no maneja sesiones, así que el guion genera otros, aleatorios, que viven solo en la memoria de ese proceso.

## HTTPS y publicación

TI provee DNS, cadena de certificados y clave privada para `DOMINIO`. `API_ORIGEN` debe coincidir con el origen que verá el navegador, incluyendo puerto si no es 443. `PUERTO_HTTPS` alimenta el puerto publicado y la redirección HTTPS del proxy; coordinarlo con `PUERTO_HTTP`. Solo el proxy está en la red `publica` (no interna): Docker no publica puertos de contenedores que solo están en redes internas. `IP_PUBLICACION` queda en `127.0.0.1` por defecto: el operador debe establecer explícitamente `0.0.0.0` o la interfaz autorizada al publicar en el servidor, con el cortafuegos correspondiente.

El proxy ejecuta como UID 101 / GID 101. El montaje TLS de solo lectura debe permitirle recorrer el directorio y leer ambos archivos. En Linux una opción es directorio `root:101` con modo `0750` y certificados/clave `root:101` con modo `0640`. Un directorio propiedad de UID 101 con modo `0740` también permite acceso al propietario; `root:101` con `0740` no permite recorrerlo al grupo. Ajustar ACL en Windows/Docker Desktop y comprobar lectura desde el contenedor. No hacer la clave legible para todos.

La CLI solo comprueba presencia de los archivos. El operador verifica permisos efectivos, cadena, hostname, vigencia y renovación, y prueba HTTPS con verificación de certificado. Para integración aislada puede usar un certificado autofirmado desechable; no representa un certificado institucional. Al renovar, sustituir el par de forma coordinada y recrear/recargar el proxy para volver a abrir los archivos montados. Confirmar HTTPS, redirección y salud después.

## Instalación y actualización coordinada

Para cada comando manual usar exactamente el mismo archivo, proyecto y Compose de despliegue. El siguiente ejemplo usa rutas Linux; adaptarlas en Windows. No ejecutar `docker compose config` sin restricción: su salida puede contener secretos.

```text
python infra/operar.py --entorno /srv/genrecursos/operacion.env --proyecto genrecursos-app validar
docker compose --env-file /srv/genrecursos/operacion.env --project-name genrecursos-app -f /repo/infra/compose.yaml build
docker compose --env-file /srv/genrecursos/operacion.env --project-name genrecursos-app -f /repo/infra/compose.yaml up -d --wait db
docker compose --env-file /srv/genrecursos/operacion.env --project-name genrecursos-app -f /repo/infra/compose.yaml run --rm migrar
docker compose --env-file /srv/genrecursos/operacion.env --project-name genrecursos-app -f /repo/infra/compose.yaml up -d --wait api worker web proxy
```

Para actualizar, acordar ventana de mantenimiento y bloquear nuevas escrituras en el borde. **En el primer paso a Django, antes de `build`, etiquetar la imagen en uso** (ver «Vuelta atrás a FastAPI»): `build` reemplaza `genrecursos-backend:local`. Construir las imágenes antes de la ventana cuando sea posible. Detener `proxy`, `api` y `worker`, dejando tiempo al worker para terminar su trabajo legítimo; el Compose concede hasta 600 segundos. Comprobar que no quedan consumidores antiguos. Crear y verificar un respaldo antes de ejecutar `migrar`. Ejecutar el migrador una vez, sin workers activos; si falla, mantener el mantenimiento y diagnosticar. Arrancar API y worker con la misma imagen y luego web/proxy; las dependencias de Compose vuelven a exigir un migrador exitoso. La exclusión mutua de migraciones protege frente a ejecuciones concurrentes, pero no sustituye detener código antiguo.

`migrar` ejecuta `adoptar_esquema`:

- **Base vacía:** crea el esquema.
- **Base de la versión anterior (23 SQL aplicados):** compara el esquema con uno de referencia; si coinciden, lo adopta sin cambiar columnas ni datos académicos. Solo vacía las sesiones: cada docente ingresa de nuevo.
- **Base ya adoptada:** aplica las migraciones pendientes, si las hay.
- **Cualquier diferencia:** termina con código 1 y la nombra; no cambia nada.
- **Base creada desde `main`:** no se adopta directamente («estado intermedio»), porque `main` tiene 16 de los 23 SQL. Hacer un respaldo, ejecutar antes `migrar` con la versión anterior (`6853b25`, ver «Vuelta atrás a FastAPI»), que aplica los que faltan, y después el de Django. **Este paso no se ha ensayado:** probarlo primero sobre una copia restaurada.

La comparación crea un esquema temporal dentro de una transacción que se revierte, así que `POSTGRES_USER` necesita el privilegio `CREATE` sobre la base. El rol que crea el Compose ya lo tiene. Con una base administrada por TI, el rol debe ser dueño de las tablas, tener `CREATE` sobre el esquema `public` y recibir `GRANT CREATE ON DATABASE <base> TO <rol>`. Sin este último privilegio, `migrar` termina con código 1 y solo muestra `{"estado": "no-listo"}`, sin nombrar la causa.

Comprobar preparación interna de API (`/salud/listo`), latido de worker, disponibilidad web/HTTPS y una operación sintética autorizada. `/salud` diagnostica IA; una caída de Qwen debe dejar utilizable la consulta y los trabajos en espera. No publicar rutas internas de salud. Confirmar que API, web, worker y BD no publican puertos al host. Aumentar réplicas de workers multiplica solicitudes al modelo: la concurrencia configurada por proceso no es un límite global.

Una imagen anterior no garantiza la vuelta atrás después de cambiar el esquema. La única vuelta probada es la de la sección siguiente, y vale mientras el esquema sea el de los 23 SQL: una migración posterior de Django puede romperla. Si hay incompatibilidad, mantener detenidas las escrituras y recuperar desde un respaldo probado en una base nueva, con el procedimiento institucional de cambio de destino. Esta CLI no cambia el destino de producción ni elimina bases.

## Vuelta atrás a FastAPI

La última versión FastAPI (commit `6853b25`) funciona sobre el esquema ya adoptado por Django, sin restaurar la base: su migrador ve los 23 SQL aplicados y no hace nada. Las tablas propias de Django quedan sin uso. El código FastAPI ya no está en esta versión: la única vía es esa imagen.

> **Qué se ensayó y qué no.** Se probó la imagen construida desde `6853b25` sobre una base adoptada, con datos sintéticos. **No** se ensayaron los comandos de esta sección para etiquetar la imagen en uso y para reconstruirla, ni el paso de una base de `main` por `6853b25`. TI debe probarlos antes del corte, fuera de producción.

> **Pendiente antes del corte:** el commit `6853b25` todavía no está en `origin`, así que `git worktree add` falla en un clon nuevo. Hay que publicarlo, por ejemplo con una etiqueta de git, y eso requiere la aprobación del responsable del proyecto.

**Antes de `build`**, conservar la imagen y el código. Si se construye primero, `genrecursos-backend:local` ya es la imagen Django y se etiquetaría la equivocada:

```text
docker tag genrecursos-backend:local genrecursos-backend:fastapi-previa
git worktree add /opt/genrecursos-fastapi 6853b25
docker image inspect --format '{{json .Config.Cmd}}' genrecursos-backend:fastapi-previa
```

El último comando debe mostrar `app.api.aplicacion:crear_app`; si muestra `config.asgi:application`, es la imagen Django. La imagen debe haberse construido desde `6853b25`: una más antigua puede no conocer los 23 SQL. Si no es así, o si ya se ejecutó `build`, reconstruirla desde ese código:

```text
docker build -f /opt/genrecursos-fastapi/infra/Dockerfile.backend --target runtime -t genrecursos-backend:fastapi-previa /opt/genrecursos-fastapi
```

**No desplegar una imagen FastAPI construida desde la rama de la migración:** ese código es intermedio.

**Para volver:**

1. Detener `proxy`, `api` y `worker` (el worker puede tardar hasta 600 s) y hacer un respaldo.
2. En el archivo de entorno, escribir `IMAGEN_BACKEND=genrecursos-backend:fastapi-previa`. Las variables nuevas no estorban.
3. Arrancar con el Compose de esa versión, el mismo archivo de entorno y el mismo proyecto:

```text
docker compose --env-file /srv/genrecursos/operacion.env --project-name genrecursos-app -f /opt/genrecursos-fastapi/infra/compose.yaml up -d --no-build --wait db api worker web proxy
```

4. Cada docente ingresa de nuevo: las sesiones de una versión no sirven en la otra.

La imagen FastAPI no comprueba los secretos al arrancar `api` sola (`--no-deps`): ejecutar antes `validar` y dejar que `migrar` termine. Para regresar a Django, quitar `IMAGEN_BACKEND` y repetir la actualización; `migrar` reconoce que la base ya está adoptada.

## Razonador entrenado (opcional)

Apagado por omisión: `RAZONADOR_RUTA` vacía en el archivo de entorno. El Compose solo se la entrega al servicio `worker`, junto con el volumen `modelos` en `/modelos` de solo lectura; la API y los demás servicios no la reciben. Guía completa, criterios y etiquetado en [ciencia-datos.md](ciencia-datos.md).

El nombre del volumen `genrecursos-app_modelos` del comando siguiente supone el nombre de proyecto por omisión (`genrecursos-app`); con otro proyecto es `<proyecto>_modelos`. Para instalar un modelo aprobado (solo con la decisión del responsable del proyecto), copiar al volumen la carpeta elegida por el informe (`modelo_elegido`, que puede ser la del base; `v1` es solo un ejemplo), con todo su contenido, con un contenedor auxiliar, porque dentro del `worker` el volumen es de solo lectura (usar una imagen mínima ya aprobada por TI en lugar de `alpine` si corresponde):

```text
docker run --rm -v genrecursos-app_modelos:/modelos -v /ruta/del/modelo/v1:/origen:ro alpine cp -r /origen /modelos/v1
```

Después escribir `RAZONADOR_RUTA=/modelos/v1` en el archivo de entorno, ejecutar `validar` y recrear el `worker` (`up -d worker`). `validar` no comprueba el modelo: revisa el archivo de entorno, sin abrir el volumen. El modelo se comprueba con el arranque del `worker`: al cargar registra `razonador cargado: version=…` y hace una inferencia de prueba. Con `ENTORNO=produccion` el `worker` no arranca si el modelo falta, está dañado, es de humo, no está aprobado o sus pesos no coinciden con los aprobados; el motivo se lee en su bitácora (`docker compose … logs worker`) y no incluye textos. Para apagarlo, dejar la variable vacía y recrear el `worker`. Un trabajo en curso que se reanude conserva el plan que ya había decidido.

Reversión: antes de volver a una imagen sin `PlanRazonado`, drenar los trabajos que empezaron con razonador, porque esa imagen no sabe leer su plan guardado.

## Respaldo e integridad

`respaldo --salida PATH` requiere la BD activa y genera `pg_dump --format=custom`. Transmite stdout a un temporal en el directorio de salida, sincroniza el archivo y calcula SHA-256 por bloques. Publica `<PATH>.sha256` y después `PATH` mediante enlaces duros exclusivos; el dump aparece completo y no se sobrescribe ningún destino, incluso ante una creación concurrente. El directorio debe existir y el sistema de archivos admitir enlaces duros (por ejemplo NTFS o ext4); no hay fallback que sobrescriba. Un fallo ordinario limpia sus temporales y publicaciones parciales. Una interrupción abrupta del sistema puede dejar un manifiesto sin dump o temporales: revisar antes de reintentar con un nombre nuevo.

Para `/respaldo/archivo.dump`, el manifiesto es `/respaldo/archivo.dump.sha256`: contiene únicamente el digest hexadecimal SHA-256 de 64 caracteres y un salto de línea. Puede verificarse con `hashlib.sha256` o herramientas externas comparando ese digest; no tiene el formato con nombre de archivo que espera `sha256sum -c`. Conservar siempre ambos archivos. Un hash detecta corrupción; no autentica el respaldo frente a una alteración de ambos archivos.

Dump y manifiesto usan modo `0600` en POSIX. En Windows el operador debe restringir la ACL del directorio y de los archivos: `chmod` no sustituye las ACL. El respaldo contiene datos sensibles y no se cifra en esta herramienta. **Se requiere cifrado mediante el mecanismo institucional externo**, control de acceso, copia externa y política de retención/rotación aprobada. No guardar dumps, claves o archivos de entorno en Git. El volcado cubre la base de la aplicación, no roles globales, certificados, configuraciones ni el servidor de IA: conservar esos elementos mediante su propia política de recuperación.

## Prueba de restauración: siempre en base nueva

`restaurar --archivo PATH --base NUEVA` primero verifica el manifiesto del mismo nombre. Solo admite nombres `[a-z_][a-z0-9_]{0,62}`, excluyendo prefijo `pg_`, la base de `POSTGRES_DB`, `postgres`, `template0` y `template1`. Consulta el catálogo y rechaza cualquier destino existente, luego crea la base con propietario `POSTGRES_USER`. PostgreSQL también impide la creación si otro proceso usa el nombre entre comprobación y creación. Ejecuta `pg_restore --exit-on-error`, sin `--clean`, transmitiendo el mismo descriptor ya verificado por stdin. No restaura sobre una base operativa.

Ante fallo de restauración la base nueva queda conservada, posiblemente parcial, para diagnóstico. No se borra automáticamente ni debe reutilizarse como destino de otro intento. Una interrupción durante creación puede dejar una base creada: inspeccionar el proyecto identificado antes de decidir su eliminación manual. La herramienta no conecta API ni worker a la base restaurada.

Para la aceptación local, el proceso padre ejecuta Docker real exclusivamente en un proyecto aislado y con datos sintéticos: instalar desde volumen vacío, migrar dos veces, sembrar datos sintéticos, respaldar, restaurar a un nombre nuevo y comparar tablas, historial de migraciones y datos. Conservar evidencia del resultado. El éxito de `pg_restore` por sí solo no demuestra consistencia funcional. Eliminar después solo los artefactos del proyecto de prueba explícitamente identificado; no usar limpiezas globales. Esta prueba local no equivale a desplegar ni verificar el servidor institucional.

## Vigilancia y rotación

Supervisar disco/volumen y espacio para temporales y respaldos, salud de servicios, antigüedad de trabajos en espera, latido del worker y caducidad TLS. Mantener logs con acceso restringido, sin cuerpos, credenciales, cookies, claves del SGA ni direcciones de correo. Revisar diagnósticos saneados antes de compartirlos.

Rotar secretos y credenciales con ventana coordinada. Cambiar `AUTH_SECRETO`, `DJANGO_SECRET_KEY` o `JWT_CLAVE` exige recrear API y worker y prever que no haya ingresos en curso; solo `JWT_CLAVE` cierra las sesiones abiertas. Los tres deben seguir siendo distintos. Cambiar `POSTGRES_PASSWORD` en el archivo no cambia el rol en un volumen ya inicializado: rotar primero de forma coordinada la credencial real y recrear consumidores. Si TI rota la cuenta de servicio del SGA (si el adaptador real la usa), coordinar el cambio con la ventana. Aplicar retención/purga de auditoría según política; no borrar historial académico sin una política aprobada.

Las pruebas unitarias `backend/tests/prueba_operar_infra.py` sustituyen subprocess y no requieren Docker ni BD. La integración real y la puesta en marcha institucional se verifican por separado.
