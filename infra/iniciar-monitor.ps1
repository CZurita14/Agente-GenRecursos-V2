# Inicia el adaptador del Monitor de Agentes UTI: solo la API UTI v1 (/v1) del Generador de Recursos.
# Uso (desde la carpeta del proyecto):  powershell -File infra/iniciar-monitor.ps1
# Mantener esta ventana abierta durante las pruebas; Ctrl+C lo detiene.
#
# El resto de la API del Generador sigue en 127.0.0.1; aquí solo se publica /v1 en la IP institucional.
# Token: MONITOR_TOKEN_HASH del .env (SHA-256). Si la variable MONITOR_TOKEN está definida en esta
# sesión, se usa su hash en su lugar (el token nunca se escribe en disco ni se imprime).
#
# Escucha en la red, así que corre con ENTORNO=produccion y pasa la misma validación que la API. Del .env
# toma la base y los correos de ADMINISTRADORES. No recibe los secretos de la API (AUTH_SECRETO,
# DJANGO_SECRET_KEY y JWT_CLAVE): /v1 no abre ni comprueba sesiones, así que este proceso usa otros,
# aleatorios, que solo viven en su memoria. Lo que la producción prohíbe y el Monitor no usa queda apagado.
param(
    [string]$Direccion = "172.18.3.25",
    [int]$Puerto = 8766,
    [string]$BaseDatos = "genrecursos_v2",
    [string]$AgenteId = "generador-recursos-uti",
    [string]$Python = (Join-Path (Split-Path -Parent $PSScriptRoot) "backend\.venv\Scripts\python.exe")
)
$ErrorActionPreference = "Stop"
$raiz = Split-Path -Parent $PSScriptRoot
$envArchivo = Join-Path $raiz ".env"

if (-not (Test-Path $Python)) { throw "No se encuentra Python en $Python (parámetro -Python)." }
if (-not (Test-Path $envArchivo)) { throw "Falta el archivo .env en $raiz." }

# La dirección debe ser de este equipo; si no, el monitor no podrá conectarse.
$propias = (Get-NetIPAddress -AddressFamily IPv4 -ErrorAction SilentlyContinue).IPAddress
if ($Direccion -ne "0.0.0.0" -and $propias -notcontains $Direccion) {
    throw "La dirección $Direccion no pertenece a este equipo. Direcciones disponibles: $($propias -join ', ')"
}
if (Get-NetTCPConnection -LocalPort $Puerto -State Listen -ErrorAction SilentlyContinue) {
    $ocupado = Get-NetTCPConnection -LocalPort $Puerto -State Listen | Select-Object -First 1
    throw "El puerto $Puerto ya está en uso (proceso $($ocupado.OwningProcess)). Deténgalo antes de iniciar el adaptador."
}

# Base de datos del Generador V2 (misma URL del .env, con la base indicada).
$linea = Select-String -Path $envArchivo -Pattern '^DATABASE_URL=' | Select-Object -First 1
if (-not $linea) { throw "El .env no tiene DATABASE_URL." }
$url = $linea.Line.Substring("DATABASE_URL=".Length).Trim()
$env:DATABASE_URL = ($url -replace '/[^/]*$', "/$BaseDatos")
$env:DB_POOL_MAX = "4"

if (-not $env:ADMINISTRADORES -and -not (Select-String -Path $envArchivo -Pattern '^ADMINISTRADORES=.*@' -Quiet)) {
    throw "El .env no tiene ADMINISTRADORES (lista JSON de correos institucionales): producción lo exige."
}

function New-Secreto {
    $aleatorio = New-Object byte[] 48
    $generador = [System.Security.Cryptography.RandomNumberGenerator]::Create()
    try { $generador.GetBytes($aleatorio) } finally { $generador.Dispose() }
    [Convert]::ToBase64String($aleatorio)
}
$env:AUTH_SECRETO = New-Secreto
$env:DJANGO_SECRET_KEY = New-Secreto
$env:JWT_CLAVE = New-Secreto

$env:ENTORNO = "produccion"
$env:DEBUG = "false"
$env:API_ORIGEN = "https://localhost"  # Sin uso en /v1: no hay CORS ni ingreso.
$env:SGA_PROVEEDOR = "real"
# Un espacio y no "": PowerShell 5.1 borra la variable vacía y entonces valdría la del .env.
$env:SGA_SIMULADO_DIR = " "
$env:ACCESO_PRUEBA = "false"
$env:CUENTAS_LOCALES = "false"
$env:LLM_TLS_ESTRICTO = "true"
$env:RAZONADOR_RUTA = " "
$env:MONITOR_AGENT_ID = $AgenteId

if ($env:MONITOR_TOKEN) {
    $sha = [System.Security.Cryptography.SHA256]::Create()
    $bytes = $sha.ComputeHash([System.Text.Encoding]::UTF8.GetBytes($env:MONITOR_TOKEN.Trim()))
    $env:MONITOR_TOKEN_HASH = -join ($bytes | ForEach-Object { $_.ToString("x2") })
} elseif (-not (Select-String -Path $envArchivo -Pattern '^MONITOR_TOKEN_HASH=[0-9a-f]{64}' -Quiet)) {
    throw "No hay token del monitor: defina MONITOR_TOKEN en esta sesión o MONITOR_TOKEN_HASH en el .env (python -m app.operacion token-monitor <archivo>)."
}

Write-Host "Adaptador del Monitor UTI: agente $AgenteId en http://${Direccion}:$Puerto (solo /v1). Ctrl+C para detener."
Set-Location (Join-Path $raiz "backend")
& $Python -m app.monitor_servidor --host $Direccion --port $Puerto
