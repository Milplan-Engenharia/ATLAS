@echo off
rem Libera agora o botao "Atualizar dados" do ATLAS (ignora o intervalo minimo de 30 min).
rem Registro em logs\liberar_atualizacao.log.
chcp 65001 >nul
set PYTHONIOENCODING=utf-8
"%~dp0..\venv\Scripts\python.exe" "%~dp0liberar_atualizacao.py" %*
set RC=%ERRORLEVEL%
if "%~1"=="" pause
exit /b %RC%
