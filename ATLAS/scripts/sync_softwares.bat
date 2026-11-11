@echo off
rem Atualiza agora o inventario de softwares do Absolute (o mesmo da tarefa "ATLAS - Softwares").
rem Demora alguns minutos; o andamento fica em logs\sync_softwares.log.
chcp 65001 >nul
set PYTHONIOENCODING=utf-8
"%~dp0..\venv\Scripts\python.exe" "%~dp0sync_softwares.py" %*
set RC=%ERRORLEVEL%
if "%~1"=="" pause
exit /b %RC%
