@echo off
setlocal
cd /d "%~dp0"
set "TARGET=%~dp0Avvia_Windows.bat"
set "WORKDIR=%~dp0"
set "LINK=%USERPROFILE%\Desktop\Music Downloader Visualizer.lnk"

powershell -NoProfile -ExecutionPolicy Bypass -Command "$s=(New-Object -COM WScript.Shell).CreateShortcut('%LINK%'); $s.TargetPath='%TARGET%'; $s.WorkingDirectory='%WORKDIR%'; $s.Description='Avvia Music Downloader / Visualizer'; $s.IconLocation='shell32.dll,137'; $s.Save()"

if exist "%LINK%" (
    echo [OK] Collegamento creato sul Desktop: Music Downloader Visualizer
) else (
    echo [ERRORE] Impossibile creare il collegamento sul Desktop.
)
pause
endlocal
