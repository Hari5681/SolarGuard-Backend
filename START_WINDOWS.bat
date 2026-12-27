@echo off
setlocal
cd /d "%~dp0"
where python >nul 2>&1
if errorlevel 1 (
  echo Python not found. Install Python 3.10+ and add to PATH.
  pause
  exit /b 1
)
if "%SOLARGUARD_TOKEN%"=="" (
  echo Set SOLARGUARD_TOKEN to a long unique secret first.
  pause
  exit /b 1
)
if "%SOLARGUARD_DEVICE_TOKEN%"=="" (
  echo Set SOLARGUARD_DEVICE_TOKEN to a different secret first.
  pause
  exit /b 1
)
python -m backend.server
pause
