@echo off
setlocal
cd /d "%~dp0"
set "HAPI_PORT=8081"
if exist ".venv\Scripts\activate.bat" call ".venv\Scripts\activate.bat"
python run.py
pause

