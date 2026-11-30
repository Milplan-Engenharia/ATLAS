<#
.SYNOPSIS
    Compila o widget Consulta de Colaboradores com o compilador C# que já acompanha o
    Windows (.NET Framework 4.8). Não requer Visual Studio nem .NET SDK.

    Saída: subpasta "pacote", pronta para distribuição aos usuários
    (WidgetColaboradores.exe + config.json + instalar.cmd).
#>
$ErrorActionPreference = 'Stop'

$raiz = $PSScriptRoot
$pacote = Join-Path $raiz 'pacote'
$csc = Join-Path $env:WINDIR 'Microsoft.NET\Framework64\v4.0.30319\csc.exe'
if (-not (Test-Path -LiteralPath $csc)) { throw "Compilador não encontrado: $csc" }

New-Item -ItemType Directory -Path $pacote -Force | Out-Null
$fontes = Get-ChildItem -LiteralPath (Join-Path $raiz 'src') -Filter *.cs | ForEach-Object { $_.FullName }
$icones = Join-Path $raiz 'icones'
$recursos = Get-ChildItem -LiteralPath $icones -Filter 'bandeja_*.png' | ForEach-Object { "/res:$($_.FullName),$($_.Name)" }

& $csc /nologo /target:winexe /optimize+ /codepage:65001 `
    "/out:$(Join-Path $pacote 'WidgetColaboradores.exe')" `
    "/win32icon:$(Join-Path $icones 'WidgetColaboradores.ico')" $recursos `
    /r:System.dll /r:System.Core.dll /r:System.Drawing.dll /r:System.Windows.Forms.dll `
    /r:System.Web.Extensions.dll /r:System.Security.dll `
    $fontes
if ($LASTEXITCODE -ne 0) { throw 'Falha na compilação.' }

Copy-Item -LiteralPath (Join-Path $raiz 'config.json') -Destination $pacote -Force
Copy-Item -LiteralPath (Join-Path $raiz 'instalar.cmd') -Destination $pacote -Force
Write-Host "Pacote gerado em: $pacote" -ForegroundColor Green
