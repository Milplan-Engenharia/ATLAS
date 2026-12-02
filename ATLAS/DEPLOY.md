# ATLAS — Implantação em servidor dedicado

Passo a passo para tirar o ATLAS do notebook do analista e colocá-lo num servidor Windows da
rede interna, acessível pelo navegador por qualquer pessoa da TI autorizada
(`http://atlas.<dominio>:8080` ou, com o passo 13, `https://atlas.<dominio>`).

```
 Navegador (rede interna)
        │  HTTP 8080  (ou HTTPS 443 via IIS, passo 13)
        ▼
 ┌─────────────── Servidor Windows ───────────────┐
 │ Serviço "ATLAS" (NSSM) → venv\python serve.py    │
 │   Waitress (1 processo, N threads) → Flask      │
 │   instance\sami.db + instance\secret.key        │
 │ Tarefa agendada → scripts\despachos_notebooks.py │
 │ Pasta dos mapas (SharePoint sincronizado/UNC)   │
 └──────────────────────┬──────────────────────────┘
                        │ HTTPS de saída
          api.absolute.com · integracao.api.emc.com.br
```

> **Por que Waitress e não `run.py`?** `run.py` sobe o servidor de desenvolvimento do Flask
> (debug ligado, auto-reload, uma requisição por vez) — nunca expor isso na rede. `serve.py`
> usa o Waitress em **um único processo** com várias threads. Não trocar por um servidor com
> vários processos/workers: o login é amarrado a um `BOOT_ID` gerado por processo
> (`atlas/auth.py`), e vários processos derrubariam as sessões uns dos outros.

---

## Instalação automática (recomendado)

