<#
.SYNOPSIS
    Instala ou atualiza o ATLAS como serviço do Windows num servidor dedicado.

.DESCRIPTION
    Automatiza os passos 4 a 16 do DEPLOY.md:
      - copia o código para a pasta de instalação (padrão C:\ATLAS), sem tocar em
        instance\, .env, logs\, exports\ e backups\;
      - cria o venv e instala as dependências (offline, se o pacote trouxer installer\wheels);
      - cria o .env (com ATLAS_FLASK_SECRET_KEY nova) ou atualiza só as chaves informadas;
      - opcionalmente importa sami.db + secret.key de uma instalação existente;
      - registra o serviço "ATLAS" com o NSSM (início automático, reinício se cair, log rotativo);
      - restringe as permissões da pasta (Administradores, SYSTEM e a conta do serviço);
      - cria a regra de firewall, a tarefa agendada dos mapas e a de backup diário;
      - inicia o serviço e confere se a página de login responde.

    Rodar de novo sobre uma instalação existente = atualização: para o serviço, faz backup do
    banco, copia o código novo, reinstala dependências e reinicia. Parâmetros não informados
    mantêm o que já está configurado.

    Migração do SAMI (nome anterior do sistema): numa instalação nova, se existir o serviço
    "SAMI" e/ou a pasta C:\SAMI, o instalador
      - para o serviço SAMI e desativa as tarefas "SAMI - *" (a porta e os dados passam para o ATLAS);
      - usa a mesma conta de serviço do SAMI (a senha é pedida);
      - copia instance\sami.db (pelo backup nativo do SQLite; o banco mantém o nome), secret.key,
        o resto de instance\ e exports\, e converte o .env (SAMI_* -> ATLAS_*);
      - depois que o ATLAS responde, remove o serviço SAMI, as tarefas "SAMI - *" e a regra de
        firewall SAMI-HTTP. A pasta C:\SAMI NÃO é apagada: fica como histórico.
    Se o ATLAS não responder, o SAMI fica parado (não removido) e o instalador mostra como voltar.

    Executar em PowerShell como administrador (ou pelo Instalar.bat, que já pede elevação).

.PARAMETER ServiceAccount
    Conta que roda o serviço e as tarefas (ex.: MILPLAN\svc-sami). A senha é pedida numa
    janela de credencial. Se omitida numa instalação nova, o serviço usa a conta virtual
    "NT SERVICE\ATLAS" e as tarefas rodam como SYSTEM — nesse caso o acesso a compartilhamentos
    de rede (ATLAS_MAPAS_DIR em UNC) é feito com a conta do computador (DOMINIO\SERVIDOR$).

.PARAMETER ImportInstance
    Pasta com sami.db e secret.key de uma instalação existente (migração, DEPLOY.md
    passo 6A). Tem precedência sobre os dados de -LegacyDir.

.PARAMETER LegacyDir
    Pasta da instalação do SAMI a migrar (padrão C:\SAMI). Nunca é apagada.

.PARAMETER SkipLegacy
    Não procura nem mexe na instalação do SAMI.

