@echo off
rem Envia agora os e-mails automaticos que estiverem na hora (o mesmo da tarefa "ATLAS - E-mails").
rem Registro em logs\enviar_emails.log.
chcp 65001 >nul
set PYTHONIOENCODING=utf-8
"%~dp0..\venv\Scripts\python.exe" "%~dp0enviar_emails.py" %*
set RC=%ERRORLEVEL%
if "%~1"=="" pause
exit /b %RC%
