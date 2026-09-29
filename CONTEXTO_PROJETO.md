# SAMI — Contexto do projeto (documento de continuidade)

> **Para quem está pegando esta conversa pela primeira vez**: este documento existe para que
> você (outra instância do Claude, em uma conversa nova) consiga continuar o trabalho no SAMI
> sem precisar re-perguntar nada que já foi decidido, nem re-descobrir bugs que já foram
> encontrados e corrigidos. Leia este arquivo inteiro antes de mexer em qualquer coisa.
> Ele é complementar ao [`v1.0/README.md`](v1.0/README.md) (referência técnica, mais granular,
> atualizada a cada mudança) — este arquivo aqui conta a *história* e o *porquê*.
>
> Última atualização: 2026-09-29, depois do commit `cec60c5`.

---

## 1. O que é o SAMI

**SAMI = Sistema de Auditoria de Máquinas e Infraestrutura** (renomeado de "SAM — Sistema de
Auditoria de Máquinas"; ver seção 6 sobre a renomeação).

Aplicativo web interno da MILPLAN ENGENHARIA para o time de TI auditar o parque de
notebooks/desktops da empresa e, quando necessário, **bloquear remotamente** máquinas fora de
conformidade (furto, nomenclatura errada, sistema operacional obsoleto, etc.), sempre com
confirmação manual explícita do analista — nunca automático.

O documento de especificação original está em
[`Documentação/Abertura de Projeto - SAMI.docx`](Documentação/Abertura%20de%20Projeto%20-%20SAMI.docx)
(e o `.pdf` correspondente). **Atenção**: só os *nomes dos arquivos* foram atualizados de SAM
para SAMI — o *conteúdo* do `.docx` ainda fala "SAM" e não reflete nada do que foi construído
depois da especificação inicial (EMC, Módulo 4, Registro, etc.). Isso ficou pendente — ver
seção 8.

O SAMI cruza dados de duas fontes externas:
- **Absolute** (Absolute Secure Endpoint): gestão de dispositivos via API — nome da máquina,
  número de série, usuário logado, sistema operacional, e as ações de bloquear/desbloquear.
- **EMC**: fornecedor que loca os equipamentos para a MILPLAN. API própria ("Itens Contrato")
  que informa qual contrato/filial cada máquina (por número de série) pertence.
- **Protheus** (ERP): planejado, **ainda não implementado** — vai fornecer patrimônio/
  colaborador responsável via view de banco SQL Server. Ver seção 8.

**Usuário principal**: Luis Kara (ramon.simoes@milplan.com.br não é o usuário — atenção: o
e-mail de contexto do sistema é de outra pessoa; quem conduziu todo o desenvolvimento e testa o
sistema é o Luis Kara, `luis.kara` no Windows). Ele testa com dados reais de produção (a conta
Absolute e EMC configuradas são as de verdade, não sandbox).

---

## 2. Onde tudo está (caminhos, ambiente)

```
C:\Users\luis.kara\OneDrive - MILPLAN ENGENHARIA S.A\CET - 08 - TI\SAMI\   <- raiz do projeto
├── .claude\launch.json          # config do preview do Claude Code (nome "sami-dev")
├── CONTEXTO_PROJETO.md          # este arquivo
├── Documentação\
│   ├── Abertura de Projeto - SAMI.docx   # especificação original (conteúdo NÃO atualizado)
│   └── Abertura de Projeto - SAMI.pdf
└── v1.0\                        # a aplicação em si
    ├── .claude\launch.json      # idem, paths relativos a v1.0/
    ├── .gitignore
    ├── README.md                # referência técnica detalhada, mantida a cada mudança
    ├── requirements.txt
    ├── run.py                   # entrypoint: `from sami import create_app`
    ├── instance\
    │   ├── sami.db               # SQLite com os DADOS REAIS de produção — NÃO apagar
    │   └── secret.key            # chave Fernet — sem ela, credenciais salvas viram lixo
    ├── venv\                    # venv Python 3.14.6 (local a este caminho — ver seção 6.5)
    └── sami\                    # pacote Python da aplicação (blueprints, models, etc.)
```

- **Pasta é sincronizada via OneDrive.** Isso já causou um travamento real ao tentar renomear
  a pasta raiz (ver seção 6.4) — o OneDrive/Explorer/outros processos podem segurar handles
  abertos na pasta.
- **Repositório git**: inicializado na raiz (`SAMI/`, não em `v1.0/`) em 2026-09-23, *antes*
  disso o projeto não tinha controle de versão nenhum. Histórico completo dos commits está
  todo neste git — para entender qualquer decisão passada, `git log -p` é a fonte mais
  confiável, mais confiável que a memória de uma conversa anterior.
- **Ambiente de execução**: o usuário roda o servidor Flask manualmente, no terminal dele
  (`venv\Scripts\python.exe run.py`), **fora do controle do Claude Code**. Isso é importante:
  quando o Claude tenta usar `preview_start`, frequentemente a porta 5000 já está ocupada pelo
  processo do próprio usuário — nesse caso, usar `navigate` direto para `http://localhost:5000`
  em vez de tentar subir um novo servidor.

---

## 3. Stack técnica e decisões de arquitetura

- **Python 3.14** + **Flask 3.0.3** + **Flask-SQLAlchemy** + **Flask-Login** + **SQLite**.
  Escolhido explicitamente pelo usuário (via pergunta direta) em vez de .NET, por ser mais
  leve para desenvolver módulo a módulo.
- **cryptography (Fernet)** para cifrar credenciais em repouso (`sami/security.py`) — chave
  gerada automaticamente em `instance/secret.key` no primeiro uso.
- **Sem Alembic** — migrações de schema são feitas à mão em `sami/db_migrations.py`
  (`ALTER TABLE` idempotente, roda a cada `create_app()`). Motivo: o banco já tinha dados
  reais desde muito cedo, e `db.create_all()` não altera tabelas existentes, só cria as que
  faltam. Se a lista de migrações crescer muito, vale migrar para Alembic de verdade.
- **Sem servidor WSGI de produção ainda** — hoje roda com `app.run(debug=True)`, que é só para
  desenvolvimento. Isso foi discutido (recomendação: Waitress, por ser Windows Server) mas
  **não foi implementado**, foi só uma resposta consultiva. Ver seção 8.
- **Padrão de "cache local com upsert + poda"**: tanto os dispositivos do Absolute quanto os
  itens de contrato da EMC são baixados via API e guardados em tabelas locais (`devices`,
  `emc_contract_items`), atualizados por um botão "Atualizar dados" (limite de 1x a cada 30
  min, regra de negócio da especificação original). Esse padrão apanhou um bug sério (ver
  seção 7.5) e hoje faz upsert **e poda** (remove do cache o que a fonte não retornou mais).

### 3.1 Módulos Python compartilhados (não specíficos de uma tela)

Esses arquivos existem para não duplicar lógica entre módulos — qualquer módulo novo
(Módulo 2, Módulo 3, etc.) deve reaproveitá-los em vez de reescrever:

| Arquivo | Para que serve |
|---|---|
| `sami/absolute_client.py` | Cliente HTTP do Absolute — assinatura JWS, paginação, freeze/remove-freeze |
| `sami/emc_client.py` | Cliente HTTP da EMC — token + listagem de itens de contrato |
| `sami/emc_lookup.py` | Cruzamento Absolute↔EMC por número de série (últimos 8 dígitos) |
| `sami/data_sync.py` | `sync_all()` — sincroniza Absolute + EMC nos caches locais, com poda |
| `sami/block_actions.py` | `freeze_devices()` / `remove_freeze()` — chama a API + grava `audit_log` |
| `sami/table_filters.py` | Filtro de texto por coluna via querystring (`?f_<coluna>=...`) |
| `sami/db_migrations.py` | Migrações leves de schema (`ALTER TABLE`) |
| `sami/security.py` | Cifra/decifra segredos (Fernet) |

---

## 4. O que já foi construído (funcionalidades, em ordem cronológica)

### 4.1 Base do sistema
- Login próprio do SAMI (usuário/senha, `Flask-Login`), sem integração com AD.
  - Usuário de teste atual: `admin` / `TrocarSenha123!` — **é um valor de desenvolvimento,
    deveria ser trocado antes de qualquer uso real fora do ambiente do Luis Kara.**
  - Tela de alterar senha existe (`/senha`).
- Tela **Configurações**, com três blocos de credenciais, todos cifrados em repouso:
  - **Absolute**: região (define qual `api_host` usar), Token ID, Secret Key (HS256), data de
    validade (informativa). Botão "Testar conexão". Botão **"Inconsistências contratuais"**
    (ver 4.5).
  - **Protheus**: servidor, banco, usuário, senha — **campos existem mas nada os usa ainda**
    (pré-requisito dos Módulos 2/3, nunca implementados).
  - **EMC**: CNPJ, Chave API. Botão "Testar conexão".
  - **Filiais x número de contrato (EMC)**: tabela de-para que o analista mantém manualmente
    (a EMC só conhece "número de contrato", a empresa usa nomenclatura própria de filial, ex.
    "M.450"). Hoje tem 11 mapeamentos cadastrados.

### 4.2 Módulo 1 — Computer Name
Primeiro módulo de auditoria implementado. Compara `deviceName` do Absolute contra o padrão
esperado `EMC` + número de patrimônio.

- **Regra de nomenclatura** (`sami/blueprints/modulo1.py`, `NAME_PATTERN`):
  `^EMC-?\d+$` — aceita `EMC81577` **e** `EMC-81577` (hífen opcional). *Isso foi alterado
  recentemente* (commit `cec60c5`) — originalmente era só `^EMC\d+$` sem hífen. O usuário pediu
  a mudança depois de eu simular o impacto (185 → 162 inconformidades).
- Botão **"Atualizar dados"**: chama `sync_all()` (Absolute + EMC juntos), limitado a 1x/30min.
- Lista as máquinas fora do padrão, com colunas: Nome, Número de série, Usuário logado,
  Filial, Patrimônio, Última ação. (A coluna "Status do agente" **foi removida** a pedido do
  usuário quando o Módulo 4 foi criado — ver 4.3).
- **Só mostra máquinas com agente ativo no Absolute** (`agentStatus == "A"`) — ver 4.6.
- Seleção de máquinas → dois botões no mesmo formulário (`formaction`): **"Bloquear máquinas
  selecionadas"** e **"Retirar bloqueio"** → tela de confirmação explícita compartilhada
  (`templates/confirmar_acao.html`) → chamada real à API do Absolute via `block_actions.py`.
- Cada ação grava uma linha em `audit_log` (módulo, ação, dispositivo, analista, status,
  `requestUid`, erro). Falha marca a máquina com selo "Falha — repetir" na listagem.
- Filtro de texto por coluna (nome, série, usuário, filial, patrimônio, última ação) via
  querystring.
- Exportação CSV.

### 4.3 Módulo 4 — Windows 10
Segundo módulo. Objetivo de negócio: forçar a migração de Windows 10 (fim de suporte da
Microsoft) para Windows 11.

- Mesma estrutura inteira do Módulo 1 (sync, seleção, bloqueio/desbloqueio, confirmação, audit
  log, filtros, CSV) — só muda o critério de listagem e a coluna extra.
- Filtra dispositivos cujo `operatingSystem.name` contém "windows 10"
  (`sami/blueprints/modulo4.py::_is_windows10`).
  - **Achado técnico importante, validado com dados reais**: Windows 10 e 11 compartilham a
    mesma numeração de kernel (`10.0.x`), mas o Absolute **diferencia corretamente por nome**
    (`"Microsoft Windows 10 Pro"` vs `"...11 Pro"`) — não precisou inferir pelo número de
    build.
  - `operatingSystem` só existe no cache a partir da sincronização feita **depois** dessa
    funcionalidade existir — isso já foi resolvido (rodei um sync completo na época), mas é
    bom saber que dispositivos nunca mais sincronizados ficam com `os_name` vazio.
- Troca a coluna "Status do agente" (que existia no Módulo 1 originalmente) por **"S.O."**.
- Também só mostra máquinas com agente ativo (ver 4.6).

### 4.4 Ação "Retirar bloqueio" (desbloqueio) — em todos os módulos
Adicionada depois dos dois módulos já existirem, para cobrir a regra de negócio de que
bloqueio/desbloqueio são sempre ações manuais e simétricas.

- `sami/block_actions.py` centraliza `freeze_devices()` e `remove_freeze()` — ambos chamam a
  API do Absolute e gravam `audit_log`, para não duplicar essa lógica sensível em cada módulo.
- Tela de confirmação compartilhada (`confirmar_acao.html`) entre bloqueio e desbloqueio, nos
  dois módulos — parametrizada por `acao`, `mostrar_mensagem`, `form_action`, `voltar_url`.
- **Bug real encontrado e corrigido aqui**: a resposta de sucesso do `remove-freeze` do
  Absolute (HTTP 202) normalmente **não** traz `data.requestUid` no corpo (diferente do
  `freeze`, que traz). A primeira versão do código usava a presença de `requestUid` para
  decidir se a ação deu certo — um desbloqueio real, confirmado como sucesso no `audit_log`,
  aparecia com a mensagem em **vermelho** (falha) na tela. Corrigido para retornar um `bool`
  de sucesso explícito em vez de inferir pelo `requestUid`. Testado contra a API real nos dois
  sentidos (bloqueio e desbloqueio).

### 4.5 Botão "Inconsistências contratuais" (Configurações → Absolute)
Não é uma tela, só um botão que gera CSV: máquinas que existem no Absolute mas **não têm
nenhum item de contrato correspondente na EMC** (cruzamento por número de série).

- Colunas do CSV: número de série, nome da máquina, último usuário logado, data/hora do
  último login/sincronização do agente (`lastConnectedDateTimeUtc` → novo campo
  `devices.last_connected_at`, adicionado via migração leve nessa época).
- Também só considera máquinas com agente ativo (ver 4.6).
- Contagem no momento da escrita deste documento: **9 máquinas** sem contrato correspondente
  (esse número muda a cada sync — não é fixo, é só o estado observado).

### 4.6 Filtro "agente ativo" em todas as telas de listagem
Pedido do usuário: "em todas as telas do SAMI, exiba apenas as máquinas que estiverem com o
agente ativo no Absolute".

- `Device.active_query()` (classmethod em `sami/models.py`) — filtra
  `agent_status == Device.AGENT_STATUS_ACTIVE` (`"A"`). Os únicos dois valores observados nos
  dados reais são `"A"` (ativo) e `"D"` (desativado).
- Aplicado em: Módulo 1, Módulo 4, CSV de Inconsistências contratuais.
- **Decisão consciente de NÃO aplicar na tela Registro**: Registro é um log histórico — um
  agente desativado depois da ação não deve apagar o registro dela do histórico de auditoria.
  Isso foi documentado explicitamente no README para não ser "corrigido" por engano depois.
- Nota visível nas telas: "Mostra apenas máquinas com o agente ativo no Absolute."

### 4.7 Tela Registro
Histórico consolidado de bloqueios/desbloqueios de **todos** os módulos, lendo direto de
`audit_log` (`sami/blueprints/registro.py`).

- Mesmas colunas/filtros de texto dos módulos (nome, série, usuário, filial, patrimônio) —
  calculados a partir do **número de série gravado no próprio log**, não do cache atual do
  dispositivo, para refletir o estado real no momento da ação (mesmo que a máquina tenha sido
  renomeada ou trocado de contrato depois).
- Filtros extras: módulo de origem, ação, status, analista, **filtro por período** (data
  de/até) — pedido explícito do usuário.
- Exportação CSV que respeita os filtros ativos.
- `MAX_ROWS = 5000`: trava de segurança porque não existe rotina de retenção/expurgo ainda
  (prevista na especificação original, nunca implementada — ver seção 8).

### 4.8 Menu do cabeçalho reorganizado
Pedido explícito: só **Início · Módulos (dropdown) · Registro · Configurações**.

- Dropdown "Módulos" (`sami/static/js/nav.js`, CSS em `style.css`) lista os 4 módulos —
  Módulo 1 e 4 clicáveis, Módulo 2 e 3 aparecem desabilitados com "(em breve)" (mesmo padrão
  que já existia na tela Início).
- Nomes dos módulos renomeados nessa mesma leva de mudanças:
  - Módulo 1 → **Computer Name** (era "Nomenclatura")
  - Módulo 2 → **User Login** (planejado, nunca implementado)
  - Módulo 3 → **Active Register** (planejado, nunca implementado)
  - Módulo 4 → **Windows 10** (não mudou)
  - **Importante**: só o nome de exibição mudou. Os identificadores internos (blueprint
    `modulo1`, `modulo4`, URLs `/modulo1/`, `/modulo4/`, valor `module` no `audit_log`)
    continuam os mesmos — não precisa (nem deve) trocar isso no código.

---

## 5. Modelo de dados (SQLite, `instance/sami.db`)

Todas as classes em `sami/models.py`. Resumo (nem todo campo está listado, só os relevantes):

| Tabela | Papel |
|---|---|
| `users` | Login do SAMI (username, password_hash) |
| `absolute_credential` | Credenciais do Absolute (linha única, id=1) — region, token_id, secret_key_encrypted, expires_at |
| `protheus_credential` | Credenciais do Protheus (linha única, id=1) — **configurada mas não usada** |
| `emc_credential` | Credenciais da EMC (linha única, id=1) — cnpj, api_key_encrypted |
| `emc_contract_branch` | De-para número de contrato EMC → nome da filial (mantido manualmente) |
| `devices` | Cache local dos dispositivos do Absolute — device_uid (PK), esn, device_name, serial_number, current_username, agent_status, device_status, os_name, os_build, last_connected_at, last_synced_at |
| `emc_contract_items` | Cache local dos itens de contrato da EMC — serie (PK), serial_key (últimos 8 dígitos), numero_contrato, imobilizado, modelo, valor, data_inicio, cnpj, last_synced_at |
| `sync_state` | Data/hora da última sincronização por fonte ("absolute" / "emc") + contagem |
| `audit_log` | Log de bloqueio/desbloqueio — module, action ("freeze"/"remove-freeze"), device_uid, device_name, serial_number, performed_by, status ("success"/"failed"), absolute_request_uid, error_message, created_at |

**Chave de conciliação entre Absolute e EMC**: número de série, considerando sempre os
**últimos 8 dígitos** (`sami/emc_lookup.py::normalize_serial_key`). Validado com dados reais:
841 de 861 dispositivos batiam por essa chave (97,7%) quando a integração EMC foi testada pela
primeira vez.

---

## 6. Histórico de descobertas e bugs reais (fonte da verdade — não redescobrir isso)

Esta seção é a mais importante para evitar retrabalho. Cada um destes foi um problema real,
encontrado testando contra as APIs de produção (não hipotético).

### 6.1 Absolute: `deviceStatus` é objeto aninhado, não string
`deviceStatus` só vem preenchido (como objeto `{type, reported, emailContacts}`) quando o
dispositivo está reportado como MISSING/STOLEN. A primeira versão do código tratava como
string simples, causando erro de bind do SQLite. Corrigido em `data_sync.py` extraindo
`device_status.get("type")`.

### 6.2 Absolute: autenticação é JWS (JSON Web Signature), não OAuth2 comum
Toda chamada é um único `POST {api_host}/jws/validate` — método, uri, query-string e payload
reais ficam **assinados dentro do corpo** (um JWS HS256 compacto), não na URL/verbo HTTP real.
Implementado em `sami/absolute_client.py::_build_jws`. A documentação original em PDF fornecida
(362 páginas) era texto vetorizado sem camada selecionável — inviável de OCR local; a
implementação foi construída a partir da documentação pública idêntica em
`https://api.absolute.com/api-doc/doc.html` e do OpenAPI spec baixado de lá.

### 6.3 EMC: WAF (Sucuri) bloqueia bibliotecas HTTP automatizadas
O domínio `integracao.api.emc.com.br` fica atrás de um WAF que bloqueia com `HTTP 403`
(`Block ID: BNP005`, "Bad bot access attempt") qualquer requisição cujo `User-Agent`
identifique uma lib tipo `python-requests` — **mesmo com credenciais válidas**, antes da EMC
avaliar CNPJ/chave. A causa só ficou clara inspecionando o corpo da resposta (era HTML do
Sucuri, não JSON de erro da EMC). Corrigido em `sami/emc_client.py` enviando sempre um
`User-Agent`/`Accept` de navegador comum (`BROWSER_HEADERS`).

### 6.4 Renomeação SAM → SAMI: pasta raiz travada pelo OneDrive/outros processos
Ao renomear a pasta raiz de `SAM` para `SAMI` (dentro do OneDrive), o `mv`/`Rename-Item` falhou
com "Device or resource busy" / "item está em uso" mesmo depois de sair da pasta no terminal.
Não era o processo Python do usuário (ele não estava rodando no momento). Causa provável:
OneDrive Sync Service e/ou outras sessões/janelas com a pasta aberta. **Resolução**: a
renomeação acabou acontecendo (não ficou claro exatamente como/quando — a conversa foi
retomada em uma sessão nova já com o caminho `SAMI` funcionando). Lição para o futuro: ao
renomear pastas sincronizadas pelo OneDrive, esperar sync terminar e fechar Explorer/outros
terminais antes de tentar.

**Efeito colateral da renomeação de pasta**: os executáveis do `venv` (ex.: `pip.exe`) têm o
caminho absoluto antigo gravado no shebang. Depois de mover a pasta, `pip.exe` parava de
funcionar até rodar `python -m pip install --force-reinstall --no-deps pip flask` (ou
equivalente) para regenerar os launchers com o novo caminho. `python.exe run.py` direto
continuava funcionando (não depende do shebang).

### 6.5 Cache "fantasma": upsert sem poda (bug mais recente, corrigido em `83557a3`)
**O bug que o usuário reportou com prints do console do Absolute** (mostrando que o número de
série `651LYL3` não existe mais lá, mas aparecia no SAMI).

- **Causa raiz**: `sync_absolute()` e `sync_emc()` (em `data_sync.py`) só faziam *upsert* —
  inseriam ou atualizavam dispositivos/itens vindos da API, mas **nunca removiam** do cache
  local algo que a API parou de retornar (máquina desenrolada/excluída do Absolute, contrato
  encerrado na EMC). Uma vez que uma máquina entrava no cache, ficava lá para sempre.
- **Correção**: depois do laço de upsert, cada função agora deleta do cache tudo cujo
  identificador não esteve no conjunto retornado nessa sincronização
  (`Device.query.filter(Device.device_uid.notin_(seen_uids)).delete(...)` e o equivalente para
  `EmcContractItem.serie`).
- **Salvaguarda**: se a API retornar uma lista **vazia**, a poda é pulada — isso evita que uma
  falha temporária/anomalia da API (que ainda retorna HTTP 200 mas com corpo vazio) apague o
  cache inteiro.
- A mensagem de sucesso do "Atualizar dados" agora informa quantos registros foram removidos,
  quando houver (`SyncResult.absolute_removed` / `emc_removed`).
- **Validado com dados reais**: primeira execução depois da correção removeu 22 dispositivos
  fantasmas do Absolute (869 → 847) e 2 itens obsoletos da EMC (1480 → 1478). Confirmado que
  `651LYL3` (e o Módulo 4, que lê da mesma tabela `devices`) refletiram a correção
  corretamente (Módulo 4 caiu de 112 para 111 máquinas Windows 10 — uma das fantasmas era
  Win10).

---

## 7. Convenções e coisas para manter ao criar código novo (Módulo 2, 3, etc.)

Se for implementar o Módulo 2 (User Login) ou Módulo 3 (Active Register), ou qualquer coisa
nova que liste máquinas, **siga o padrão já estabelecido**:

1. Reaproveite `sami/data_sync.py::sync_all`, `sami/emc_lookup.py`, `sami/table_filters.py`,
   `sami/block_actions.py` e `Device.active_query()` — não duplique essa lógica.
2. Use `templates/confirmar_acao.html` para a tela de confirmação de bloqueio/desbloqueio
   (parametrizada, já serve qualquer módulo).
3. Grave em `audit_log` com `module` = o identificador interno do módulo (ex.: `"modulo2"`),
   usando `block_actions.freeze_devices()`/`remove_freeze()`.
4. Filtro de texto por coluna via `table_filters.py`, seguindo o mesmo padrão de querystring
   (`?f_<coluna>=...`).
5. Colunas Filial/Patrimônio (quando fizer sentido) via `emc_lookup.build_emc_info_by_serial()`.
6. Toda listagem de máquinas deve usar `Device.active_query()`, não `Device.query` direto.
7. Se adicionar coluna nova em model existente, adicionar em `sami/db_migrations.py::_COLUMNS`
   (não dá para só editar o model — o SQLite já tem dados reais e `create_all()` não altera
   tabela existente).
8. Nomenclatura de exibição usa o nome "bonito" do módulo (ex. "User Login"), mas
   identificadores internos (blueprint name, url_prefix, `module` no audit_log) usam
   `moduloN` — não misture os dois.

---

## 8. Pendências conhecidas (nada disso foi feito ainda)

1. **Módulo 2 — User Login** e **Módulo 3 — Active Register**: nunca implementados. Dependem
   da leitura da view do Protheus.
2. **Integração com Protheus** (`pyodbc`): campos de credencial existem na tela Configurações,
   mas nada lê o banco de fato. É pré-requisito dos Módulos 2 e 3. Há uma amostra de CSV da
   view do Protheus que foi usada só para entender as colunas no início do projeto (colunas:
   `RA_ADMISSA, RA_DEMISSA, RA_DESFUNM, RA_FILIAL, RA_MAT, RA_NOMECMP, RA_SITFOLH, SITFOLHA,
   Situação, ZZ4_DESCPT, ZZ4_DTFIM, ZZ4_DTINI, ZZ4_NUMPAT, ZZ4_NUMSER`).
3. **"Máquina ainda contratada" como critério de auditoria**: hoje só a coluna Filial é
   exibida; a EMC não documenta um campo explícito de status ativo/inativo do contrato — a
   suposição de trabalho é que a ausência do item na resposta de `itenscontrato` (e portanto no
   cache local, já que agora há poda) indica que o contrato não está mais ativo. Isso nunca foi
   confirmado formalmente com a EMC, nem virou coluna/filtro em nenhum módulo.
4. **Retenção/expurgo de logs**: a especificação original pede reter `audit_log` por um período
   (ex. 1 ano) e depois expurgar. A tela Registro existe, mas não há job de expurgo — hoje só
   existe uma trava de leitura (`MAX_ROWS = 5000` em `registro.py`) para não carregar tudo na
   memória.
5. **Deploy em servidor WSGI de produção**: discutido (recomendação foi Waitress, por rodar em
   Windows Server, mais NSSM para registrar como serviço do Windows, e IIS/Nginx como proxy
   reverso HTTPS na frente) — **nada disso foi implementado**, ficou só na conversa.
6. **Conteúdo do documento de especificação**: `Documentação/Abertura de Projeto - SAMI.docx`
   teve só o nome do arquivo atualizado. O texto interno ainda fala "SAM" e não menciona EMC,
   Módulo 4, Registro, Inconsistências contratuais, etc. — nunca foi pedido para atualizar o
   conteúdo, só ofereci e o usuário não confirmou ainda.
7. **Renomear a variável de ambiente `SAM_FLASK_SECRET_KEY` → `SAMI_FLASK_SECRET_KEY`** no
   ambiente real de produção, se/quando existir um (hoje só existe o ambiente de
   desenvolvimento do próprio usuário).

---

## 9. Como rodar localmente (resumo — detalhes no README)

```bash
cd "C:\Users\luis.kara\OneDrive - MILPLAN ENGENHARIA S.A\CET - 08 - TI\SAMI\v1.0"
venv\Scripts\python.exe run.py
```

Acesse `http://localhost:5000`. Login: `admin` / `TrocarSenha123!` (trocar antes de expor a
qualquer pessoa além do Luis Kara).

**Se o `pip`/`flask` do venv derem erro de caminho não encontrado** (por exemplo depois de a
pasta ter sido movida/renomeada), regenere os launchers:
```bash
venv\Scripts\python.exe -m pip install --force-reinstall --no-deps pip flask
```
`python.exe run.py` direto não tem esse problema.

**Antes de rodar qualquer operação destrutiva** (`git reset --hard`, apagar `instance/`, etc.):
lembre que `instance/sami.db` tem dados reais de produção (centenas de dispositivos, mapeamento
de filiais, histórico de auditoria) e `instance/secret.key` é insubstituível — sem ela, os
segredos cifrados no banco (Absolute Secret Key, senha do Protheus, EMC API Key) ficam
permanentemente ilegíveis.
