param(
    [switch]$DebugConsole
)

$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent (Split-Path -Parent (Split-Path -Parent $PSScriptRoot))
Set-Location $RepoRoot

if ((Test-Path ".\.venv\Scripts\Activate.ps1") -and (Test-Path ".\.venv\Scripts\pyinstaller.exe")) {
    Write-Host "Activating .\.venv..." -ForegroundColor Cyan
    & .\.venv\Scripts\Activate.ps1
}

Write-Host "Running pytest pre-build gate..." -ForegroundColor Cyan
python -m pytest
if ($LASTEXITCODE -ne 0) {
    Write-Error "Tests failed. Aborting PyInstaller build."
    exit $LASTEXITCODE
}

if (Test-Path "build") { Remove-Item -Recurse -Force "build" }
if (Test-Path "dist") { Remove-Item -Recurse -Force "dist" }

if ($DebugConsole) {
    $env:JARVIS_DEBUG_CONSOLE = "1"
    Write-Host "Building with JARVIS_DEBUG_CONSOLE=1 (console enabled)..." -ForegroundColor Yellow
} else {
    $env:JARVIS_DEBUG_CONSOLE = "0"
    Write-Host "Building release bundle (console hidden)..." -ForegroundColor Cyan
}

python -m PyInstaller --noconfirm --distpath dist --workpath build apps\windows\packaging\jarvis.spec
if ($LASTEXITCODE -ne 0) {
    Write-Error "PyInstaller build failed."
    exit $LASTEXITCODE
}

$exePath = Resolve-Path "dist\Jarvis\Jarvis.exe"
$totalBytes = (Get-ChildItem "dist\Jarvis" -Recurse -File | Measure-Object -Property Length -Sum).Sum
$totalMB = [math]::Round($totalBytes / 1MB, 2)

Write-Host "Build succeeded: $exePath" -ForegroundColor Green
Write-Host "Bundle size: $totalMB MB" -ForegroundColor Green
