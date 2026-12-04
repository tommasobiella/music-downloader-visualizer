@echo off
setlocal EnableExtensions
title Music Downloader / Visualizer
cd /d "%~dp0"

echo ==================================================
echo   Music Downloader / Visualizer
echo ==================================================
echo.

REM --- 1. Individuazione percorso reale python.exe (Python 3) ---
set "PYTHON_EXE="

for /f "delims=" %%P in ('where python 2^>nul') do (
    if not defined PYTHON_EXE (
        "%%~fP" -c "import sys; assert sys.version_info[0] == 3" >nul 2>&1 && set "PYTHON_EXE=%%~fP"
    )
)

if not defined PYTHON_EXE (
    for /f "delims=" %%P in ('py -3 -c "import sys; print(sys.executable)" 2^>nul') do (
        if exist "%%~fP" set "PYTHON_EXE=%%~fP"
    )
)

if not defined PYTHON_EXE (
    for /d %%D in ("%LOCALAPPDATA%\Programs\Python\Python3*") do (
        if exist "%%~fD\python.exe" set "PYTHON_EXE=%%~fD\python.exe"
    )
)

if not defined PYTHON_EXE (
    for /d %%D in ("C:\Program Files\Python3*") do (
        if exist "%%~fD\python.exe" set "PYTHON_EXE=%%~fD\python.exe"
    )
)

if not defined PYTHON_EXE (
    echo [ERRORE] Python 3 non trovato sul sistema!
    echo Scarica Python 3.10+ da https://www.python.org/downloads/
    echo IMPORTANTE: spunta "Add Python to PATH" durante l'installazione.
    echo.
    pause
    exit /b 1
)

echo [INFO] Python rilevato: "%PYTHON_EXE%"

REM --- 2. Setup ambiente virtuale locale (.venv) o verifica dipendenze ---
set "APP_PY="
if exist ".venv\Scripts\python.exe" (
    set "APP_PY=%~dp0.venv\Scripts\python.exe"
) else (
    "%PYTHON_EXE%" -c "import fastapi, uvicorn, yt_dlp, demucs, soundfile, webview" >nul 2>&1 && set "APP_PY=%PYTHON_EXE%"
)

if not defined APP_PY (
    echo [INFO] Primo avvio: creazione ambiente virtuale .venv...
    "%PYTHON_EXE%" -m venv .venv
    if errorlevel 1 (
        echo [ERRORE] Impossibile creare .venv. Verifica l'installazione di Python.
        pause
        exit /b 1
    )
    set "APP_PY=%~dp0.venv\Scripts\python.exe"
    echo [INFO] Installazione librerie da requirements.txt...
    "%~dp0.venv\Scripts\python.exe" -m pip install --upgrade pip
    "%~dp0.venv\Scripts\python.exe" -m pip install -r requirements.txt
    if errorlevel 1 (
        echo [ERRORE] Installazione dipendenze fallita. Controlla la connessione internet.
        pause
        exit /b 1
    )
)

REM --- 3. Avvio finestra desktop nativa senza console nera ---
set "APP_PYW=%APP_PY%"
for %%F in ("%APP_PY%") do if exist "%%~dpFpythonw.exe" set "APP_PYW=%%~dpFpythonw.exe"

echo [INFO] Avvio finestra applicazione...
start "" "%APP_PYW%" "%~dp0server.py"
endlocal