A pasta `installer\` automatiza os passos 4 a 16 abaixo. Os passos manuais continuam valendo
como referência do que o instalador faz e para diagnóstico. Continuam **manuais**: Python
(passo 3), conta de serviço no AD (passo 2) e DNS (passo 12). O HTTPS/IIS (passo 13) tem um
script à parte, `installer\configurar_iis.ps1`.

**Na máquina de desenvolvimento — gerar o pacote**

1. Fazer commit do estado atual (a versão do pacote leva o hash do commit).
2. Baixar o NSSM 2.24 (https://nssm.cc/download) e copiar `win64\nssm.exe` para
   `ATLAS\installer\tools\nssm.exe` (fora do git).
3. Gerar o zip (inclui as dependências em `installer\wheels`, para o servidor instalar sem
   acesso ao PyPI):

```powershell
powershell -ExecutionPolicy Bypass -File .\installer\build_package.ps1
```

Resultado: `ATLAS\dist\ATLAS-<data>-<commit>.zip`.

**No servidor — instalar**

1. Instalar o Python 3.14 para todos os usuários (passo 3).
2. Extrair o zip numa pasta temporária (ex. `C:\Temp\ATLAS-...`) — não em `C:\ATLAS`.
3. PowerShell como administrador, na pasta extraída:

```powershell
.\installer\install.ps1 -ServiceAccount MILPLAN\svc-sami -MapasDir "\\fileserver\GAT\MAPA EQUIPAMENTOS SUP" -AllowFrom 10.0.10.0/24 -ImportInstance D:\migracao\instance
```

(ou dar dois cliques em `installer\Instalar.bat` para instalar com os valores padrão).

O instalador: copia o código para `C:\ATLAS`; cria o venv e instala as dependências; cria o
`.env` com uma `ATLAS_FLASK_SECRET_KEY` nova; importa `sami.db` + `secret.key` (se
`-ImportInstance`); cria o usuário `admin` se o banco não tiver nenhum (pede a senha);
registra o serviço `ATLAS` no NSSM (início automático, reinício em caso de queda, log rotativo
em `logs\servico.log`); concede "Fazer logon como serviço" à conta; restringe as permissões
de `C:\ATLAS`; cria a regra de firewall e as tarefas "ATLAS - Backup" (diário, 02:00, em
`C:\ATLAS\backups`, 30 cópias), "ATLAS - Despachos notebooks" (EMC + CSV do Power BI), "ATLAS - Absolute",
"ATLAS - EMC", "ATLAS - Softwares", "ATLAS - Comprovantes" e "ATLAS - Solicitacoes" (conferem se está
na hora de atualizar cada fonte — a cada 5 min, e a do formulário de desbloqueio a cada 1 min; a
periodicidade de cada uma é configurada no ATLAS, em Configurações > Conexões; padrão: inventário
de softwares todo dia às 03:00, formulário de desbloqueio a cada 5 min, mapas de movimentação
de hora em hora, Absolute, EMC e comprovantes da EMC desligados) e "ATLAS - E-mails" (a cada 5 min: envia os e-mails
automáticos que estiverem na hora — Configurações > Geral > Notificações); inicia o serviço e confere
se `/login` responde.

Principais parâmetros (lista completa: `Get-Help .\installer\install.ps1 -Full`):

| Parâmetro | Padrão | Uso |
|---|---|---|
| `-InstallDir` | `C:\ATLAS` | Pasta de instalação (nunca OneDrive/SharePoint) |
| `-ServiceAccount` | conta virtual `NT SERVICE\ATLAS` | Conta de domínio do serviço e das tarefas; a senha é pedida numa janela |
| `-Port` / `-BindHost` | `8080` / `0.0.0.0` | Gravados no `.env`; `-BindHost 127.0.0.1` quando houver IIS na frente |
| `-MapasDir` | — | Pasta dos mapas do Módulo 5 (caminho UNC — passo 10) |
| `-AllowFrom` | qualquer origem (perfil Domínio) | Sub-redes liberadas no firewall |
| `-ImportInstance` | — | Pasta com `sami.db` e `secret.key` da instalação atual (passo 6A) |
| `-DespachosIntervalHours` | `1` | `0` não cria a tarefa dos mapas; outro valor cria (a periodicidade fica em Configurações > Conexões > Mapas de movimentação) |
| `-FontesIntervalMinutes` | `5` | Intervalo em que as tarefas do Absolute, da EMC, dos softwares e dos comprovantes da EMC conferem a agenda; `0` remove |
| `-SolicitacoesIntervalMinutes` | `1` | De quanto em quanto tempo a tarefa do formulário de desbloqueio confere a agenda (a leitura em si segue Configurações > Conexões > SharePoint); `0` remove |
| `-EmailsIntervalMinutes` | `5` | Intervalo da conferência dos e-mails automáticos; `0` remove |
| `-BackupDir` | `C:\ATLAS\backups` | Destino do backup diário (ex. `\\fileserver\backup\ATLAS`) |

Sem `-ServiceAccount`, o serviço roda com a conta virtual `NT SERVICE\ATLAS` e as tarefas como
SYSTEM; o acesso a compartilhamentos (mapas, backup em rede) é feito como a conta do
computador (`MILPLAN\<SERVIDOR>$`), que precisa ser liberada nesses compartilhamentos.

**Atualizar para uma nova versão**: gerar um pacote novo, extrair no servidor e rodar o mesmo
`install.ps1` (sem parâmetros, ou só com o que mudar). Ele para o serviço, faz backup do banco
em `C:\ATLAS\backups`, copia o código, reinstala as dependências e reinicia — `.env`,
`instance\`, conta do serviço e tarefas existentes são mantidos. Avisar a equipe: reiniciar
derruba as sessões.

**Desinstalar**: `C:\ATLAS\installer\uninstall.ps1` remove serviço, tarefas e regra de firewall
e mantém os arquivos; `-RemoveFiles` apaga também `C:\ATLAS` (pede confirmação).

---

### Migração do SAMI para o ATLAS (servidor que já roda o SAMI)

O sistema se chamava **SAMI** até nov/2026. Num servidor com o SAMI instalado (serviço `SAMI`,
pasta `C:\SAMI`), basta rodar o instalador do ATLAS normalmente — ele detecta a instalação
antiga sozinho (parâmetros `-LegacyDir`, padrão `C:\SAMI`, e `-SkipLegacy` para não mexer nela):

1. Para o serviço `SAMI` (inicialização desativada) e desativa as tarefas `SAMI - *`.
2. Usa a mesma conta de serviço do SAMI (ex.: `MILPLAN\svc-sami`) — a senha é pedida.
3. Copia para `C:\ATLAS`: `instance\sami.db` (backup nativo do SQLite; o banco mantém o nome),
   `secret.key` e o resto de `instance\`, `exports\` e o `.env` com as variáveis renomeadas
   (`SAMI_*` → `ATLAS_*`, mesmos valores — inclusive a chave das sessões).
4. Instala o ATLAS (serviço `ATLAS`, tarefas `ATLAS - *`, regra `ATLAS-HTTP`) e confere `/login`.
   Na primeira subida o banco recebe os valores novos (origem das licenças `sami` → `atlas`).
5. Só se o ATLAS responder: remove o serviço `SAMI`, as tarefas `SAMI - *` e a regra `SAMI-HTTP`.
   **A pasta `C:\SAMI` não é apagada** — fica como histórico (banco congelado no momento da migração).

Se o ATLAS não responder, o SAMI fica parado e o instalador mostra os comandos para voltar
(reativar o serviço `SAMI` e as tarefas). Endereço e porta não mudam (mesmo `.env`), então o
Widget de Licenças continua apontando para o mesmo servidor.

Depois da migração, conferir:
- DNS amigável: se existir `sami.<dominio>`, pedir `atlas.<dominio>` (passo 12) e, se usado,
  ajustar `ATLAS_BASE_URL` em `C:\ATLAS\.env`;
- regras de e-mail que filtrem pelo assunto "SAMI |" (agora "ATLAS |");
- a lista do SharePoint "SAMI - Desbloqueios" pode ser renomeada no SharePoint; se for, atualizar
  o nome em Configurações > Conexões > SharePoint.

---

## 1. Pré-requisitos

| Item | Recomendação |
|---|---|
| Sistema | Windows Server 2019/2022 (ou Windows 10/11 Pro sempre ligado), no domínio |
| Hardware | 2 vCPU, 4 GB RAM, 20 GB livres — o ATLAS é leve (SQLite, poucos usuários) |
| Python | **3.14** (mesma versão usada no desenvolvimento) — instalador oficial python.org |
| Rede de saída | HTTPS (443) liberado para `api.absolute.com` (ou o host da região configurada) e `integracao.api.emc.com.br` |
| Rede de entrada | Porta 8080 (ou 443 com IIS) liberada a partir das sub-redes da TI |
| DNS | Um nome amigável apontando para o servidor, ex.: `atlas.milplan.local` |
| Conta de serviço | Usuário de domínio dedicado, ex.: `MILPLAN\svc-sami` (ver passo 2) |
| Acesso | Administrador local no servidor para a instalação |

## 2. Conta de serviço

Criar (com o time de AD) um usuário dedicado, ex. `svc-sami`, senha forte sem expiração
(ou gMSA, se a infraestrutura permitir). É ele que:

- roda o serviço do ATLAS e a tarefa agendada dos mapas;
- tem acesso de leitura à pasta dos **mapas de movimentação** (Módulo 5 — passo 10);
- é dono da pasta `C:\ATLAS` (banco, chave de criptografia, logs).

Conceder a ele **"Fazer logon como serviço"** e **"Fazer logon como trabalho em lotes"**
(`secpol.msc` → Políticas Locais → Atribuição de Direitos de Usuário), ou via GPO.

## 3. Instalar o Python

1. Baixar o instalador **Python 3.14 (64-bit)** em https://www.python.org/downloads/windows/.
2. Executar como administrador: marcar **"Install for all users"** e **"Add python.exe to PATH"**
   (instalação em `C:\Program Files\Python314\`). Instalação por usuário não serve — a conta
   de serviço não enxergaria o Python instalado no perfil de outra pessoa.
3. Conferir num PowerShell novo:

```powershell
python --version
```

## 4. Copiar o código para o servidor

**Não** hospedar o ATLAS numa pasta do OneDrive/SharePoint no servidor (sincronização
disputando o `sami.db` corrompe o banco). Usar uma pasta local, ex. `C:\ATLAS`.

Antes de copiar, fazer commit do estado atual no git da máquina de desenvolvimento, para
saber exatamente qual versão foi implantada.

Da máquina de desenvolvimento, copiar a pasta `ATLAS` **sem** `venv`, `instance`, `exports`,
`logs` e `__pycache__` (o banco e a chave vão separados, no passo 6):

```powershell
robocopy "C:\Users\<voce>\OneDrive - MILPLAN ENGENHARIA S.A\CET - 08 - TI\SAMI\ATLAS" "\\<SERVIDOR>\C$\ATLAS" /E /XD venv instance exports logs __pycache__ /XF *.pyc .env
```

Resultado esperado no servidor: `C:\ATLAS\run.py`, `C:\ATLAS\serve.py`, `C:\ATLAS\requirements.txt`,
`C:\ATLAS\atlas\...`, `C:\ATLAS\scripts\...`.

## 5. Ambiente virtual e dependências

No servidor, PowerShell como administrador:

```powershell
cd C:\ATLAS
python -m venv venv
.\venv\Scripts\python -m pip install --upgrade pip
.\venv\Scripts\pip install -r requirements.txt
```

(Se o servidor não tiver acesso ao PyPI, baixar os pacotes na máquina de desenvolvimento com
`pip download -r requirements.txt -d pacotes`, copiar a pasta e instalar com
`pip install --no-index --find-links pacotes -r requirements.txt`.)

## 6. Banco de dados e chave de criptografia

Escolher **uma** das opções:

### Opção A — Migrar a instalação atual (recomendado)

Mantém usuários, credenciais do Absolute/EMC/Protheus, mapeamento de filiais, caches e todo o
histórico de bloqueios (`audit_log`).

1. Na máquina atual, **parar** o ATLAS (fechar o `run.py`) e não rodar o script dos mapas
   durante a cópia.
2. Copiar **juntos** os dois arquivos de `ATLAS\instance\` para `C:\ATLAS\instance\`:
   - `sami.db` — o banco;
   - `secret.key` — a chave que cifra as credenciais salvas no banco.
     **Sem ela, as credenciais do banco ficam ilegíveis** (teria que recadastrar tudo em
     Configurações). Transferir por caminho seguro (nunca por e-mail/chat).
3. (Opcional) copiar `exports\despachos_notebooks.csv` se o Power BI já depende dele.

### Opção B — Instalação limpa

```powershell
cd C:\ATLAS
.\venv\Scripts\python -m flask --app run.py init-db
.\venv\Scripts\python -m flask --app run.py create-user admin
```

Depois, no navegador, cadastrar em **Configurações** as credenciais do Absolute, EMC e
Protheus e o mapeamento Filial × contrato, e clicar em **Atualizar dados** na tela Início.

## 7. Arquivo de configuração `.env`

Criar `C:\ATLAS\.env` (lido automaticamente pelo servidor web, pelo script agendado e pelos
comandos `flask` — `atlas/config.py`):

```ini
# Obrigatória em produção: assina o cookie de sessão. Gerar uma nova (comando abaixo),
# nunca reaproveitar o valor de desenvolvimento.
ATLAS_FLASK_SECRET_KEY=<cole aqui o valor gerado>

