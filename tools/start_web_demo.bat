@echo off
title Kitchen Demo Services - KEEP THIS WINDOW OPEN
cd /d "%~dp0.."

rem Portable Python lives 4 levels up from tools\ : <root>\.local\python311\python.exe
rem Pure ASCII + relative paths so Chinese directories never garble the script.
set "PY=%~dp0..\..\..\..\.local\python311\python.exe"
if not exist "%PY%" set "PY=python"
set "NODE=C:\Users\chenzhiming\.workbuddy\binaries\node\versions\22.23.4-6\node.exe"
if not exist "%NODE%" set "NODE=node"

rem src-layout: kitchen package lives in .\src, expose it to the interpreter.
rem (A global PYTHONPATH may already exist; we override it for this window.)
set "PYTHONPATH=%~dp0..\src"
rem Demo-only auth seed. Production must use KITCHEN_ENV=production and
rem KITCHEN_ACCOUNTS instead of this default secret.
set "DEMO_SECRET=kitchen-demo-secret-2026-change-me-32chars"

echo.
echo   [1/3] backend API  --^> http://0.0.0.0:8848  (minimized window "Kitchen API")
rem DEMO_BROKER: real-device mode switch. Set = subscribe firmware frames over
rem MQTT and DISABLE the built-in synthetic sampling. Clear it (or delete the
rem --broker line) to run pure-simulation demo data instead.
set "DEMO_BROKER=127.0.0.1:1883"
set "BROKER_ARG="
if defined DEMO_BROKER set "BROKER_ARG=--broker %DEMO_BROKER%"
start "Kitchen API" /min "%PY%" -m kitchen.api.server --host 0.0.0.0 --port 8848 --var var\api --db var\runtime.db %BROKER_ARG% --schedule --secret "%DEMO_SECRET%"
if errorlevel 1 echo [WARN] backend window failed to open.

echo   [2/3] MQTT broker  --^> 0.0.0.0:1883         (minimized window "Kitchen MQTT")
start "Kitchen MQTT" /min "%PY%" tools\mqtt_broker_standalone.py

echo   [3/3] frontend     --^> http://localhost:5173/  (THIS window)
echo   Keep this window open. Close it = frontend down (backend/broker keep running).
echo.
"%NODE%" node_modules\vite\bin\vite.js

echo Frontend exited (code %errorlevel%). Backend and broker windows are still running.
pause
