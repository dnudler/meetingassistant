@echo off
REM Inicia Meeting Assistant (el backend Python se levanta solo desde Electron)
cd /d "%~dp0desktop"
call npx electron .
