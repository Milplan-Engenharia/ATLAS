# ATLAS — Contexto do projeto (documento de continuidade)

> **Renomeação (nov/2026): SAMI → ATLAS** (Auditoria de TI, Licenças, Ativos e Segurança).
> O código atual está em [`ATLAS/`](ATLAS/README.md): pacote Python `atlas/`, banco `instance/sami.db` (nome mantido),
> variáveis `ATLAS_*`, serviço `ATLAS` em `C:\ATLAS`, tarefas `ATLAS - *`, regra de firewall `ATLAS-HTTP`.
> As pastas `v1.0/` e `v1.2/` são o histórico do SAMI e **não são mais alteradas** — os caminhos
> `v1.2/...` citados abaixo existem em `ATLAS/` com `sami` trocado por `atlas`. O instalador do ATLAS
> migra um servidor com o SAMI (ver `ATLAS/DEPLOY.md`, "Migração do SAMI para o ATLAS") e mantém
> `C:\SAMI` como histórico. Mantidos com o nome antigo: a pasta do projeto (`SAMI`), a conta de
> serviço `svc-sami`/`svc.sami` e o documento `Documentação/Abertura de Projeto - SAMI`.

> **Para quem está pegando esta conversa pela primeira vez**: este documento existe para que
> você (outra instância do Claude, em uma conversa nova) consiga continuar o trabalho no ATLAS
> sem precisar re-perguntar nada que já foi decidido, nem re-descobrir bugs que já foram
> encontrados e corrigidos. Leia este arquivo inteiro antes de mexer em qualquer coisa.
> Ele é complementar ao [`v1.2/README.md`](v1.2/README.md) (referência técnica, mais granular,
> atualizada a cada mudança) — este arquivo aqui conta a *história* e o *porquê*.
>
> Última atualização: 2026-10-03 — **v1.2**: interface refeita com o template AdminLTE 4
> (seção 4.13). A versão oficial passou a ser a pasta `v1.2\`; `v1.0\` ficou como versão
> anterior, ainda utilizável.

---

## 1. O que é o ATLAS

**ATLAS = Auditoria de TI, Licenças, Ativos e Segurança** (renomeado de "SAM — Sistema de
Auditoria de Máquinas"; ver seção 6 sobre a renomeação).

Aplicativo web interno da MILPLAN ENGENHARIA para o time de TI auditar o parque de
notebooks/desktops da empresa e, quando necessário, **bloquear remotamente** máquinas fora de
conformidade (furto, nomenclatura errada, sistema operacional obsoleto, etc.), sempre com
confirmação manual explícita do analista — nunca automático.

O documento de especificação original está em
[`Documentação/Abertura de Projeto - SAMI.docx`](Documentação/Abertura%20de%20Projeto%20-%20SAMI.docx)
(e o `.pdf` correspondente). **Atenção**: só os *nomes dos arquivos* foram atualizados de SAM
para ATLAS — o *conteúdo* do `.docx` ainda fala "SAM" e não reflete nada do que foi construído
depois da especificação inicial (EMC, Módulo 4, Registro, etc.). Isso ficou pendente — ver
seção 8.

O ATLAS cruza dados de duas fontes externas:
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
├── AdminLTE-4.10.0\             # template original baixado (só referência; fora do código)
├── v1.0\                        # versão ANTERIOR (layout antigo) — mantida utilizável, com o
│                                 #   próprio instance\ congelado no dia da troca (2026-10-03)
└── v1.2\                        # versão OFICIAL atual (layout AdminLTE) — estrutura abaixo
    ├── .claude\launch.json      # idem, paths relativos à pasta da versão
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
| `sami/table_filters.py` | Filtros por coluna via querystring (`?f_<coluna>=...`): texto ou opções (caixas de marcar) |
| `sami/timezone.py` | Horário de Brasília: filtro Jinja `brt`, conversões UTC → Brasília, data de arquivo |
| `sami/sync_ui.py` | Botão "Atualizar dados": intervalo mínimo entre sincronizações + mensagens de resultado |
| `sami/catalog.py` | Catálogo de categorias (PC Lock, Rede, Telefonia) e módulos — menu, Início, rótulos do Registro |
| `sami/mapas_movimentacao.py` | Leitura dos mapas de movimentação (.xls) — patrimônios da coluna C (Módulo 5 e script) |
| `sami/db_migrations.py` | Migrações leves de schema (`ALTER TABLE`) |
| `sami/security.py` | Cifra/decifra segredos (Fernet) |

---

## 4. O que já foi construído (funcionalidades, em ordem cronológica)

### 4.1 Base do sistema
- Login próprio do ATLAS (usuário/senha, `Flask-Login`), sem integração com AD.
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
Pedido do usuário: "em todas as telas do ATLAS, exiba apenas as máquinas que estiverem com o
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
  - **Substituído pela seção 4.10** (menu "Módulos" virou "Ferramentas").

### 4.9 Script de despachos + Módulo 5 — Envio à Obra
Pedido em duas etapas no mesmo dia (2026-09-29):

1. **Script para o Power BI** (`v1.0/scripts/despachos_notebooks.py` + `.bat`): lê os mapas
   de movimentação de equipamento da logística (`.xls` legado/BIFF, lidos com `xlrd`) na
   biblioteca SharePoint `MAPA EQUIPAMENTOS SUP`, pega os patrimônios da coluna C dos mapas
   com "Notebook" no nome modificados desde 01/2026, cruza com a EMC e gera
   `exports/despachos_notebooks.csv`. Pedidos do usuário: série só com os **últimos 8
   dígitos**; "Erro" quando o patrimônio não existe na EMC; data = data de modificação do
   arquivo; preparado para Agendador de Tarefas (log em `logs/`, novas tentativas, código de
   saída) — a tarefa agendada **não foi criada**, só o comando foi passado ao usuário.
   Achado real nos mapas: células "compostas" são quase sempre `patrimônio / série`
   (`195939 / PE0FLW90`, `154396 (HYG36V3)`), não dois patrimônios; a regra é "sequência só
   de dígitos = patrimônio, com letras = série escrita à mão".
2. **Módulo 5** — objetivo: máquina enviada à obra fica bloqueada até a TI da sede liberar.
   Por pedido explícito ("manter o padrão"), os dados do CSV viraram tabela no `sami.db`
   (`dispatch_items`), e o script passou a ser só um invólucro do mesmo sync do app
   (`sync_emc` + `sync_despachos` + exportação). A tela abre num calendário (dia =
   data de modificação do mapa); escolhido o dia, mesmas colunas/regras do Módulo 1.
   Patrimônios do dia sem máquina bloqueável aparecem numa tabela separada com o motivo.
   Validado com dados reais: 333 patrimônios de 158 mapas, 45 fora da EMC (quase todos
   devolução); no dia mais cheio (20/08/2026) 20 de 22 patrimônios casaram com máquina
   ativa no Absolute.

### 4.10 Menu "Ferramentas" e tela Início por categorias
"Módulos" virou **Ferramentas**, com categorias **PC Lock** (Módulos 1–5), **Rede** e
**Telefonia** (as duas últimas sem módulos → "Em desenvolvimento"). Tudo sai de
`sami/catalog.py` — menu, cartões da tela Início e `MODULE_LABELS` do Registro. A tela
Início ganhou também o status da EMC e dos mapas de movimentação, cartões de categoria
recolhíveis (estado por navegador, `localStorage`) e um botão **Atualizar dados** no cartão
"Status das integrações" (Absolute + EMC + mapas, mesmo intervalo mínimo de 30 min).
A lógica do botão (intervalo + mensagens) está em `sami/sync_ui.py`, usada pela tela Início
e por todos os módulos (1, 4 e 5).

### 4.11 Login obrigatório ao reabrir
Reclamação do usuário: o ATLAS "logava sozinho" ao ser reaberto. Causa: cookie de sessão sem
expiração no servidor + `SECRET_KEY` fixa + navegador que restaura sessões/roda em segundo
plano. Correção: sessão com expiração por inatividade (30 min, renovada a cada requisição),
amarrada a um `BOOT_ID` por início do servidor, `Cache-Control: no-store`. Consequência
conhecida: em desenvolvimento (`debug=True`), cada auto-reload pede login de novo.

### 4.12 Filtros por opção
Pedido: filtros com opções pré-definidas devem ser marcados, não digitados (ex.: Módulo no
Registro). Filial, Última ação, S.O. (Módulo 4), Módulo/Ação/Status/Analista (Registro)
viraram caixas de marcar com múltipla seleção; nome/série/usuário/patrimônio continuam
texto. Armadilha corrigida junto: o link "Exportar CSV" do Registro usava
`**request.args`, que perde parâmetros repetidos.

### 4.13 v1.2 — interface AdminLTE 4 (2026-10-03)
Pedido: testar o template AdminLTE 4.10 (pasta `AdminLTE-4.10.0\`) sem afetar o ATLAS em uso.
Feito primeiro como protótipo dentro da v1.0 (`v1.0\serve_prototipo.py`, porta 8081, banco de
cópia em `v1.0\instance\prototipo\`, bloqueios desativados, templates em
`v1.0\sami\templates_adminlte\`) e, aprovado, promovido a versão oficial na pasta `v1.2\`.
- Não dava para só trocar o CSS: os templates antigos usam classes com os mesmos nomes do
  Bootstrap (`btn`, `card`, `badge`...) com outro significado — todas as telas foram reescritas.
- Tudo servido localmente (`sami/static/adminlte/`, incluindo Bootstrap JS, Bootstrap Icons,
  OverlayScrollbars e a fonte, baixados do jsDelivr) — nenhuma dependência de CDN.
- Pedidos do usuário incorporados: logo da Milplan no cabeçalho (colorido no tema claro,
  texto branco no escuro — arquivos de `FIN - TI - Documentos\...\logos milplan`); card
  "Operações nos últimos 30 dias" na tela Início (linhas do `audit_log`, sem legenda);
  botão para recolher o calendário do Módulo 5; botões "Exportar CSV"/"Reimportar mapas"
  com fonte e borda brancas no tema escuro (classe `btn-export`).
- Código Python igual ao da v1.0, exceto `blueprints/dashboard.py` (contagem dos 30 dias).
- Migração: `instance\` (sami.db + secret.key) e `.env` copiados da v1.0 no momento da troca;
  venv novo com as mesmas versões de pacote da v1.0. A tarefa agendada "SAMI - Servidor web"
  passa a apontar para `v1.2\`. A v1.0 continua rodável (`run.py`/`serve.py`), mas com o banco
  congelado — nunca usar as duas para bloqueios reais ao mesmo tempo.

### 4.14 Novidades — patch notes semanais (2026-11-19) — DESCONTINUADAS em 2026-11-27
**Descontinuadas a pedido do usuário (2026-11-27):** tudo desligado por `ATLAS_NOVIDADES` (padrão
desligado; telas 404, megafone/abas/permissão ocultos, agenda e importação paradas). Código, tabelas e
dados mantidos; religar = `ATLAS_NOVIDADES=1`. Não usar mais as linhas `Obra:` como obrigação nos commits.
Pedido (`PROMPT_PATCH_NOTES.md`): edições curtas sobre o que mudou no ATLAS, voltadas ao perfil
**Obra** (Sede preparado, desligado). Ajuste do usuário: o conteúdo é focado na obra, mas **todos**
os usuários ativos visualizam (megafone, tela, aviso no Teams e "quem leu"). Detalhes técnicos em `ATLAS/README.md`, "Novidades".
- O servidor não tem git: o `build_package.ps1` grava no zip um `CHANGELOG_PACOTE.json` com os
  commits desde o pacote anterior, e o ATLAS o importa ao subir (data de implantação = importação).
  Decidido com o usuário: a base é o zip mais recente em `-OutDir` **e** em `dist\` (os pacotes vão
  para a Área de Trabalho, não para `dist\`), com `-Desde` para forçar.
- **Filtro de envio restritivo** (reforçado pelo usuário): para a IA vai só o estritamente necessário
  para escrever um texto completo — linhas `Obra:`, assunto e tópicos limpos, nomes de tela. Nada de
  endereços, IPs, servidores, contas, APIs, arquivos, código. Linha duvidosa é descartada inteira.
- Nenhum emoji em lugar nenhum da funcionalidade (regra fixa no prompt + limpeza em todas as etapas).
- Permissão nova **Editor** (`can_patch_notes`). Pedido extra do usuário: Editores/Administradores
  veem **quem abriu e quem leu** cada edição (`patch_note_reads`); ninguém mais vê isso.
- Sem dependência nova: Gemini e Power Automate por `requests`; markdown com renderizador próprio
  que escapa o HTML. Primeiros testes automatizados do projeto em `ATLAS/tests/` (`unittest`).

### 4.15 Solicitar Locação — pedido à EMC e recebimento por saldo (2026-11-20)
Pedido (`prompt_locacao_equipamentos.md`): obras e sede pedem equipamentos à EMC pelo ATLAS. Detalhes
técnicos em `ATLAS/README.md`, "Dispositivos > Solicitar Locação". Decisões que não estão no código:
- **Ligação pelo chamado do comprovante** (pedido do usuário, 2026-11-20, substituiu a ligação por
  saldo): a EMC não devolve pedido/O.S./NF no registro, mas o comprovante de entrega tem o campo
  TICKET (chamado), digitado à mão pela EMC (hoje vem o chamado do helpdesk, até com erro de grafia:
  "CHAMDO: 59772"). O e-mail à EMC pede o LOC-xxxxxx nesse campo; o ATLAS vincula sozinho só quando o
  chamado é de uma solicitação na EMC, da mesma filial e com saldo do tipo. O saldo sozinho só sugere
  (antes 1 candidata vinculava: com muitas obras ainda pedindo fora do ATLAS, isso consumiria o saldo
  com equipamento de outro pedido). Sem comprovante, a remessa espera 10 dias antes de virar pendência.
- **Remover da lista de pendências** (pedido do usuário): até todas as obras usarem a Solicitar Locação,
  chega muito equipamento sem solicitação; a sede remove em lote, motivo opcional, aba Removidos com
  "Voltar às pendências". Um comprovante com chamado válido vincula mesmo um removido.
- **Transferência entre obras nunca abate saldo**: só item novo no cache da EMC gera remessa pela API
  (mesma `nfRemessa` em outro contrato = transferência); o primeiro sync não gera nada.
- **Sede -> obra pela nota de movimentação** (pedido do usuário, 2026-11-24): "Recebido na sede" = comprovante
  de entrega lido (todo tipo, não só notebook/tablet: desktops também saem da 0001 na view); "Enviado à obra" =
  nota na view "Movimentação de dispositivos" (antes "Devolução de locados"; mesma view da devolução) com
  ORIGEM 0001 e data a partir do comprovante — o Envio à Obra deixou de contar. Notas da 0001 para a EMC
  (devolução) e para a própria 0001 não contam. "Posterior" = mesmo dia ou depois (C6_DATFAT só tem o dia).
- **Perfil do notebook e justificativa** (pedido do usuário): Padrão / Intermediário / Alto Desempenho por vaga;
  justificativa em toda vaga, obrigatória acima do Padrão. **"De Acordo" dispensado na Troca**: obrigatório
  só se houver vaga de Aquisição.
- **Monitor do desktop**: herda colaborador e começa como Aquisição; o patrimônio a substituir dele é
  opcional (a troca do desktop nem sempre troca o monitor). Decisão minha, confirmar com o usuário.
- **Modelo do e-mail editável** (pedido do usuário, 2026-11-20), igual ao das inconformidades: a tela
  `email_modelo.html` passou a ser comum aos dois modelos. O código da locação vai sempre no assunto e
  o aviso do TICKET (`{{ aviso_chamado }}`) sempre no corpo: se o modelo os tirar, o ATLAS acrescenta.
- **Modo de teste não manda e-mail à EMC**, mas o fluxo avança (evento avisa) para testar ponta a ponta.
- **Envio de e-mail com CC e anexo**: `mailer.send_mail` ganhou `cc`/`attachments` (SMTP e Graph),
  primeiro uso no ATLAS — conferir no servidor real com a conta escolhida.
- **Fixture da NF-e**: o XML real (NF 101553) não estava no computador quando foi feito; a fixture
  `ATLAS/tests/fixtures/nfe_101553_remessa_locacao.xml` reproduz a estrutura NF-e 4.00 com os números da
  NF real e CNPJs/contato fictícios. Trocar pelo XML real (sem `<Signature>`) quando disponível e
  rodar os testes.

### 4.16 Sininho do topo, sininho das locações e nome pela matrícula (2026-11-20)
Pedido do usuário (exemplo: notificações do portal da Claro). Detalhes em `ATLAS/README.md`, "Sininho do topo"
e "Nome do colaborador pela matrícula". Decisões:
- **Um ponto só**: a notificação nasce em `notifications._send_logged`, por onde passa todo e-mail do ATLAS —
  e-mail novo no futuro já cai no sininho. Destinatário que não é usuário do ATLAS não tem sininho.
- **Fica no sininho mesmo sem e-mail** (falha de envio, modo de teste, usuário sem e-mail), para o fluxo ser
  testável no notebook. Código de verificação do login nunca entra (é segredo).
- **Sininho das locações por vaga**, igual ao das devoluções, e também **começa desligado**
  (decisão do usuário: quem quiser ser avisado liga). Quem fez a mudança não é avisado dela. A mesma conta de envio serve aos dois.
- **Matrícula**: um script comum (`atlas-matricula.js`) em vez de um por tela; o Desbloqueio manteve o dele
  (escolha entre filiais) e ganhou a busca ao digitar.

---

## 5. Modelo de dados (SQLite, `instance/sami.db`)

Todas as classes em `sami/models.py`. Resumo (nem todo campo está listado, só os relevantes):

| Tabela | Papel |
|---|---|
| `users` | Login do ATLAS (username, password_hash) |
| `absolute_credential` | Credenciais do Absolute (linha única, id=1) — region, token_id, secret_key_encrypted, expires_at |
| `protheus_credential` | Credenciais do Protheus (linha única, id=1) — **configurada mas não usada** |
| `emc_credential` | Credenciais da EMC (linha única, id=1) — cnpj, api_key_encrypted |
| `emc_contract_branch` | De-para número de contrato EMC → nome da filial (mantido manualmente) |
| `devices` | Cache local dos dispositivos do Absolute — device_uid (PK), esn, device_name, serial_number, current_username, agent_status, device_status, os_name, os_build, last_connected_at, last_synced_at |
| `emc_contract_items` | Cache local dos itens de contrato da EMC — serie (PK), serial_key (últimos 8 dígitos), numero_contrato, imobilizado, modelo, valor, data_inicio, cnpj, last_synced_at |
| `sync_state` | Data/hora da última sincronização por fonte ("absolute" / "emc" / "despachos") + contagem |
| `dispatch_items` | Patrimônios dos mapas de movimentação (Módulo 5) — patrimonio, numero_serie (8 últimos), numero_contrato, data_modificacao, status OK/Erro, arquivo, linha. **Regerada por inteiro** a cada sync |
| `rental_requests` / `rental_request_lines` / `rental_slots` / `rental_request_events` | Solicitar Locação: solicitação (LOC-xxxxxx), linhas tipo+quantidade, vagas (colaborador, motivo, patrimônio recebido, status) e histórico |
| `emc_remessas` / `emc_remessa_itens` / `emc_nf_messages` | Remessas da EMC (NF-e de remessa ou API), patrimônios e vínculo com as vagas; e-mails de NF já lidos |
| `user_notifications` | Sininho do topo: uma linha por usuário para cada e-mail que o ATLAS mandou a ele (lida/não lida, link, corpo) |
| `rental_slot_watches` | Sininho das vagas da Solicitar Locação (quem acompanha cada vaga) |
| `emc_comprovante_refs` | Chamado (TICKET) de cada patrimônio dos comprovantes de entrega da EMC: liga a remessa à solicitação de locação |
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

### 6.4 Renomeação SAM → ATLAS: pasta raiz travada pelo OneDrive/outros processos
Ao renomear a pasta raiz de `SAM` para `ATLAS` (dentro do OneDrive), o `mv`/`Rename-Item` falhou
com "Device or resource busy" / "item está em uso" mesmo depois de sair da pasta no terminal.
Não era o processo Python do usuário (ele não estava rodando no momento). Causa provável:
OneDrive Sync Service e/ou outras sessões/janelas com a pasta aberta. **Resolução**: a
renomeação acabou acontecendo (não ficou claro exatamente como/quando — a conversa foi
retomada em uma sessão nova já com o caminho `ATLAS` funcionando). Lição para o futuro: ao
renomear pastas sincronizadas pelo OneDrive, esperar sync terminar e fechar Explorer/outros
terminais antes de tentar.

**Efeito colateral da renomeação de pasta**: os executáveis do `venv` (ex.: `pip.exe`) têm o
caminho absoluto antigo gravado no shebang. Depois de mover a pasta, `pip.exe` parava de
funcionar até rodar `python -m pip install --force-reinstall --no-deps pip flask` (ou
equivalente) para regenerar os launchers com o novo caminho. `python.exe run.py` direto
continuava funcionando (não depende do shebang).

### 6.5 Cache "fantasma": upsert sem poda (bug mais recente, corrigido em `83557a3`)
**O bug que o usuário reportou com prints do console do Absolute** (mostrando que o número de
série `651LYL3` não existe mais lá, mas aparecia no ATLAS).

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

### 6.6 Contador de dispositivos maior que o painel do Absolute (846 x 837)
Reportado pelo usuário em 2026-09-29: o painel oficial do Absolute mostrava 837 máquinas e o
ATLAS, 846. **Causa**: a API `/v3/reporting/devices` devolve também registros com
`agentStatus = "D"` (agente desativado), que o painel não conta. As listagens já filtravam
só agentes ativos (4.6), mas os **contadores** (tela Início, Módulos 1/4/5, mensagem do
"Atualizar dados", `sync_state.device_count`) usavam o total do cache. Os 9 "D" eram:
5 registros antigos de máquinas reinstaladas (mesmo número de série hoje ativo com outro
registro — ex. `1NN74G3`: "PC01" de 10/2025 → "EMC127955") e 4 máquinas só com agente
desativado. Nenhum tinha ação no `audit_log`.
**Correção**: contadores exibem só ativos (= painel) — `Device.agent_status_counts()` +
macro `absolute_count` em `templates/_macros.html`. Numa primeira versão os desativados
apareciam à parte ("+9 com agente desativado"); o usuário pediu para **nunca** exibi-los,
só os ativos — não reintroduzir; `sync_absolute` devolve ativos e desativados
separados e grava em `sync_state.device_count` só os ativos. Os "D" continuam no cache
(histórico). Os Módulos 1 e 4 passaram a usar `sami/sync_ui.py` (antes tinham cópias
próprias da mensagem com o total errado).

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
9. Módulo novo entra em `sami/catalog.py` (categoria + `endpoint`) — menu, Início e
   Registro se atualizam sozinhos. Não editar o menu à mão em `base.html`.
10. Filtro de coluna com valores conhecidos vai em `CHOICE_COLUMNS` do blueprint, com
    opções via `table_filters.choice_options()` e macro `choice_filter` de
    `templates/_filters.html`; o getter devolve o valor bruto (não o rótulo).
11. Helpers de listagem compartilhados: `emc_lookup.build_emc_columns_by_device`,
    `block_actions.latest_audit_by_device` / `last_action_label` — não copiar de novo.
12. Tabela nova é criada sozinha (`db.create_all()` roda em `create_app()`); coluna nova em
    tabela existente continua exigindo `db_migrations.py`.
13. **Fuso horário**: gravar em UTC (`datetime.utcnow()`), exibir/exportar em horário de
    Brasília — `{{ dt|brt }}` nos templates, `sami/timezone.py::format_brasilia` no Python.
    Pedido do usuário em 2026-09-29 ("todos os registros no horário de Brasília"); decidido
    não converter o banco para não mexer nos dados reais já gravados em UTC.
14. **Convenção de commit (2026-11-19 a 2026-11-27; opcional desde que as Novidades foram descontinuadas)**: no fim da mensagem, uma linha
    `Obra: <texto em linguagem de usuário>` para cada mudança visível ao perfil Obra (e, quando o
    público Sede for ligado, `Sede: ...`). Frase para quem usa o sistema — o que a pessoa pode fazer
    agora e onde —, sem nomes técnicos, arquivos ou endereços e sem emojis. As Novidades
    (`atlas/patch_notes.py`) usam essas linhas com prioridade; commit sem nada visível à obra não leva
    a linha. Exemplo:
    `Obra: Na tela Solicitar Devolução, agora você pode excluir uma solicitação enquanto ela está na primeira etapa.`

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
cd "C:\Users\luis.kara\OneDrive - MILPLAN ENGENHARIA S.A\CET - 08 - TI\SAMI\v1.2"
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
