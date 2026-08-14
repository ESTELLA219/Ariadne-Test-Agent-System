@echo off
setlocal
cd /d "%~dp0"

set "SERVER_MODE=LAN"
if /I "%~1"=="local" set "SERVER_MODE=LOCAL"
title Testing Agent MCP Server - %SERVER_MODE% HTTP

set "MCP_PORT=8000"
set "AUTO_STOP_EXISTING=true"
if exist ".env" (
  for /f "usebackq tokens=1,* delims==" %%A in (`findstr /B /I "AGENT_MCP_PORT=" ".env" 2^>nul`) do set "MCP_PORT=%%B"
  for /f "usebackq tokens=1,* delims==" %%A in (`findstr /B /I "AGENT_MCP_AUTO_STOP_EXISTING=" ".env" 2^>nul`) do set "AUTO_STOP_EXISTING=%%B"
)

call :release_existing_listener
if errorlevel 1 (
  echo.
  pause
  exit /b 1
)

set "PYTHON_EXE=python"
if defined AGENT_PYTHON_EXE (
  set "PYTHON_EXE=%AGENT_PYTHON_EXE%"
) else if exist ".venv\Scripts\python.exe" (
  ".venv\Scripts\python.exe" -c "import dotenv, mcp" >nul 2>&1
  if not errorlevel 1 set "PYTHON_EXE=.venv\Scripts\python.exe"
)

"%PYTHON_EXE%" -c "import dotenv, mcp" >nul 2>&1
if errorlevel 1 (
  echo [ERROR] Python runtime or Agent dependencies are unavailable.
  echo [ERROR] Selected Python: %PYTHON_EXE%
  echo.
  pause
  exit /b 1
)

set "AGENT_MCP_TRANSPORT=streamable-http"
if /I "%SERVER_MODE%"=="LOCAL" (
  set "AGENT_MCP_HOST=127.0.0.1"
  set "AGENT_MCP_PUBLIC_URL=http://127.0.0.1:%MCP_PORT%"
)

set "MCP_PUBLIC_URL=%AGENT_MCP_PUBLIC_URL%"
if not defined MCP_PUBLIC_URL if exist ".env" (
  for /f "usebackq tokens=1,* delims==" %%A in (`findstr /B /I "AGENT_MCP_PUBLIC_URL=" ".env" 2^>nul`) do set "MCP_PUBLIC_URL=%%B"
)

echo Starting Testing Agent MCP Server in %SERVER_MODE% HTTP mode...
echo Python: %PYTHON_EXE%
if defined MCP_PUBLIC_URL echo Endpoint: %MCP_PUBLIC_URL%/mcp
echo Press Ctrl+C to stop the service.
echo.

"%PYTHON_EXE%" -m agent.mcp_server
set "EXIT_CODE=%ERRORLEVEL%"

echo.
if not "%EXIT_CODE%"=="0" echo [ERROR] Agent MCP stopped with exit code %EXIT_CODE%.
pause
exit /b %EXIT_CODE%

:release_existing_listener
set "LISTENER_PID="
for /f "tokens=5" %%P in ('netstat -ano ^| findstr /R /C:":%MCP_PORT% .*LISTENING"') do (
  if not defined LISTENER_PID set "LISTENER_PID=%%P"
)
if not defined LISTENER_PID exit /b 0

if /I "%AUTO_STOP_EXISTING%"=="false" goto listener_in_use
if /I "%AUTO_STOP_EXISTING%"=="0" goto listener_in_use
if /I "%AUTO_STOP_EXISTING%"=="no" goto listener_in_use

echo [INFO] Stopping the previous process on MCP port %MCP_PORT% ^(PID %LISTENER_PID%^)...
echo [WARN] The configured MCP port is reserved for this Agent launcher.
taskkill /PID %LISTENER_PID% /T /F >nul 2>&1
if errorlevel 1 (
  echo [ERROR] Unable to stop PID %LISTENER_PID%.
  exit /b 1
)

set /a WAIT_SECONDS=0
:wait_for_port_release
set "LISTENER_PID="
for /f "tokens=5" %%P in ('netstat -ano ^| findstr /R /C:":%MCP_PORT% .*LISTENING"') do (
  if not defined LISTENER_PID set "LISTENER_PID=%%P"
)
if not defined LISTENER_PID exit /b 0
if %WAIT_SECONDS% GEQ 10 (
  echo [ERROR] Port %MCP_PORT% is still occupied by PID %LISTENER_PID% after 10 seconds.
  exit /b 1
)
timeout /t 1 /nobreak >nul
set /a WAIT_SECONDS+=1
goto wait_for_port_release

:listener_in_use
echo [INFO] Port %MCP_PORT% is already in use by PID %LISTENER_PID%.
echo [INFO] Set AGENT_MCP_AUTO_STOP_EXISTING=true to replace the previous Agent process automatically.
exit /b 1