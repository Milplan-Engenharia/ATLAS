@echo off
rem Gera exports\despachos_notebooks.csv (patrimonios dos mapas de Notebook x EMC).
rem Argumentos extras sao repassados ao script (ex.: --desde 2026-01-01 --saida C:\caminho\arquivo.csv).
chcp 65001 >nul
set PYTHONIOENCODING=utf-8
"%~dp0..\venv\Scripts\python.exe" "%~dp0despachos_notebooks.py" %*
set RC=%ERRORLEVEL%
if "%~1"=="" pause
exit /b %RC%
