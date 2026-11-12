<#
.SYNOPSIS
    Publica o ATLAS em HTTPS com o IIS como proxy reverso (DEPLOY.md, passo 13).

.DESCRIPTION
    Internet/rede --443--> IIS (certificado) --http--> Waitress em 127.0.0.1:<porta do ATLAS>

    O que faz:
      - importa o certificado (-PfxPath) no repositório da máquina, ou usa um já importado
        (-CertThumbprint), e confere se ele cobre o -HostName;
      - liga o proxy do ARR (preserva o Host, X-Forwarded-For sem porta, tempo limite maior
        para as atualizações longas) e libera a variável HTTP_X_FORWARDED_PROTO no URL Rewrite;
      - cria o site "ATLAS" (pasta C:\inetpub\atlas, só com o web.config) com binding HTTPS 443
        + SNI para o -HostName, e binding HTTP 80 que só redireciona para HTTPS;
      - grava no C:\ATLAS\.env ATLAS_HOST=127.0.0.1 e ATLAS_BASE_URL=https://<HostName>,
        remove a regra de firewall da porta do Waitress (ATLAS-HTTP), cria ATLAS-HTTPS (443/80)
        e reinicia o serviço (as sessões abertas caem);
      - confere se https://<HostName>/login responde.

    Pré-requisitos (manuais): IIS, URL Rewrite 2.1 e Application Request Routing 3.0
    (https://www.iis.net/downloads/microsoft/url-rewrite e .../application-request-routing).
    Rodar de novo é seguro: o que já existe é atualizado.

    Executar em PowerShell como administrador.

.PARAMETER HostName
    Nome público do ATLAS, igual ao registro DNS e ao certificado (ex.: atlas.milplan.com.br).

.PARAMETER PfxPath
    Certificado em .pfx (com a chave privada e a cadeia). A senha é pedida. Para .crt + .key,
    converter antes:  openssl pkcs12 -export -in atlas.crt -inkey atlas.key -certfile cadeia.crt -out atlas.pfx

.PARAMETER CertThumbprint
    Impressão digital de um certificado já importado em Cert:\LocalMachine\My.

.PARAMETER AllowFrom
    Origens liberadas no firewall para 443/80 (ex.: 200.1.2.0/24). Padrão: qualquer origem.

.EXAMPLE
    .\configurar_iis.ps1 -HostName atlas.milplan.com.br -PfxPath D:\certificados\atlas.pfx

.EXAMPLE
    .\configurar_iis.ps1 -HostName atlas.milplan.com.br -CertThumbprint 3A1F...C9
#>
[CmdletBinding(DefaultParameterSetName = "Pfx")]
param(
    [Parameter(Mandatory)][string]$HostName,
    [Parameter(Mandatory, ParameterSetName = "Pfx")][string]$PfxPath,
    [Parameter(Mandatory, ParameterSetName = "Thumb")][string]$CertThumbprint,
    [string]$InstallDir = "C:\ATLAS",
    [string]$ServiceName = "ATLAS",
    [string]$SiteName = "ATLAS",
    [string]$SitePath = "C:\inetpub\atlas",
    [string[]]$AllowFrom,
    # Tempo máximo (s) que o IIS espera o ATLAS responder (Atualizar dados, relatórios).
    [int]$ProxyTimeoutSeconds = 600,
    [switch]$NoHttpRedirect,
    [switch]$SkipAtlasEnv
)

$ErrorActionPreference = "Stop"
$HostName = $HostName.Trim().ToLower()
$appcmd = Join-Path $env:windir "system32\inetsrv\appcmd.exe"

function Write-Step([string]$m) { Write-Host "`n== $m" -ForegroundColor Cyan }
function Write-Info([string]$m) { Write-Host "   $m" }
function Write-Warn([string]$m) { Write-Host "   AVISO: $m" -ForegroundColor Yellow }

function Invoke-AppCmd([string[]]$arguments) {
    $out = & $appcmd @arguments 2>&1
    if ($LASTEXITCODE -ne 0) { throw "appcmd $($arguments -join ' ') falhou: $out" }
}

function Get-EnvValue([string]$path, [string]$key, [string]$default) {
    if (Test-Path $path) {
        foreach ($l in [IO.File]::ReadAllLines($path)) {
            if ($l -match "^\s*$([regex]::Escape($key))\s*=\s*(.*)$") { return $Matches[1].Trim() }
        }
    }
    return $default
}

function Set-EnvKeys([string]$path, [hashtable]$values) {
    # Mesmo formato do install.ps1: preserva o resto do arquivo, UTF-8 sem BOM.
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
    [IO.File]::WriteAllLines($path, $lines, (New-Object Text.UTF8Encoding $false))
}

function Test-CertCoversHost($cert, [string]$name) {
    $names = @($cert.DnsNameList | ForEach-Object { $_.Unicode.ToLower() })
    foreach ($n in $names) {
        if ($n -eq $name) { return $true }
        if ($n.StartsWith("*.") -and $name.EndsWith($n.Substring(1)) -and
            ($name.Substring(0, $name.Length - $n.Length + 1) -notmatch "\.")) { return $true }
    }
    return $false
}

# --- Pré-requisitos --------------------------------------------------------------------------
Write-Step "Pré-requisitos"
$principal = New-Object Security.Principal.WindowsPrincipal([Security.Principal.WindowsIdentity]::GetCurrent())
if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    throw "Execute em PowerShell como administrador."
}
if (-not (Test-Path $appcmd)) {
    if (Get-Command Install-WindowsFeature -ErrorAction SilentlyContinue) {
        Write-Info "Instalando o IIS..."
        Install-WindowsFeature Web-Server -IncludeManagementTools | Out-Null
    } else {
        throw "IIS não instalado. Ative 'Serviços de Informações da Internet' em Recursos do Windows e rode de novo."
    }
}
$missing = @()
if (-not (Test-Path (Join-Path $env:windir "system32\inetsrv\rewrite.dll"))) {
    $missing += "URL Rewrite 2.1  -> https://www.iis.net/downloads/microsoft/url-rewrite"
}
if (-not (Test-Path (Join-Path $env:ProgramFiles "IIS\Application Request Routing"))) {
    $missing += "Application Request Routing 3.0  -> https://www.iis.net/downloads/microsoft/application-request-routing"
}
if ($missing) { throw ("Instale antes e rode de novo:`n   " + ($missing -join "`n   ")) }
Import-Module WebAdministration
Write-Info "IIS, URL Rewrite e ARR encontrados."

