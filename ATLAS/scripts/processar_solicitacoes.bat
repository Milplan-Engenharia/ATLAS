@echo off
rem Le agora as respostas do formulario de desbloqueio (o mesmo da tarefa "ATLAS - Solicitacoes").
rem Registro em logs\processar_solicitacoes.log.
chcp 65001 >nul
set PYTHONIOENCODING=utf-8
"%~dp0..\venv\Scripts\python.exe" "%~dp0processar_solicitacoes.py" %*
set RC=%ERRORLEVEL%
if "%~1"=="" pause
exit /b %RC%
