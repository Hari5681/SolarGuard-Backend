@echo off
setlocal
cd /d "%~dp0"
where python >nul 2>&1
if errorlevel 1 (
  echo Python not found. Install Python 3.10+ and add to PATH.
  pause
  exit /b 1
)
if "%SOLARGUARD_GATEWAY_BIND%"=="" (
  echo Set SOLARGUARD_GATEWAY_BIND to your laptop's private LAN IPv4 address (for example 192.168.1.50).
  echo Do NOT use 0.0.0.0.
  pause
  exit /b 1
)
if "%SOLARGUARD_GATEWAY_PORT%"=="" set SOLARGUARD_GATEWAY_PORT=8766
if "%SOLARGUARD_GATEWAY_UPSTREAM%"=="" set SOLARGUARD_GATEWAY_UPSTREAM=http://127.0.0.1:8765
if "%SOLARGUARD_GATEWAY_ALLOWED_NODES%"=="" set SOLARGUARD_GATEWAY_ALLOWED_NODES=SG-ROBOT
python -m backend.gateway
pause
