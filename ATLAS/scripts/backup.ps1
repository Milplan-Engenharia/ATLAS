<#
.SYNOPSIS
    Backup do banco do ATLAS (instance\sami.db) com o backup nativo do SQLite — pode rodar com
    o serviço no ar. Agendado diariamente pelo installer\install.ps1 (tarefa "ATLAS - Backup").

    secret.key e .env NÃO entram aqui de propósito: guardá-los uma vez, em local separado
    (DEPLOY.md passo 16) — banco + chave juntos permitem decifrar as credenciais.

.EXAMPLE
    powershell -NoProfile -ExecutionPolicy Bypass -File C:\ATLAS\scripts\backup.ps1 -Destino \\fileserver\backup\ATLAS
#>
param(
    [string]$Destino,
    [int]$Manter = 30
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
if (-not $Destino) { $Destino = Join-Path $root "backups" }
$python = Join-Path $root "venv\Scripts\python.exe"
$db = Join-Path $root "instance\sami.db"
$log = Join-Path $root "logs\backup.log"

function Log([string]$msg) {
    $line = "$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') $msg"
    Write-Host $line
    Add-Content -Path $log -Value $line -Encoding UTF8
}

try {
    New-Item -ItemType Directory -Force $Destino | Out-Null
    $dest = Join-Path $Destino ("atlas-" + (Get-Date -Format "yyyyMMdd-HHmm") + ".db")
    & $python -c "import sqlite3,sys; s=sqlite3.connect(sys.argv[1]); d=sqlite3.connect(sys.argv[2]); s.backup(d); d.close(); s.close()" $db $dest
    if ($LASTEXITCODE -ne 0) { throw "python saiu com código $LASTEXITCODE" }
    Get-ChildItem $Destino -Filter "atlas-*.db" | Sort-Object LastWriteTime -Descending |
        Select-Object -Skip $Manter | Remove-Item
    Log "OK $dest"

    # Termos de desbloqueio anexados no formulário do ATLAS (instance\termos_desbloqueio): cópia
    # incremental, sem apagar nada no destino (o banco guarda o caminho de cada termo).
    $termos = Join-Path $root "instance\termos_desbloqueio"
    if (Test-Path $termos) {
        $termosDest = Join-Path $Destino "termos_desbloqueio"
        robocopy $termos $termosDest /E /XO /R:2 /W:5 /NP /NFL /NDL /NJH /NJS | Out-Null
        if ($LASTEXITCODE -ge 8) { throw "robocopy dos termos saiu com código $LASTEXITCODE" }
        $global:LASTEXITCODE = 0
        Log "OK termos -> $termosDest"
    }

    # Imagens das Novidades (instance\patch_notes): mesma cópia incremental dos termos.
    $novidades = Join-Path $root "instance\patch_notes"
    if (Test-Path $novidades) {
        $novidadesDest = Join-Path $Destino "patch_notes"
        robocopy $novidades $novidadesDest /E /XO /R:2 /W:5 /NP /NFL /NDL /NJH /NJS | Out-Null
        if ($LASTEXITCODE -ge 8) { throw "robocopy das imagens das Novidades saiu com código $LASTEXITCODE" }
        $global:LASTEXITCODE = 0
        Log "OK novidades -> $novidadesDest"
    }
} catch {
    Log "ERRO $_"
    exit 1
}
