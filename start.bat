@echo off
setlocal EnableExtensions

REM DBA Agent - Fresh launcher from scratch
REM Starts backend + frontend in separate clean CMD windows

REM Usage:
REM   start.bat           → dev mode (Flask dev server)
REM   start.bat prod      → production mode (Waitress on Windows, Gunicorn on Unix)

cd /d "%~dp0"

set "BACKEND_PORT=5000"
set "FRONTEND_PORT=5500"
set "BACKEND_URL=http://127.0.0.1:%BACKEND_PORT%"
set "FRONTEND_URL=http://127.0.0.1:%FRONTEND_PORT%"

echo.
echo =====================================================
echo   DBA Agent - Starting Backend + Frontend
echo =====================================================
echo.

REM ---------- Python check ----------
where python >nul 2>&1
if errorlevel 1 (
  echo ERROR: Python not found. Install Python 3.9+
  pause
  exit /b 1
)

REM ---------- .env check ----------
if not exist ".env" (
  if exist ".env.example" (
    echo .env missing. Copying from .env.example...
    copy /Y ".env.example" ".env" >nul
  ) else (
    echo WARNING: .env and .env.example are missing.
  )
)

REM ---------- dependencies ----------
if exist "requirements.txt" (
  echo Installing backend dependencies...
  pip install -r requirements.txt -q
)

if not exist "data" mkdir "data"
if not exist "logs"  mkdir "logs"

REM ---------- choose mode ----------
if /i "%~1"=="prod" goto PRODUCTION
if /i "%~1"=="production" goto PRODUCTION

REM ── DEVELOPMENT MODE ─────────────────────────────────────────────────────
:DEVELOPMENT
echo [DEV mode] Starting Flask dev server on %BACKEND_URL%
start "DBA Backend" cmd /c "cls && cd /d "%~dp0" && title DBA Backend && python app.py && pause"
goto FRONTEND

REM ── PRODUCTION MODE ─────────────────────────────────────────────────────────
:PRODUCTION
REM Windows has no gunicorn (fcntl unix-only). Check for waitress as Windows-compatible alternative.
python -c "import waitress" 2>nul >nul
if not errorlevel 1 (
  echo [PROD mode] Starting Waitress (Windows-compatible) on %BACKEND_URL%
  start "DBA Backend" cmd /c "cls && cd /d "%~dp0" && title DBA Backend && python -m waitress --host 127.0.0.1 --port %BACKEND_PORT% app:app && pause"
  goto FRONTEND
)

REM Unix/Linux/WSL: try gunicorn
where gunicorn >nul 2>&1
if not errorlevel 1 (
  echo [PROD mode] Starting Gunicorn with %GUNICORN_WORKERS% workers on %BACKEND_URL%
  start "DBA Backend" cmd /c "cls && cd /d "%~dp0" && title DBA Backend && gunicorn -c gunicorn_config.py app:app && pause"
  goto FRONTEND
)

REM Neither available — fall back to dev mode
echo WARNING: Neither waitress (Windows) nor gunicorn (Unix) found.
echo Run: pip install waitress
echo Falling back to dev mode...
goto DEVELOPMENT

REM ---------- choose frontend mode ----------
:FRONTEND
if exist "frontend\package.json" goto FRONTEND_SUBDIR
if exist "package.json" goto FRONTEND_ROOT
if exist "dashboard\index.html" goto FRONTEND_STATIC

echo WARNING: No frontend entry found.
goto OPEN_URLS

:FRONTEND_SUBDIR
where npm >nul 2>&1
if errorlevel 1 (
  echo ERROR: npm not found. Install Node.js.
  goto OPEN_URLS
)
echo Starting frontend from frontend\package.json ...
start "DBA Frontend" cmd /c "cls && cd /d "%~dp0frontend" && title DBA Frontend && npm install && npm run dev && pause"
goto OPEN_URLS

:FRONTEND_ROOT
where npm >nul 2>&1
if errorlevel 1 (
  echo ERROR: npm not found. Install Node.js.
  goto OPEN_URLS
)
echo Starting frontend from root package.json ...
start "DBA Frontend" cmd /c "cls && cd /d "%~dp0" && title DBA Frontend && npm install && npm run dev && pause"
goto OPEN_URLS

:FRONTEND_STATIC
echo Starting static frontend server on %FRONTEND_URL%
start "DBA Frontend" cmd /c "cls && cd /d "%~dp0dashboard" && title DBA Frontend && python -m http.server %FRONTEND_PORT% && pause"
goto OPEN_URLS

:OPEN_URLS
echo.
echo Opening dashboard...
start "" "http://127.0.0.1:5000"

echo.
echo Done.
echo If a service exits, its window will pause so you can read errors.
echo.
echo PRODUCTION tip: run "start.bat prod" to use Gunicorn with connection pooling.
echo.

endlocal
exit /b 0
