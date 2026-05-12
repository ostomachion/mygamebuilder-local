@echo off
setlocal EnableExtensions EnableDelayedExpansion

rem ============================================================
rem  MyGameBuilder Local - Windows launcher
rem  Double-click this file from a fresh checkout to:
rem    1. Locate a working Python 3
rem    2. Create / reuse a virtual environment in .venv\
rem    3. Install backend requirements
rem    4. Launch the backend (which also serves the Flash client
rem       through Ruffle at http://127.0.0.1:3000/play)
rem
rem  The backend itself checks whether port 3000 is in use and
rem  offers to stop the conflicting process before starting.
rem ============================================================

cd /d "%~dp0"

set "PORT=3000"
set "VENV_DIR=%~dp0.venv"
set "REQ_FILE=%~dp0server\requirements.txt"
set "SERVER_SCRIPT=%~dp0server\mgb_local_server.py"
set "URL=http://127.0.0.1:%PORT%/play"

echo.
echo === MyGameBuilder Local launcher ===
echo Project root: %~dp0
echo.

rem ---- 1. Find a Python 3 interpreter -----------------------------------
set "PY_CMD="
where py >nul 2>nul
if not errorlevel 1 (
	for /f "delims=" %%V in ('py -3 -c "import sys;print(sys.version.split()[0])" 2^>nul') do (
		set "PY_CMD=py -3"
		set "PY_VER=%%V"
	)
)
if not defined PY_CMD (
	where python >nul 2>nul
	if not errorlevel 1 (
		for /f "delims=" %%V in ('python -c "import sys;print(sys.version.split()[0])" 2^>nul') do (
			set "PY_CMD=python"
			set "PY_VER=%%V"
		)
	)
)
if not defined PY_CMD (
	echo ERROR: Python 3 was not found on PATH.
	echo Install Python 3.10+ from https://www.python.org/downloads/windows/
	echo Make sure to tick "Add Python to PATH" during installation.
	goto :fail
)
echo Found Python !PY_VER! ^(!PY_CMD!^)

rem ---- 2. Virtual environment ------------------------------------------
if not exist "%VENV_DIR%\Scripts\python.exe" (
	echo Creating virtual environment in .venv ...
	%PY_CMD% -m venv "%VENV_DIR%"
	if errorlevel 1 (
		echo ERROR: Failed to create virtual environment.
		goto :fail
	)
) else (
	echo Reusing existing virtual environment in .venv
)

set "VENV_PY=%VENV_DIR%\Scripts\python.exe"
if not exist "%VENV_PY%" (
	echo ERROR: Virtual environment is missing %VENV_PY%
	goto :fail
)

rem ---- 3. Install / update dependencies --------------------------------
echo Ensuring pip is up to date ...
"%VENV_PY%" -m pip install --quiet --disable-pip-version-check --upgrade pip
if errorlevel 1 (
	echo WARNING: pip self-upgrade failed; continuing with bundled pip.
)

if not exist "%REQ_FILE%" (
	echo ERROR: Missing %REQ_FILE%
	goto :fail
)

echo Installing backend requirements ...
"%VENV_PY%" -m pip install --disable-pip-version-check -r "%REQ_FILE%"
if errorlevel 1 (
	echo ERROR: Failed to install dependencies from %REQ_FILE%.
	goto :fail
)

rem ---- 4. Check for self-update ----------------------------------------
"%VENV_PY%" "%~dp0server\updater.py"
set "UPDATER_RC=%ERRORLEVEL%"
if "%UPDATER_RC%"=="75" (
	echo.
	echo Restarting launcher to pick up the update ...
	timeout /t 1 /nobreak >nul
	endlocal & call "%~f0"
	exit /b %ERRORLEVEL%
)

rem ---- 5. Launch backend + open browser --------------------------------
if not exist "%SERVER_SCRIPT%" (
	echo ERROR: Missing %SERVER_SCRIPT%
	goto :fail
)

echo.
echo Starting backend ...
echo.

rem Generate a per-run token so the poller can tell this backend apart
rem from any stale server that might still be answering on the same port.
for /f %%T in ('powershell -NoProfile -Command "[guid]::NewGuid().ToString('N')"') do set "MGB_LAUNCH_TOKEN=%%T"
set "HEALTH_URL=http://127.0.0.1:%PORT%/healthz"

rem Launch the browser-poller in a hidden, detached PowerShell so it
rem doesn't steal keystrokes from this console. We capture its PID so
rem we can kill it once the backend exits (or never started).
set "POLLER_PID="
for /f %%P in ('powershell -NoProfile -Command ^
	"$p = Start-Process -WindowStyle Hidden -PassThru powershell -ArgumentList '-NoProfile','-Command','$deadline = (Get-Date).AddSeconds(60); $token = ''%MGB_LAUNCH_TOKEN%''; while ((Get-Date) -lt $deadline) { try { $r = Invoke-WebRequest -UseBasicParsing -TimeoutSec 2 -Uri ''%HEALTH_URL%''; if ($r.Content.Trim() -eq $token) { Start-Process ''%URL%''; exit 0 } } catch {} Start-Sleep -Milliseconds 500 }'; $p.Id"') do set "POLLER_PID=%%P"

"%VENV_PY%" "%SERVER_SCRIPT%"
set "EXITCODE=%ERRORLEVEL%"

rem Make sure the background poller is gone before we pause.
if defined POLLER_PID (
	taskkill /PID %POLLER_PID% /T /F >nul 2>nul
)

echo.
echo Backend exited with code %EXITCODE%.
goto :end

:fail
echo.
echo Launcher aborted.
set "EXITCODE=1"

:end
echo.
pause
endlocal & exit /b %EXITCODE%
