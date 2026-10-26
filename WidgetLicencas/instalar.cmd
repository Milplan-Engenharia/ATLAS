@echo off
rem Instala o Widget de Licencas M365 para o usuario Windows atual (sem administrador)
rem e o configura para iniciar com o Windows. Basta dar dois cliques neste arquivo.
setlocal
set "ORIGEM=%~dp0"
set "DESTINO=%LOCALAPPDATA%\Programs\WidgetLicencasM365"

if not exist "%ORIGEM%WidgetLicencas.exe" (
    echo WidgetLicencas.exe nao encontrado em "%ORIGEM%".
    echo Extraia todo o pacote e execute este arquivo de dentro da pasta extraida.
    goto erro
)

rem Encerra uma versao anterior em execucao, se houver.
taskkill /f /im WidgetLicencas.exe >nul 2>&1
ping -n 2 127.0.0.1 >nul

if not exist "%DESTINO%" mkdir "%DESTINO%" || goto erro
copy /y "%ORIGEM%WidgetLicencas.exe" "%DESTINO%\" >nul || goto erro
copy /y "%ORIGEM%config.json" "%DESTINO%\" >nul || goto erro

rem Remove a marca de "baixado da internet" dos arquivos instalados (evita bloqueio do SmartScreen).
powershell -NoProfile -Command "Get-ChildItem -LiteralPath $env:LOCALAPPDATA\Programs\WidgetLicencasM365 | Unblock-File" >nul 2>&1

reg add "HKCU\Software\Microsoft\Windows\CurrentVersion\Run" /v WidgetLicencasM365 /t REG_SZ /d "\"%DESTINO%\WidgetLicencas.exe\"" /f >nul || goto erro

start "" "%DESTINO%\WidgetLicencas.exe"
echo Widget instalado em "%DESTINO%" e configurado para iniciar com o Windows.
ping -n 4 127.0.0.1 >nul
exit /b 0

:erro
echo.
echo A instalacao nao foi concluida.
pause
exit /b 1
