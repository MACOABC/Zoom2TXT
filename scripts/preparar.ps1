# Deja esta PC lista para trabajar en Zoom2TXT: entorno, librerías, herramientas y pruebas.
#   powershell -ExecutionPolicy Bypass -File scripts\preparar.ps1 [-SinPruebas]
param([switch]$SinPruebas)

$ErrorActionPreference = 'Stop'
Set-Location (Split-Path -Parent $PSScriptRoot)
$python = '.venv\Scripts\python.exe'

function Assert-Done([string]$Step) {
    if ($LASTEXITCODE -ne 0) { throw "No se pudo $Step (código $LASTEXITCODE)." }
}

if (-not (Test-Path $python)) {
    Write-Host 'Creando el entorno .venv con Python 3.12...'
    if (Get-Command py -ErrorAction SilentlyContinue) { py -3.12 -m venv .venv }
    else { python -m venv .venv }
    Assert-Done 'crear el entorno. Instala Python 3.12 con: winget install --id Python.Python.3.12 -e'
}
& $python -c "import sys; sys.exit(sys.version_info[:2] != (3, 12))"
Assert-Done 'usar este Python: el proyecto necesita la versión 3.12. Borra .venv y repite'

Write-Host 'Instalando las librerías con sus versiones fijadas...'
& $python -m pip install --quiet --disable-pip-version-check -r requirements-dev.txt
Assert-Done 'instalar las librerías'

if (-not (Get-Command ffmpeg -ErrorAction SilentlyContinue)) {
    Write-Warning 'Falta ffmpeg, que prepara el audio. Instálalo con: winget install --id Gyan.FFmpeg -e'
    Write-Warning 'Después abre otra terminal y repite este guion.'
}

& $python scripts\privacy_audit.py
Assert-Done 'aprobar la auditoría de privacidad'
if (-not $SinPruebas) {
    Write-Host 'Corriendo las pruebas (un minuto)...'
    & $python tests\run_parallel.py
    Assert-Done 'aprobar las pruebas'
}

Write-Host ''
Write-Host 'Listo. Para ver la demostración, sin cuentas ni conexión:'
Write-Host '  .\.venv\Scripts\python.exe main.py --demo'
Write-Host 'Para usar la app con tus cuentas:'
Write-Host '  .\.venv\Scripts\python.exe main.py'