# Rede
ATLAS_HOST=0.0.0.0
ATLAS_PORT=8080
ATLAS_THREADS=8

# Minutos sem uso até pedir login de novo
ATLAS_SESSION_IDLE_MINUTES=30

# Módulo 5 — pasta dos mapas de movimentação (ver passo 10) e data mínima dos mapas
ATLAS_MAPAS_DIR=C:\Users\svc-sami\MILPLAN ENGENHARIA S.A\FIN - TI - Documentos\Documentacao\Registros GAT\MAPA EQUIPAMENTOS SUP
ATLAS_MAPAS_DESDE=2026-01-01

# Endereço do ATLAS nos links dos e-mails automáticos (opcional; padrão: http://<nome completo
# do servidor>:<ATLAS_PORT>). Usar o endereço que os analistas abrem, ex. com HTTPS/IIS na frente.
# ATLAS_BASE_URL=https://atlas.milplan.local
```

Gerar a `ATLAS_FLASK_SECRET_KEY`:

```powershell
C:\ATLAS\venv\Scripts\python -c "import secrets; print(secrets.token_hex(32))"
```

## 8. Permissões da pasta

O `.env` e `instance\` contêm segredos: só administradores e a conta de serviço devem ler.

```powershell
icacls C:\ATLAS /inheritance:r /grant:r "*S-1-5-32-544:(OI)(CI)F" "*S-1-5-18:(OI)(CI)F" "MILPLAN\svc-sami:(OI)(CI)M"
```

(`*S-1-5-32-544` = Administradores e `*S-1-5-18` = SYSTEM — por SID porque o nome do grupo
muda com o idioma do Windows.)

## 9. Teste manual

```powershell
cd C:\ATLAS
.\venv\Scripts\python serve.py
```

Deve aparecer `ATLAS em http://0.0.0.0:8080 (8 threads)`. No próprio servidor, abrir
http://localhost:8080, fazer login e navegar pela tela Início e por um módulo. Encerrar com
`Ctrl+C`.

