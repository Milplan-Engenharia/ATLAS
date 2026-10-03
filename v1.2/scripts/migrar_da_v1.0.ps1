<#
.SYNOPSIS
    Troca o SAMI publicado no notebook (tarefa "SAMI - Servidor web", porta 8080) da v1.0 para a v1.2.

.DESCRIPTION
    1. Para a tarefa agendada (derruba a sessão de todos os usuários).
    2. Copia instance\sami.db (backup nativo do SQLite, consistente) e instance\secret.key da
       v1.0 para a v1.2. Se a v1.2 já tiver um banco, ele é renomeado para .bak-<data> antes.
    3. Aponta a ação da tarefa para v1.2\venv\Scripts\pythonw.exe + v1.2\serve.py.
    4. Inicia a tarefa e confere se /login responde com o layout novo. Se não responder,
       volta a tarefa para a v1.0 e a inicia de novo.

    A v1.0 não é alterada: fica com o próprio banco (congelado neste momento) e pode ser
    rodada manualmente se necessário — mas nunca em paralelo para bloqueios reais.

.PARAMETER Reverter
    Aponta a tarefa de volta para a v1.0 (sem copiar banco) e a reinicia.
#>
param([switch]$Reverter)

$ErrorActionPreference = "Stop"
$TaskName = "SAMI - Servidor web"
$Root = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)   # ...\SAMI
$Old = Join-Path $Root "v1.0"
$New = Join-Path $Root "v1.2"

function Set-SamiTask([string]$dir) {
    $action = New-ScheduledTaskAction -Execute (Join-Path $dir "venv\Scripts\pythonw.exe") `
        -Argument ('"' + (Join-Path $dir "serve.py") + '"') -WorkingDirectory $dir
    Set-ScheduledTask -TaskName $TaskName -Action $action | Out-Null
}

function Stop-Sami {
    Stop-ScheduledTask -TaskName $TaskName
    for ($i = 0; $i -lt 20; $i++) {
        $busy = Get-NetTCPConnection -LocalPort 8080 -State Listen -ErrorAction SilentlyContinue
        if (-not $busy) { return }
        Start-Sleep -Milliseconds 500
    }
    throw "A porta 8080 continua ocupada depois de parar a tarefa."
}

function Test-Sami([string]$marker) {
    for ($i = 0; $i -lt 30; $i++) {
        Start-Sleep -Seconds 1
        try {
            $r = Invoke-WebRequest -Uri "http://localhost:8080/login" -UseBasicParsing -TimeoutSec 5
            if ($r.StatusCode -eq 200 -and (-not $marker -or $r.Content -match $marker)) { return $true }
        } catch { }
    }
    return $false
}

if ($Reverter) {
    Stop-Sami
    Set-SamiTask $Old
    Start-ScheduledTask -TaskName $TaskName
    if (Test-Sami "") { Write-Host "SAMI voltou para a v1.0 (porta 8080)." -ForegroundColor Green }
    else { Write-Host "A v1.0 não respondeu em /login - ver $Old\logs\servico.log" -ForegroundColor Red }
    return
}

foreach ($f in @("$New\venv\Scripts\pythonw.exe", "$New\serve.py", "$New\.env", "$Old\instance\sami.db", "$Old\instance\secret.key")) {
    if (-not (Test-Path $f)) { throw "Arquivo necessário não encontrado: $f" }
}

Write-Host "Parando a tarefa '$TaskName' (v1.0)..."
Stop-Sami

$inst = Join-Path $New "instance"
New-Item -ItemType Directory -Force $inst | Out-Null
$stamp = Get-Date -Format "yyyyMMdd-HHmmss"
if (Test-Path "$inst\sami.db") { Rename-Item "$inst\sami.db" "sami.db.bak-$stamp" }
Write-Host "Copiando o banco e a chave da v1.0 para a v1.2..."
& "$New\venv\Scripts\python.exe" -c "import sqlite3,sys; s=sqlite3.connect('file:'+sys.argv[1]+'?mode=ro', uri=True); d=sqlite3.connect(sys.argv[2]); s.backup(d); d.close(); s.close()" "$Old\instance\sami.db" "$inst\sami.db"
if ($LASTEXITCODE -ne 0) { throw "Falha ao copiar o banco." }
Copy-Item "$Old\instance\secret.key" "$inst\secret.key" -Force

Write-Host "Apontando a tarefa para a v1.2 e iniciando..."
Set-SamiTask $New
Start-ScheduledTask -TaskName $TaskName

if (Test-Sami "milplan-logo") {
    Write-Host "SAMI v1.2 no ar em http://localhost:8080 (e pelo nome do notebook na rede)." -ForegroundColor Green
} else {
    Write-Host "A v1.2 não respondeu em /login - voltando para a v1.0. Ver $New\logs\servico.log" -ForegroundColor Red
    Stop-Sami
    Set-SamiTask $Old
    Start-ScheduledTask -TaskName $TaskName
    exit 1
}
