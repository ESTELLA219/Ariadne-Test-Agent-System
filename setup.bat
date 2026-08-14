@echo off
setlocal

cd /d "%~dp0"

echo.
echo Testing Agent setup
echo.

if not exist ".venv\Scripts\python.exe" (
  echo Creating Python virtual environment...
  python -m venv .venv
  if errorlevel 1 goto :fail
)

echo Installing Python dependencies...
".venv\Scripts\python.exe" -m pip install -r requirements.txt
if errorlevel 1 goto :fail

where npm >nul 2>nul
if errorlevel 1 (
  echo npm was not found. Install Node.js 20+ and rerun setup.bat.
  goto :fail
)

echo Installing Node dependencies...
npm install
if errorlevel 1 goto :fail

echo.
echo Optional but recommended for default Runner browser:
echo   npx playwright install chromium
echo.
echo If you use system Chrome or Edge instead, configure playwright.config.ts accordingly.
echo.
echo Setup completed.
pause
exit /b 0

:fail
echo.
echo Setup failed.
pause
exit /b 1
