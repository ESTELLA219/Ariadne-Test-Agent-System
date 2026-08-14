@echo off
setlocal

cd /d "%~dp0"
set "VENV_PYTHON=%~dp0.venv\Scripts\python.exe"
set "PYTHON_EXE="
set "APP_ADDRESS=127.0.0.1"
set "APP_PORT=8501"

echo.
echo Testing Agent
echo.

if exist "%VENV_PYTHON%" (
  for %%A in ("%VENV_PYTHON%") do (
    if %%~zA GTR 0 set "PYTHON_EXE=%VENV_PYTHON%"
  )
)

if not defined PYTHON_EXE (
  if exist "%VENV_PYTHON%" (
    echo Project virtual environment Python is invalid or empty:
    echo   %VENV_PYTHON%
    echo Falling back to the first python.exe on PATH.
    echo.
  ) else (
    echo Project virtual environment not found:
    echo   %VENV_PYTHON%
    echo Falling back to the first python.exe on PATH.
    echo.
  )
  for /f "delims=" %%P in ('where python 2^>nul') do (
    if not defined PYTHON_EXE set "PYTHON_EXE=%%P"
  )
)

if not defined PYTHON_EXE (
  echo Python was not found on PATH.
  echo.
  echo Install Python 3.11+ or recreate the project virtual environment:
  echo   python -m venv .venv
  echo   .venv\Scripts\python.exe -m pip install -r requirements.txt
  echo.
  pause
  exit /b 1
)

"%PYTHON_EXE%" -c "import streamlit" >nul 2>nul
if errorlevel 1 (
  echo Streamlit is not installed for:
  echo   %PYTHON_EXE%
  echo.
  echo Install dependencies with:
  echo   "%PYTHON_EXE%" -m pip install -r requirements.txt
  echo.
  pause
  exit /b 1
)

where node >nul 2>nul
if errorlevel 1 (
  echo Node.js was not found. Install Node.js 20+ before using Playwright MCP or Runner.
  echo.
  pause
  exit /b 1
)

where npx >nul 2>nul
if errorlevel 1 (
  echo npx was not found. Install Node.js 20+ before using Playwright MCP or Runner.
  echo.
  pause
  exit /b 1
)

if not exist "%~dp0node_modules\@playwright\test" (
  echo Node dependencies are not installed:
  echo   node_modules\@playwright\test
  echo.
  echo Install project dependencies first:
  echo   npm install
  echo.
  echo If Runner should use Playwright-managed Chromium, also run:
  echo   npx playwright install chromium
  echo.
  echo If you prefer system Chrome or Edge, configure playwright.config.ts or RUNNER browser settings instead.
  echo.
  pause
  exit /b 1
)

echo Checking for an old server on %APP_ADDRESS%:%APP_PORT%...
set "FOUND_OLD_SERVER=0"
for /f "tokens=5" %%P in ('netstat -ano ^| findstr /R /C:":%APP_PORT% .*LISTENING"') do (
  set "FOUND_OLD_SERVER=1"
  echo Stopping old server on port %APP_PORT%: PID %%P
  taskkill /PID %%P /F >nul 2>nul
)
if "%FOUND_OLD_SERVER%"=="0" echo No old server found.

timeout /t 1 /nobreak >nul

"%PYTHON_EXE%" -m streamlit run app.py --server.address %APP_ADDRESS% --server.port %APP_PORT%
set "EXIT_CODE=%ERRORLEVEL%"

echo.
echo Streamlit exited with code: %EXIT_CODE%.
pause
exit /b %EXIT_CODE%
