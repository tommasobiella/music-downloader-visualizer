@echo off
setlocal
cd /d "%~dp0"
set "OUTZIP=%~dp0..\Music_Downloader_Visualizer_Shareable.zip"

echo [INFO] Creazione pacchetto ZIP condivisibile (esclusi .venv, logs e librerie personali)...
powershell -NoProfile -ExecutionPolicy Bypass -Command ^
  "$root = (Get-Location).Path; " ^
  "$temp = Join-Path $env:TEMP 'mdv_zip_stage'; " ^
  "if (Test-Path $temp) { Remove-Item $temp -Recurse -Force }; " ^
  "New-Item -ItemType Directory -Path $temp | Out-Null; " ^
  "$items = @('server.py', 'requirements.txt', '.gitignore', 'README.md', 'Avvia_Windows.bat', 'Avvia_Mac.command', 'Crea_Icona_Desktop.bat', 'Crea_Pacchetto_ZIP.bat', 'canzoni.txt', 'backend', 'frontend'); " ^
  "foreach ($it in $items) { if (Test-Path (Join-Path $root $it)) { Copy-Item (Join-Path $root $it) -Destination (Join-Path $temp $it) -Recurse -Force } }; " ^
  "Get-ChildItem $temp -Recurse -Directory -Filter '__pycache__' | Remove-Item -Recurse -Force -ErrorAction SilentlyContinue; " ^
  "Compress-Archive -Path (Join-Path $temp '*') -DestinationPath '%OUTZIP%' -Force; " ^
  "Remove-Item $temp -Recurse -Force"

if exist "%OUTZIP%" (
    echo [OK] Pacchetto creato in:
    echo     %OUTZIP%
) else (
    echo [ERRORE] Impossibile creare il pacchetto ZIP.
)
pause
endlocal