## 10. Mapas de movimentação (Módulo 5)

Desde dez/2026 o Módulo 5 **grava** em `ATLAS_MAPAS_DIR` o PDF de cada registro de envio de
notebooks (subpasta por ano, criada na virada) e lê a pasta só para continuar a numeração MAP do
ano. Os `.xls` antigos são importados uma única vez para o banco no primeiro início desta versão
(com a pasta acessível). A conta do serviço precisa de **leitura e gravação** na pasta; sem ela,
o botão Novo registro avisa e bloqueia. No servidor há dois caminhos:

**Opção A — OneDrive sincronizado no perfil da conta de serviço**

1. Entrar no servidor (RDP) **como `svc-sami`**, abrir o OneDrive e sincronizar a biblioteca
   *FIN - TI - Documentos* (botão "Sincronizar" no SharePoint).
2. Na pasta `MAPA EQUIPAMENTOS SUP`: botão direito → **"Sempre manter neste dispositivo"**.
   Isto é obrigatório: o serviço roda sem ninguém logado, o OneDrive não está aberto, e
   arquivos "somente online" não podem ser lidos.
3. Atenção: o OneDrive só sincroniza enquanto `svc-sami` tem uma sessão aberta. Se a sessão
   for encerrada, os mapas param de atualizar. Por isso a opção B é preferível.

**Opção B — Compartilhamento de rede (preferível)**

Pedir para a pasta dos mapas estar disponível num compartilhamento (ex.:
`\\fileserver\GAT\MAPA EQUIPAMENTOS SUP`) com leitura e gravação para `svc-sami`, e apontar
`ATLAS_MAPAS_DIR` para esse caminho UNC (não usar letra de unidade mapeada — serviços não as
enxergam). Se a pasta for alimentada por cópia, usar uma cópia que preserve a data de
modificação (ex.: `robocopy`, que preserva por padrão) — senão todos os itens "mudam de dia"
no calendário.

## 11. Rodar o ATLAS como serviço do Windows (NSSM)

O NSSM transforma o `serve.py` num serviço que inicia com o Windows e é reiniciado se cair.