$envFile = Join-Path $InstallDir ".env"
$backendPort = [int](Get-EnvValue $envFile "ATLAS_PORT" "8080")

# --- Certificado ---------------------------------------------------------------------------
Write-Step "Certificado"
if ($PfxPath) {
    $pfxPassword = Read-Host "Senha do arquivo $PfxPath" -AsSecureString
    $imported = Import-PfxCertificate -FilePath $PfxPath -CertStoreLocation Cert:\LocalMachine\My -Password $pfxPassword
    $cert = @($imported | Where-Object { $_.HasPrivateKey })[0]
    if (-not $cert) { throw "O .pfx não trouxe a chave privada." }
    Write-Info "Importado em Cert:\LocalMachine\My."
} else {
    $cert = Get-Item ("Cert:\LocalMachine\My\" + ($CertThumbprint -replace "\s", "").ToUpper()) -ErrorAction SilentlyContinue
    if (-not $cert) { throw "Certificado $CertThumbprint não encontrado em Cert:\LocalMachine\My." }
    if (-not $cert.HasPrivateKey) { throw "O certificado não tem a chave privada nesta máquina." }
}
Write-Info "Assunto: $($cert.Subject)"
Write-Info "Nomes: $(($cert.DnsNameList | ForEach-Object { $_.Unicode }) -join ', ')"
Write-Info "Validade: $($cert.NotBefore.ToString('dd/MM/yyyy')) a $($cert.NotAfter.ToString('dd/MM/yyyy'))"
if (-not (Test-CertCoversHost $cert $HostName)) { throw "O certificado não cobre $HostName." }
if ($cert.NotAfter -lt (Get-Date)) { throw "O certificado está vencido." }
if ($cert.NotAfter -lt (Get-Date).AddDays(30)) { Write-Warn "o certificado vence em menos de 30 dias." }
$thumb = $cert.Thumbprint

# --- ARR / URL Rewrite (nível do servidor) ---------------------------------------------------
Write-Step "Proxy do ARR"
$timeout = [TimeSpan]::FromSeconds($ProxyTimeoutSeconds).ToString()
# preserveHostHeader: o ATLAS recebe o nome público (links e redirecionamentos corretos).
# includePortInXForwardedFor=False: o Waitress lê o IP real do usuário (limite de tentativas).
Invoke-AppCmd @("set", "config", "-section:system.webServer/proxy", "/enabled:True",
    "/preserveHostHeader:True", "/reverseRewriteHostInResponseHeaders:False",
    "/includePortInXForwardedFor:False", "/timeout:$timeout", "/commit:apphost")
$allowed = & $appcmd list config -section:system.webServer/rewrite/allowedServerVariables 2>&1 | Out-String
if ($allowed -notmatch "HTTP_X_FORWARDED_PROTO") {
    Invoke-AppCmd @("set", "config", "-section:system.webServer/rewrite/allowedServerVariables",
        "/+[name='HTTP_X_FORWARDED_PROTO']", "/commit:apphost")
}
Write-Info "Proxy ligado (Host preservado, tempo limite $ProxyTimeoutSeconds s)."

# --- Site --------------------------------------------------------------------------------------
Write-Step "Site $SiteName"
New-Item -ItemType Directory -Force $SitePath | Out-Null
$redirectRule = if ($NoHttpRedirect) { "" } else { @"
        <rule name="ATLAS - HTTP para HTTPS" stopProcessing="true">
          <match url="(.*)" />
          <conditions><add input="{HTTPS}" pattern="^OFF$" /></conditions>
          <action type="Redirect" url="https://{HTTP_HOST}/{R:1}" redirectType="Permanent" />
        </rule>
"@ }
$webConfig = @"
<?xml version="1.0" encoding="UTF-8"?>
<!-- Gerado por ATLAS\installer\configurar_iis.ps1 (DEPLOY.md, passo 13). -->
<configuration>
  <system.webServer>
    <rewrite>
      <rules>
$redirectRule        <rule name="ATLAS - proxy" stopProcessing="true">
          <match url="(.*)" />
          <serverVariables>
            <set name="HTTP_X_FORWARDED_PROTO" value="https" />
          </serverVariables>
          <action type="Rewrite" url="http://127.0.0.1:$backendPort/{R:1}" />
        </rule>
      </rules>
    </rewrite>
    <!-- Respostas de erro do ATLAS (ex.: 429 do Widget) chegam como o ATLAS mandou. -->
    <httpErrors existingResponse="PassThrough" />
    <security>
      <requestFiltering allowDoubleEscaping="true">
        <requestLimits maxAllowedContentLength="104857600" />
      </requestFiltering>
    </security>
  </system.webServer>
</configuration>
"@
[IO.File]::WriteAllText((Join-Path $SitePath "web.config"), $webConfig, (New-Object Text.UTF8Encoding $false))

if (-not (Test-Path "IIS:\AppPools\$SiteName")) {
    New-WebAppPool -Name $SiteName | Out-Null
}
Set-ItemProperty "IIS:\AppPools\$SiteName" -Name managedRuntimeVersion -Value ""

if (-not (Get-Website -Name $SiteName)) {
    New-Website -Name $SiteName -PhysicalPath $SitePath -ApplicationPool $SiteName `
        -Port 443 -Ssl -HostHeader $HostName -SslFlags 1 | Out-Null
    Write-Info "Site criado."
} else {
    Set-ItemProperty "IIS:\Sites\$SiteName" -Name physicalPath -Value $SitePath
    Set-ItemProperty "IIS:\Sites\$SiteName" -Name applicationPool -Value $SiteName
    if (-not (Get-WebBinding -Name $SiteName -Protocol https -Port 443 -HostHeader $HostName)) {
        New-WebBinding -Name $SiteName -Protocol https -Port 443 -HostHeader $HostName -SslFlags 1
    }
    Write-Info "Site existente atualizado."
}
$httpsBinding = Get-WebBinding -Name $SiteName -Protocol https -Port 443 -HostHeader $HostName
$httpsBinding.AddSslCertificate($thumb, "My")
Write-Info "HTTPS 443 ($HostName, SNI) com o certificado $thumb."

if (-not $NoHttpRedirect -and -not (Get-WebBinding -Name $SiteName -Protocol http -Port 80 -HostHeader $HostName)) {
    New-WebBinding -Name $SiteName -Protocol http -Port 80 -HostHeader $HostName
    Write-Info "HTTP 80 ($HostName) redireciona para HTTPS."
}
Start-Website -Name $SiteName -ErrorAction SilentlyContinue

# --- Firewall --------------------------------------------------------------------------------
Write-Step "Firewall"
Get-NetFirewallRule -Name "ATLAS-HTTPS" -ErrorAction SilentlyContinue | Remove-NetFirewallRule
$ports = if ($NoHttpRedirect) { @("443") } else { @("443", "80") }
$fw = @{ Name = "ATLAS-HTTPS"; DisplayName = "ATLAS (HTTPS via IIS)"; Direction = "Inbound";
         Protocol = "TCP"; LocalPort = $ports; Action = "Allow"; Profile = "Any" }
if ($AllowFrom) { $fw.RemoteAddress = $AllowFrom }
New-NetFirewallRule @fw | Out-Null
Write-Info ("Portas $($ports -join '/') liberadas para " + $(if ($AllowFrom) { $AllowFrom -join ", " } else { "qualquer origem" }) + ".")

# --- ATLAS -------------------------------------------------------------------------------------
if (-not $SkipAtlasEnv) {
    Write-Step "ATLAS (.env e serviço)"
    if (-not (Test-Path $envFile)) { throw "$envFile não encontrado. Instale o ATLAS antes (install.ps1)." }
    Set-EnvKeys $envFile @{ "ATLAS_HOST" = "127.0.0.1"; "ATLAS_BASE_URL" = "https://$HostName" }
    Write-Info "ATLAS_HOST=127.0.0.1 e ATLAS_BASE_URL=https://$HostName gravados."
    $old = Get-NetFirewallRule -Name "ATLAS-HTTP" -ErrorAction SilentlyContinue
    if ($old) { $old | Remove-NetFirewallRule; Write-Info "Regra ATLAS-HTTP (porta $backendPort) removida." }
    if (Get-Service $ServiceName -ErrorAction SilentlyContinue) {
        Restart-Service $ServiceName
        Write-Info "Serviço $ServiceName reiniciado (as sessões abertas caíram)."
        Start-Sleep -Seconds 5
    }
}

# --- Teste ---------------------------------------------------------------------------------------
Write-Step "Teste"
try {
    $resp = Invoke-WebRequest -Uri "http://127.0.0.1:$backendPort/login" -UseBasicParsing -TimeoutSec 20
    Write-Info "ATLAS local respondeu ($($resp.StatusCode))."
} catch { Write-Warn "o ATLAS não respondeu em 127.0.0.1:$backendPort ($($_.Exception.Message)). Ver $InstallDir\logs\servico.log." }
try {
    [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
    $resp = Invoke-WebRequest -Uri "https://$HostName/login" -UseBasicParsing -TimeoutSec 20
    Write-Info "https://$HostName/login respondeu ($($resp.StatusCode))."
} catch {
    Write-Warn "https://$HostName/login não respondeu daqui ($($_.Exception.Message))."
    Write-Info "Se o DNS público ainda não resolve dentro da rede, teste de fora ou com uma entrada no hosts."
}

Write-Host "`nPróximos passos:" -ForegroundColor Green
Write-Host "   - DNS público: registro A $HostName -> IP público; no firewall de borda, NAT 443 (e 80) para este servidor."
Write-Host "   - Login Microsoft: no aplicativo do Entra ID, plataforma Web com https://$HostName/login/microsoft/retorno"
Write-Host "   - Antes de abrir para a internet: ligar 'Exigir conta Microsoft' e a verificação em duas etapas (DEPLOY.md, passo 13)."
Write-Host "   - Widget de Licenças: apontar para https://$HostName"
