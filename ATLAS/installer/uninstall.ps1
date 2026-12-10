<#
.SYNOPSIS
    Remove o serviço, as tarefas agendadas e a regra de firewall do ATLAS.

.DESCRIPTION
    Por padrão NÃO apaga a pasta de instalação: banco (instance\sami.db), chave
    (instance\secret.key), .env, logs, exports e backups continuam lá. Com -RemoveFiles,
    apaga a pasta inteira depois de pedir confirmação digitando o nome da pasta.
#>
[CmdletBinding()]
param(
    [string]$InstallDir = "C:\ATLAS",
    [string]$ServiceName = "ATLAS",
    [switch]$RemoveFiles
)

$ErrorActionPreference = "Stop"

$id = [Security.Principal.WindowsIdentity]::GetCurrent()
if (-not (New-Object Security.Principal.WindowsPrincipal $id).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    throw "Execute como administrador."
}

$svc = Get-Service -Name $ServiceName -ErrorAction SilentlyContinue
if ($svc) {
    if ($svc.Status -ne "Stopped") { Stop-Service $ServiceName -Force; $svc.WaitForStatus("Stopped", "00:00:30") }
    $nssm = Join-Path $InstallDir "installer\tools\nssm.exe"
    if (Test-Path $nssm) { & $nssm remove $ServiceName confirm | Out-Host }
    else { & sc.exe delete $ServiceName | Out-Host }
    Write-Host "Serviço '$ServiceName' removido."
} else {
    Write-Host "Serviço '$ServiceName' não existe."
}

foreach ($t in @("ATLAS - Despachos notebooks", "ATLAS - Backup", "ATLAS - Softwares", "ATLAS - Solicitacoes", "ATLAS - E-mails", "ATLAS - Absolute", "ATLAS - EMC", "ATLAS - Comprovantes", "ATLAS - NFs EMC", "ATLAS - Protheus", "ATLAS - Licencas M365", "ATLAS - Snapshot Microsoft", "ATLAS - Snapshot EMC", "ATLAS - Sophos")) {
    if (Get-ScheduledTask -TaskName $t -ErrorAction SilentlyContinue) {
        Unregister-ScheduledTask -TaskName $t -Confirm:$false
        Write-Host "Tarefa '$t' removida."
    }
}

Get-NetFirewallRule -Name "ATLAS-HTTP" -ErrorAction SilentlyContinue | Remove-NetFirewallRule
Write-Host "Regra de firewall removida (se existia)."

if ($RemoveFiles -and (Test-Path $InstallDir)) {
    Write-Host ""
    Write-Host "ATENÇÃO: isto apaga $InstallDir inteiro, incluindo o banco, a chave de criptografia e os backups locais." -ForegroundColor Yellow
    $answer = Read-Host "Para confirmar, digite o caminho da pasta ($InstallDir)"
    if ($answer -eq $InstallDir) {
        Remove-Item -Recurse -Force $InstallDir
        Write-Host "Pasta removida."
    } else {
        Write-Host "Confirmação não confere — pasta mantida."
    }
} else {
    Write-Host "Arquivos mantidos em $InstallDir."
}
