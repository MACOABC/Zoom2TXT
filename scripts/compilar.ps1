# Compila la app para Windows, comprueba que esté completa y arma el paquete para repartirla.
#   powershell -ExecutionPolicy Bypass -File scripts\compilar.ps1 [-SinZip]
# Deja release\Zoom2TXT-Gemini-Windows-v<versión> y su ZIP.
param([switch]$SinZip)

$ErrorActionPreference = 'Stop'
Set-Location (Split-Path -Parent $PSScriptRoot)
$python = '.venv\Scripts\python.exe'

function Assert-Done([string]$Step) {
    if ($LASTEXITCODE -ne 0) { throw "No se pudo $Step (código $LASTEXITCODE)." }
}

if (-not (Test-Path $python)) { throw 'Falta el entorno. Corre antes scripts\preparar.ps1' }
$ffmpeg = Get-Command ffmpeg -ErrorAction SilentlyContinue
if (-not $ffmpeg) { throw 'Falta ffmpeg. Instálalo con: winget install --id Gyan.FFmpeg -e' }
$ffmpeg = Get-Item $ffmpeg.Source
if ($ffmpeg.Target) { $ffmpeg = Get-Item ($ffmpeg.Target | Select-Object -First 1) }
$license = Join-Path $ffmpeg.Directory.Parent.FullName 'LICENSE'
if (-not (Test-Path $license)) { throw "Falta la licencia de ffmpeg, que debe ir con él: $license" }

$version = & $python -c "from zoom2txt import __version__; print(__version__)"
Assert-Done 'leer la versión'
$name = "Zoom2TXT-Gemini-Windows-v$version"
$target = Join-Path (Get-Location) "release\$name"
if (Test-Path $target) { throw "Ya existe $target. Bórrala o cambia la versión." }

Write-Host "Compilando la versión $version (unos 3 minutos)..."
& $python -m PyInstaller --noconfirm --clean --log-level ERROR zoom2txt.spec
Assert-Done 'compilar'
New-Item -ItemType Directory -Force release | Out-Null
Move-Item dist\Zoom2TXT-Gemini $target
Copy-Item $ffmpeg.FullName "$target\ffmpeg.exe"
Copy-Item $license "$target\LICENSE.ffmpeg.txt"
Copy-Item LEEME.txt, LICENSE $target

Write-Host 'Comprobando el ejecutable...'
$check = Join-Path ([IO.Path]::GetTempPath()) "zoom2txt-comprobacion-$PID"
New-Item -ItemType Directory $check | Out-Null
$saved = $env:PATH
try {
    # Solo con Windows en el PATH: lo que falte en la carpeta no se encuentra en otra parte.
    $env:PATH = "$env:SystemRoot\System32;$env:SystemRoot"
    $env:QT_QPA_PLATFORM = 'offscreen'
    $env:ZOOM2TXT_DATA_DIR = $check
    Start-Process "$target\Zoom2TXT-Gemini.exe" -Wait -ArgumentList '--self-test', "`"$check\resultado.json`""
    $result = Get-Content "$check\resultado.json" -Raw -Encoding UTF8 | ConvertFrom-Json
    if (-not $result.passed) { throw "El ejecutable está incompleto: $($result | ConvertTo-Json -Compress)" }
    $downloader = & "$target\yt-dlp.exe" --version
    Assert-Done 'abrir yt-dlp'
}
finally {
    $env:PATH = $saved
    Remove-Item Env:\QT_QPA_PLATFORM, Env:\ZOOM2TXT_DATA_DIR
    Remove-Item -Recurse -Force $check
}

Write-Host "Listo: $target (yt-dlp $downloader)"
if (-not $SinZip) {
    Write-Host 'Comprimiendo...'
    & "$env:SystemRoot\System32\tar.exe" -a -c -f "$target.zip" -C release $name
    Assert-Done 'comprimir'
    $zip = Get-Item "$target.zip"
    Write-Host ('{0} · {1:N0} MB · SHA-256 {2}' -f $zip.FullName, ($zip.Length / 1MB), (Get-FileHash $zip).Hash)
}
