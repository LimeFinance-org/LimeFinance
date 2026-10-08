@echo off
setlocal EnableExtensions
cd /d "%~dp0"

set "ROOT=%~dp0"
set "PYTHON_EXE="
set "APP_EXE="
set "SCRIPT=%ROOT%app.py"

rem Prefer the per-user Python 3.12 installation, then search PATH.
if exist "%LocalAppData%\Programs\Python\Python312\pythonw.exe" set "PYTHON_EXE=%LocalAppData%\Programs\Python\Python312\pythonw.exe"
if not defined PYTHON_EXE for /f "delims=" %%P in ('where pythonw.exe 2^>nul') do if not defined PYTHON_EXE set "PYTHON_EXE=%%P"
if not defined PYTHON_EXE for /f "delims=" %%P in ('where python.exe 2^>nul') do if not defined PYTHON_EXE set "PYTHON_EXE=%%P"

if defined PYTHON_EXE goto :run_source

rem A machine without Python can still launch the packaged build.
for /f "delims=" %%F in ('dir /b /a-d /o:-n "%ROOT%dist\SignalMonitorV*.exe" 2^>nul') do if not defined APP_EXE set "APP_EXE=%ROOT%dist\%%F"
if defined APP_EXE (
  start "" "%APP_EXE%"
  exit /b 0
)

echo Python 3.12 or a SignalMonitorV*.exe package was not found.
pause
exit /b 1

:run_source
fltmc >nul 2>&1
if errorlevel 1 (
  powershell.exe -NoProfile -ExecutionPolicy Bypass -Command "$ErrorActionPreference='Stop'; Start-Process -FilePath '%PYTHON_EXE%' -ArgumentList @('%SCRIPT%') -WorkingDirectory '%ROOT%' -Verb RunAs -WindowStyle Hidden"
  if errorlevel 1 start "" /b "%PYTHON_EXE%" "%SCRIPT%"
  exit /b 0
)

start "" /b "%PYTHON_EXE%" "%SCRIPT%"
exit /b 0
