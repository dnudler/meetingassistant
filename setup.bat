@echo off
REM Instalación inicial: entorno Python + dependencias + Electron
cd /d "%~dp0backend"
if not exist .venv ( py -3.12 -m venv .venv )
.venv\Scripts\python -m pip install --use-feature=truststore --upgrade pip
.venv\Scripts\python -m pip install -r requirements.txt
cd /d "%~dp0desktop"
call npm install
echo.
echo Listo. Ejecuta start.bat para abrir la app.
