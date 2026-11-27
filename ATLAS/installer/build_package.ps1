<#
.SYNOPSIS
    Gera o pacote de instalação do ATLAS (dist\ATLAS-<versão>.zip) na máquina de desenvolvimento.

.DESCRIPTION
    O zip contém o código (sem venv, instance, .env, logs, exports), o instalador e, por
    padrão, as dependências baixadas em installer\wheels — assim o servidor instala sem
    acesso ao PyPI. As wheels são baixadas para o Python do venv local; o servidor deve usar
    a mesma versão (3.14, 64-bit).

    O nssm.exe entra se estiver em installer\tools\nssm.exe ou for informado em -NssmPath.

    CHANGELOG_PACOTE.json (Novidades / patch notes, DESCONTINUADAS em 2026-11-27): só com
    -Changelog (e o ATLAS só o importa com ATLAS_NOVIDADES=1). Commits desde o pacote anterior (hash,
    data, autor, assunto, corpo, arquivos alterados) e o diff resumido de README.md e
    CONTEXTO_PROJETO.md no período. Base: o commit do pacote ATLAS-*.zip mais recente em
    -OutDir e em dist\ (ou -Desde <commit>); sem nenhum, 4695290. O ATLAS importa o arquivo na
    subida (atlas/patch_notes.py), com data de implantação = data da importação.

    No servidor: extrair o zip numa pasta temporária e rodar installer\Instalar.bat (ou
    installer\install.ps1 com parâmetros — ver DEPLOY.md, "Instalação automática").
