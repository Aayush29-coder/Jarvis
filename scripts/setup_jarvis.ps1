$ErrorActionPreference = "Stop"
$JarvisDir = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
Set-Location $JarvisDir

Write-Host "[1/3] Installing Python dependencies..." -ForegroundColor Cyan
python -m pip install -r (Join-Path $JarvisDir "requirements.txt")

Write-Host "[2/3] Registering silent Windows Startup shortcut (JarvisAssistant.lnk)..." -ForegroundColor Cyan
$pyw = python -c "import sys, pathlib; p = pathlib.Path(sys.executable).with_name('pythonw.exe'); print(p if p.exists() else sys.executable)"
$startupDir = [Environment]::GetFolderPath("Startup")
$shortcutPath = Join-Path $startupDir "JarvisAssistant.lnk"

$wsh = New-Object -ComObject WScript.Shell
$sc = $wsh.CreateShortcut($shortcutPath)
$sc.TargetPath = $pyw.Trim()
$sc.Arguments = "`"$JarvisDir\tray.py`""
$sc.WorkingDirectory = $JarvisDir
$sc.WindowStyle = 7
$sc.Description = "Jarvis Autonomous Windows Assistant"
$sc.Save()

Write-Host "Shortcut created: $shortcutPath -> $($sc.TargetPath)" -ForegroundColor Green
Write-Host "[3/3] Starting Jarvis silently in system tray..." -ForegroundColor Cyan
Get-Process python, pythonw -ErrorAction SilentlyContinue | Stop-Process -Force
Start-Process $shortcutPath
Write-Host "Done! Look for the JARVIS orb icon in your bottom-right taskbar tray." -ForegroundColor Green
