<#
.SYNOPSIS
  Copia LoraData a la carpeta de la Synology para construirlo con Docker.

.DESCRIPTION
  Estructura que crea en el destino:
    docker-compose.yml, .env
    config\  (config.yaml, data\)  -> persistente: solo se crea la primera vez
    src\                          -> copia del repositorio: se sustituye en cada publicación

.EXAMPLE
  .\deploy\publicar-nas.ps1 -Destino \192.168.0.10\docker\loradata
#>
param(
  [Parameter(Mandatory = $true)][string]$Destino,
  [switch]$ActualizarConfig   # sobrescribe config.yaml en la NAS con el del PC (o con el de ejemplo)
)
$ErrorActionPreference = "Stop"
$Repo = Split-Path $PSScriptRoot -Parent
$padre = Split-Path $Destino -Parent
if (-not (Test-Path $padre)) {
  throw "No se encuentra $padre. Comprueba la IP, la carpeta compartida y que has iniciado sesión en la NAS desde el Explorador."
}
Write-Host "Publicando $Repo en $Destino" -ForegroundColor Cyan
$src = Join-Path $Destino "src"
$cfg = Join-Path $Destino "config"
New-Item -ItemType Directory -Force (Join-Path $cfg "data"), $src | Out-Null

# 1. Código: copia del repositorio sin entornos, datos ni ficheros privados
$exDirs = @(".git", ".venv", "venv", "__pycache__", ".pytest_cache", "data", "loradata.egg-info", ".claude")
$exFiles = @("config.yaml", ".env", "*.db", "*.db-wal", "*.db-shm", "*.log")
& robocopy $Repo $src /MIR /NFL /NDL /NJH /NJS /NP /R:2 /W:2 /XD @exDirs /XF @exFiles | Out-Null
if ($LASTEXITCODE -ge 8) { throw "robocopy falló ($LASTEXITCODE) copiando el código" }
Copy-Item (Join-Path $PSScriptRoot "docker-compose.yml") (Join-Path $Destino "docker-compose.yml") -Force
Write-Host "  Código copiado en src\ y docker-compose.yml actualizado"

# 2. .env (PUID/PGID): solo la primera vez
$envFile = Join-Path $Destino ".env"
if (-not (Test-Path $envFile)) {
  Copy-Item (Join-Path $PSScriptRoot "env.example") $envFile
  Write-Host "  Creado .env con PUID=1026 / PGID=100: compruébalos por SSH con 'id'" -ForegroundColor Yellow
}

# 3. Configuración: la del PC si existe; si no, la de ejemplo
$cfgDest = Join-Path $cfg "config.yaml"
if (-not (Test-Path $cfgDest) -or $ActualizarConfig) {
  $origen = Join-Path $Repo "config.yaml"
  if (-not (Test-Path $origen)) { $origen = Join-Path $Repo "config.example.yaml" }
  Copy-Item $origen $cfgDest -Force
  Write-Host "  config.yaml copiado desde $(Split-Path $origen -Leaf)"
} else {
  Write-Host "  config.yaml ya existe en la NAS: no se toca (usa -ActualizarConfig para sobrescribirlo)"
}

Write-Host ""
Write-Host "Hecho. En la NAS, por SSH:" -ForegroundColor Green
Write-Host "  cd /volume1/docker/loradata && sudo docker-compose up -d --build"
exit 0