#>
[CmdletBinding()]
param(
    [string]$OutDir,
    [string]$NssmPath,
    [switch]$NoWheels,
    # Gera o CHANGELOG_PACOTE.json das Novidades (descontinuadas: desligado por padrão).
    [switch]$Changelog,
    # Commit base do CHANGELOG_PACOTE.json (padrão: o do pacote anterior).
    [string]$Desde
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
if (-not $OutDir) { $OutDir = Join-Path $root "dist" }
$python = Join-Path $root "venv\Scripts\python.exe"

# Versão = data + commit; avisa se há alterações sem commit (não daria para saber o que foi implantado).
$commit = (& git -C $root rev-parse --short HEAD 2>$null)
if (-not $commit) { $commit = "semgit" }
$dirty = (& git -C $root status --porcelain -- . 2>$null)
$version = "$(Get-Date -Format 'yyyyMMdd')-$commit" + $(if ($dirty) { "-alterado" } else { "" })
if ($dirty) { Write-Host "AVISO: há alterações sem commit em ATLAS — o pacote leva o estado atual dos arquivos." -ForegroundColor Yellow }

# Caminho longo: com o nome curto do perfil (ex. LUIS~1.KAR) o Remove-Item falha na limpeza.
$stageRoot = Join-Path (Get-Item $env:TEMP).FullName ("atlas-pkg-" + [guid]::NewGuid())
$stage = Join-Path $stageRoot "ATLAS-$version"
try {
    & robocopy.exe $root $stage /E /NFL /NDL /NJH /NJS /NP `
        /XD venv instance exports logs backups __pycache__ .git .claude dist wheels tools `
        /XF .env *.pyc *.log | Out-Null
    if ($LASTEXITCODE -ge 8) { throw "robocopy falhou (código $LASTEXITCODE)." }
    Set-Content -Path (Join-Path $stage "VERSION.txt") -Value $version -Encoding ASCII

    # --- CHANGELOG_PACOTE.json (Novidades; só com -Changelog) ---
    if ($Changelog) {
    [Console]::OutputEncoding = [Text.Encoding]::UTF8
    $base = $Desde
    if (-not $base) {
        $last = @($OutDir, (Join-Path $root "dist")) | Where-Object { Test-Path $_ } | Sort-Object -Unique |
            ForEach-Object { Get-ChildItem $_ -Filter "ATLAS-*.zip" -File } |
            Where-Object { $_.BaseName -match '^ATLAS-\d{8}-([0-9a-f]{7,40})' -and $Matches[1] -ne $commit } |
            Sort-Object LastWriteTime -Descending | Select-Object -First 1
        if ($last -and $last.BaseName -match '^ATLAS-\d{8}-([0-9a-f]{7,40})') { $base = $Matches[1] }
    }
    if (-not $base) { $base = "4695290" }
    $baseOk = $false
    try { & git -C $root cat-file -e "$base^{commit}" 2>$null; $baseOk = ($LASTEXITCODE -eq 0) } catch { $baseOk = $false }
    if (-not $baseOk) { Write-Host "AVISO: commit base $base não encontrado; usando 4695290." -ForegroundColor Yellow; $base = "4695290" }
    $sep = [char]0x1f
    $commits = @()
    foreach ($h in @(& git -C $root -c i18n.logOutputEncoding=UTF-8 log --reverse --format=%H "$base..HEAD" -- .)) {
        if (-not $h) { continue }
        $raw = (& git -C $root -c i18n.logOutputEncoding=UTF-8 show -s "--format=%aI$sep%an$sep%s$sep%b" $h) -join "`n"
        $parts = $raw -split [regex]::Escape([string]$sep), 4
        $files = @(& git -C $root -c core.quotepath=false show --name-only --format= $h | Where-Object { $_ })
        $commits += [ordered]@{
            hash = $h; data = $parts[0]; autor = $parts[1]; assunto = $parts[2]
            corpo = $(if ($parts.Count -gt 3) { $parts[3].Trim() } else { "" }); arquivos = $files
        }
    }
    $docs = [ordered]@{}
    foreach ($doc in @("README.md", ":/CONTEXTO_PROJETO.md")) {
        $added = @(& git -C $root -c core.quotepath=false diff --unified=0 "$base" HEAD -- $doc |
            Where-Object { $_ -match '^\+[^+]' } | ForEach-Object { $_.Substring(1) } | Select-Object -First 200)
        $docs[$doc.TrimStart(':', '/')] = ($added -join "`n")
    }
    $changelog = [ordered]@{ pacote = $version; gerado_em = (Get-Date).ToString("s"); base = $base; commits = $commits; documentacao = $docs }
    $json = ConvertTo-Json $changelog -Depth 6
    [IO.File]::WriteAllText((Join-Path $stage "CHANGELOG_PACOTE.json"), $json, (New-Object Text.UTF8Encoding $false))
    Write-Host "CHANGELOG_PACOTE.json: $($commits.Count) commit(s) desde $base."
    }

    # Widget de Licenças compilado junto: o ATLAS o oferece para download em Microsoft >
    # Movimentações de Licenças (pasta widget\, com o config.json montado na hora do download).
    $widgetRoot = Join-Path (Split-Path -Parent $root) "WidgetLicencas"
    if (Test-Path (Join-Path $widgetRoot "build.ps1")) {
        & (Join-Path $widgetRoot "build.ps1") | Out-Null
        $widgetStage = Join-Path $stage "widget"
        New-Item -ItemType Directory -Force $widgetStage | Out-Null
        foreach ($f in @("pacote\WidgetLicencas.exe", "instalar.cmd", "LEIAME.md")) {
            Copy-Item (Join-Path $widgetRoot $f) $widgetStage
        }
        $widgetVersion = (& git -C $widgetRoot log -1 --format="%cd-%h" --date=format:%Y%m%d -- . 2>$null)
        Set-Content -Path (Join-Path $widgetStage "VERSION.txt") -Value $widgetVersion -Encoding ASCII
        Write-Host "Widget de Licenças incluído ($widgetVersion)."
    } else {
        Write-Host "AVISO: WidgetLicencas não encontrado ao lado do ATLAS; o download do widget fica indisponível." -ForegroundColor Yellow
    }

    $nssmSrc = $null
    foreach ($c in @($NssmPath, (Join-Path $PSScriptRoot "tools\nssm.exe"))) { if ($c -and (Test-Path $c)) { $nssmSrc = $c; break } }
    if ($nssmSrc) {
        New-Item -ItemType Directory -Force (Join-Path $stage "installer\tools") | Out-Null
        Copy-Item $nssmSrc (Join-Path $stage "installer\tools\nssm.exe")
        Write-Host "nssm.exe incluído."
    } else {
        Write-Host "AVISO: nssm.exe não incluído (coloque em installer\tools\ ou use -NssmPath); o servidor precisará dele." -ForegroundColor Yellow
    }

    if (-not $NoWheels) {
        Write-Host "Baixando dependências para installer\wheels..."
        & $python -m pip download --disable-pip-version-check -q -r (Join-Path $root "requirements.txt") -d (Join-Path $stage "installer\wheels")
        if ($LASTEXITCODE -ne 0) { throw "pip download falhou." }
    }

    New-Item -ItemType Directory -Force $OutDir | Out-Null
    $zip = Join-Path $OutDir "ATLAS-$version.zip"
    if (Test-Path $zip) { Remove-Item $zip }
    # Entradas montadas à mão: no PowerShell 5.1, Compress-Archive e ZipFile.CreateFromDirectory
    # gravam caminhos com "\", que outras ferramentas de extração não tratam como pastas.
    Add-Type -AssemblyName System.IO.Compression, System.IO.Compression.FileSystem
    $archive = [IO.Compression.ZipFile]::Open($zip, [IO.Compression.ZipArchiveMode]::Create)
    try {
        foreach ($f in Get-ChildItem $stage -Recurse -File) {
            $entry = "ATLAS-$version/" + $f.FullName.Substring($stage.Length + 1).Replace("\", "/")
            [void][IO.Compression.ZipFileExtensions]::CreateEntryFromFile($archive, $f.FullName, $entry, [IO.Compression.CompressionLevel]::Optimal)
        }
    } finally { $archive.Dispose() }
    Write-Host "Pacote gerado: $zip" -ForegroundColor Green
} finally {
    Remove-Item -Recurse -Force $stageRoot -ErrorAction SilentlyContinue
}
