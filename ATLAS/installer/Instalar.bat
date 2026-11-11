@echo off
rem Instala/atualiza o ATLAS como servico (installer\install.ps1) com os valores padrao.
rem Parametros extras sao repassados ao install.ps1, ex.:
rem   Instalar.bat -ServiceAccount MILPLAN\svc-sami -AllowFrom 10.0.10.0/24
rem Pede elevacao (UAC) se nao estiver rodando como administrador.
net session >nul 2>&1
if errorlevel 1 (
    powershell -NoProfile -Command "Start-Process -Verb RunAs -FilePath '%~f0' -ArgumentList '%*'"
    exit /b
)
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0install.ps1" %*
echo.
pause