1. Baixar o NSSM em https://nssm.cc/download (versão 2.24, 64-bit), extrair `nssm.exe` para
   `C:\Tools\nssm\`.
2. PowerShell como administrador:

```powershell
$nssm = "C:\Tools\nssm\nssm.exe"
& $nssm install ATLAS "C:\ATLAS\venv\Scripts\python.exe" "C:\ATLAS\serve.py"
& $nssm set ATLAS AppDirectory "C:\ATLAS"
& $nssm set ATLAS DisplayName "ATLAS - Auditoria de Máquinas"
& $nssm set ATLAS Start SERVICE_AUTO_START
& $nssm set ATLAS ObjectName "MILPLAN\svc-sami" "<senha da conta de serviço>"
& $nssm set ATLAS AppEnvironmentExtra "PYTHONIOENCODING=utf-8"
& $nssm set ATLAS AppStdout "C:\ATLAS\logs\servico.log"
& $nssm set ATLAS AppStderr "C:\ATLAS\logs\servico.log"
& $nssm set ATLAS AppRotateFiles 1
& $nssm set ATLAS AppRotateBytes 5242880
New-Item -ItemType Directory -Force C:\ATLAS\logs
Start-Service ATLAS
Get-Service ATLAS
```

(Para não digitar a senha no terminal, pular a linha `ObjectName` e definir a conta em
`services.msc` → ATLAS → Logon.)

Comandos do dia a dia:

```powershell
Restart-Service ATLAS
```

> Reiniciar o serviço **derruba a sessão de todos os usuários** (comportamento intencional do
> ATLAS) — avisar a equipe antes.

## 12. Firewall e DNS

Liberar a porta só para a rede da TI (ajustar as sub-redes):

```powershell
New-NetFirewallRule -DisplayName "ATLAS (8080)" -Direction Inbound -Protocol TCP -LocalPort 8080 -Action Allow -Profile Domain -RemoteAddress 10.0.10.0/24
```

Pedir ao responsável pelo DNS um registro `atlas.milplan.local` (A ou CNAME) para o servidor.
A partir daí, qualquer pessoa autorizada acessa **http://atlas.milplan.local:8080**.

### Saída para as Novidades (patch notes)

> Novidades **descontinuadas em 2026-11-27** (desligadas por padrão; `ATLAS_NOVIDADES=1` religa).
> Esta seção e a seguinte só valem se forem religadas.

O servidor precisa de saída HTTPS (443) para:

- `generativelanguage.googleapis.com`: IA que escreve o rascunho (Google Gemini). Sem ela, o rascunho
  sai pelo modelo fixo, montado a partir das linhas `Obra:` dos commits.
- o host do webhook do Power Automate (o da URL do gatilho HTTP do fluxo, ex. `*.logic.azure.com` ou
  `*.environment.api.powerplatform.com`): aviso no Teams ao publicar.

### Novidades: chave da IA e aviso no Teams

1. **Chave de API**: criar uma chave do Gemini no Google AI Studio (aistudio.google.com, "Get API key"),
   no plano gratuito. Em **Configurações > Patch notes**: provedor Google Gemini, modelo
   (sugestão `gemini-2.5-flash`; conferir o nome atual na lista de modelos do AI Studio), colar a chave
   (fica cifrada) e **Salvar** → **Testar conexão**.
2. Marcar o público **Obra**, revisar as telas, as palavras-chave e o estilo, e ligar o **rascunho
   automático** (dia, horário, período em dias; a tarefa "ATLAS - E-mails" confere a agenda, não precisa
   de tarefa nova). Escolher a conta de e-mail que avisa os Editores.
3. Dar a permissão **Editor** (Usuários) a quem revisa e publica. Administradores já têm.
4. **Power Automate**: fluxo com o gatilho *Quando uma solicitação HTTP for recebida* (esquema abaixo);
   para cada item de `destinatarios`, postar um cartão no chat da pessoa no Teams (Flow bot) com
   `titulo`, `resumo` e um botão para `url`. Colar a URL do gatilho em **Webhook do Power Automate**
   (fica cifrada), Salvar e **Enviar teste**: o teste vai só para o e-mail do administrador logado.
   No modo de teste o envio fica bloqueado.

JSON enviado pelo ATLAS ao publicar (e no "Reenviar aviso"):

```json
{
  "titulo": "Devoluções mais simples",
  "periodo_inicio": "2026-11-13",
  "periodo_fim": "2026-11-19",
  "resumo": "Semana de ajustes que poupam cliques na obra.",
  "url": "https://atlas.milplan.local/novidades/12",
  "destinatarios": ["fulano@milplan.com.br", "ciclano@milplan.com.br"]
}
```

`destinatarios` = todos os usuários ativos com e-mail (o conteúdo é focado na obra, mas todos leem); `url` usa `ATLAS_BASE_URL` (passo 7). Falha no
envio não desfaz a publicação: a tela mostra o erro e o botão "Reenviar aviso".

Esquema para o gatilho HTTP:

```json
{"type": "object", "properties": {
  "titulo": {"type": "string"}, "periodo_inicio": {"type": "string"}, "periodo_fim": {"type": "string"},
  "resumo": {"type": "string"}, "url": {"type": "string"},
  "destinatarios": {"type": "array", "items": {"type": "string"}}}}
```

**Implementações**: cada pacote traz `CHANGELOG_PACOTE.json` com os commits desde o pacote anterior
(`build_package.ps1`, base = commit do zip mais recente em `-OutDir`/`dist\`, ou `-Desde <commit>`). O
ATLAS importa o arquivo sozinho ao subir. Para reimportar à mão:
`venv\Scripts\python.exe -m flask --app run.py patchnotes-importar C:\ATLAS\CHANGELOG_PACOTE.json`.

## 13. HTTPS com IIS na frente (obrigatório para publicar na internet)

Sem HTTPS, a senha do login e o cookie de sessão trafegam em texto claro. O certificado fica no
**IIS**, que recebe o HTTPS e repassa ao Waitress, que passa a escutar só em `127.0.0.1`:

```
Internet/rede ──443──► IIS (certificado) ──http──► Waitress 127.0.0.1:8080
```

**Automático** — `installer\configurar_iis.ps1` (PowerShell como administrador, depois de
instalar IIS, [URL Rewrite 2.1](https://www.iis.net/downloads/microsoft/url-rewrite) e
[ARR 3.0](https://www.iis.net/downloads/microsoft/application-request-routing)):

```powershell
C:\ATLAS\installer\configurar_iis.ps1 -HostName atlas.milplan.com.br -PfxPath D:\certificados\atlas.pfx
```

Ele importa o certificado (e confere se cobre o nome), liga o proxy do ARR, cria o site `ATLAS`
(`C:\inetpub\atlas`, HTTPS 443 com SNI + HTTP 80 que redireciona), grava no `.env`
`ATLAS_HOST=127.0.0.1` e `ATLAS_BASE_URL=https://<nome>`, troca a regra de firewall `ATLAS-HTTP`
(8080) por `ATLAS-HTTPS` (443/80), reinicia o serviço e testa `/login`. Certificado já importado:
`-CertThumbprint <impressão digital>` no lugar de `-PfxPath`. Certificado em `.crt` + `.key`:

```bash
openssl pkcs12 -export -in atlas.crt -inkey atlas.key -certfile cadeia.crt -out atlas.pfx
```

**O que o ATLAS faz com isso** (sem configuração extra):
- `ATLAS_BASE_URL` com `https://` → cookies de sessão só por HTTPS (`ATLAS_COOKIE_SECURE=0` desliga,
  para diagnóstico) e links absolutos com https;
- `ATLAS_HOST=127.0.0.1` → o Waitress aceita `X-Forwarded-For`/`X-Forwarded-Proto` só do IIS
  (`ATLAS_TRUSTED_PROXY`, padrão `127.0.0.1`; `0` desliga): enxerga o HTTPS (HSTS de 1 ano) e o
  IP real de quem acessa;
- login com senha (tela e Widget de Licenças): 5 erros do mesmo usuário/IP ou 20 do mesmo IP em
  15 min bloqueiam novas tentativas até a janela passar (`atlas/login_throttle.py`).

**Manual, fora do servidor:**
1. DNS público: registro A `atlas.<domínio>` → IP público; no firewall de borda, NAT da 443 (e 80)
   para o servidor. Na rede interna, o mesmo nome precisa resolver (DNS interno apontando para o IP
   interno, ou NAT de retorno no firewall).
2. Entra ID: plataforma **Web** com `https://atlas.<domínio>/login/microsoft/retorno` (ver "Login com
   conta Microsoft", passo 15).
3. Widget de Licenças: apontar para `https://atlas.<domínio>` (a porta 8080 deixa de responder na rede).
4. Renovação do certificado: rodar o script de novo com o `.pfx` novo.

**Antes de abrir para a internet:** ligar **Exigir conta Microsoft** (MFA e Acesso Condicional da
organização) e a verificação em duas etapas; se possível, restringir a 443 por origem
(`-AllowFrom` no script ou no firewall de borda). Alternativa sem abrir porta nenhuma: Microsoft
Entra Application Proxy, com pré-autenticação no Entra antes de chegar ao servidor.

## 14. Tarefa agendada dos mapas (Power BI)

Se o `scripts\despachos_notebooks.py` hoje roda agendado na máquina do analista, **mover para
o servidor** (e desativar a tarefa antiga — as duas gravariam em bancos diferentes).

```powershell
schtasks /Create /TN "ATLAS - Despachos notebooks" /SC HOURLY /MO 1 /RU "MILPLAN\svc-sami" /RP * /TR "\"C:\ATLAS\venv\Scripts\pythonw.exe\" \"C:\ATLAS\scripts\despachos_notebooks.py\""
```

(`/RP *` pede a senha. Ajustar a frequência conforme necessário.) Acompanhar pelo log
`C:\ATLAS\logs\despachos_notebooks.log`.

O CSV sai em `C:\ATLAS\exports\despachos_notebooks.csv`. Para o Power BI ler de outra
máquina, compartilhar apenas a pasta `exports` em modo leitura
(ex. `\\<SERVIDOR>\ATLAS-exports`) e trocar a origem do relatório para esse caminho — nunca
compartilhar `C:\ATLAS` inteiro (contém `instance\` e `.env`).

## 15. Usuários

Cada pessoa deve ter **o próprio usuário** — é o nome do usuário que aparece como "Analista"
no log de bloqueios (tela Registro). Criar/redefinir senha no servidor:

```powershell
cd C:\ATLAS
.\venv\Scripts\python -m flask --app run.py create-user fulano.silva
```

O comando pede a senha duas vezes; repassar a senha inicial à pessoa por canal seguro.
Depois do primeiro administrador, o mais prático é cadastrar os demais pela tela **Usuários**
do próprio ATLAS. Só quem tem o checkbox **Administrador** marcado acessa Usuários e
Configurações. Para criar (ou recuperar) um administrador pela linha de comando, acrescentar
`--admin` ao comando acima.

Para **trocar o login** de alguém (mantendo o histórico no nome novo), parar o serviço e rodar:

```powershell
sc.exe stop ATLAS
cd C:\ATLAS
.\venv\Scripts\python -m flask --app run.py rename-user login.antigo login.novo
sc.exe start ATLAS
```

Para **excluir** um usuário sem registros no histórico (ter entrado no ATLAS não impede), com o serviço rodando:

```powershell
cd C:\ATLAS
.\venv\Scripts\python -m flask --app run.py delete-user login.do.usuario
```

O comando lista o que encontrou e pede confirmação; se houver qualquer registro, ele recusa e o
caminho é desativar o usuário na tela Usuários.

### Login com conta Microsoft

Configurações > Geral > Login Microsoft. No registro do aplicativo no Entra ID (o de Conexões >
SharePoint ou um próprio, recomendado — ex. "ATLAS - Login"):

1. Permissão **delegada** `User.Read` do Microsoft Graph.
2. Enquanto o ATLAS estiver em HTTP: Autenticação > **Permitir fluxos de cliente público** = Sim
   (login por código em microsoft.com/devicelogin). Se houver Acesso Condicional bloqueando o
   "fluxo de código de dispositivo", liberar para este aplicativo ou publicar em HTTPS.
3. Com HTTPS (passo 13): plataforma **Web** com a URI `https://<endereço do ATLAS>/login/microsoft/retorno`
   e `ATLAS_BASE_URL=https://<endereço do ATLAS>` no `.env` — o login passa a redirecionar para a Microsoft.

Ordem segura: configurar, sair, entrar com "Entrar com conta Microsoft" e só então ligar
**Exigir conta Microsoft**. Se o login Microsoft parar e ninguém entrar:

```powershell
cd C:\ATLAS
.\venv\Scripts\python -m flask --app run.py login-microsoft --desligar
```

Com a **verificação em duas etapas** ligada (Configurações > Contas de E-mail), o login pede um
código enviado ao e-mail do cadastro — todo usuário ativo precisa ter e-mail. Se a conta de
envio parar de funcionar e ninguém conseguir entrar, desligar a verificação no servidor:

```powershell
cd C:\ATLAS
.\venv\Scripts\python -m flask --app run.py mfa --desligar
```

## 16. Backup

Arquivos que precisam de backup: `instance\sami.db`, `instance\secret.key` e `.env` (o
`scripts\backup.ps1` copia também `instance\termos_desbloqueio` e as imagens das Novidades em
`instance\patch_notes`).
O banco pode ser copiado com o ATLAS rodando usando o backup nativo do SQLite. O pacote já traz
`scripts\backup.ps1` (parâmetros `-Destino` e `-Manter`, log em `logs\backup.log`); a versão
mínima equivalente é:

```powershell
$dest = "\\fileserver\backup\ATLAS"   # ajustar
$stamp = Get-Date -Format "yyyyMMdd-HHmm"
New-Item -ItemType Directory -Force $dest | Out-Null
& "C:\ATLAS\venv\Scripts\python.exe" -c "import sqlite3,sys; s=sqlite3.connect(r'C:\ATLAS\instance\sami.db'); d=sqlite3.connect(sys.argv[1]); s.backup(d); d.close(); s.close()" "$dest\atlas-$stamp.db"
Get-ChildItem $dest -Filter "atlas-*.db" | Sort-Object LastWriteTime -Descending | Select-Object -Skip 30 | Remove-Item
```

Agendar diariamente com a conta de serviço:

```powershell
schtasks /Create /TN "ATLAS - Backup" /SC DAILY /ST 02:00 /RU "MILPLAN\svc-sami" /RP * /TR "powershell.exe -NoProfile -ExecutionPolicy Bypass -File C:\ATLAS\scripts\backup.ps1"
```

Guardar `secret.key` e `.env` **uma vez**, num cofre de senhas ou local restrito, separado
dos backups do banco (quem tem o banco + a chave consegue decifrar as credenciais).

## 17. Atualizar para uma nova versão

```powershell
Stop-Service ATLAS
# backup antes de atualizar (script do passo 16)
powershell -File C:\ATLAS\scripts\backup.ps1
# copiar a nova versão do código (mesmo robocopy do passo 4, da máquina de desenvolvimento)
cd C:\ATLAS
.\venv\Scripts\pip install -r requirements.txt
Start-Service ATLAS
```

Tabelas e colunas novas são criadas automaticamente ao iniciar (`db.create_all()` +
`atlas/db_migrations.py`). O robocopy do passo 4 não toca em `instance\`, `.env`, `logs\` nem
`exports\`.

**Licenças de software — cópia única da view do Protheus (nov/2026).** Depois de instalar a
versão em que o ATLAS passou a gerir as licenças, faça a cópia no próprio servidor (é ele que
alcança o Protheus): em Softwares > Contratados, como administrador, **Ver prévia da cópia** →
conferir as licenças como ficarão no ATLAS → **Confirmar**. Alternativa em linha de comando, com o
serviço rodando ou parado:

```powershell
cd C:\ATLAS
.\venv\Scripts\python -m flask --app run.py licencas-copiar-protheus             # prévia
.\venv\Scripts\python -m flask --app run.py licencas-copiar-protheus --aplicar --usuario seu.login
```

A cópia só pode ser feita uma vez; depois dela a view não é mais lida.

**Licenças do Microsoft 365 em Contratados (Copilot Business e Project, nov/2026).** Ao iniciar,
a migração cria `m365_product_map`, `m365_license_sync_state` e a coluna
`software_license_assignments.m365_upn`, cria o software M365 COPILOT BUSINESS (sigla `COPILO`) no
catálogo e mapeia `PROJECTPROFESSIONAL` → PROJECT PLAN 3 e `MICROSOFT_365_COPILOT_FOR_BUSINESS` →
M365 COPILOT BUSINESS (conferir em Configurações > Microsoft > "Licenças em Softwares >
Contratados"). Fazer o backup do passo 16 antes. Nada muda nas licenças até a carga inicial:
em Softwares > Contratados, com a permissão "Licenças de software", **Ver pré-visualização** →
conferir (no snapshot de 17/11/2026: PROJEC 88 licenças, 87 em uso, 1 livre; Copilot 63, 63 em
uso, 0 livres) → **Confirmar carga inicial**. Daí em diante a sincronização roda ao fim de cada
snapshot Microsoft (tarefa existente "ATLAS - Snapshot Microsoft", nenhuma tarefa nova) e no botão
**Sincronizar com Microsoft 365**. Se aparecer "Sincronização Microsoft 365 retida pelas travas"
(snapshot suspeito: SKU ausente, total zerado, queda > 30%), nada foi excluído nem liberado:
aguardar o próximo snapshot ou usar **Revisar e confirmar**. Movimentações em Registro > Licenças
(ações Liberou a licença, Alerta Microsoft 365, Sincronizou com o Microsoft 365).
O botão **Atualizar licenças agora** lê o Graph e a view de colaboradores na hora (o servidor
precisa alcançar o Protheus). A coluna Setor da lista vem da coluna `SETOR` da view configurada
em Configurações > Conexões > Protheus > "Faturamento Microsoft" (`VIEW_BI_TI_SRA`): conferir que o
SQL da view inclui `[SETOR]` (coluna nova `m365_snapshot_employees.setor`, criada ao iniciar).

## 18. Desativar a instância antiga

Depois de validar o servidor:

- parar de usar o `run.py` na máquina de desenvolvimento para operação (usar só para
  desenvolver, com uma cópia do banco — nunca apontar duas instâncias para bloqueios reais);
- desativar a tarefa agendada antiga dos mapas (passo 14);
- apagar a cópia de trabalho de `instance\sami.db`/`secret.key` da máquina pessoal, se não
  for mais necessária para desenvolvimento.

## 19. Checklist de validação

- [ ] `Get-Service ATLAS` → *Running*; após reiniciar o servidor, sobe sozinho
- [ ] De outra máquina da TI, `http://atlas.milplan.local:8080` (ou `https://...`) abre o login
- [ ] Login com um usuário individual funciona; após 30 min parado, pede login de novo
- [ ] Configurações → **Testar conexão** do Absolute e da EMC com sucesso (confirma saída
      para a internet e que o `secret.key` correto foi copiado)
- [ ] Início → **Atualizar dados** conclui; contadores batem com o painel do Absolute
- [ ] Módulo 5 mostra os despachos do mês (histórico importado); **Novo registro** grava o PDF na pasta do ano
- [ ] Tela Registro mostra o histórico migrado
- [ ] Tarefa "ATLAS - Despachos notebooks" executa com código 0 (ver log) e o Power BI lê o CSV
- [ ] `scripts\liberar_atualizacao.bat` libera o botão "Atualizar dados" antes dos 30 min
      (registro em `logs\liberar_atualizacao.log`)
- [ ] Configurações → SharePoint: **Testar conexão** lê a lista; uma resposta de teste do
      formulário aparece em Geral → pendentes (ou recusada, com o motivo) em até 5 min
- [ ] Configurações → Conexões → Comprovantes EMC: **Testar conexão** acessa a caixa
      `automation@milplan.com.br` (aplicativo com Mail.Read); **Ler comprovantes da EMC** no
      Envio à Obra registra os desktops dos comprovantes
- [ ] Configurações → Easy Inventory: token salvo, **Testar conexão** mostra computadores com número de
      série ligados a máquinas do Absolute (se não, informar o "Campo do número de série")
- [ ] Tarefa "ATLAS - Softwares" executa com código 0 (`logs\sync_softwares.log`); para rodar
      fora do horário: `Start-ScheduledTask "ATLAS - Softwares"`
- [ ] Backup gerou um arquivo em `\\fileserver\backup\ATLAS`

## 20. Problemas comuns

| Sintoma | Causa provável / solução |
|---|---|
| Serviço inicia e para em seguida | Ver `C:\ATLAS\logs\servico.log`. Comum: dependência faltando (refazer passo 5) ou porta em uso (`netstat -ano \| findstr 8080`) |
| Outras máquinas não abrem a página | Firewall (passo 12), `ATLAS_HOST=127.0.0.1` sem IIS na frente, ou DNS ainda não criado |
| "Testar conexão" falha com erro de decifrar / credenciais vazias | `secret.key` não é o mesmo par do `sami.db` — copiar o arquivo certo ou recadastrar as credenciais |
| EMC responde 403 | Proxy/firewall de saída bloqueando, ou WAF da EMC (ver README, "Sobre a API da EMC") |
| Todos são deslogados de repente | O serviço reiniciou (queda ou `Restart-Service`) — comportamento esperado |
| Módulo 5 vazio / "pasta não encontrada" | `ATLAS_MAPAS_DIR` errado, sem permissão para `svc-sami`, ou arquivos "somente online" do OneDrive (passo 10) |
| `database is locked` | Algo abrindo o `sami.db` por fora (antivírus, OneDrive, visualizador de SQLite) — excluir `C:\ATLAS\instance` da varredura em tempo real e não sincronizar a pasta |
| Login sempre volta para a tela de login | `ATLAS_FLASK_SECRET_KEY` mudando, ou mais de um processo servindo o ATLAS — usar só o serviço do passo 11 |