.PARAMETER BaseUrl
    Endereço público do ATLAS (ex.: https://atlas.milplan.com.br), gravado como ATLAS_BASE_URL.
    Com https:// os cookies passam a ser só HTTPS e o login Microsoft usa redirecionamento.
    Usar junto com -BindHost 127.0.0.1 e o installer\configurar_iis.ps1 (DEPLOY.md, passo 13).

.PARAMETER AllowFrom
    Endereços/sub-redes liberados no firewall (ex.: 10.0.10.0/24). Sem isso, a porta fica
    liberada para qualquer origem no perfil de domínio.

.EXAMPLE
    .\install.ps1 -ServiceAccount MILPLAN\svc-sami -MapasDir "\\fileserver\GAT\MAPA EQUIPAMENTOS SUP" -AllowFrom 10.0.10.0/24

.EXAMPLE
    .\install.ps1 -ImportInstance D:\migracao\instance
#>
[CmdletBinding()]
param(
    [string]$InstallDir = "C:\ATLAS",
    [string]$ServiceName = "ATLAS",
    [string]$ServiceAccount,
    [string]$BindHost,
    [string]$BaseUrl,
    [int]$Port,
    [int]$Threads,
    [int]$SessionIdleMinutes,
    [string]$MapasDir,
    [string]$MapasDesde,
    [string[]]$AllowFrom,
    [string]$ImportInstance,
    [switch]$ForceImport,
    [string]$LegacyDir = "C:\SAMI",
    [string]$LegacyServiceName = "SAMI",
    [switch]$SkipLegacy,
    [string]$AdminUser = "admin",
    [string]$PythonExe,
    [string]$NssmPath,
    # 0 = não cria/remove a tarefa dos mapas (scripts\despachos_notebooks.py); outro valor = cria.
    # A periodicidade da leitura fica em Configurações > Conexões > Mapas de movimentação; a tarefa
    # confere a agenda a cada -FontesIntervalMinutes. (Nome mantido por compatibilidade.)
    [int]$DespachosIntervalHours = 1,
    # Intervalo (minutos) em que as tarefas "ATLAS - Absolute", "ATLAS - EMC", "ATLAS - Softwares",
    # "ATLAS - Comprovantes", "ATLAS - NFs EMC", "ATLAS - Licencas M365", "ATLAS - Snapshot Microsoft", "ATLAS - Snapshot EMC" e "ATLAS - Sophos"
    # conferem se está na hora de atualizar (a periodicidade em si fica em Configurações). 0 remove as nove tarefas.
    # ("ATLAS - Protheus" é sempre removida: as licenças de software passaram a ser geridas no ATLAS.)
    [int]$FontesIntervalMinutes = 5,
    # Intervalo (minutos) da conferência do formulário de desbloqueio (scripts\processar_solicitacoes.py).
    # 1 = a leitura pode ser configurada a cada 1 min no ATLAS. 0 remove a tarefa. Função e
    # periodicidade da leitura em Configurações > Conexões > SharePoint.
    [int]$SolicitacoesIntervalMinutes = 1,
    # Intervalo (minutos) da conferência dos e-mails automáticos (scripts\enviar_emails.py).
    # 0 remove a tarefa. Os envios em si são ligados/desligados em Configurações > Notificações.
    [int]$EmailsIntervalMinutes = 5,
    [string]$BackupDir,
    [int]$BackupKeep = 30,
    [switch]$SkipFirewall,
    [switch]$SkipBackupTask,
    [switch]$NoStart
)

$ErrorActionPreference = "Stop"
Set-StrictMode -Version 2

$SourceDir = Split-Path -Parent $PSScriptRoot
$TaskDespachos = "ATLAS - Despachos notebooks"
$TaskBackup = "ATLAS - Backup"
$TaskAbsolute = "ATLAS - Absolute"
$TaskEmc = "ATLAS - EMC"
$TaskSoftwares = "ATLAS - Softwares"
$TaskSolicitacoes = "ATLAS - Solicitacoes"
$TaskComprovantes = "ATLAS - Comprovantes"
$TaskNfs = "ATLAS - NFs EMC"
$TaskProtheus = "ATLAS - Protheus"
$TaskM365 = "ATLAS - Licencas M365"
$TaskSnapshot = "ATLAS - Snapshot Microsoft"
$TaskSnapshotEmc = "ATLAS - Snapshot EMC"
$TaskSophos = "ATLAS - Sophos"
$TaskEmails = "ATLAS - E-mails"
$FirewallRule = "ATLAS-HTTP"
$LegacyTaskPattern = "SAMI - *"
$LegacyFirewallRule = "SAMI-HTTP"
$VirtualAccount = "NT SERVICE\$ServiceName"
$MinPython = [version]"3.12"
$ExpectedPython = "3.14"

function Write-Step([string]$msg) { Write-Host ""; Write-Host "==> $msg" -ForegroundColor Cyan }
function Write-Info([string]$msg) { Write-Host "    $msg" }
function Write-Warn([string]$msg) { Write-Host "    AVISO: $msg" -ForegroundColor Yellow }

function Invoke-Native {
    # Executa um programa externo e falha se o código de saída não for aceito.
    param([string]$Exe, [string[]]$Arguments, [int[]]$OkCodes = @(0))
    # Out-Host: a saída do programa vai para a tela, não para o valor de retorno da função.
    & $Exe @Arguments | Out-Host
    if ($OkCodes -notcontains $LASTEXITCODE) {
        throw "Falhou (código $LASTEXITCODE): $Exe $($Arguments -join ' ')"
    }
}

function Test-Admin {
    $id = [Security.Principal.WindowsIdentity]::GetCurrent()
    (New-Object Security.Principal.WindowsPrincipal $id).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
}

function Get-AccountSid([string]$account) {
    (New-Object Security.Principal.NTAccount $account).Translate([Security.Principal.SecurityIdentifier]).Value
}

function Find-Python {
    if ($PythonExe) { return (Resolve-Path $PythonExe).Path }
    $candidates = @()
    if (Get-Command py.exe -ErrorAction SilentlyContinue) {
        $p = & py.exe "-$ExpectedPython" -c "import sys; print(sys.executable)" 2>$null
        if ($LASTEXITCODE -eq 0 -and $p) { $candidates += $p.Trim() }
    }
    $candidates += @(
        "$env:ProgramFiles\Python$($ExpectedPython -replace '\.', '')\python.exe"
    )
    $onPath = Get-Command python.exe -ErrorAction SilentlyContinue
    if ($onPath -and $onPath.Source -notlike "*\WindowsApps\*") { $candidates += $onPath.Source }
    foreach ($c in $candidates) { if ($c -and (Test-Path $c)) { return $c } }
    throw "Python $ExpectedPython não encontrado. Instale-o 'para todos os usuários' (DEPLOY.md passo 3) ou informe -PythonExe."
}

function Set-EnvFile([string]$path, [System.Collections.Specialized.OrderedDictionary]$values) {
    # Atualiza/acrescenta chaves no .env preservando o resto (comentários, outras chaves).
    $lines = New-Object System.Collections.Generic.List[string]
    if (Test-Path $path) { foreach ($l in [IO.File]::ReadAllLines($path)) { $lines.Add($l) } }
    foreach ($key in $values.Keys) {
        $newLine = "$key=$($values[$key])"
        $idx = -1
        for ($i = 0; $i -lt $lines.Count; $i++) {
            if ($lines[$i] -match "^\s*$([regex]::Escape($key))\s*=") { $idx = $i; break }
        }
        if ($idx -ge 0) { $lines[$idx] = $newLine } else { $lines.Add($newLine) }
    }
    # UTF-8 sem BOM: o python-dotenv leria o BOM como parte do primeiro nome de variável.
    [IO.File]::WriteAllLines($path, $lines, (New-Object Text.UTF8Encoding $false))
}

function Get-EnvValue([string]$path, [string]$key, [string]$default) {
    if (Test-Path $path) {
        foreach ($l in [IO.File]::ReadAllLines($path)) {
            if ($l -match "^\s*$([regex]::Escape($key))\s*=\s*(.*)$") { return $Matches[1].Trim() }
        }
    }
    return $default
}

function New-SecretHex([int]$bytes = 32) {
    $buf = New-Object byte[] $bytes
    $rng = [Security.Cryptography.RandomNumberGenerator]::Create()
    $rng.GetBytes($buf); $rng.Dispose()
    -join ($buf | ForEach-Object { $_.ToString("x2") })
}

function Grant-ServiceLogonRight([string]$account) {
    # "Fazer logon como serviço" (SeServiceLogonRight) — sc.exe/CIM não concedem sozinhos.
    # Se uma GPO definir esse direito, ela sobrescreve isto: incluir a conta na GPO.
    $sid = Get-AccountSid $account
    # Caminho longo: com o nome curto do perfil (ex. C:\Users\SVC~1.SAM) o Remove-Item do
    # finally falha com erro terminante e interrompe a instalação (mesmo caso do build_package).
    $tmp = Join-Path (Get-Item $env:TEMP).FullName ("atlas-secedit-" + [guid]::NewGuid())
    New-Item -ItemType Directory $tmp | Out-Null
    try {
        $inf = Join-Path $tmp "export.inf"
        Invoke-Native secedit.exe @("/export", "/cfg", $inf, "/areas", "USER_RIGHTS", "/quiet")
        $current = ""
        foreach ($l in Get-Content $inf) {
            if ($l -match "^SeServiceLogonRight\s*=\s*(.*)$") { $current = $Matches[1].Trim() }
        }
        if ($current -split "," -contains "*$sid") { Write-Info "Conta já tem 'Fazer logon como serviço'."; return }
        $newValue = if ($current) { "$current,*$sid" } else { "*$sid" }
        $cfg = Join-Path $tmp "apply.inf"
        @(
            "[Unicode]", "Unicode=yes",
            "[Version]", 'signature="$CHICAGO$"', "Revision=1",
            "[Privilege Rights]", "SeServiceLogonRight = $newValue"
        ) | Set-Content -Path $cfg -Encoding Unicode
        Invoke-Native secedit.exe @("/configure", "/db", (Join-Path $tmp "atlas.sdb"), "/cfg", $cfg, "/areas", "USER_RIGHTS", "/quiet")
        Write-Info "Concedido 'Fazer logon como serviço' a $account."
    } finally {
        # Limpeza da pasta temporária nunca deve derrubar a instalação.
        try { Remove-Item -LiteralPath $tmp -Recurse -Force -ErrorAction Stop } catch { Write-Warn "Não foi possível apagar $tmp (pode ser removida à mão)." }
    }
}

function Backup-Database([string]$python, [string]$db, [string]$destDir) {
    New-Item -ItemType Directory -Force $destDir | Out-Null
    $dest = Join-Path $destDir ("atlas-" + (Get-Date -Format "yyyyMMdd-HHmmss") + ".db")
    Invoke-Native $python @("-c", "import sqlite3,sys; s=sqlite3.connect(sys.argv[1]); d=sqlite3.connect(sys.argv[2]); s.backup(d); d.close(); s.close()", $db, $dest)
    return $dest
}

# ---------------------------------------------------------------------------------------

if (-not (Test-Admin)) { throw "Execute como administrador (ou use o Instalar.bat)." }
if (-not (Test-Path (Join-Path $SourceDir "serve.py"))) {
    throw "serve.py não encontrado em $SourceDir — execute o install.ps1 de dentro do pacote do ATLAS."
}

$InstallDir = [IO.Path]::GetFullPath($InstallDir)
if ($InstallDir -match "OneDrive|SharePoint") {
    throw "Não instale o ATLAS numa pasta sincronizada ($InstallDir): o OneDrive corrompe o sami.db. Use uma pasta local, ex. C:\ATLAS."
}
$EnvFile = Join-Path $InstallDir ".env"
$InstanceDir = Join-Path $InstallDir "instance"
$DbFile = Join-Path $InstanceDir "sami.db"
$VenvPython = Join-Path $InstallDir "venv\Scripts\python.exe"
$VenvPythonW = Join-Path $InstallDir "venv\Scripts\pythonw.exe"
if (-not $BackupDir) { $BackupDir = Join-Path $InstallDir "backups" }

$existingService = Get-Service -Name $ServiceName -ErrorAction SilentlyContinue
$isUpdate = [bool]$existingService
$version = if (Test-Path (Join-Path $SourceDir "VERSION.txt")) { (Get-Content (Join-Path $SourceDir "VERSION.txt") -TotalCount 1).Trim() } else { "(sem VERSION.txt)" }

Write-Host "ATLAS — instalador" -ForegroundColor Green
Write-Info "Versão do pacote : $version"
Write-Info "Origem           : $SourceDir"
Write-Info "Destino          : $InstallDir"
Write-Info ("Modo             : " + $(if ($isUpdate) { "ATUALIZAÇÃO (serviço '$ServiceName' já existe)" } else { "instalação nova" }))

# --- Instalação anterior com o nome SAMI -------------------------------------------------
$legacyService = $null
$legacyDb = $null
$migrateLegacy = $false
if (-not $SkipLegacy -and -not $isUpdate) {
    $LegacyDir = [IO.Path]::GetFullPath($LegacyDir)
    $legacyService = Get-Service -Name $LegacyServiceName -ErrorAction SilentlyContinue
    $candidateDb = Join-Path $LegacyDir "instance\sami.db"
    if (Test-Path $candidateDb) { $legacyDb = $candidateDb }
    $migrateLegacy = [bool]$legacyService -or [bool]$legacyDb
    if ($LegacyDir.TrimEnd("\") -ieq $InstallDir.TrimEnd("\")) { throw "-LegacyDir e -InstallDir não podem ser a mesma pasta." }
}
if ($migrateLegacy) {
    Write-Info ("Migração do SAMI : " + $(if ($legacyService) { "serviço '$LegacyServiceName'" } else { "sem serviço" }) +
        $(if ($legacyDb) { ", dados de $LegacyDir" } else { ", sem banco em $LegacyDir" }) + " (a pasta é mantida)")
    if (-not $ServiceAccount -and $legacyService) {
        $legacyAccount = (Get-CimInstance Win32_Service -Filter "Name='$LegacyServiceName'").StartName
        if ($legacyAccount -and $legacyAccount -notmatch "^(LocalSystem|NT SERVICE\\|NT AUTHORITY\\)") {
            $ServiceAccount = $legacyAccount
            Write-Info "Conta de serviço : $ServiceAccount (a mesma do SAMI)"
        }
    }
}

# --- Credencial da conta de serviço (pedida logo no início, antes de mexer em algo) ------
$credential = $null
if ($ServiceAccount) {
    try { Get-AccountSid $ServiceAccount | Out-Null } catch { throw "Conta '$ServiceAccount' não encontrada no domínio/máquina." }
    $credential = Get-Credential -UserName $ServiceAccount -Message "Senha da conta de serviço do ATLAS ($ServiceAccount)"
    if (-not $credential) { throw "Instalação cancelada: senha da conta de serviço não informada." }
}

# --- NSSM --------------------------------------------------------------------------------
Write-Step "NSSM"
$nssmTarget = Join-Path $InstallDir "installer\tools\nssm.exe"
$nssmSource = $null
foreach ($c in @($NssmPath, (Join-Path $PSScriptRoot "tools\nssm.exe"), $nssmTarget)) {
    if ($c -and (Test-Path $c)) { $nssmSource = (Resolve-Path $c).Path; break }
}
if (-not $nssmSource) {
    throw "nssm.exe não encontrado. Baixe o NSSM 2.24 (https://nssm.cc/download), coloque o win64\nssm.exe em installer\tools\ ou informe -NssmPath."
}
Write-Info "Usando $nssmSource"

# --- Python ------------------------------------------------------------------------------
Write-Step "Python"
$basePython = Find-Python
$pyVersion = [version](& $basePython -c "import sys; print('%d.%d.%d' % sys.version_info[:3])")
Write-Info "$basePython ($pyVersion)"
if ($pyVersion -lt $MinPython) { throw "Python $pyVersion é antigo demais; instale o Python $ExpectedPython." }
if ("$($pyVersion.Major).$($pyVersion.Minor)" -ne $ExpectedPython) { Write-Warn "o ATLAS é desenvolvido no Python $ExpectedPython; esta é a $pyVersion." }
if ($basePython -like "$env:SystemDrive\Users\*") {
    throw "Este Python está no perfil de um usuário ($basePython) e a conta de serviço não o enxerga. Instale o Python 'para todos os usuários' (DEPLOY.md passo 3)."
}

# --- Parar o serviço e backup (atualização) ----------------------------------------------
if ($isUpdate) {
    Write-Step "Parando o serviço '$ServiceName' (derruba a sessão de todos os usuários)"
    if ($existingService.Status -ne "Stopped") { Stop-Service $ServiceName -Force; $existingService.WaitForStatus("Stopped", "00:00:30") }
    if ((Test-Path $DbFile) -and (Test-Path $VenvPython)) {
        $b = Backup-Database $VenvPython $DbFile $BackupDir
        Write-Info "Backup do banco: $b"
    }
}

# --- Parar o SAMI (migração) -------------------------------------------------------------
$legacyTasks = @()
if ($migrateLegacy) {
    Write-Step "Parando o SAMI (o serviço e as tarefas são removidos só depois que o ATLAS responder)"
    if ($legacyService -and $legacyService.Status -ne "Stopped") {
        Stop-Service $LegacyServiceName -Force
        $legacyService.WaitForStatus("Stopped", "00:00:30")
        Write-Info "Serviço '$LegacyServiceName' parado."
    }
    if ($legacyService) { Set-Service -Name $LegacyServiceName -StartupType Disabled }
    $legacyTasks = @(Get-ScheduledTask -TaskName $LegacyTaskPattern -ErrorAction SilentlyContinue)
    foreach ($t in $legacyTasks) {
        Stop-ScheduledTask -InputObject $t -ErrorAction SilentlyContinue
        Disable-ScheduledTask -InputObject $t | Out-Null
        Write-Info "Tarefa '$($t.TaskName)' desativada."
    }
}

# --- Código ------------------------------------------------------------------------------
Write-Step "Copiando o código"
New-Item -ItemType Directory -Force $InstallDir | Out-Null
if ((Resolve-Path $SourceDir).Path.TrimEnd("\") -ieq $InstallDir.TrimEnd("\")) {
    Write-Info "Origem e destino são a mesma pasta — cópia ignorada."
} else {
    # /E (não /MIR): nunca apaga nada no destino. Dados e segredos ficam de fora.
    $rc = & robocopy.exe $SourceDir $InstallDir /E /NFL /NDL /NJH /NJS /NP `
        /XD venv instance exports logs backups __pycache__ .git .claude dist wheels `
        /XF .env *.pyc *.log
    if ($LASTEXITCODE -ge 8) { throw "robocopy falhou (código $LASTEXITCODE)." }
    New-Item -ItemType Directory -Force (Split-Path $nssmTarget) | Out-Null
    if ($nssmSource -ne $nssmTarget) { Copy-Item $nssmSource $nssmTarget -Force }
    Write-Info "Código copiado."
}
$nssm = $nssmTarget
foreach ($d in @("instance", "logs", "exports")) { New-Item -ItemType Directory -Force (Join-Path $InstallDir $d) | Out-Null }

# --- venv e dependências -----------------------------------------------------------------
Write-Step "Ambiente virtual e dependências"
Invoke-Native $basePython @("-m", "venv", (Join-Path $InstallDir "venv"))
$wheels = Join-Path $PSScriptRoot "wheels"
$req = Join-Path $InstallDir "requirements.txt"
if ((Test-Path $wheels) -and (Get-ChildItem $wheels -File | Select-Object -First 1)) {
    Write-Info "Instalando offline a partir de $wheels"
    Invoke-Native $VenvPython @("-m", "pip", "install", "--disable-pip-version-check", "--no-index", "--find-links", $wheels, "-r", $req)
} else {
    Write-Info "Instalando do PyPI (sem pasta wheels no pacote)"
    Invoke-Native $VenvPython @("-m", "pip", "install", "--disable-pip-version-check", "-r", $req)
}

# --- Dados do SAMI (migração) ------------------------------------------------------------
if ($migrateLegacy) {
    Write-Step "Copiando os dados do SAMI ($LegacyDir -> $InstallDir)"
    $legacyEnv = Join-Path $LegacyDir ".env"
    if ((Test-Path $legacyEnv) -and -not (Test-Path $EnvFile)) {
        # Mesmas configurações (inclusive a chave das sessões), com as variáveis renomeadas.
        $converted = foreach ($l in [IO.File]::ReadAllLines($legacyEnv)) { $l -replace "^(\s*)SAMI_", '$1ATLAS_' }
        [IO.File]::WriteAllLines($EnvFile, [string[]]$converted, (New-Object Text.UTF8Encoding $false))
        Write-Info ".env convertido (SAMI_* -> ATLAS_*)."
    }
    if ($legacyDb -and -not $ImportInstance) {
        if ((Test-Path $DbFile) -and -not $ForceImport) {
            throw "Já existe $DbFile. Use -ForceImport para substituí-lo pelos dados do SAMI (o atual vai para $BackupDir)."
        }
        if (Test-Path $DbFile) { $b = Backup-Database $VenvPython $DbFile $BackupDir; Write-Info "Banco anterior salvo em $b" }
        $legacyInstance = Join-Path $LegacyDir "instance"
        # Demais arquivos de instance\ (secret.key, importações); o banco vai pelo backup do SQLite.
        $rc = & robocopy.exe $legacyInstance $InstanceDir /E /NFL /NDL /NJH /NJS /NP /XF "sami.db*" "*.db-journal" "*.db-wal" "*.db-shm"
        if ($LASTEXITCODE -ge 8) { throw "robocopy de instance\ falhou (código $LASTEXITCODE)." }
        if (Test-Path $DbFile) { Remove-Item $DbFile -Force }
        Invoke-Native $VenvPython @("-c", "import sqlite3,sys; s=sqlite3.connect(sys.argv[1]); d=sqlite3.connect(sys.argv[2]); s.backup(d); d.close(); s.close()", $legacyDb, $DbFile)
        Write-Info "Banco copiado: $legacyDb -> $DbFile"
        $legacyExports = Join-Path $LegacyDir "exports"
        if (Test-Path $legacyExports) {
            # /XC /XN /XO: só arquivos que ainda não existem no ATLAS.
            $rc = & robocopy.exe $legacyExports (Join-Path $InstallDir "exports") /E /XC /XN /XO /NFL /NDL /NJH /NJS /NP
            if ($LASTEXITCODE -ge 8) { throw "robocopy de exports\ falhou (código $LASTEXITCODE)." }
            Write-Info "exports\ copiada."
        }
    }
}

# --- .env --------------------------------------------------------------------------------
Write-Step "Configuração (.env)"
$envValues = New-Object System.Collections.Specialized.OrderedDictionary
if (-not (Test-Path $EnvFile)) {
    $envValues["ATLAS_FLASK_SECRET_KEY"] = New-SecretHex
    $envValues["ATLAS_HOST"] = "0.0.0.0"
    $envValues["ATLAS_PORT"] = "8080"
    $envValues["ATLAS_THREADS"] = "8"
    $envValues["ATLAS_SESSION_IDLE_MINUTES"] = "30"
    $envValues["ATLAS_MAPAS_DESDE"] = "2026-01-01"
    Write-Info "Criando $EnvFile com ATLAS_FLASK_SECRET_KEY nova."
} elseif (-not (Get-EnvValue $EnvFile "ATLAS_FLASK_SECRET_KEY" "")) {
    $envValues["ATLAS_FLASK_SECRET_KEY"] = New-SecretHex
}
if ($PSBoundParameters.ContainsKey("BindHost")) { $envValues["ATLAS_HOST"] = $BindHost }
if ($PSBoundParameters.ContainsKey("BaseUrl")) { $envValues["ATLAS_BASE_URL"] = $BaseUrl.TrimEnd("/") }
if ($PSBoundParameters.ContainsKey("Port")) { $envValues["ATLAS_PORT"] = "$Port" }
if ($PSBoundParameters.ContainsKey("Threads")) { $envValues["ATLAS_THREADS"] = "$Threads" }
if ($PSBoundParameters.ContainsKey("SessionIdleMinutes")) { $envValues["ATLAS_SESSION_IDLE_MINUTES"] = "$SessionIdleMinutes" }
if ($PSBoundParameters.ContainsKey("MapasDir")) { $envValues["ATLAS_MAPAS_DIR"] = $MapasDir }
if ($PSBoundParameters.ContainsKey("MapasDesde")) { $envValues["ATLAS_MAPAS_DESDE"] = $MapasDesde }
if ($envValues.Count) { Set-EnvFile $EnvFile $envValues; Write-Info ("Gravado: " + (($envValues.Keys | Where-Object { $_ -ne "ATLAS_FLASK_SECRET_KEY" }) -join ", ")) }
else { Write-Info ".env existente mantido." }
$effectivePort = [int](Get-EnvValue $EnvFile "ATLAS_PORT" "8080")
$effectiveHost = Get-EnvValue $EnvFile "ATLAS_HOST" "0.0.0.0"
$effectiveMapas = Get-EnvValue $EnvFile "ATLAS_MAPAS_DIR" ""
if (-not $effectiveMapas) { Write-Warn "ATLAS_MAPAS_DIR não definido: o Módulo 5 procuraria os mapas no perfil da conta de serviço. Informe -MapasDir (DEPLOY.md passo 10)." }
elseif ($effectiveMapas -match "^[A-Za-z]:" -and $effectiveMapas -notmatch "^[Cc]:") { Write-Warn "ATLAS_MAPAS_DIR usa letra de unidade ($effectiveMapas); serviços não enxergam unidades mapeadas — prefira o caminho UNC." }

# --- Banco e chave -----------------------------------------------------------------------
Write-Step "Banco de dados"
if ($ImportInstance) {
    $srcDb = Join-Path $ImportInstance "sami.db"
    $srcKey = Join-Path $ImportInstance "secret.key"
    if (-not ((Test-Path $srcDb) -and (Test-Path $srcKey))) { throw "-ImportInstance precisa conter sami.db E secret.key (vão sempre juntos)." }
    if ((Test-Path $DbFile) -and -not $ForceImport) {
        throw "Já existe $DbFile. Use -ForceImport para substituí-lo (o atual vai para $BackupDir)."
    }
    if (Test-Path $DbFile) {
        $b = Backup-Database $VenvPython $DbFile $BackupDir
        $keyBackup = Join-Path $InstanceDir "secret.key"
        if (Test-Path $keyBackup) { Copy-Item $keyBackup ($b -replace "\.db$", ".secret.key") }
        Write-Info "Banco anterior salvo em $b"
    }
    Copy-Item $srcDb $DbFile -Force
    Copy-Item $srcKey (Join-Path $InstanceDir "secret.key") -Force
    Write-Info "Importados sami.db e secret.key de $ImportInstance"
}
Push-Location $InstallDir
try {
    # create_app() cria as tabelas que faltam e aplica as migrações leves.
    Invoke-Native $VenvPython @("-m", "flask", "--app", "run.py", "init-db")
    $users = [int](& $VenvPython -c "import sqlite3,sys; c=sqlite3.connect(sys.argv[1]); print(c.execute('select count(*) from users').fetchone()[0])" $DbFile)
    if ($users -eq 0) {
        Write-Info "Nenhum usuário cadastrado — criando '$AdminUser'. Digite a senha inicial:"
        # Chamada direta (sem Invoke-Native/Out-Host) para o prompt de senha ser interativo.
        & $VenvPython -m flask --app run.py create-user $AdminUser
        if ($LASTEXITCODE -ne 0) { throw "Falha ao criar o usuário '$AdminUser'." }
    } else {
        Write-Info "$users usuário(s) no banco."
    }
} finally { Pop-Location }

# --- Serviço (NSSM) ----------------------------------------------------------------------
Write-Step "Serviço '$ServiceName'"
if (-not $isUpdate) {
    Invoke-Native $nssm @("install", $ServiceName, $VenvPython)
}
$svcLog = Join-Path $InstallDir "logs\servico.log"
$nssmSettings = @(
    @("Application", $VenvPython),
    # Relativo ao AppDirectory: evita problemas de aspas se a pasta tiver espaços.
    @("AppParameters", "serve.py"),
    @("AppDirectory", $InstallDir),
    @("DisplayName", "ATLAS - Auditoria de TI, Licenças, Ativos e Segurança"),
    @("Description", "ATLAS (Waitress/Flask). Instalado por installer\install.ps1 — ver DEPLOY.md."),
    @("Start", "SERVICE_AUTO_START"),
    @("AppEnvironmentExtra", "PYTHONIOENCODING=utf-8", "PYTHONUNBUFFERED=1"),
    @("AppStdout", $svcLog),
    @("AppStderr", $svcLog),
    @("AppRotateFiles", "1"),
    @("AppRotateOnline", "1"),
    @("AppRotateBytes", "5242880"),
    @("AppExit", "Default", "Restart"),
    @("AppRestartDelay", "5000")
)
foreach ($s in $nssmSettings) { Invoke-Native $nssm (@("set", $ServiceName) + $s) }

$serviceAccountName = $null
if ($credential) {
    Grant-ServiceLogonRight $ServiceAccount
    $svc = Get-CimInstance Win32_Service -Filter "Name='$ServiceName'"
    $r = Invoke-CimMethod -InputObject $svc -MethodName Change -Arguments @{
        StartName = $ServiceAccount; StartPassword = $credential.GetNetworkCredential().Password
    }
    if ($r.ReturnValue -ne 0) { throw "Não foi possível definir a conta do serviço (Win32_Service.Change retornou $($r.ReturnValue))." }
    $serviceAccountName = $ServiceAccount
    Write-Info "Serviço roda como $ServiceAccount."
} elseif (-not $isUpdate) {
    Invoke-Native sc.exe @("config", $ServiceName, "obj=", $VirtualAccount)
    $serviceAccountName = $VirtualAccount
    Write-Info "Serviço roda como $VirtualAccount (conta virtual)."
} else {
    $serviceAccountName = (Get-CimInstance Win32_Service -Filter "Name='$ServiceName'").StartName
    Write-Info "Conta do serviço mantida: $serviceAccountName"
}
$usesVirtualAccount = $serviceAccountName -ieq $VirtualAccount -or $serviceAccountName -ieq "LocalSystem"

# --- Permissões da pasta -----------------------------------------------------------------
Write-Step "Permissões de $InstallDir"
# SIDs em vez de nomes: "Administrators"/"Administradores" muda com o idioma do Windows.
$grants = @("*S-1-5-32-544:(OI)(CI)F", "*S-1-5-18:(OI)(CI)F")
if ($serviceAccountName -and $serviceAccountName -ine "LocalSystem") {
    $grants += "*$(Get-AccountSid $serviceAccountName):(OI)(CI)M"
}
# Só a raiz recebe as permissões explícitas (sem herança de C:\); todo o conteúdo volta a
# herdar dela. Não usar /T junto com /inheritance:r /grant:r: nos arquivos as entradas
# (OI)(CI) não se aplicam e eles ficavam sem nenhuma permissão (nem para o serviço —
# "Acesso negado" ao iniciar o nssm.exe).
Invoke-Native icacls.exe (@($InstallDir, "/inheritance:r", "/grant:r") + $grants + @("/C", "/Q"))
Invoke-Native icacls.exe @((Join-Path $InstallDir "*"), "/reset", "/T", "/C", "/Q")
Write-Info "Acesso restrito a Administradores, SYSTEM e $serviceAccountName."

# --- Firewall ----------------------------------------------------------------------------
if (-not $SkipFirewall) {
    Write-Step "Firewall"
    Get-NetFirewallRule -Name $FirewallRule -ErrorAction SilentlyContinue | Remove-NetFirewallRule
    if ($effectiveHost -eq "127.0.0.1") {
        Write-Info "ATLAS_HOST=127.0.0.1 (atrás do IIS): nenhuma porta aberta para a rede."
    } else {
        $fw = @{
            Name = $FirewallRule; DisplayName = "ATLAS (TCP $effectivePort)"; Direction = "Inbound"
            Protocol = "TCP"; LocalPort = $effectivePort; Action = "Allow"; Profile = "Domain"
        }
        if ($AllowFrom) { $fw.RemoteAddress = $AllowFrom }
        New-NetFirewallRule @fw | Out-Null
        if ($AllowFrom) { Write-Info "Porta $effectivePort liberada para: $($AllowFrom -join ', ')" }
        else { Write-Warn "porta $effectivePort liberada para qualquer origem no perfil de domínio. Use -AllowFrom para restringir às sub-redes da TI." }
    }
}

# --- Tarefas agendadas -------------------------------------------------------------------
function Register-AtlasTask([string]$name, $action, $trigger) {
    $settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Hours 2)
    Unregister-ScheduledTask -TaskName $name -Confirm:$false -ErrorAction SilentlyContinue
    if ($credential) {
        Register-ScheduledTask -TaskName $name -Action $action -Trigger $trigger -Settings $settings `
            -User $ServiceAccount -Password $credential.GetNetworkCredential().Password -RunLevel Limited | Out-Null
        Write-Info "'$name' registrada (roda como $ServiceAccount)."
    } else {
        $principal = New-ScheduledTaskPrincipal -UserId "SYSTEM" -LogonType ServiceAccount -RunLevel Highest
        Register-ScheduledTask -TaskName $name -Action $action -Trigger $trigger -Settings $settings -Principal $principal | Out-Null
        Write-Info "'$name' registrada (roda como SYSTEM)."
    }
}
# Tarefas são (re)criadas na instalação nova ou quando a conta muda; numa atualização
# simples, as existentes (e a senha gravada nelas) são mantidas.
$recreateTasks = (-not $isUpdate) -or [bool]$credential

Write-Step "Tarefas agendadas"
$existingDesp = Get-ScheduledTask -TaskName $TaskDespachos -ErrorAction SilentlyContinue
# Versões anteriores rodavam os mapas de hora em hora fixo na tarefa (sem --agendado).
$despOutdated = $existingDesp -and (
    -not ($existingDesp.Actions | Where-Object { $_.Arguments -like "*--agendado*" }) -or
    -not ($existingDesp.Triggers | Where-Object { $_.Repetition.Interval -and [System.Xml.XmlConvert]::ToTimeSpan($_.Repetition.Interval).TotalMinutes -eq $FontesIntervalMinutes }))
if ($DespachosIntervalHours -le 0 -or $FontesIntervalMinutes -le 0) {
    if ($existingDesp) { Unregister-ScheduledTask -TaskName $TaskDespachos -Confirm:$false; Write-Info "'$TaskDespachos' removida." }
} elseif ($recreateTasks -or -not $existingDesp -or $despOutdated -or $PSBoundParameters.ContainsKey("DespachosIntervalHours")) {
    if ($existingDesp -and -not $recreateTasks -and $existingDesp.Principal.UserId -notmatch "SYSTEM") {
        # Recriar exigiria a senha da conta gravada na tarefa (a que sincroniza a pasta dos mapas).
        Write-Warn "para atualizar '$TaskDespachos' (roda como $($existingDesp.Principal.UserId)), rode de novo com -ServiceAccount $($existingDesp.Principal.UserId)."
    } else {
        $action = New-ScheduledTaskAction -Execute $VenvPythonW -Argument "`"$(Join-Path $InstallDir 'scripts\despachos_notebooks.py')`" --agendado" -WorkingDirectory $InstallDir
        $trigger = New-ScheduledTaskTrigger -Once -At ((Get-Date).AddMinutes(3)) -RepetitionInterval (New-TimeSpan -Minutes $FontesIntervalMinutes)
        Register-AtlasTask $TaskDespachos $action $trigger
    }
} else { Write-Info "'$TaskDespachos' mantida." }

# Atualização automática das fontes (Configurações > Conexões): cada tarefa roda o script com
# --agendado a cada poucos minutos e ele só trabalha na periodicidade configurada no ATLAS
# (atlas/agendamento.py). Sem nada ligado, o script só sai. Só precisam de rede, então SYSTEM serve.
function Set-SourceTask([string]$name, [string]$scriptArgs, [int]$minutes, [bool]$paramGiven, [int]$startDelay) {
    $existing = Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue
    if ($minutes -le 0) {
        if ($existing) { Unregister-ScheduledTask -TaskName $name -Confirm:$false; Write-Info "'$name' removida." }
        return
    }
    # Versões anteriores chamavam os scripts sem --agendado (ex.: softwares às 03:00 fixo na tarefa)
    # ou conferiam em outro intervalo (ex.: solicitações a cada 5 min, hoje a cada 1).
    $outdated = $existing -and (
        -not ($existing.Actions | Where-Object { $_.Arguments -like "*--agendado*" }) -or
        -not ($existing.Triggers | Where-Object { $_.Repetition.Interval -and [System.Xml.XmlConvert]::ToTimeSpan($_.Repetition.Interval).TotalMinutes -eq $minutes }))
    if ($recreateTasks -or -not $existing -or $outdated -or $paramGiven) {
        $action = New-ScheduledTaskAction -Execute $VenvPythonW -Argument $scriptArgs -WorkingDirectory $InstallDir
        $trigger = New-ScheduledTaskTrigger -Once -At ((Get-Date).AddMinutes($startDelay)) -RepetitionInterval (New-TimeSpan -Minutes $minutes)
        Register-AtlasTask $name $action $trigger
    } else { Write-Info "'$name' mantida." }
}
$fontesGiven = $PSBoundParameters.ContainsKey("FontesIntervalMinutes")
$scriptsDir = Join-Path $InstallDir "scripts"
Set-SourceTask $TaskAbsolute "`"$scriptsDir\sync_fontes.py`" absolute --agendado" $FontesIntervalMinutes $fontesGiven 1
Set-SourceTask $TaskEmc "`"$scriptsDir\sync_fontes.py`" emc --agendado" $FontesIntervalMinutes $fontesGiven 2
Set-SourceTask $TaskSoftwares "`"$scriptsDir\sync_softwares.py`" --agendado" $FontesIntervalMinutes $fontesGiven 4
Set-SourceTask $TaskComprovantes "`"$scriptsDir\sync_fontes.py`" comprovantes --agendado" $FontesIntervalMinutes $fontesGiven 3
Set-SourceTask $TaskNfs "`"$scriptsDir\sync_fontes.py`" nfs --agendado" $FontesIntervalMinutes $fontesGiven 3
# Licenças de software passaram a ser geridas no ATLAS (nov/2026): a view não é mais lida.
Set-SourceTask $TaskProtheus "" 0 $false 0
Set-SourceTask $TaskM365 "`"$scriptsDir\sync_fontes.py`" m365 --agendado" $FontesIntervalMinutes $fontesGiven 3
Set-SourceTask $TaskSnapshot "`"$scriptsDir\sync_fontes.py`" snapshot --agendado" $FontesIntervalMinutes $fontesGiven 4
Set-SourceTask $TaskSnapshotEmc "`"$scriptsDir\sync_fontes.py`" emc_snapshot --agendado" $FontesIntervalMinutes $fontesGiven 4
# Endpoint de Segurança: só lê o Sophos Central (horário em Configurações > Conexões > Sophos).
Set-SourceTask $TaskSophos "`"$scriptsDir\sync_fontes.py`" sophos --agendado" $FontesIntervalMinutes $fontesGiven 4
Set-SourceTask $TaskSolicitacoes "`"$scriptsDir\processar_solicitacoes.py`" --agendado" $SolicitacoesIntervalMinutes `
    $PSBoundParameters.ContainsKey("SolicitacoesIntervalMinutes") 2

# E-mails automáticos (relatórios de inconformidades e aprovações pendentes): confere a cada
# poucos minutos se há envio na hora. Sem nada ligado, o script só sai. Só precisa de rede, então SYSTEM serve.
$existingMail = Get-ScheduledTask -TaskName $TaskEmails -ErrorAction SilentlyContinue
if ($EmailsIntervalMinutes -le 0) {
    if ($existingMail) { Unregister-ScheduledTask -TaskName $TaskEmails -Confirm:$false; Write-Info "'$TaskEmails' removida." }
} elseif ($recreateTasks -or -not $existingMail -or $PSBoundParameters.ContainsKey("EmailsIntervalMinutes")) {
    $action = New-ScheduledTaskAction -Execute $VenvPythonW -Argument "`"$(Join-Path $InstallDir 'scripts\enviar_emails.py')`"" -WorkingDirectory $InstallDir
    $trigger = New-ScheduledTaskTrigger -Once -At ((Get-Date).AddMinutes(3)) -RepetitionInterval (New-TimeSpan -Minutes $EmailsIntervalMinutes)
    Register-AtlasTask $TaskEmails $action $trigger
} else { Write-Info "'$TaskEmails' mantida." }

$existingBkp = Get-ScheduledTask -TaskName $TaskBackup -ErrorAction SilentlyContinue
if ($SkipBackupTask) {
    Write-Info "Backup agendado não configurado (-SkipBackupTask)."
} elseif ($recreateTasks -or -not $existingBkp) {
    $bkpScript = Join-Path $InstallDir "scripts\backup.ps1"
    $action = New-ScheduledTaskAction -Execute "powershell.exe" -WorkingDirectory $InstallDir `
        -Argument "-NoProfile -ExecutionPolicy Bypass -File `"$bkpScript`" -Destino `"$BackupDir`" -Manter $BackupKeep"
    $trigger = New-ScheduledTaskTrigger -Daily -At "02:00"
    Register-AtlasTask $TaskBackup $action $trigger
    if ($BackupDir -like "\\*" -and $usesVirtualAccount) {
        Write-Warn "backup em compartilhamento com a tarefa rodando como SYSTEM: libere a escrita para a conta do computador ($env:USERDOMAIN\$env:COMPUTERNAME`$)."
    }
}

# --- Início e verificação ----------------------------------------------------------------
if ($NoStart) {
    Write-Step "Serviço não iniciado (-NoStart). Para iniciar: Start-Service $ServiceName"
} else {
    Write-Step "Iniciando o serviço"
    Start-Service $ServiceName
    $url = "http://127.0.0.1:$effectivePort/login"
    $ok = $false
    for ($i = 0; $i -lt 30 -and -not $ok; $i++) {
        Start-Sleep -Seconds 1
        try { $ok = (Invoke-WebRequest -Uri $url -UseBasicParsing -TimeoutSec 3).StatusCode -eq 200 } catch { }
    }
    if ($ok) { Write-Info "OK: $url respondeu." }
    else {
        Write-Warn "o ATLAS não respondeu em $url. Últimas linhas de $svcLog :"
        if (Test-Path $svcLog) { Get-Content $svcLog -Tail 20 | ForEach-Object { Write-Host "      $_" } }
        if ($migrateLegacy) {
            Write-Warn "o SAMI foi apenas parado. Para voltar a ele: Stop-Service $ServiceName; Set-Service $LegacyServiceName -StartupType Automatic; Start-Service $LegacyServiceName; Get-ScheduledTask -TaskName '$LegacyTaskPattern' | Enable-ScheduledTask"
        }
        exit 1
    }
}

# --- Remover o SAMI (migração concluída) -------------------------------------------------
if ($migrateLegacy) {
    if ($NoStart) {
        Write-Warn "com -NoStart o SAMI fica só parado/desativado. Depois de conferir o ATLAS, rode de novo o instalador (atualização) ou remova o serviço '$LegacyServiceName' e as tarefas '$LegacyTaskPattern' à mão."
    } else {
        Write-Step "Removendo o serviço, as tarefas e a regra de firewall do SAMI (a pasta $LegacyDir é mantida)"
        if ($legacyService) {
            try {
                Invoke-Native $nssm @("remove", $LegacyServiceName, "confirm")
                Write-Info "Serviço '$LegacyServiceName' removido."
            } catch { Write-Warn "não foi possível remover o serviço '$LegacyServiceName' ($_). Ele está parado; remova com: sc.exe delete $LegacyServiceName" }
        }
        foreach ($t in $legacyTasks) {
            Unregister-ScheduledTask -TaskName $t.TaskName -TaskPath $t.TaskPath -Confirm:$false
            Write-Info "Tarefa '$($t.TaskName)' removida."
        }
        $legacyFw = Get-NetFirewallRule -Name $LegacyFirewallRule -ErrorAction SilentlyContinue
        if ($legacyFw) { $legacyFw | Remove-NetFirewallRule; Write-Info "Regra de firewall '$LegacyFirewallRule' removida." }
    }
}

$hostName = [Net.Dns]::GetHostEntry("").HostName
Write-Host ""
Write-Host "ATLAS instalado em $InstallDir." -ForegroundColor Green
if ($effectiveHost -ne "127.0.0.1") { Write-Info "Acesso: http://$($hostName):$effectivePort" }
Write-Info "Log do serviço: $svcLog"
Write-Info "Próximos passos: DEPLOY.md passos 12 (DNS), 13 (HTTPS/IIS) e 19 (checklist de validação)."
if (-not $ImportInstance -and -not $isUpdate) {
    Write-Info "Instalação limpa: cadastre em Configurações as credenciais do Absolute, EMC e Protheus."
}
