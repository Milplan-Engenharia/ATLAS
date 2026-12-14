# ATLAS — Auditoria de TI, Licenças, Ativos e Segurança

> Até nov/2026 o sistema se chamava **SAMI**. As pastas `../v1.0` e `../v1.2` são o histórico
> do SAMI e não são mais alteradas; o desenvolvimento segue nesta pasta (`ATLAS`). A migração de
> um servidor com o SAMI está em `DEPLOY.md` ("Migração do SAMI para o ATLAS").

Aplicação Flask + SQLite. Baseada em `Documentação/Abertura de Projeto - SAMI.docx`.

**Banco ocupado ("database is locked")** — o SQLite grava uma coisa por vez. Quem chega durante outra
gravação espera até 30 s (`DB_LOCK_WAIT_SECONDS` em `atlas/config.py`). A leitura das licenças do
Microsoft 365 e a gravação do snapshot do Faturamento Microsoft repetem até 5 vezes antes de desistir
(`atlas/db_retry.py`, ~2,5 min no total; o snapshot não lê a Microsoft de novo, só regrava).
Cada "database is locked" vai para `logs/banco_ocupado.log`: quem tentou gravar (tarefa ou tela, com o
usuário), o comando, e as gravações do ATLAS em andamento naquele momento (tarefa/tela, tabelas, desde
quando, processo). Cada processo anota as próprias gravações em `instance/db_atividade/` enquanto elas
duram (`atlas/db_atividade.py`). "Nenhuma gravação do ATLAS em andamento" = quem segurava era uma leitura
longa, o backup ou um programa externo com o banco aberto.

> **v1.2** = mesma aplicação da v1.0 com a interface refeita sobre o template
> **AdminLTE 4.10** (Bootstrap 5.3). A pasta `../v1.0` continua utilizável como versão
> anterior (com o próprio `instance\`, congelado no momento da troca) — ver
> "Interface (AdminLTE)" abaixo e o histórico em `../CONTEXTO_PROJETO.md`.

> **Retomando este projeto numa conversa nova?** Leia primeiro
> [`../CONTEXTO_PROJETO.md`](../CONTEXTO_PROJETO.md) — histórico completo do que foi construído,
> decisões tomadas, bugs reais já encontrados/corrigidos (não redescobrir) e pendências
> conhecidas. Este README aqui é a referência técnica granular; aquele é o contexto/narrativa.

## Status atual

- [x] Login (usuário/senha próprios do ATLAS)
- [x] Cadastro de usuários (menu **Usuários**): nome, sobrenome, e-mail, login, senha e
      ativo/inativo. Sem perfis de permissão por enquanto; sem exclusão (desativar preserva
      o vínculo com o log de auditoria) e o login não é editável depois do cadastro.
- [x] Tela de configuração de credenciais (Absolute + Protheus + EMC, cifradas em repouso)
- [x] Mapeamento de filial x número de contrato EMC (tela de Configurações)
- [x] Cliente da API do Absolute v3 (autenticação JWS/HS256, listagem de dispositivos, freeze/remove-freeze)
- [x] Cliente da API "Itens Contrato" da EMC (token + listagem de itens contratados),
      sincronizado junto com o Absolute pelo botão "Atualizar dados" e cacheado localmente
      (`emc_contract_items`) do mesmo jeito que os dispositivos do Absolute
- [x] **Bug corrigido**: `sync_absolute`/`sync_emc` faziam só upsert — uma máquina removida/
      desenrolada do Absolute (ou item de contrato encerrado na EMC) nunca saía do cache
      local, e continuava aparecendo nas telas do ATLAS indefinidamente. Agora cada sync poda
      do cache tudo que não veio na resposta mais recente (`atlas/data_sync.py`).
- [x] Colunas **Filial** e **Patrimônio** no Módulo 1 (helper pronto para os módulos 2/3):
      cruzam o número de série do Absolute com o cache da EMC (últimos 8 dígitos) —
      Filial via número de contrato → mapeamento em Configurações; Patrimônio direto do
      campo `imobilizado` do item de contrato
- [x] Módulo 1 — Computer Name (nomenclatura fora do padrão EMC+PATRIMONIO), com
      atualização de dados, seleção, confirmação explícita de bloqueio/desbloqueio,
      log de auditoria, exportação CSV e filtro de texto por coluna
      (Nome, Série, Usuário, Filial, Patrimônio, Última ação)
- [x] Módulo 4 — Windows 10 (fim de suporte da Microsoft): mesma estrutura do
      Módulo 1, trocando a coluna "Status do agente" por "S.O.", cruzando
      `operatingSystem.name` do Absolute; usa o mesmo cache/sync compartilhado
- [x] Ação **Retirar bloqueio** (remove-freeze) em todos os módulos, com a mesma tela de
      confirmação explícita e o mesmo log de auditoria do bloqueio — `atlas/block_actions.py`
      centraliza freeze/remove-freeze + audit_log para não duplicar essa lógica por módulo
- [x] Tela **Registro** — histórico consolidado de bloqueios/desbloqueios de todos os
      módulos, com os mesmos filtros de texto por coluna + filtro por período (data de/até)
      e exportação CSV
- [x] Menu lateral (AdminLTE): Início · **Auditoria** (por seção: **Dispositivos** com
      Geral, Envio à Obra, Nome do Dispositivo, Windows 10 e os planejados; **Microsoft** com
      Faturamento e Movimentações de Licenças; **Softwares** com Geral e Contratados; **Rede**
      e **Telefonia** "em breve", no fim) · **Histórico** (Registro, de todo o ATLAS) · Usuários ·
      Configurações. Clicar numa seção só a expande — toda tela é um módulo. Categorias/módulos
      definidos num lugar só: `atlas/catalog.py` (usado pelo menu, pela tela Início e pelos
      rótulos da tela Registro), em ordem alfabética, com o "Geral" (`first=True`) primeiro em
      cada seção e as seções sem módulo implantado no fim. A tela mostra só o nome (ex.: "Geral");
      o id do módulo (`geral`, `modulo6`) fica só no código, nas URLs e no `audit_log.module` — no
      Registro os dois "Geral" continuam como "Dispositivos" e "Softwares" (`log_label`)
- [x] Tela Início: categorias de ferramentas recolhíveis (estado lembrado no navegador) e
      botão **Atualizar dados** em "Status das integrações" (Absolute + EMC + mapas, mesmo
      intervalo mínimo de 30 min dos módulos). Lógica do botão compartilhada em
      `atlas/sync_ui.py` (intervalo mínimo + mensagens), usada também pelos Módulos 1, 4 e 5
- [x] **Contadores do Absolute iguais ao painel oficial**: todas as telas e mensagens mostram
      só agentes ativos ("837 dispositivo(s) com agente ativo"). Os registros com agente
      desativado que a API também devolve (ex.: registro antigo de máquina reinstalada)
      ficam no cache como histórico, mas não são exibidos nem contados em lugar nenhum
      (pedido do usuário). `Device.agent_status_counts()` (global `absolute_device_counts`,
      usado em `templates/_listagem.html` e na tela Início)
- [x] Módulo 5 — Envio à Obra: registro de envio dos notebooks no ATLAS (gera o mapa de
      movimentação), calendário de despachos (`dispatch_items`) → máquinas do dia → bloqueio
- [x] Login obrigatório ao reabrir o ATLAS: sessão expira por inatividade
      (`SESSION_IDLE_MINUTES`, padrão 30) e a cada reinício do servidor; páginas com
      `Cache-Control: no-store`
- [x] Filtros com valores conhecidos (filial, última ação, S.O., módulo, ação, status,
      analista) são caixas de marcar (várias opções), não texto digitado
- [x] Botão **Inconsistências contratuais** em Configurações → Absolute: exporta CSV com as
      máquinas que existem no Absolute mas não têm item de contrato correspondente na EMC
      (mesmo cruzamento por número de série dos outros relatórios)
- [x] Todas as listagens de máquinas (Módulo 1, Módulo 4, Inconsistências contratuais) só
      mostram dispositivos com `agentStatus == "A"` (agente ativo) — `Device.active_query()`
      em `atlas/models.py`. A tela Registro **não** filtra por isso, de propósito: é um log
      histórico, e um agente desativado depois da ação não deve apagar o registro dela.
- [x] Módulo 6 — Softwares: inventário de softwares do Absolute x blacklist/whitelist
      (Configurações → Absolute → Softwares); chave "apenas inconformidades" x todas as máquinas
- [x] Registro no Protheus (ZZ4) dos notebooks (N) e desktops (D) com termo de desbloqueio
      aprovado, pela API REST do Protheus (campos ZZ4_*), com fila e novas tentativas; a URL do
      POST ainda depende da equipe do Protheus (seção em Dispositivos > Geral)
- [ ] Módulo 2 — User Login (usuário logado x colaborador, Protheus)
- [ ] Módulo 3 — Active Register (máquina sem registro ativo, Protheus)
- [ ] Usar "máquina ainda contratada" (presença/ausência no cache da EMC) como critério de
      auditoria — hoje só a Filial é exibida, a informação de contrato ativo ainda não vira coluna
- [ ] Leitura da view do Protheus (pyodbc) — necessária para os módulos 2 e 3
- [ ] Retenção/expurgo de logs (a tela de Registro já existe, mas ainda lista tudo — sem
      job de expurgo, `audit_log` cresce indefinidamente; hoje só há uma trava de leitura,
      `MAX_ROWS = 5000`, em `atlas/blueprints/registro.py`)

## Interface (AdminLTE)

A partir da v1.2 o visual usa o **AdminLTE 4.10** (licença MIT), sem build/Node: só os
arquivos prontos, todos servidos localmente (o ATLAS não depende de CDN/internet para a tela).

- `atlas/static/adminlte/` — `css/adminlte.min.css` (já inclui o Bootstrap 5.3),
  `js/adminlte.min.js`, `vendor/` (Bootstrap 5.3.8 bundle, Bootstrap Icons 1.13.1,
  OverlayScrollbars 2.11, fonte Source Sans 3), `img/` (logos da Milplan: colorido para o
  tema claro, texto branco para o escuro).
- `atlas/static/adminlte/css/atlas.css` e `js/atlas.js` — ajustes e comportamentos do ATLAS
  (tabelas com cabeçalho fixo, calendário do Módulo 5 e botão de recolhê-lo, botão
  "marcar todas" + contador de selecionadas, filtros por opções, categorias recolhíveis
  da tela Início). `js/theme-init.js` aplica o tema claro/escuro antes de desenhar a página.
- Templates: `base.html` (cabeçalho, menu lateral, mensagens), `_ui.html` (mensagens,
  info-box, card de filtros, lista vazia, selo de última ação), `_listagem.html` (tabela de
  máquinas com bloqueio/desbloqueio dos Módulos 1, 4 e 5), `_filters.html` (filtros).
- Botões "Exportar CSV" usam a classe `btn-export` (branco no tema
  escuro). Ícones: Bootstrap Icons (`bi-*`); ícones de categoria/módulo ficam em `base.html`.
- Tela Início: card **Operações nos últimos 30 dias** = linhas do `audit_log` com
  `created_at` nos últimos 30 dias (uma por máquina por ação) — calculado em
  `atlas/blueprints/dashboard.py`.
- **Colunas das tabelas** (`js/atlas-colunas.js`, carregado no `base.html`) — em toda tabela com
  `<thead>` e 3+ colunas com título: arrastar o cabeçalho muda a ordem das colunas e o botão
  discreto de colunas (`bi-layout-three-columns`, nas ferramentas do card ou numa barra fina
  acima da tabela; fica azul quando há coluna oculta) escolhe as visíveis e tem "Restaurar
  padrão". Cabeçalho em duas linhas (Devolução, "Dias em cada etapa") anda/some como bloco;
  colunas sem título (caixa de seleção, seta) ficam fixas; linhas "nenhum registro"/detalhe
  ajustam o `colspan`. A ordenação por clique segue a coluna certa (`window.atlasColumnIndex`).
  Ficam de fora o calendário e tabelas com `data-no-columns`. Escolha por tela + tabela (id ou
  posição + títulos) em `localStorage` (`atlas.colunas:*`); tabelas internas iguais (máquinas
  de cada software no Módulo 6) dividem a mesma escolha. Não altera o CSV dos botões "Exportar CSV".
- **Exportar a tabela** (`bi-box-arrow-up`, ao lado do botão de colunas, mesmo script) — em toda tabela
  com `<thead>`, inclusive as de menos de 3 colunas: baixa em CSV (";", UTF-8 com BOM) o que está na tela,
  com as linhas filtradas, a ordem e as colunas visíveis. Totais do rodapé e colunas só de botões ficam
  fora. `data-no-export` no `<th>` tira a coluna do arquivo (chave de ativação, código de desbloqueio);
  `data-export="..."` num elemento troca o texto exportado (listas abreviadas na tela). Os botões
  "Exportar CSV" das telas continuam: são gerados no servidor, com mais campos.
- Estado de interface lembrado só no navegador (`localStorage`): tema, categorias
  recolhidas, calendário do Módulo 5 recolhido, aba de Configurações, colunas das tabelas.

## Rodando localmente

```bash
python -m venv venv
venv\Scripts\pip install -r requirements.txt
venv\Scripts\python -m flask --app run.py init-db
venv\Scripts\python -m flask --app run.py create-user admin
venv\Scripts\python run.py
```

Acesse http://localhost:5000. Isto é só para desenvolvimento — para colocar o ATLAS num
servidor acessível pela equipe (Waitress + serviço do Windows, `.env`, backup), ver
[`DEPLOY.md`](DEPLOY.md). O comando `create-user` pede a senha interativamente
para criar o primeiro usuário; os demais são cadastrados pela tela **Usuários**.

## Configuração de credenciais

Antes de usar o Módulo 1, configure em **Configurações**:

- **Absolute**: região (define a URL de API), Token ID e Secret Key de um token
  gerado no Secure Endpoint Console com **criptografia simétrica (HS256)**. O botão
  "Testar conexão" chama `GET /v3/reporting/devices` para validar as credenciais.
- **Protheus**: servidor, banco, usuário e senha (usados pelos Módulos 2 e 3, ainda
  em desenvolvimento — hoje só ficam salvos, sem uso ainda).
- **EMC** (fornecedor do Absolute, API "Itens Contrato"): CNPJ e Chave API. Usada para
  saber a qual filial cada máquina pertence (via `numeroContrato` → `serie`, que bate com
  o número de série do Absolute/Protheus). O botão "Testar conexão" chama `POST /v1/token`.
- **Filiais x número de contrato (EMC)**: a EMC identifica os equipamentos por número de
  contrato; nesta tabela o analista mapeia cada número de contrato para o nome de filial
  usado internamente. Sem esse mapeamento cadastrado, a coluna Filial fica em branco
  mesmo com os dados da EMC sincronizados.

As secrets (Client Secret / senha do Protheus) são cifradas com uma chave gerada
automaticamente em `instance/secret.key` no primeiro uso. **Esse arquivo não pode
ser perdido nem versionado** — sem ele as credenciais salvas não podem ser
decifradas (já está no `.gitignore`).

## Dispositivos > Geral

Todos os dispositivos com agente ativo, sem regra de conformidade — para bloquear ou
desbloquear qualquer máquina, com a mesma seleção, confirmação e `audit_log`
(`module="geral"`) dos outros módulos (`atlas/blueprints/geral.py`). Cada linha expande ao
clicar (a caixa de seleção só marca) e mostra, além das colunas, IP local e público,
última localização (cidade/estado/país, coordenadas com link para o mapa, data e precisão),
processador (modelo, núcleos, threads, frequência) e memória RAM. Esses dados vêm do mesmo
`GET /v3/reporting/devices` do "Atualizar dados" (campos `localIp`, `publicIp`, `cpu`,
`totalPhysicalRamBytes` e `geoData`, gravados em colunas novas de `devices`). Filtro extra
por IP; CSV com todos os detalhes.

A coluna **Última ação** desta tela mostra a última ação de bloqueio/desbloqueio da máquina
feita em **qualquer** tela do ATLAS (módulos, Envio à Obra, Registro → Desfazer, formulários),
com o nome da tela de origem — não só as feitas pela própria Geral. As telas dos módulos
continuam mostrando só as ações do próprio módulo.

### Bloqueio/Desbloqueio (Dispositivos → Bloqueio/Desbloqueio)

Antigo "Solicitar Desbloqueio". A mesma tela tem as duas operações (botões no topo,
`?operacao=bloqueio`):

- **Conferência imediata** — nas duas operações, assim que patrimônio e número de série são
  preenchidos a tela confere com a base do ATLAS (`GET /desbloqueio/conferir`: patrimônio na EMC,
  série do patrimônio, máquina com agente ativo no Absolute e, para usuário de obra, obra dele) e
  mostra na hora se confere. Dados que não batem **não são registrados** — nem solicitação, nem
  termo, nem log (`unlock_requests.check_machine`, conferido de novo no envio).
- **Desbloqueio** — os mesmos campos e regras de antes (seção abaixo): conferindo os dados,
  o ATLAS desbloqueia na hora e a TI da sede valida o termo depois.
- **Bloqueio** — patrimônio, número de série e **observação** (justificativa). O ATLAS confere
  os dados como no desbloqueio (EMC + Absolute; usuário de obra só pede máquinas das obras
  dele; uma solicitação pendente por máquina) e a solicitação fica **Aguardando aprovação** —
  nada é bloqueado sozinho (`atlas/block_requests.py`, tabela `block_requests`).
  Os analistas da sede veem as pendentes no **Início** (card e indicador "Bloqueios a aprovar")
  e no topo de **Dispositivos → Geral**, onde **Aprovar e bloquear** passa pela tela de
  confirmação (mensagem exibida na máquina; `audit_log` `module="geral"`) e **Recusar** pede o
  motivo, que o solicitante vê em "Minhas solicitações". Falha no Absolute mantém a solicitação
  pendente para tentar de novo. O solicitante pode **cancelar** enquanto estiver pendente.
  Log em `unlock_request_log` (eventos `bloqueio_*`, Registro → Solicitações).
- **Aviso no widget** — analistas da sede (perfil Sede) podem entrar no Widget de Licenças
  mesmo sem papel de licenças; cada nova solicitação de bloqueio gera um aviso do Windows (o
  clique abre a aprovação no ATLAS) e o ícone da bandeja ganha um ponto vermelho enquanto houver
  pendentes. O aviso é ligado/desligado no menu do widget ("Avisar solicitações de bloqueio"),
  preferência gravada no ATLAS por usuário (`widget.notificar_bloqueios`). API:
  `GET /api/m365/estado?desde_bloqueio=<id>` (bloco `bloqueios`) e
  `POST /api/m365/bloqueios/notificacoes`.

### Solicitações de desbloqueio pelo formulário das filiais

Os analistas das obras/filiais não acessam o ATLAS: eles preenchem um formulário (Microsoft
Lists/Forms) que grava a resposta numa lista do SharePoint — Número de Patrimônio, Número de
Série e o termo de responsabilidade assinado (anexo). O ATLAS lê essa lista pelo Microsoft
Graph (`atlas/sharepoint_client.py`, somente leitura) e processa cada resposta nova
(`atlas/unlock_requests.py`):

1. **Confere os dados** — o patrimônio existe nos contratos da EMC; o número de série
   informado é o da EMC para esse patrimônio (últimos 8 dígitos); há máquina com agente
   ativo no Absolute com essa série; o termo foi anexado (opcional em Configurações).
   Qualquer divergência: solicitação **Recusada**, nada é desbloqueado.
2. **Desbloqueia** (remove-freeze, com `audit_log` `module="geral"`, analista "Formulário
   (e-mail de quem enviou)") e a solicitação fica **Aguardando aprovação**.
3. **Um analista valida o termo** na seção "Pendentes de aprovação" da tela Geral (atalho e
   card "Análises pendentes" na tela Início): **Termo OK** aprova; **Bloquear novamente**
   passa pela tela de confirmação (mensagem + motivo) e deixa a solicitação **Rebloqueada**,
   aguardando um novo formulário. Falhas do Absolute ao desbloquear são tentadas de novo
   até 5 vezes ("Erro no desbloqueio").

O termo **não é guardado** no ATLAS: a tela mostra o link para a resposta no SharePoint (o
anexo fica no item da lista) ou, se a coluna do termo for apontada e tiver links, para o
arquivo. Tabelas: `unlock_requests` (uma linha por item da lista, chave `sp_item_id`) e
`unlock_request_log` (Registro → aba **Solicitações de desbloqueio**, com CSV).

A chave **Exibir desbloqueios por formulário** da tela Geral troca a lista de dispositivos
pela lista de todas as solicitações (filtros por patrimônio, série, máquina, quem enviou e
situação).

**Leitura da lista**: tarefa agendada **"ATLAS - Solicitacoes"** (a cada 5 min, criada pelo
instalador; `-SolicitacoesIntervalMinutes`) rodando `scripts/processar_solicitacoes.py`
(log em `logs/processar_solicitacoes.log`, só quando algo acontece), e botão **Buscar
solicitações agora** na tela Geral.

**Configuração** — Configurações → aba **SharePoint (solicitações)**:
1. Registrar um aplicativo no Microsoft Entra ID com a permissão de aplicativo
   **Microsoft Graph → Sites.Selected** (consentimento do administrador) e conceder a ele
   leitura (`read`) só no site da lista; criar um segredo (client secret).
2. Informar tenant ID, client ID, segredo e a URL do site → **Salvar e entrar** (o ATLAS
   resolve o site pelo Graph).
3. Escolher a lista e apontar as colunas de patrimônio e de número de série (e, opcional, a
   do termo); definir a data a partir da qual as respostas valem e **ativar**. Respostas
   anteriores a essa data são ignoradas (sem data, vale a partir do momento da ativação).

### Registro no Protheus (ZZ4) dos equipamentos com termo aprovado

`atlas/protheus_patrimonios.py` (montagem, fila e tentativas) e `atlas/protheus_api.py` (cliente
REST). Quando a TI aprova o termo (**Termo OK**) de uma solicitação feita pelo **formulário do
ATLAS**, o equipamento é registrado na tabela **ZZ4** do Protheus para o colaborador da matrícula
informada. As do SharePoint (não trazem a matrícula) e as aprovadas antes de dez/2026 entram pela
importação retroativa (abaixo). Um equipamento por POST no endpoint configurado, com os campos da ZZ4 no formato que a
API do Protheus espera (dez/2026):

```json
{"ZZ4_MAT": "900100", "ZZ4_NUMPAT": "137747", "ZZ4_DESCPT": "NOTEBOOK DELL LATITUDE 3420",
 "ZZ4_DTINI": "2026-12-10", "ZZ4_NUMSER": "JXMHVP3", "ZZ4_TPEQPT": "N", "ZZ4_LOCADO": "S",
 "ZZ4_OPERAD": "N"}
```

Endpoint: `<URL do REST>/api/v1/patrimonio`, com URL do REST
`https://<servidor>:4050/rest04/WSZZ4PAT` (testado na base de testes em 11/12/2026). Resposta de
sucesso: **HTTP 201** com `{"status": "OK", "mensagem": "Patrimonio vinculado com sucesso.",
"matricula": ..., "patrimonio": ..., "seq": ...}`; um 2xx com `status` diferente de `OK` vira Erro.

- **ZZ4_MAT** — a matrícula, conferida no cadastro **ativo** da view de colaboradores
  (`colaboradores.find_by_matricula`). A mesma matrícula pode estar em mais de uma filial
  (transferências): com mais de um cadastro ativo, o nome da solicitação (sem acento e pontuação)
  precisa apontar um deles; senão, erro. A filial e o nome não vão no JSON.
- **ZZ4_TPEQPT** — `N` (notebook) ou `D` (desktop), pela regra da coluna Tipo do Envio à Obra
  (`atlas/device_type.py`: descrição da EMC; o gabinete do Absolute quando ela não decide, ex.:
  "WS MOBILE"). Sem tipo (ex.: monitor), erro.
- **ZZ4_DESCPT** — o modelo do item na EMC; **ZZ4_NUMSER** — os 8 últimos dígitos da série;
  **ZZ4_NUMPAT** — o imobilizado da EMC; **ZZ4_DTINI** — dia (Brasília) do envio do formulário,
  AAAA-MM-DD; **ZZ4_LOCADO** — sempre `S` (locados da EMC); **ZZ4_OPERAD** — sempre `N` para
  notebooks e desktops (a operadora só existe nas linhas telefônicas).
- **Troca de colaborador** — se o item estiver com outro colaborador sem DTFIM, o Protheus grava o
  DTFIM dele e passa o item ao novo, na mesma chamada. O mesmo item de novo para a mesma matrícula
  não duplica: a API responde **HTTP 409** com o JSON dela embrulhado em `errorMessage`
  (`"Patrimonio X ja esta vinculado em aberto na matricula Y."`). Com Y = a matrícula enviada, o
  ATLAS dá como **Registrado** ("já estava vinculado"); qualquer outro 409 é Erro, com a mensagem
  de dentro.
- **Fila** (`protheus_asset_sends`, uma linha por solicitação) — o envio é tentado na hora da
  aprovação; se não der, pela tarefa **"ATLAS - Solicitações"** (`retry_pending`, com espera de 5,
  10, 20... até 240 min). A aprovação nunca falha por causa do Protheus, e nenhuma transação do
  SQLite fica aberta durante a consulta da matrícula e o POST. Situações: **Pendente** (envio
  desligado, modo de teste, falha passageira: sem resposta, 401/403/404/405/408/429 ou 5xx — sai
  sozinho), **Registrado** (2xx) e **Erro** (outro 4xx, ou dado que o ATLAS não montou — só sai pelo
  botão **Reenviar**). Sem resposta do Protheus, a tarefa para na primeira falha da rodada.
- **Telas** — coluna **Protheus** na lista de solicitações da Geral (**Reenviar**/**Enviar agora**),
  linha "Registro no Protheus" no detalhe da solicitação (só sede), resumo da fila no card da API e
  eventos `protheus_registrado`/`protheus_pendente`/`protheus_erro` em Registro → Solicitações (a
  mesma falha não se repete no log a cada tentativa).
- **Importação retroativa** (termos aprovados antes da integração, dez/2026) —
  `scripts/importar_termos_protheus.py <planilha.csv>` (prévia: não grava nem envia nada) e
  `... --enviar` (`atlas/protheus_retroativo.py`). A planilha tem uma linha por termo, com Data do
  termo, Origem, Patrimônio, Número de série, Matrícula, Nome no termo, **Registrar** (Sim/Não) e
  Observação; as do SharePoint trazem nela a matrícula que a lista não tinha. Cada linha "Sim" é
  ligada à solicitação aprovada do mesmo patrimônio e série (a do dia do termo; senão a mais
  próxima). No envio, a matrícula/nome da planilha são gravados na solicitação (evento
  `matricula_informada` no log) e ela segue o caminho normal (fila, coluna Protheus, Reenviar), do
  termo mais antigo para o mais novo. Ao lado da planilha sai `<planilha>_relatorio_<data>.csv`
  com o resultado de cada linha (Erro e A corrigir primeiro). Pode ser importada de novo depois de
  corrigida: solicitação já Registrada nunca é reenviada. Sem resposta do Protheus, para e as
  restantes ficam "Não tentado". Em modo de teste ou com o envio desligado, `--enviar` é recusado.
- **Configuração** — Configurações → Conexões → Protheus → **API REST do Protheus — Patrimônios
  (ZZ4)**: URL do REST, **Endpoint dos patrimônios** (no banco, coluna `licenses_path`, da época das
  licenças), autenticação, `tenantId`, tempo limite e **Envio ao Protheus ligado**. Desligado, os
  registros ficam pendentes e vão quando ele for ligado. "Testar conexão" (Basic) faz um GET no
  endpoint: 405 = rota existe e só aceita POST (ok); 404 = falha (até dez/2026 o 404 contava como
  ok). Em modo de teste nada é enviado.

## Módulo 1 — Computer Name

Compara o nome da máquina contra o padrão `EMC` + dígitos, com ou sem hífen
(`NAME_PATTERN = ^EMC-?\d+$` em `atlas/blueprints/modulo1.py` — "EMC81577" e "EMC-81577"
são ambos conformes).

**Nome da máquina = Easy Inventory.** Desde 11/2026 o nome exibido em todo o ATLAS e comparado aqui
(`Device.device_name`) é o `host` do computador no Easy Inventory (API.004; sem ele, o `name` do ativo),
ligado à máquina do Absolute pelo número de série — o Easy Inventory acompanha as renomeações mais
rápido e não corta o nome em 15 caracteres. O `deviceName` do Absolute fica em
`devices.absolute_device_name` (aparece abaixo do nome quando diferente) e só vale quando o Easy
Inventory não tem a máquina ou o último inventário dela é mais de 30 dias anterior à última conexão
no Absolute (`EI_NAME_STALE_DAYS`, `data_sync.apply_device_names`). O **usuário logado**
(`Device.current_username`) segue a mesma regra: vem do `idLogon` do computador, resolvido pela
API.015 (`logon`, "usuário@DOMÍNIO") e escrito como no Absolute — "DOMÍNIO\usuário" para conta de
domínio (domínios vistos nos usuários do Absolute, ex.: MILPLAN) e "MÁQUINA\usuário" para conta local;
o do Absolute fica em `devices.absolute_username`. Os computadores e logons do Easy Inventory
são relidos a cada atualização do Absolute ("Atualizar dados" e tarefa "ATLAS - Absolute" —
`data_sync.sync_ei_computers`, sem os softwares). Fluxo:

1. **Atualizar dados**: chama `atlas/data_sync.py::sync_all`, que busca todos os dispositivos
   no Absolute (paginado) e todos os itens de contrato na EMC, gravando cada um no seu
   cache local (`devices` / `emc_contract_items`) com o mesmo padrão de upsert — e removendo
   do cache tudo que não veio na resposta mais recente (máquina desenrolada, contrato
   encerrado etc.), para não deixar dado morto aparecendo nas telas. A mensagem de sucesso
   mostra quantos registros foram removidos, quando houver. Limitado a 1 atualização a cada
   30 min (`Config.MIN_SYNC_INTERVAL_MINUTES`), conforme a especificação — o intervalo é
   controlado pelo `SyncState` do Absolute e vale para os dois em conjunto.
   Esse mesmo `sync_all` deve ser reaproveitado pelos Módulos 2 e 3.
2. A lista mostra apenas as máquinas fora do padrão, com as colunas **Filial** e
   **Patrimônio** calculadas em tempo de render por `atlas/emc_lookup.py::build_emc_info_by_serial`:
   número de série do Absolute → (últimos 8 dígitos) → `serie` no cache da EMC →
   `imobilizado` (Patrimônio, direto) e `numeroContrato` → filial mapeada em Configurações.
3. Selecionar máquinas → **Bloquear máquinas selecionadas** ou **Retirar bloqueio** (dois
   botões no mesmo formulário, via `formaction`) → tela de confirmação explícita
   compartilhada (`templates/confirmar_acao.html`, obrigatória, nunca pulada, já mostra
   Filial e Patrimônio) → chamada real a `POST /v3/actions/requests/freeze` ou
   `POST /v3/actions/freeze/remove-freeze`, via `atlas/block_actions.py`.
4. Cada tentativa é gravada em `audit_log` (sucesso ou falha, freeze ou remove-freeze).
   Uma falha marca a máquina com o selo "Falha — repetir" na listagem, para nova
   tentativa manual (nunca automática).
5. A listagem tem filtro de texto por coluna (nome, série, usuário, filial, patrimônio,
   última ação), via querystring (`?f_device_name=...`), usando `atlas/table_filters.py`
   — o mesmo helper (e o mesmo `atlas/block_actions.py`) já é reaproveitado pelo Módulo 4
   e deve seguir sendo usado pelos Módulos 2 e 3.

## Módulo 4 — Windows 10

Mesma estrutura do Módulo 1 (sync compartilhado, seleção, bloqueio/desbloqueio,
confirmação, audit log, filtros, CSV), mudando apenas o critério da lista e a coluna
"Status do agente" → "S.O.":

- Lista dispositivos cujo `operatingSystem.name` (cache local `devices.os_name`) contém
  "windows 10" — ver `atlas/blueprints/modulo4.py::_is_windows10`.
- Windows 10 e 11 compartilham a mesma numeração de kernel (`10.0.x`); confirmado com
  dados reais que o Absolute diferencia corretamente por nome (`operatingSystem.name`
  vem "Microsoft Windows 10 Pro" ou "...11 Pro"), sem precisar inferir pelo build.
- `operatingSystem` só é gravado no cache a partir da sincronização feita **depois** dessa
  funcionalidade existir — dispositivos sincronizados antes ficam com `os_name` vazio
  (e portanto fora da lista) até a próxima atualização de dados.

## Tela Registro

Histórico consolidado de todas as ações de bloqueio/desbloqueio já registradas em
`audit_log`, de qualquer módulo (`atlas/blueprints/registro.py`):

- Mesmas colunas/filtros de texto dos módulos (nome, série, usuário logado, filial,
  patrimônio), calculados a partir do **número de série gravado no próprio log** — não
  do cache atual do dispositivo, para refletir o estado real no momento da ação mesmo
  que a máquina tenha sido renomeada ou trocado de contrato depois.
- Filtros adicionais próprios da tela: módulo de origem, ação (bloqueio/desbloqueio),
  status (sucesso/falha) e analista que confirmou — mais um filtro por período
  (`date_from`/`date_to`).
- Exportação CSV que respeita os filtros ativos (o link já inclui a querystring atual).
- `MAX_ROWS = 5000`: sem rotina de retenção ainda (seção 8 da especificação prevê
  expurgo após um período, ex. 1 ano), a tela sempre carrega os N registros mais
  recentes para não crescer sem limite. Ajustar/remover quando a retenção existir.

## Inconsistências contratuais (Configurações → Absolute)

Botão que só exporta um CSV (sem tela própria) com as máquinas que existem no cache do
Absolute mas **não têm nenhum item de contrato correspondente na EMC**
(`atlas/blueprints/settings.py::inconsistencias_contratuais_csv`):

- Cruzamento pelo número de série (últimos 8 dígitos, mesma regra — `atlas/emc_lookup.py`):
  para cada dispositivo do Absolute, verifica se a chave de série existe entre os itens
  de contrato da EMC já sincronizados; se não existir (ou o dispositivo não tiver número
  de série), a máquina entra no relatório.
- Colunas: número de série, nome da máquina, último usuário logado
  (`currentUsername`) e data/hora do último login/sincronização do agente
  (`lastConnectedDateTimeUtc`, novo campo `devices.last_connected_at`, adicionado
  via `atlas/db_migrations.py` e preenchido a partir da próxima sincronização).
- Testado com dados reais: 20 de 866 dispositivos do Absolute sem contrato correspondente
  na EMC — bate exatamente com a diferença (861 sincronizados − 841 que batem por série)
  observada quando a integração com a EMC foi validada.

## Módulo 5 — Envio à Obra

Objetivo: máquinas recém-enviadas pela sede às filiais ficam bloqueadas até a TI da sede
liberar. Fontes: os **registros de envio** feitos no próprio ATLAS para os notebooks (desde
dez/2026; antes, os mapas `.xls` da logística, importados uma vez como histórico) e os
comprovantes de entrega da EMC (e-mail) para os desktops.

- **Coluna "Tipo" (Notebook / Computador)** — `atlas/device_type.py`. Referência: a descrição do
  item na EMC (`emc_contract_items.modelo`, "NOTEBOOK ..." / "COMPUTADOR ..."), conferida com o
  `chassisType` do Absolute (SMBIOS: 10 = notebook, 3 = desktop; coluna `devices.chassis_type`,
  gravada pelo "Atualizar dados"). A EMC decide quando a descrição é conclusiva; senão (ex.:
  "WS ...", ou sem item na EMC) vale o Absolute; se as duas discordarem, fica a EMC com um "!"
  de divergência na tela (a dica mostra as duas fontes). Patrimônio sem máquina no Absolute:
  EMC pelo patrimônio ou a descrição do comprovante. Conferido em 13/10/2026: nas 856 máquinas
  ativas as fontes concordam (692 notebooks, 163 computadores, 1 "WS" = Precision 3591 portátil).
  Filtro "Tipo" e coluna `tipo` no CSV.
- **Desktops (comprovantes da EMC)** — os desktops não passam pela TI: a EMC entrega direto na
  obra e manda o e-mail "Comprovante de Entrega" (de `naoresponda@emc.com.br` para
  `automation@milplan.com.br`) com um PDF dos itens. `atlas/comprovantes_emc.py` lê a Caixa de
  Entrada pelo Microsoft Graph (permissão de aplicativo **Mail.Read**, somente leitura — nada é
  movido nem marcado como lido), e `atlas/comprovante_pdf.py` (pdfplumber) extrai O.S., contrato,
  data e a tabela "Nº | ITEM | MODELO" (ITEM = patrimônio, MODELO = descrição). Os itens cuja
  descrição tem uma das palavras-chave (padrão `COMPUTADOR`) entram em `dispatch_items` com
  `origem="comprovante"` e a data/hora de recebimento do e-mail como data do envio; série e
  contrato vêm do cache da EMC pelo patrimônio (itens ainda fora do cache são conferidos de
  novo a cada leitura). Cada e-mail é lido uma vez (`emc_receipts`; os com erro de leitura são
  tentados até 5 vezes). **Todos** os itens de cada comprovante (notebooks também) ficam em
  `emc_receipt_items`: é deles que sai a lista de notebooks na sede pendentes de envio (abaixo).
  Comprovantes lidos antes disso são baixados de novo aos poucos (`backfill_items`, 25 por leitura).
  Configuração em **Configurações → Conexões → Comprovantes EMC** (caixa, remetente, assunto,
  palavras-chave, data inicial e o aplicativo — o mesmo do SharePoint ou outro); roda pela
  tarefa **"ATLAS - Comprovantes"** (`scripts/sync_fontes.py comprovantes --agendado`, na
  periodicidade configurada) e pelo botão **Ler comprovantes da EMC** da tela.

- **Novo registro (notebooks, só sede)** — `atlas/envio_obra.py` + `templates/_envio_obra.html`.
  O analista escolhe a obra e digita o destinatário; o remetente é o usuário logado e a data de
  envio é a do registro (não editável). A janela lista os notebooks **na sede pendentes de envio**
  daquela obra e permite pesquisar pelo patrimônio. Pendente = último item do comprovante da EMC
  (`emc_receipt_items`) com descrição de notebook, ainda no contrato da EMC (`emc_contract_items`),
  contrato ≠ sede (**15932**), com filial no mapeamento contrato → filial e sem despacho
  (`origem` mapa ou registro) na data do recebimento ou depois. Item que sai da API da EMC sai da
  lista sozinho; contrato sem filial gera aviso. **Dispensar** (justificativa obrigatória) tira um
  item da lista (limpeza do histórico, perda, roubo). **Outro dispositivo**: patrimônio digitado
  é consultado no cache da EMC (atualiza a EMC se não achar, no máximo a cada 5 min) e mostra
  filial, série, descrição e data de início; justificativa e confirmação obrigatórias. Item fora
  da EMC ou desktop é recusado (mapa feito fora do ATLAS). **RM - S.A** é obrigatório por item,
  sugerido com o código da Solicitação de Locação (LOC-xxxxxx) quando houver (só leitura das
  locações). Vários notebooks por envio.
- **Mapa de movimentação** — `atlas/mapa_movimentacao_doc.py` gera PDF (reportlab) e XLSX
  (openpyxl) no padrão LOG.FP-25 REV.01 (logo MILPLAN, 16 linhas por página, várias páginas se
  preciso, rodapé do ATLAS no PDF). Número: maior `MAPnnnn` da pasta do ano (qualquer tipo de mapa —
  celular, chip, tablet...) ou do banco + 1, reservado por restrição única (`envios_obra`, ano +
  número). O PDF é salvo em `Config.MAPAS_DIR\<ano>\MAPnnnn - <ano> - Notebook - M447.pdf` (pasta
  do ano criada na virada); sem a pasta, o registro é bloqueado; falha ao gravar mantém o registro
  e oferece **Salvar na pasta**. Exportação PDF/XLSX no card do envio e em **Registros de envio**.
- **Cancelar** (sede, motivo obrigatório) — o número não é reaproveitado, o PDF da pasta é regravado
  com a marca CANCELADO e os notebooks voltam a pendentes. Eventos em `envio_obra_eventos`.
- **Excluir** (só administrador, motivo obrigatório, `envio_obra.excluir`) — apaga o registro, os itens
  e os despachos do calendário, os notebooks voltam a pendentes e o PDF que o ATLAS salvou na pasta é
  apagado (se for o último mapa do ano, o número fica livre). O evento `exclusao` guarda o que foi
  apagado. Se o PDF não puder ser apagado (pasta inacessível, arquivo travado), o aviso pede para
  apagá-lo à mão.
- **Lista "Registros de envio"** — filtros por patrimônio (parte do número, sem zeros à esquerda) e
  data de envio (início e fim, `rf_pat`/`rf_de`/`rf_ate`); sem filtro mostra os 50 mais recentes.
  **Exportar CSV** (`/modulo5/envio/registros.csv`, UTF-8 com BOM, `;`) sai com os filtros aplicados,
  uma linha por notebook (mapa, data, obra, destinatário, remetente, situação, patrimônio, série,
  contrato, descrição, RM, outro dispositivo/justificativa, arquivo, cancelamento).
- **Alerta de 7 dias** — `envio_obra.check_alerts`, chamado pela tarefa "ATLAS - E-mails" a partir
  das 08:00: notebooks na sede há 7 dias ou mais geram um aviso agrupado no sininho dos usuários
  da sede (uma vez por item, `emc_receipt_items.alerta_em`), com link que abre o Novo registro.
  Também aparecem no selo do botão e na cor da coluna "Na sede há" (amarelo 7–10, vermelho 11+).
- **Dados** — `dispatch_items` (`DispatchItem`): `origem="registro"` (com `envio_id`) para os
  envios do ATLAS, `origem="mapa"` para o histórico importado uma única vez dos `.xls` (migração
  `envio_obra_mapas_historico_2026_12`, que usa `sync_despachos` de `atlas/data_sync.py` com
  `Config.MAPAS_DESDE`; só é dada como feita se leu mapas sem falha, senão tenta de novo no
  próximo início) e `origem="comprovante"` para os desktops. O ATLAS não lê mais a pasta dos mapas.
- **Tela** — calendário mensal com a quantidade de patrimônios despachados por dia (registro:
  dia do registro; histórico: data de modificação do mapa). Escolhido o dia, lista as máquinas do
  Absolute (agente ativo) cujo número de série (últimos 8 dígitos) bate com o despacho — mesmas
  colunas, filtros, seleção, confirmação explícita (`confirmar_acao.html`) e `audit_log`
  (`module="modulo5"`) do Módulo 1. Abaixo, os patrimônios do dia **sem máquina para bloquear**.
  Exportação CSV do dia inclui os dois grupos. **Atualizar dados** = Absolute + EMC.

## Módulo 6 — Softwares

Objetivo: acompanhar os softwares instalados em cada máquina e apontar os que não
deveriam estar instalados.

- **Fonte: Easy Inventory** (desde 13/11/2026; antes, o Absolute) — mais confiável para
  softwares instalados. Configurações → Conexões → **Easy Inventory**: token da API
  (`EasyInventoryCredential`, cifrado), id da empresa (opcional) e campo do número de série.
  Cliente em `atlas/easy_inventory_client.py` (documentação em "Documentação
  Geral/API_Easy_Inventory.pdf"; GET `https://api.easyinventory.com.br/v1/<recurso>?token=`,
  `page=0` devolve `totalPages`, dados nas páginas 1..N). O bloqueio/desbloqueio continua
  pelo Absolute, e a lista de máquinas da tela continua sendo a do Absolute (agente ativo).
- **Dados** — `atlas/data_sync.py::sync_softwares`:
  1. `computer` (API.004) → tabela `easy_inventory_computers` (`EasyInventoryComputer`): só
     id, número de série e `lastInventory`; cada computador é ligado à máquina do Absolute
     pelo número de série (série inteira, sem diferenciar maiúsculas/espaços; senão os
     últimos 8 caracteres, como com a EMC — `device_by_serial`);
  2. `software` (API.027, catálogo: nome/fornecedor/versão) + `computer/software` (API.005,
     computador x software) → cache `installed_software` (`InstalledSoftware`), chave
     `ei:<idComputer>:<idSoftware>`, upsert + poda do que não veio mais (nunca apaga se a
     API não devolver computadores). Computador sem máquina correspondente fica com
     `device_uid = ei:<id>` (fora das listagens). Datas do Easy Inventory não têm hora:
     gravadas às 12:00 UTC para não mudarem de dia no horário de Brasília.
  - **Número de série**: a documentação não traz o campo. Automático: campo
    serialNumber/serial/série do computador ou campo personalizado (`fields`) com
    "série"/"serial" no nome; ou o campo informado em Configurações. O **Testar conexão**
    lê a 1ª página de computadores, diz quantos têm série e quantos casam com máquinas do
    Absolute e, se faltar série, lista os campos disponíveis.
- **Atualização** — tarefa agendada **"ATLAS - Softwares"** (diária, 03:00, criada pelo
  instalador; `-SoftwaresAt` muda o horário; agenda em Configurações → Easy Inventory), que
  roda `scripts/sync_softwares.py` (log em `logs/sync_softwares.log`, novas tentativas em
  falha passageira). **Atualizar softwares agora** (Configurações → Easy Inventory) roda o
  mesmo script em segundo plano (`--por <usuário>`; trava `instance/sync_softwares.running`
  impede duas execuções) — funciona também no modo de teste, em que a tarefa não roda. O
  botão **Atualizar dados** das telas não atualiza os softwares.
- **Instalados recentemente pela primeira vez no parque** — seção no topo da tela (períodos
  de 7 a 90 dias, padrão 30): softwares cuja primeira detecção em qualquer máquina caiu no
  período, com as máquinas que os têm e os mesmos botões **Blacklist**/**Whitelist**. A data
  vem da tabela `software_first_seen` (`SoftwareFirstSeen`), mantida pelo `sync_softwares`:
  uma linha por nome normalizado, com a detecção mais antiga já vista
  (data de inclusão no Easy Inventory). Não é podada — software desinstalado
  de todo o parque e reinstalado depois não volta a aparecer como novo. Softwares da
  whitelist não aparecem (só a contagem no rodapé).
- **Regras** — tabela `software_rules` (`SoftwareRule`), editada em Configurações →
  Easy Inventory (só administradores). O nome cadastrado é procurado *dentro* do nome
  do software, sem diferenciar maiúsculas (`atlas/software_rules.py`). **Blacklist**: não
  deveria estar instalado → inconformidade. **Whitelist**: não é exibido no módulo. Se casar
  com as duas, a blacklist prevalece. A tela mostra, por regra, quantos nomes de software do
  inventário ela pega (para conferir se a regra ficou ampla demais).
- **Tela** — chave **Exibir apenas inconformidades** (padrão ligada): máquinas com software
  em blacklist, com a mesma seleção, confirmação e `audit_log` (`module="modulo6"`) dos
  outros módulos de bloqueio. Desligada: todas as máquinas (agente ativo), também com
  seleção + **Bloquear/Retirar bloqueio** (a confirmação volta para esta visão), cada uma
  expansível ao clicar — a lista de softwares é carregada sob demanda
  (`/modulo6/dispositivo/<uid>`), blacklist primeiro e em vermelho. Exportar CSV segue a
  visão e os filtros atuais (uma linha por máquina x software).
- **Último estado da tela, por usuário** — tabela `user_preferences` (`atlas/preferencias.py`),
  no banco (acompanha o analista em qualquer computador). Visão ("Exibir apenas
  inconformidades"), filtros e período de "Instalados recentemente" ficam na URL e são
  gravados a cada abertura; abrir `/modulo6/` sem parâmetros (menu, Início, volta de
  bloqueio/marcação) restaura o último estado. Links da tela que levam ao estado padrão
  usam `?padrao=1` para não restaurar o antigo. Seções Filtros e Instalados recentemente
  abertas/recolhidas são gravadas a cada clique (`POST /modulo6/preferencias/secao`).
- **Marcar softwares (administradores e permissão "Licenças de software")** — na linha expandida, cada software tem os botões
  **Blacklist**/**Whitelist**. As marcações valem pelo nome (marcado em uma máquina, aparece
  marcado em todas) e ficam guardadas na aba do navegador (`sessionStorage`) até confirmar
  ou limpar. **Confirmar** abre `/modulo6/softwares/confirmar`: o que vai para cada lista,
  quantas máquinas cada regra afeta, conflitos (já está em alguma lista) e avisos (ex.:
  whitelist que não esconde nada porque a blacklist prevalece). Só depois de confirmar é
  gravado (`/modulo6/softwares/aplicar`, que revalida tudo). Quem pode: `User.can_edit_software_lists`
  (administradores e a permissão **Licenças de software**). Remover regras e importar/exportar as
  listas continua só em Configurações (administradores).
- **Log** — tabela `software_rule_log` (`SoftwareRuleLog`): toda inclusão/remoção nas
  listas, pelo Módulo 6 ou por Configurações. Tela **Registro → aba "Listas de softwares"**
  (`/registro/softwares`), com filtros e CSV próprios, separada do log de bloqueios.

## Softwares > Contratados (licenças de software)

Gestão das licenças de software contratadas, **feita só no ATLAS** desde nov/2026
(`atlas/licencas.py`, `atlas/licencas_migracao.py`, `atlas/blueprints/contratados.py`,
URL `/softwares/contratados/`).

- **Cópia única da view do Protheus** — a VIEW_BI_TI_SOFT (tabela ZZY) não é mais lida
  periodicamente: é copiada uma vez, no servidor de produção (o único que alcança o Protheus),
  pelo botão **Ver prévia da cópia** da tela (administradores) ou por
  `flask licencas-copiar-protheus [--aplicar] [--cache] [--usuario LOGIN]`. A prévia não grava
  nada; ao confirmar, a cópia é gravada numa transação, a fonte agendada "View do Protheus" é
  desligada e o instalador remove a tarefa "ATLAS - Protheus". Se o Protheus não responder, a
  prévia usa a cópia que a sincronização antiga já tinha deixado no banco. Só pode ser feita
  uma vez (`license_config`).
- **Padronização na cópia** — textos sem espaços sobrando, em maiúsculas; NF sem zeros à
  esquerda; **cada linha da view é uma licença** (linhas com o mesmo ZZY_CODIGO são licenças
  distintas); código `SIGLA-NNNN` (a primeira linha de um código fica com ele, as demais — e
  código vazio, fora do padrão ou de outra sigla — recebem o próximo número livre: todo código
  é único); mesmo software em siglas diferentes vira um só; grafias do mesmo fornecedor
  unificadas (`supplier_key`: sem acentos, pontuação e palavras genéricas como COMERCIO/LTDA);
  sem vencimento e não locada = perpétua; locada sem vencimento = pendência de cadastro. A
  prévia mostra só as licenças como ficarão no ATLAS; o ATLAS não guarda o código antigo nem um
  relatório de como os dados estavam no Protheus. Licenças já sincronizadas antes são
  reaproveitadas (mesmo id: avisos já enviados continuam valendo).
- **Identificação** — catálogo de softwares (`software_products`: sigla única que forma os
  códigos, nome único, licenciamento padrão) e de fornecedores (`software_suppliers`: nome
  único, CNPJ único — a chave para reconhecer o fornecedor nas notas fiscais), com renomear
  (propaga às licenças) e mesclar fornecedores duplicados (tela **Catálogo**).
- **Licença** — software do catálogo, código gerado, chave cifrada, perpétua ou vencimento,
  valor pago (`valor_centavos`), fornecedor, NF, data da NF, locado, filial, status,
  colaborador. Pendências de cadastro (sem vencimento definido, fornecedor ou software do
  catálogo) aparecem no indicador e no filtro "Cadastro"; valor pago é opcional.
- **Dia a dia** (ficha da licença) — **Renovar**: NF, data, valor, fornecedor e vencimento
  (sugerido = data da NF + 12 meses; ou perpétua); o período vira histórico em
  `software_license_renewals`. **Trocar colaborador**: busca no cadastro de colaboradores do
  Protheus (último snapshot do Faturamento Microsoft) ou digitação; histórico em
  `software_license_assignments`; "Liberar" deixa a licença sem colaborador. Colaborador
  desligado no Protheus é apontado na lista (indicador e filtro "Uso"): desligado = todos os
  registros dele na view com DEMISSA preenchida (registro sem DEMISSA = ativo; SITUACAO não conta;
  matrícula com registro desligado e outro ativo, ou ativo com o mesmo nome em outra matrícula = ativo).
- **Permissão** "Licenças de software" (Usuários): cadastrar, renovar, trocar colaborador,
  editar o catálogo, importar planilha e ver chaves. A cópia do Protheus é só de administradores.
- **Chave de ativação** — cifrada no banco e nunca no HTML: o olho busca em
  `POST /softwares/contratados/chaves`; cada chave exibida e cada alteração vão para
  `license_log` (Registro → aba **Licenças**).
- **Operações em massa na lista** (permissão "Licenças de software") — checkboxes nas licenças
  (e "marcar todas" da lista filtrada). **Excluir selecionadas** só habilita com licenças de um
  mesmo software; **Renovar selecionadas** só com licenças de mesmo vencimento (todas com data,
  nenhuma perpétua). As duas abrem uma tela de confirmação com as licenças marcadas (nada é
  gravado antes); o servidor confere as mesmas regras ao abrir e ao confirmar
  (`contratados.bulk_error`). Renovação: um período novo igual para todas (NF, data da NF,
  vencimento, fornecedor; valor em branco = cada licença mantém o seu), recusada se o vencimento
  mudou desde que a tela abriu. Exclusão apaga licença, histórico de compras e de colaboradores;
  cada licença fica em `license_log` ("exclusão em massa" / "renovação em massa").
- **Atualização em massa por planilha** (.xlsx) — **Baixar para atualizar** gera a planilha
  com as licenças da lista (filtros atuais, sem chaves; `/planilha.xlsx`), modelo vazio em
  `/modelo.xlsx` (aba Instruções). Ao importar, **nada é gravado**: o ATLAS mostra o relatório
  (licenças novas com o código que vão receber, licenças alteradas campo a campo "hoje no ATLAS
  → passa a ser", o que entra no Catálogo, linhas com erro) e só grava depois da confirmação —
  como no bloqueio de máquinas. Regras (`licencas.plan_import`/`apply_import`): Código
  preenchido atualiza (precisa existir), em branco inclui; célula vazia não altera nada; nova
  NF sem vencimento na linha = NF + 12 meses; matrícula nova completa nome e centro de custo
  pelo cadastro do Protheus; trocar o software ou liberar a licença só pela ficha. Mudança de
  NF/valor/vencimento vira período em `software_license_renewals` (origem "Planilha") e troca
  de colaborador vai para `software_license_assignments`. A planilha fica em
  `instance\importacoes_licencas` entre o relatório e a confirmação (apagada ao confirmar,
  cancelar ou após um dia); se as licenças mudarem nesse meio-tempo, o relatório é refeito e
  precisa ser confirmado de novo. Qualquer linha com erro impede a confirmação.
- **Avisos** — card na tela Início e e-mails de vencimento (Configurações > Notificações);
  perpétuas não entram. O e-mail só inclui softwares com "Notificar" ligado no Catálogo (desligado
  por padrão). A sede recebe a lista completa e cada obra, nos Contatos das Filiais, as licenças dos
  usuários cadastrados nela (filial do colaborador no último snapshot do Protheus).
- **Envio ao Protheus (descontinuado em dez/2026)** — as licenças não são gravadas no Protheus
  (tabela ZZY). A API REST do Protheus, que estava reservada a isso, passou a registrar os
  patrimônios na ZZ4 (ver "Registro no Protheus (ZZ4)" em Dispositivos > Geral).
- **Próximo passo de automação** — ler as notas fiscais na caixa automation@milplan.com.br
  (Graph Mail.Read, como os comprovantes da EMC) para preencher valor, fornecedor (pelo CNPJ) e
  vencimento (data de emissão + 12 meses) automaticamente (`LicenseRenewal.SOURCE_EMAIL`).

### Licenças do Microsoft 365 em Contratados (Copilot Business e Project)

`atlas/licencas_m365.py`. Depois de cada snapshot Microsoft (tarefa `ATLAS - Snapshot Microsoft`
e "Novo snapshot" do Faturamento; o snapshot importado de arquivos não dispara) e no botão
**Sincronizar com Microsoft 365** da tela Contratados (último snapshot), as licenças dos
softwares mapeados espelham o Microsoft 365:

- **Mapeamento SKU → software** — Configurações > Microsoft > "Licenças em Softwares > Contratados"
  (`m365_product_map`). Padrão (migração `m365_contratados_mapa_2026_11`): `PROJECTPROFESSIONAL`
  → PROJECT PLAN 3 (`PROJEC`) e `MICROSOFT_365_COPILOT_FOR_BUSINESS` → M365 COPILOT BUSINESS
  (`COPILO`, criado no catálogo, fabricante Microsoft). Os SKUs `*_DEPT` ficam fora (incluir é só
  mapear). Desmapear deixa as licenças como estão, sem sincronização.
- **Quantidades** — cadastradas = `total` (contratadas) do SKU; com colaborador = contas com a
  licença (só `enabled` e `user_type = "Member"`); livres = contratadas − atribuídas. Licenças
  criadas pela rotina: `origin = "atlas"`, código `SIGLA-NNNN` (`next_code`), locada, não perpétua,
  sem NF/valor/vencimento (pendência de cadastro). Contratação reduzida: exclui só licenças
  livres, da maior para a menor (mesma rotina de exclusão da tela, `licencas.delete_license`);
  nunca exclui licença com colaborador — se ainda sobrar mais que o contratado, `alerta_m365` e
  aviso na tela até normalizar.
- **Conta → colaborador** — `upn` e depois `mail` contra o e-mail da view de colaboradores do
  **mesmo snapshot**, só linhas **sem `demissao`** (transferência entre obras = linha desligada +
  linha ativa: vale a ativa). Mais de uma linha ativa: situação ATIVO, depois admissão mais
  recente (a escolha vai na observação da atribuição). Colaborador = nome do Protheus, matrícula,
  centro de custo da view e `ident` = "filial - matrícula - NOME". Sem correspondência: a conta
  ocupa a licença com o nome do M365, sem matrícula, observação "sem correspondência no Protheus —
  upn" e aparece em **Pendências Microsoft**; quando casar, a licença é atualizada (`alteracao`).
- **Atribuições** — vínculo licença ↔ conta = atribuição atual com `source = "m365"` ("Microsoft
  365") e `software_license_assignments.m365_upn`. Conta nova ocupa a licença livre de menor código
  (ou uma nova); conta que perdeu a licença fecha a atribuição (`ended_on` = data do snapshot) e
  libera a licença; matrícula/centro de custo mudou = atribuição nova. Licença do software com
  colaborador cadastrado à mão: vira da conta de mesma matrícula, senão é liberada.
- **Travas contra leitura falha do Graph** — snapshot vazio/sem quantidades/sem a view do
  Protheus, SKU mapeado ausente, `total = 0` quando antes era maior, ou queda de mais de 30% no
  `total` ou nas contas em relação ao snapshot anterior (o último aplicado, ou o anterior por
  data): nada é excluído nem liberado (atribuições e criações seguem), `alerta_m365` no Registro,
  aviso na tela e **Revisar e confirmar** (pré-visualização forçando a execução). O próximo
  snapshot normal libera a trava. Reduções menores são aplicadas sozinhas.
- **Primeira execução** — a rotina automática não grava nada até a **carga inicial** ser
  confirmada na pré-visualização (`/softwares/contratados/m365/previa`, mesmo padrão do
  `plan_import`/`apply_import`, com impressão digital do plano). Estado em `m365_license_sync_state`.
- **Nunca altera** NF, valor, vencimento, fornecedor nem a observação da licença. Repetir sobre o
  mesmo snapshot não altera nada (só grava o resumo).
- **Registro > Licenças** (origem "Microsoft 365", autor `sistema (snapshot M365)` ou o usuário do
  botão; detalhe com a data do snapshot): `cadastro` (aumento de contratação / carga inicial),
  `exclusao` (redução), `troca_colaborador` (conta passou a usar), **`liberacao`** (conta perdeu a
  licença), `alteracao` (transferência / pendência resolvida), **`alerta_m365`** (em uso > contratado,
  snapshot suspeito, execução bloqueada) e **`sincronizacao_m365`** (resumo por software: criadas,
  excluídas, atribuídas, liberadas, atualizadas, pendências).
- **Tela** — card "Microsoft 365" (contratadas na Microsoft × cadastradas × em uso × livres, em
  amarelo quando diverge), Pendências Microsoft, selo "Microsoft 365" na lista e filtro **Origem**.
- **Atualizar licenças agora** (permissão "Licenças de software") — tira um snapshot na hora
  (contas e licenças do Graph + view de colaboradores do Protheus, ligadas pelo e-mail; mesmo
  `faturamento.capture_snapshot`, ~15 s) com origem "Atualização de licenças (Contratados)"
  (`M365Snapshot.SOURCE_LICENSES`, guardado como os diários) e roda a sincronização
  sobre ele. "Sincronizar com Microsoft 365" roda só sobre o último snapshot, sem nova leitura.

**Lista de Contratados** — a coluna **Setor** (e o filtro) substitui Status: setor do colaborador
na `VIEW_BI_TI_SRA` (coluna `SETOR`, guardada em `m365_snapshot_employees.setor` a cada snapshot;
snapshots anteriores à coluna usam o setor de `employee_admissions`, pela matrícula). NF e Data NF
saíram da lista e ficam na ficha da licença; Status continua na ficha e no CSV (que ganhou `setor`).

**Pendências de cadastro** — licenças dos softwares mapeados ao Microsoft 365 (Configurações >
Microsoft) não geram pendência por falta de vencimento/perpétua nem de fornecedor (assinatura
gerida pela sincronização); "software fora do catálogo" continua valendo (`licencas.pendencias`).

## Microsoft > Movimentações de Licenças (licenças M365 + Widget de Licenças)

Licenças do Microsoft 365 ao longo do tempo e solicitações de licenças feitas pelo **Widget de
Licenças** (cliente Windows com instalador próprio, código em `..\WidgetLicencas\`).
Regras em `atlas/m365.py`; tela em `atlas/blueprints/m365.py` (URL `/microsoft/licencas/`); API do
widget em `atlas/blueprints/m365_api.py` (`/api/m365/...`); configurações em
`atlas/blueprints/settings_m365.py`.

- **Fonte** — Microsoft Graph `GET /subscribedSkus` (a mesma do widget antigo):
  `prepaidUnits.enabled` = contratadas, `consumedUnits` = em uso. Login de aplicativo do Entra ID
  com permissão de **aplicativo** `Organization.Read.All` (o de Conexões > SharePoint ou um próprio),
  em Configurações > Microsoft > **Licenças M365**.
- **Dados** — `m365_skus` (quantidade atual + nome/exibição/alerta de cada licença) e
  `m365_sku_history` (uma linha **a cada mudança** de contratadas ou em uso — linha do tempo e
  variação mês a mês; aumentos e reduções). Licença que some do Graph vira 0 contratadas (só se a
  resposta não vier vazia). O histórico começa na primeira leitura do ATLAS.
- **Histórico anterior** — `atlas/data/m365_historico_licencas.csv`: alterações do registro
  "Alterações de Licenças" de 27/08 a 26/10/2026 (sem as que deram erro), por assinatura (de → para).
  A primeira leitura do Graph importa sozinha (linhas com `origin = 'importado'` e `changed_by`):
  a licença de cada assinatura vem de `subscriptionIds` do Graph (ou da coluna sku) e a soma é
  ancorada na primeira leitura (assinaturas fora do registro entram como constantes). Só vale para
  "contratadas" — "em uso"/"disponíveis" começam na coleta. Para refazer (com o serviço parado):
  `venv\Scripts\python -m flask --app run.py m365-importar-historico [arquivo.csv]`.
- **Leituras** — tarefa `ATLAS - Licencas M365` (`scripts/sync_fontes.py m365 --agendado`, padrão a
  cada 60 min), botão **Atualizar agora** da tela e os widgets abertos (`ensure_fresh`: no máximo
  uma leitura do Graph por minuto, por mais widgets que haja).
- **Tela** — indicadores (variação no mês +/−, contratadas das licenças "Sempre", solicitações
  pendentes, tempo médio de atendimento em 90 dias, licenças sem folga), pendentes com
  **Atendida**/**Cancelar**, situação atual (Δ no mês), linha do tempo (licenças, período,
  contratadas/em uso/disponíveis, opção "variação desde o início do período"; filtros lembrados
  por usuário em `user_preferences`), variação mês a mês, movimentações e histórico das
  solicitações (CSV). Indicadores e seleção padrão usam as licenças com exibição "Sempre".
- **Solicitações** — `m365_license_requests` + eventos em `m365_request_events` (criada,
  reenviada, atendida, cancelada). O widget acompanha os eventos pelo id (`desde`): pedido novo e
  reenvio viram aviso nos widgets dos **responsáveis**; atendimento/cancelamento, no do
  **solicitante**, que dá "OK" para tirar da lista. Reenvio liberado a cada 5 min.
- **Exclusão** — pelo widget, só o próprio solicitante e só enquanto pendente
  (`POST /api/m365/solicitacoes/<id>/excluir`; os responsáveis são avisados de que não é mais
  preciso provisionar); no portal, só administradores, em qualquer situação (o solicitante é
  avisado). Exclusão lógica: status `excluida` + `deleted_by`/`deleted_at` e evento `excluida`;
  some das listas e indicadores, e só administradores a veem (filtro "Excluída" do histórico e CSV).
- **Login do widget** — usuário e senha do ATLAS (`POST /api/m365/login`) ou conta Microsoft pelo
  navegador (`atlas/widget_login.py`: o widget manda o hash de uma chave secreta, abre o navegador em
  `/api/m365/login/microsoft/<pedido>`, que segue o mesmo redirecionamento da tela de login, e busca o
  resultado em `.../<pedido>/resultado` com a chave; exige o ATLAS em HTTPS; o navegador não fica logado).
  `GET /api/m365/login/opcoes` diz ao widget quais formas valem; com **Exigir conta Microsoft** a senha
  é recusada também no widget (`codigo: so_microsoft`). Token devolvido guardado
  com DPAPI na máquina; no banco só o hash (`m365_api_tokens`). Token sem uso por 30 dias expira;
  sessões podem ser encerradas em Configurações > Microsoft > Widget de Licenças. Só usuários
  ativos marcados como **solicitante** e/ou **responsável pelo provisionamento** (mesma tela,
  `m365_participants`) entram. 5 senhas erradas em 5 min bloqueiam o login/IP por alguns minutos.
- **Exibição no widget** — título, intervalo padrão, alerta padrão e, por licença, nome, exibir
  (sempre / só com saldo negativo / nunca) e alerta: substituem o antigo `config.json` do widget
  (que agora só tem `atlasUrl`). Licenças novas do tenant entram como "Só com saldo negativo".
- **Token por widget** — `m365_api_tokens.app` diz qual widget abriu a sessão (`licencas` ou
  `colaboradores`); o token de um não vale no outro. A lista de sessões mostra a coluna **Widget**.

## Widget Consulta de Colaboradores

Cliente Windows (código e instalador em `..\WidgetColaboradores\`, mesmo molde do Widget de Licenças)
que confere se um colaborador está registrado e ativo, pelo **nome** (todas as palavras, sem
diferenciar acentos, ao menos 3 letras) ou pelo **CPF completo**. Mostra filial, nome, CPF, cargo,
admissão (e matrícula). Por pessoa (CPF) só o registro ativo (`DEMISSA` em branco); com todos
desligados, o de demissão mais recente (`colaboradores.pick_records`). Situação: ativo, férias ou
afastado (coluna `SITUACAO`, só com `DEMISSA` em branco) e desligado, com a data de demissão.

- **Dados** — direto na view de colaboradores do Protheus (funcionalidade `colaboradores`,
  `VIEW_BI_TI_SRA`, coluna `RA_CIC` = CPF), `colaboradores.search_people`: filtro no SQL Server
  (subconsulta; consulta personalizada que não aceita ser subconsulta é lida inteira e filtrada no
  ATLAS). Busca por nome lê até 400 linhas, ativas primeiro (`ORDER BY`), e junta por CPF; até 50
  registros no resultado; nada é guardado além do registro da consulta.
- **API** — `atlas/blueprints/colaboradores_api.py` (`/api/colaboradores/...`): `login`, `login/opcoes`,
  `login/microsoft` (+ `/<pedido>/resultado`), `logout`, `sessao`, `consulta?q=`. Login e sessões
  reaproveitam os do Widget de Licenças (`m365_api.check_token`, `password_login`,
  `start_microsoft_login`; `widget_login` guarda qual widget abriu o pedido).
- **Quem entra** — usuários ativos de perfil **Sede** (e administradores) e de perfil **Widget**; Obra não.
- **Auditoria** — cada consulta em `employee_lookup_log` (usuário, nome pesquisado ou CPF mascarado
  `123.***.***-01`, quantidade de resultados ou erro).

## Microsoft > Faturamento (rateio da fatura da Lattine)

Rateio da fatura mensal da Lattine entre obras/filiais e sede — mesmas regras validadas na
planilha de `Documentação/Faturamento Lattine/gerar_rateio_lattine.py`. Regras em
`atlas/faturamento.py`; telas em `blueprints/faturamento.py` (`/microsoft/faturamento`).

- **Snapshot** (`m365_snapshots` + `m365_snapshot_skus/_licenses/_sites/_employees`) — foto do
  ambiente no dia escolhido para fechar: contas e licenças atribuídas (Graph `/users`,
  `/subscribedSkus`), armazenamento por site (`getSharePointSiteUsageDetail` + `getAllSites` para
  as URLs) e a view de colaboradores do Protheus (funcionalidade **Faturamento Microsoft** em
  Conexões > Protheus, ou o CSV da view). Também pode ser importado dos CSVs das coletas
  (`Coletar-LicencasM365.ps1`, `Coletar-ArmazenamentoSharePoint.ps1`). Permissões do aplicativo do
  Microsoft 365: User.Read.All (ou Directory.Read.All), Organization.Read.All, Reports.Read.All e
  Sites.Read.All (esta pode ficar no aplicativo de Conexões > SharePoint).
- **Snapshot diário** — tarefa `ATLAS - Snapshot Microsoft` (`scripts/sync_fontes.py snapshot
  --agendado`), padrão todos os dias às 18:00 (agenda em Configurações > Microsoft). Lê o Graph e
  a view do Protheus (sem CSV: a view precisa estar configurada) e grava com origem "agendado".
  Não há retenção: nenhum snapshot é apagado por tempo, só quando alguém exclui
  (`m365_config.snapshot_retention_days` ficou no banco, sem uso). A lista dos snapshots fica em
  Configurações > Licenças M365 (botão "Ver snapshots" no card dos snapshots diários); o "Novo snapshot"
  continua na tela inicial do Faturamento.
- **Pedido** (`lattine_billings`, `lattine_billing_items`) — importação da planilha
  "PEDIDOS MILPLAN - <MÊS>_<AA>.xlsx": blocos "Nome da assinatura" e seção de cada um (anual,
  mensal, adições, consumo); competência pelo nome do arquivo. Nome da licença no pedido ->
  SKU, tipo e grupo pelo **Mapa de licenças** (`lattine_sku_map`, editável na tela).
- **Aglomeração de custos** — botão na competência (`lattine_cost_merges`): a filial destino
  absorve o custo da filial origem naquele mês (sem cadeia; M.001, M.002 e M.018 não são origem).
- **Exportar** — Planilha Detalhada (.xlsx, com a aba "Rateio total por filial") ou PDF Faturamento
  (rateio por filial e histórico do ano; `HISTORICO` em `atlas/faturamento.py` guarda jan–out/2026, os
  demais meses vêm dos faturamentos fechados).
- **Cálculo** — licenças: valor do grupo no pedido ÷ licenças contratadas no tenant na data do
  snapshot (`prepaidUnits`; nunca menos que as atribuídas), e as contratadas sem conta vão para a
  sede (E3 e Business Standard no Teams formam um grupo); e-mails fixos de Configurações > Licenças M365
  (`m365_fixed_accounts`) mandam primeiro; depois o código da filial no e-mail (contas de setor
  `suprimentos.m446@` → M.446, contas `mob0447@` → M.447); senão paga a última filial do e-mail no Protheus (sem
  demissão, admissão mais recente; só demitidos: a da demissão mais recente — a sede não fica com
  demitidos das obras; não encontrado ou sem centro de custo: M.002); M.001 e M.018 somam no
  total da sede; grupo do pedido sem nenhuma conta: sede. Armazenamento: sites fixos de
  Configurações > Licenças M365 > Faturamento (`m365_fixed_sites`, por nome ou endereço) pagam pelo centro de
  custo informado; senão, só sites de obra. A sede não paga armazenamento: os sites dela e os das filiais que
  ela absorve na aglomeração saem da conta e o custo se dilui entre as demais obras. Preço por GB = custo ÷
  GB dos sites que pagam, centavos no site de maior GB. Fechar grava essas regras na competência
  (`lattine_billings.storage_rules_json`); as fechadas antes disso continuam na regra antiga até serem reabertas. Centavos do total: sede. Consumo Azure fica fora.
- **Exportação** — `.xlsx` com Rateio total, Rateio licenças (por filial e licença), Valor por
  licença, Rateio armazenamento (por obra), Sites e Contas. **Fechar** trava o pedido e o snapshot.

## Acompanhamentos > EMC (painel de equipamentos locados)

Separador **ACOMPANHAMENTO** do menu lateral (`MENU_GROUPS` em `atlas/catalog.py`), seção
Acompanhamentos, módulo **EMC** (`/acompanhamento/emc/`, blueprint `acompanhamento_emc`, regras em
`atlas/acompanhamento_emc.py`). Visível para todos, inclusive o perfil Obra — que recebe só os dados
das obras dele (a restrição é feita no servidor, antes de mandar os dados à tela).

- Painel interativo no estilo Power BI: a tela recebe todos os dados de uma vez (JSON) e filtra/cruza
  no navegador. Filtros compactos no topo (Patrimônio, N. Série, NF, Obra, Data Aquisição, Tipo) —
  formato que virou o padrão de todos os filtros do ATLAS (`.atlas-filterbar` em atlas.css,
  `_ui.html::filter_card` e `_filters.html`: barra sempre aberta, rótulo pequeno em cima de cada campo,
  funil à esquerda, contador e Filtrar/Limpar filtros à direita). Clicar numa obra (gráficos,
  Custo total por obra, comparativo) liga/desliga a obra no filtro.
- Indicadores: custo mensal, dispositivos, custo médio por obra, desktops, notebooks e monitores.
  Filtrar uma obra tira as demais de toda a tela (nada fica só esmaecido). Tabelas: itens ativos, custo por obra, itens devolvidos (saídas
  detectadas nos snapshots + itens da Solicitar Devolução com o andamento). Gráficos: aquisições nos
  últimos 30 dias e devolvidos nos últimos 60 dias, por obra.
- **Locado no mês x limite mensal**: em Configurações > EMC > Filiais x contrato cada obra tem início e
  final previstos, meses previstos (preenchidos pelas datas, ajustáveis) e valor total estimado de
  locação; limite mensal = valor total ÷ meses. Barras por obra (verde até 90%, amarelo 90–100%,
  vermelho acima) e tabela com o saldo do mês. Esse bloco considera só o filtro de Obra.
- **Evolução mensal por obra** (fim da tela): gráfico de linhas com o total locado de cada obra por
  mês (último snapshot diário de cada mês; mês atual = cache), só as obras do usuário/filtro.
- **Atualizar dados** (só sede; rota barrada para o perfil Obra): relê os itens de contrato da EMC,
  grava o snapshot do dia com a fonte "painel" (substitui o do mesmo dia feito pelo botão) — que
  alimenta o histórico mensal e os devolvidos — e confere o andamento das
  devoluções (Protheus + EMC). Uma etapa com erro não impede as outras.

## Acompanhamentos > Microsoft (contas, licenças e histórico)

Substitui o Power BI **MSLicenses** (menos o quadro "Análise de uso de aplicativos"). Módulo
`acompanhamento_microsoft` (`/acompanhamento/microsoft/`), regras em `atlas/acompanhamento_microsoft.py`.
Só sede (fora de `OBRA_MODULES`).

- **Fontes**: contas e licenças (Graph `/users`), caixas de e-mail (`/reports/getMailboxUsageDetail`,
  permissão Reports.Read.All, a mesma do snapshot do Faturamento) e, para filial e situação, a view de
  colaboradores do Protheus (funcionalidade Faturamento Microsoft), pelo e-mail ou UPN. Conta fora da
  view com código de obra no endereço (`suprimentos.m446@`): a obra do código. Convidados não entram.
- **E-mails com centro de custo fixo** (Configurações > Microsoft, os do Faturamento): valem antes do Protheus
  e do código no endereço, nas contas e no histórico. Só na exibição (`build_panel`): mudar a lista vale ao
  recarregar a tela e não gera Transferência; as transferências mostram a origem e o destino do Protheus.
- **Quando lê**: tarefa "ATLAS - Licencas M365" (junto das quantidades) e o botão **Atualizar dados**.
  Protheus ou relatório de caixas fora do ar: o resto é atualizado e os dados deles ficam como estavam.
- **Histórico** (`m365_account_events`): cada leitura é comparada com a anterior (`m365_accounts`) —
  conta incluída, conta excluída (Descrição = licenças que tinha), licença incluída/removida e
  **Transferência** (a filial do colaborador mudou no Protheus; Descrição `M.449 -> M.450`). Com dois
  registros abertos no Protheus, vale a filial em que a conta já está até o antigo ser encerrado.
- **Carga inicial** (migração `m365_contas_historico_2026_12`, uma vez): `data/m365_auditoria_contas.csv`
  (Auditoria_Licencas.csv até 07/12/2026 08:31) e `data/m365_contas_base.csv` (contas no mesmo instante).
  A primeira leitura compara com esse estado: o que mudou até a instalação entra com a data dela. Filial e
  licenças das contas excluídas do CSV saem dos snapshots diários do Faturamento; exclusões anteriores ao
  primeiro snapshot (30/10/2026) e sem rastro no CSV ficam "Licenças não registradas".
- **Inconsistência**: pares de licenças de `INCONSISTENT_PAIRS` na mesma conta (regra do Power BI).
  O filtro só aparece quando há alguma conta inconsistente.
- **Situação do colaborador**: Ativo, Desligado (só registros com demissão, conta ainda existe) ou Sem
  cadastro (não está na view: contas de setor, salas, serviços).
- **Tela**: só licenças com nome e não marcadas "Nunca" em Configurações > Microsoft; contas com licença
  ou caixa de e-mail. Clicar numa conta ou licença filtra as outras tabelas (a clicada fica inteira, com a
  linha destacada); clicar de novo desfaz. "Últ. atividade" é a da caixa de e-mail (o Power BI mostrava a
  última sincronização com o AD).
- **Total de usuários**: com licença + só com caixa de e-mail (compartilhadas, tablets). O cartão do Power
  BI dava mais porque contava todo endereço (`DISTINCTCOUNT(export_users[Mail])`), inclusive salas e contas
  sem licença e sem caixa, e os endereços vazios como um usuário.

## Telefonia > Faturamento (rateio da conta das operadoras)

Substitui as planilhas `Conta_Vivo.xlsm` / `Conta_VIVO_SEDE_<ano>.xlsx`. Regras em
`atlas/telefonia.py`; telas em `blueprints/telefonia.py` (`/telefonia/faturamento`, permissão
"Faturamento").

- **Novo faturamento** — escolhe a operadora (um leitor por operadora em `telefonia.READERS`) e
  importa o arquivo detalhado dela. Os lançamentos ficam somados por linha × tipo × descrição
  (`telecom_charges`).
  - **Vivo**: CSV `FAT_<MMAAAA>_<conta>_Detalhado.CSV`, sem cabeçalho. Conta e competência saem do
    nome; o período da fatura, das assinaturas. O PDF da fatura não tem texto: o total a pagar é
    digitado para conferência.
  - **Claro**: TXT `<cliente>_<conta>_<AAAA>_<MM>_<dia>_<n>.txt` (Minha Claro Empresas). O
    cabeçalho traz período de referência, vencimento, total a pagar ("Valor") e o nº da conta
    (identificação do débito automático); a competência sai do nome (`AAAA_MM`). Vale o "Valor
    Cobrado". O tipo sai da Sub-Seção/Seção: Mensalidades e Franquias → Assinatura, Ligações
    Locais → locais, Interurbanas → Interurbano (minutos), Internet → Dados, Torpedos → SMS.
    Lançamentos sem linha (parcelamento de aparelho) e multas vão para os custos gerais. O PDF não é
    necessário.
- **Linhas no Protheus** — view da funcionalidade **Faturamento Telefonia** (Conexões > Protheus)
  ou o arquivo da consulta, só a operadora (`ZAC_OPERAD`: `V` Vivo, `C` Claro), gravados no faturamento
  (`telecom_assignments`). Para o período do rateio: filial de quem está com a linha no fim do
  período (`ZZ4_DTINI` até o fim e `ZZ4_DTFIM` em branco), mesmo com troca de usuário no período;
  senão, de quem a devolveu no período (`ZZ4_DTFIM`); senão sede (M.002) como DISPONIVEL, SEM USO
  ou não encontrada.
- **Custos por linha** — Assinatura (ASS, SAF, INT...), SMS, Outros, Ligações locais (VC1),
  Interurbano (VC2/VC3, com minutos), Dados. Compra de aparelho (PARC/PARD), multa (CANC) e o
  ajuste manual são custos gerais, divididos pelo número de linhas dos centros de custo, exceto os
  da regra (padrão M.002 e M.902). Centros somados à sede: regra editável (padrão M.017–M.019).
- **Rateio** — total, linhas, média, % e o **valor unitário** (verba mensal, digitado por
  centro de custo; o faturamento seguinte começa com os do anterior) com o consumo.
- **Exportação** — aba no formato da `Conta_VIVO_SEDE` (linhas, GERAL, TOTAL DA CONTA, conferência
  com a fatura e RATEIO com valor unitário e consumo), aba **Linhas** (quem usou cada linha e a
  regra) e **Lançamentos**.

## Notificações e contatos das filiais

**Configurações > Geral > Notificações** tem o menu superior Inconformidades (relatório por
filial/obra e solicitações aguardando aprovação), Avisos (licenças vencendo e novos colaboradores)
Telefonia (linhas fora do relatório) e LOG (últimos envios).

- **Relatório de inconformidades por filial/obra** (`atlas/inconformidades.py`): além dos módulos
  por máquina (Nome do Dispositivo, Windows 10, Softwares), cada filial tem chave para
  **Licenças de software vencendo** (licenças dos usuários da obra que vencem dentro da maior
  antecedência do aviso de licenças, só softwares com o aviso ligado no Catálogo) e **Linhas de
  colaboradores demitidos** (view "Faturamento Telefonia" de Conexões > Protheus, lida na hora do
  envio: `RA_DEMISSA` preenchida e `ZZ4_DTFIM` em branco, filial do colaborador por `RA_FILIAL`).
  As linhas da aba Telefonia (`telecom_report_exceptions`) nunca entram. Se o Protheus falhar, o
  e-mail sai com o aviso de que a telefonia não foi conferida. A coluna "Atuais" da tela não conta
  a telefonia (a tela não consulta o Protheus).

- **Contatos das Filiais** (Configurações > Geral, tabela `branch_contacts`): cadastro único de
  quem recebe os alertas de cada filial. Todo e-mail enviado às obras deve usar
  `notifications.branch_recipients(filial)`. Uma obra dentro de uma filial do Protheus (ex.: centro
  de custo 454A… na filial 0454) é cadastrada ali com o prefixo do centro de custo;
  `notifications.branch_for(filial, centro_custo)` escolhe o destino. Inconformidades seguem o
  contrato da EMC (Filiais x contrato), que pode apontar para o mesmo nome da obra.
- **Novos colaboradores** (`atlas/colaboradores.py`): lê a view "Cadastro de colaboradores" de
  Conexões > Protheus (colunas FILIAL, MAT, NOME, ADMISSA, DEMISSA, FUNCAO, SETOR; a filial 0902
  vira M.902) na periodicidade do card da aba Avisos, pela tarefa "ATLAS - E-mails". A primeira
  leitura só guarda quem já existe, sem avisar. Depois, é novo quem tem registro inédito, sem
  demissão e admissão nos últimos 45 dias (transferência cria registro com admissão antiga).
  Filial sem contato ou envio com falha fica pendente para a próxima leitura. O envio retroativo
  manda os admitidos nos últimos N dias, mesmo já avisados. CPF e e-mail do colaborador não são lidos.

## Relatórios em PDF

Todo PDF do ATLAS usa `atlas.pdf.AtlasDocTemplate` no lugar do `SimpleDocTemplate` do reportlab: ele
põe em todas as páginas o rodapé padrão (logo do sistema + "Sistema de Auditoria de Máquinas e
Infraestrutura - ATLAS", discreto, à direita). A margem inferior precisa ter ao menos 12 mm.

## Modo de teste (cópia local)

`ATLAS_MODO_TESTE=1` no `.env`: nenhuma tarefa agendada executa (`agendamento.claim`), os e-mails
agendados não saem, os widgets não disparam leitura do Graph, solicitações de desbloqueio não são
processadas e bloquear/desbloquear máquinas devolve erro sem chamar o Absolute. O topo das telas
mostra o selo "Modo de teste". Os botões de atualização manual continuam funcionando.

## Script: notebooks despachados (CSV do Power BI)

`scripts/despachos_notebooks.py` (atalho: `scripts/despachos_notebooks.bat`, que usa o `venv`
do projeto): `sync_emc` (atualiza o cache da EMC) → exporta os despachos de notebooks
(`dispatch_items` com `origem` registro ou mapa) para `exports/despachos_notebooks.csv` (UTF-8
com BOM, separador `;`). Não lê mais os mapas `.xls`.

- Colunas do CSV: `Patrimonio`, `Numero_Serie` (últimos 8 dígitos do `serie` da EMC),
  `Numero_Contrato`, `Data_Modificacao`, `Status` (OK/Erro), `Multiplos_Patrimonios`,
  `Celula_Original`, `Descricao`, `Arquivo`, `Linha`.
- Parâmetro `--saida` (padrão vem de `Config`).
- Credenciais da EMC: as mesmas de Configurações (o script roda com `create_app()` e grava
  no `instance/sami.db` — cache da EMC, `dispatch_items` e `sync_state`, com
  `last_synced_by = "script (<usuário>)"`).
- `.bat` é para uso manual (sem argumentos pausa no fim, para ler o resultado).
- **Execução agendada**: agendar o `.py` direto, com `venv\Scripts\pythonw.exe` (sem
  janela) e caminho absoluto do script — não depende do diretório de trabalho.
  Acompanhamento pelo log `logs/despachos_notebooks.log` (rotativo, 5 × 1 MB).
  Falha passageira da EMC é tentada de novo (30s/2min/5min; 401 não repete) e CSV
  travado por Excel/Power BI também (15s/30s/1min/2min).
- Código de saída: 0 ok; 1 pasta/credencial/EMC indisponível; 2 algum mapa não pôde ser
  lido (os demais são gravados mesmo assim); 3 não foi possível gravar o CSV.

## Sobre a API do Absolute

A documentação em PDF fornecida pela Absolute (362 páginas, não versionada no
projeto — recebida fora da pasta `Documentação/`) é, na prática, um PDF com texto
vetorizado sem camada de texto selecionável — não foi possível extrair via OCR
local. A implementação em `atlas/absolute_client.py` foi construída
a partir da documentação pública idêntica em https://api.absolute.com/api-doc/doc.html
(mesmo conteúdo do PDF) e do OpenAPI spec oficial baixado de lá. Pontos-chave:

- Toda chamada é um único `POST {api_host}/jws/validate` com o corpo sendo uma
  string JWS (JSON Web Signature) compacta — método, uri, query-string e payload
  reais ficam assinados dentro do JWS, não na URL/verbo HTTP real.
- Autenticação simétrica: `alg=HS256`, `kid=token_id`, assinatura HMAC-SHA256 com
  a secret key. Ver `atlas/absolute_client.py::_build_jws`.
- `GET /v3/reporting/devices` — paginado via `metadata.pagination.nextPage`.
- `POST /v3/actions/requests/freeze` — cria um pedido de bloqueio (`OnDemand`).
- `POST /v3/actions/freeze/remove-freeze` — desbloqueia.

Testado manualmente contra `api.absolute.com` com um token/secret inválidos: o
servidor responde `401` (não `400`), confirmando que o formato da assinatura
JWS está correto — falta apenas um token real da conta para uso em produção.
Validado em produção com credenciais reais: 866 dispositivos sincronizados com sucesso.

**Bug real já encontrado e corrigido**: a resposta de sucesso do `remove-freeze` (HTTP 202)
normalmente não traz `data.requestUid` no corpo, diferente do `freeze`. A primeira versão
de `atlas/block_actions.py` usava a presença de `requestUid` para decidir se a ação foi
bem-sucedida — um desbloqueio real (confirmado no `audit_log` como `status="success"`)
aparecia com a mensagem em vermelho (falha) na tela. Corrigido retornando um `bool` de
sucesso explícito em vez de inferir pelo `requestUid`. Testado contra a API real: bloqueio
e desbloqueio de uma máquina real, confirmando a cor correta da mensagem nos dois casos.

## Sobre a API da EMC

Documentação: PDF "API Itens Contrato" fornecido pela EMC (3 páginas, texto
selecionável, não versionado no projeto — recebido fora da pasta `Documentação/`).
Resumo:

- `POST https://integracao.api.emc.com.br/v1/token?cnpj_cpf={cnpj}&chave_api={chave}`
  → `{"token", "validade"}`.
- `GET https://integracao.api.emc.com.br/v1/itenscontrato` com
  `Authorization: Bearer <token>` → lista de itens: `imobilizado`, `numeroContrato`,
  `serie` (chave de conciliação com o número de série do Absolute), `modelo`, `valor`,
  `dataInicio`, `cnpj`.
- A documentação não define explicitamente um campo de status "ativo/inativo" —
  a suposição de trabalho é que a presença do item na resposta de `itenscontrato`
  indica que a máquina ainda está contratada. **Validar essa suposição com a EMC ou
  observando a resposta real antes de usar isso como critério de auditoria** (hoje o
  cache é sobrescrito a cada sync, então um item que sai do contrato também some do
  cache local — mas essa informação ainda não é exibida em nenhuma tela).
- Chave de conciliação com o Absolute: **últimos 8 dígitos** do número de série,
  sempre normalizados a partir do `serie` da EMC (`atlas/emc_lookup.py::normalize_serial_key`).
  Se dois números de série completos diferentes tiverem os mesmos últimos 8 caracteres,
  a busca é ambígua — não observado nos dados reais até agora, mas vale ter em mente.

**Armadilha real já encontrada**: o domínio `integracao.api.emc.com.br` fica atrás de um
WAF (Sucuri) que bloqueia com `HTTP 403` (`Block ID: BNP005`, "Bad bot access attempt")
qualquer requisição cujo `User-Agent` identifique uma biblioteca HTTP automatizada — isso
acontecia mesmo com credenciais válidas, antes de a EMC sequer avaliar CNPJ/chave. A causa
só ficou clara inspecionando o corpo da resposta (era uma página HTML do Sucuri, não um JSON
de erro da EMC). Corrigido em `atlas/emc_client.py` enviando sempre um `User-Agent`/`Accept`
de navegador comum (`BROWSER_HEADERS`). Validado com credenciais reais após a correção:
1.478 itens de contrato sincronizados, com 841 de 861 dispositivos do Absolute (97,7%)
batendo pela chave de série — confirma que a regra dos últimos 8 dígitos está correta.

### Snapshots da API da EMC

`atlas/emc_snapshots.py`, mesmo modelo dos snapshots do Microsoft: a tarefa `ATLAS - Snapshot EMC`
(`scripts/sync_fontes.py emc_snapshot --agendado`, padrão todos os dias às 18:00, agenda em
Configurações > Conexões > EMC) grava em `emc_snapshots`/`emc_snapshot_items` tudo o que
`/v1/itenscontrato` devolveu (campos conhecidos + JSON completo do item em `raw`). Não há
retenção: nenhum snapshot é apagado por tempo (diários, manuais e os do "Atualizar dados" ficam até
alguém excluir na lista), para o histórico mensal do Acompanhamento EMC e as movimentações.
`emc_credential.snapshot_retention_days` ficou no banco, sem uso.

## Fuso horário (horário de Brasília)

Todo horário **exibido ou exportado** pelo ATLAS está no horário de Brasília
(`America/Sao_Paulo`, `atlas/timezone.py`); o banco continua gravando em **UTC**
(`datetime.utcnow()`), como sempre — os dados antigos seguem válidos e contas de intervalo
(ex.: 30 min entre sincronizações) não dependem de fuso.

- Templates: sempre `{{ dt|brt }}` (ou `{{ dt|brt('%d/%m %H:%M') }}`), nunca
  `dt.strftime(...)` direto num campo do banco.
- Python (CSV, mensagens): `timezone.format_brasilia(dt, fmt)` / `to_brasilia(dt)`.
- Filtro por data (Registro): os dias escolhidos são dias de Brasília, convertidos para UTC
  com `brasilia_day_start_utc` antes de comparar com `created_at`.
- Exceção: `dispatch_items.data_modificacao` (Módulo 5) já é gravada em horário de Brasília
  (`file_mtime_brasilia`), porque é data de arquivo comparada com o calendário local.
- Também em Brasília: título do pedido de bloqueio enviado ao Absolute, log do script
  agendado, coluna `data_hora_brasilia` do CSV do Registro e a data de último login do CSV
  de Inconsistências contratuais.
- Windows não traz a base de fusos: depende do pacote `tzdata` (requirements.txt).

## Perfis: administrador x usuário

Cada usuário tem o checkbox **Administrador** no cadastro (Usuários → Editar/Novo;
`users.is_admin`). Só administradores veem e acessam **Usuários** e **Configurações**
(inclui salvar credenciais, filiais e o CSV de Inconsistências contratuais); os demais
usam normalmente Início, Ferramentas e Registro.

- A trava é por blueprint (`bp.before_request(require_admin)` em `usuarios.py` e
  `settings.py`, função em `atlas/auth.py`), então rotas novas nesses blueprints já nascem
  protegidas. Esconder o link no menu (`base.html`) é só conveniência.
- Sempre sobra ao menos um administrador ativo: ninguém tira o próprio perfil de
  administrador nem desativa/rebaixa o último administrador ativo.
- Ao criar a coluna num banco existente (`atlas/db_migrations.py`), o usuário ativo mais
  antigo vira administrador — antes do perfil, todos acessavam tudo.
- Recuperação (nenhum administrador consegue entrar):
  `venv\Scripts\python -m flask --app run.py create-user <login> --admin`
  (cria ou redefine a senha e marca como administrador ativo).
- Trocar o login (a tela não permite, porque o login fica gravado como texto em todas as
  colunas "quem fez" — `*_by`): com o serviço parado,
  `venv\Scripts\python -m flask --app run.py rename-user <login-atual> <login-novo>`.
  Mostra quantos registros de cada tabela serão atualizados, pede confirmação e troca o
  login no cadastro e no histórico numa única transação (a senha não muda).
- Excluir um cadastro sem registros (criado por engano, conta Microsoft errada, pedido de acesso
  que não será aprovado): `venv\Scripts\python -m flask --app run.py delete-user <login>`
  (`atlas/usuarios_exclusao.py`). Ter entrado no ATLAS não impede: sessões, navegadores
  liberados, preferências de tela, obras, papel no widget e vínculo Microsoft saem junto. Recusa
  se o login aparece em qualquer coluna `*_by` (fora os e-mails gerados só pelo login) ou se é o
  único administrador ativo — nesses casos, desativar.
- Mesma pessoa com outra conta Microsoft: trocar o e-mail no cadastro desfaz o vínculo com a conta
  antiga (`users.entra_oid`); o próximo login com a conta do e-mail novo usa o mesmo usuário.

### Permissões por tela

Além do perfil, o cadastro tem **Permissões** (`User.PERMISSIONS`, uma coluna `can_<id>` cada).
**Faturamento** (`users.can_faturamento`): Microsoft > Faturamento e as próximas telas
de faturamento. **Licenças de software** (`users.can_licencas`): Softwares > Contratados e adicionar
softwares à blacklist/whitelist em Softwares > Geral. **Editor** (`users.can_patch_notes`): Novidades —
gerar, revisar, editar e publicar os patch notes e ver quem leu cada edição. Administradores têm todas as permissões (`User.has_permission`); a marcação vale
para os demais usuários.

- A trava é por blueprint: `bp.before_request(require_permission("faturamento"))` (`atlas/auth.py`).
- Módulo do catálogo com `permission="faturamento"` (`atlas/catalog.py`) some do menu e da tela
  Início para quem não tem a permissão (`visible_categories`).
- Tela nova de faturamento: as duas linhas acima. Permissão nova: entrada em
  `User.PERMISSIONS`, coluna `can_<id>` no model e em `atlas/db_migrations.py`.

### Perfil Sede x Obra x Widget

O cadastro tem o **Perfil** (`users.perfil`): **Sede** (como sempre), **Widget** ou **Obra**, com as
**obras** do usuário (`user_obras`; filiais do de-para de contratos da EMC, ex.: `M.450`; pode
ter mais de uma). Administrador acessa tudo, qualquer que seja o perfil — o cadastro não deixa
marcar Obra + Administrador. Regras em `atlas/obras.py`:

- Usuário de obra só vê a seção **Dispositivos** (Geral, Nome do Dispositivo, Windows 10,
  Solicitar Devolução e Solicitar Locação) — sem Início, Registro, Envio à Obra, Usuários e Configurações.
- Nunca bloqueia/desbloqueia nem dispara "Atualizar dados" (sem seleção nem barra de ações).
- Só enxerga as máquinas das obras marcadas (filial pela EMC), inclusive nos CSVs.
- A trava vale para todas as requisições (`before_app_request` em `atlas/auth.py`,
  lista `OBRA_ENDPOINTS`): rota fora da lista volta para Solicitar Devolução.
- Lê as **Novidades** (`novidades.*` em `OBRA_ENDPOINTS`); a edição e a publicação ficam no
  blueprint `novidades_editor`, fora do alcance do perfil.

Perfil **Widget** (`User.is_widget_only`): nenhuma tela do ATLAS pelo navegador, só os widgets da área
de trabalho (Consulta de Colaboradores e, se tiver papel em Configurações > Microsoft, o Widget de
Licenças). O login pela tela (senha ou conta Microsoft) é recusado com aviso, e uma sessão aberta cai
na próxima requisição se o perfil mudar (`atlas/auth.py`). Sem permissões de tela e não pode ser
administrador; não recebe o aviso de solicitações de bloqueio (só a sede, `User.is_sede`).

## Novidades (patch notes semanais)

> **Descontinuadas em 2026-11-27.** Desligadas por padrão (`NOVIDADES_ATIVAS` em `atlas/config.py`,
> variável `ATLAS_NOVIDADES`): rotas `/novidades*`, `/registro/novidades*` e `/configuracoes/patch-notes*`
> respondem 404; somem o megafone, a aba Configurações > Patch notes, Registro > Novidades e a
> permissão Editor no cadastro (o valor gravado não é alterado); agenda, importação do
> `CHANGELOG_PACOTE.json` e `flask patchnotes-importar` não rodam; o `build_package.ps1` só gera o
> changelog com `-Changelog`. Tabelas `patch_note_*` e imagens em `instance\patch_notes` ficam
> intactas. Para religar: `ATLAS_NOVIDADES=1` no `.env` e reiniciar o serviço. O texto abaixo descreve
> a funcionalidade quando ligada.

Edições curtas sobre o que mudou no ATLAS. O **conteúdo** é focado no que mudou para o perfil **Obra**
(Sede preparado, desligado), mas **todos** os usuários ativos (obra, sede, administradores) leem e recebem o aviso.
Regras em `atlas/patch_notes.py`, IA em `atlas/patch_notes_ai.py`, telas em `atlas/blueprints/novidades.py`
e configuração em `atlas/blueprints/settings_patch_notes.py`.

- **Implementações**: o pacote traz `CHANGELOG_PACOTE.json` (gerado pelo `installer\build_package.ps1`
  com os commits desde o pacote anterior). O ATLAS importa o arquivo ao subir (tabela
  `patch_note_implementations`, idempotente pelo hash; implantado em = data da importação). Manual:
  `flask --app run.py patchnotes-importar <arquivo>`.
- **Convenção de commit**: linhas no fim da mensagem `Obra: <texto em linguagem de usuário>` (e
  futuramente `Sede: ...`) para tudo que muda algo visível àquele perfil. O rascunho dá prioridade a elas.
- **Rascunho**: implementações do período (padrão 7 dias) que ainda não saíram numa edição publicada →
  telas consideradas (de `OBRA_ENDPOINTS`, com mapa prefixo de arquivo → tela; `base.html`, `_ui.html`,
  `_listagem.html` e `static/adminlte/js/atlas*` contam como a tela virtual "Todas as telas", porque o
  que muda neles aparece também para a obra) e palavras-chave
  (incluir sempre / ignorar) → **filtro de envio** → IA (Gemini, `generateContent` com
  `responseMimeType: application/json`, chave só no cabeçalho `x-goog-api-key`).
- **Filtro de envio** (`sanitize_line`, `build_payload`): para a IA vão só as linhas `Obra:`, o assunto e
  até 4 tópicos do commit (estes só quando não há linhas `Obra:`; primeiro os que citam as telas
  consideradas), já limpos, e o nome amigável das telas. `>` entre espaços (caminho de menu,
  "Configurações > Notificações") é texto; grudado (`->`, `a>b`) é tratado como código.
  São removidos e-mails, URLs, IPs, caminhos UNC/locais, pastas e arquivos, nomes de servidor, contas de
  serviço, variáveis, identificadores de código, hashes e tokens; linha que fala de API, chave, senha,
  servidor, banco, script, log etc. é descartada inteira. README/CONTEXTO/DEPLOY nunca vão. O conteúdo
  exato enviado fica na edição (botão "O que foi enviado à IA").
- **Sem emojis**: regra fixa no prompt, limpeza da resposta, do modelo fixo, ao salvar, ao publicar e no aviso.
- **Fallback**: sem chave, cota estourada ou erro da IA → rascunho pelo modelo fixo a partir das linhas
  `Obra:`, com aviso no topo para o editor (registro `falha_ia`).
- **Agenda**: Configurações > Patch notes (dia, horário, período). Conferida pela tarefa "ATLAS - E-mails"
  (`notifications.run_scheduled`); não roda no modo de teste. Ao gerar, avisa Editores/Administradores
  por e-mail (conta escolhida) e no megafone (badge amarelo = rascunho para revisar).
- **Revisão** (Editor ou Administrador): título, introdução e itens em markdown com pré-visualização,
  ligar/desligar, reordenar, colar/arrastar imagens por item (`instance\patch_notes\`, no backup).
  Regerar com edições manuais pede confirmação.
- **Publicar**: pop-up com o foco, quantos recebem o aviso e quem está sem e-mail. Publicado
  é imutável; "Despublicar" só administrador, com motivo no registro.
- **Aviso no Teams**: POST no webhook do Power Automate (formato em DEPLOY.md, "Novidades"). Falha não
  desfaz a publicação ("Reenviar aviso"); bloqueado no modo de teste.
- **Leitura**: megafone no cabeçalho, ao lado da tela cheia, com badge das edições não lidas (última
  leitura em `get_pref/set_pref`, chave `novidades.ultima_leitura`). Markdown renderizado com o HTML
  escapado (sem dependência nova).
- **Quem abriu e quem leu** (`patch_note_reads`), visível só para Editores/Administradores: "abriu" = a
  edição apareceu na tela Novidades da pessoa; "leu" = ficou ao menos metade visível por 4 segundos.
  Lista todos os usuários ativos, inclusive quem não abriu.
- **Registro > Novidades** (`patch_note_log`): importação, rascunho gerado/editado, imagens, emojis
  removidos, publicação, despublicação, aviso enviado/falhou/bloqueado, configuração.
- Testes: `venv\Scripts\python.exe -m unittest discover -s tests -v`.

## Dispositivos > Solicitar Devolução

Obra devolve itens locados da EMC à sede, que devolve à EMC (`atlas/devolucoes.py`,
blueprint `devolucao`). "Nova solicitação" lista os itens de contrato da EMC da obra (contrato
-> filial em Configurações), com observação por item; nada é gravado antes da tela de
confirmação.

O **status é por dispositivo** (devoluções parciais são comuns: alguns itens andam, outros
ficam esquecidos). A lista mostra um dispositivo por linha, ligado à solicitação de origem
(nº, data, filial, solicitante); os indicadores contam dispositivos. Cada linha abre o pop-up
da solicitação com o andamento daquele dispositivo (datas de cada etapa), os demais itens com
o status de cada um, o histórico e o **mapa de movimentação** (LOG.FP-25) em Excel e PDF.
Ao abrir a tela, o filtro de Status vem com todos os status menos "Devolução Concluída", para
todos os usuários (o formulário manda `filtrado=1`; desmarcar tudo mostra todos).

**Dias em cada etapa** (lista e pop-up; `ReturnRequestItem.stage_days`): para cada dispositivo,
quantos dias ele ficou em Logística, Nota Sede e Nota EMC, do dia em que chegou à etapa até o
dia em que chegou à seguinte; a etapa atual conta até hoje, e o total vai da solicitação até a
conclusão (ou hoje). As etapas de nota usam a data da nota (`C6_DATFAT`); etapa pulada fica "—".

Status de cada dispositivo (só avança):

1. **Entregue na logística - Obra** — ao registrar a solicitação.
2. **Nota Emitida para Sede** — na view do Protheus "Movimentação de dispositivos" (Configurações >
   Conexões > Protheus, padrão `VIEW_BI_TI_MOV_LOCADO`): patrimônio no `C6_DESCRI`,
   `ORIGEM` = qualquer filial que não a sede (o código no Protheus nem sempre é o da filial da
   EMC: `M.451` já veio com `ORIGEM` `0440`), `DESTINO` = `0001`, `C6_DATFAT` a partir do dia
   da solicitação.
3. **Nota Devolução EMC Emitida** — patrimônio no `C6_DESCRI`, `ORIGEM` = `0001`,
   `A2_NOME` = `EMC TECNOLOGIA LTDA`, `C6_DATFAT` a partir da nota da etapa 2. Item que estava
   na própria sede (sem nota obra -> sede) vai direto da etapa 1 para a 3, com a etapa 2
   pulada; aí vale nota de até 30 dias antes da solicitação (`NOTA_EMC_ANTES_DIAS`).
4. **Devolução Concluída** — o patrimônio não consta mais nos itens de contrato da API da EMC.

No `C6_DESCRI` o patrimônio tem que aparecer como número inteiro; números de nota
("NFE: 89036", "NF EMC 97589") são ignorados. A conferência roda junto da tarefa agendada
"ATLAS - EMC" (`scripts/sync_fontes.py emc`) e pelo botão "Conferir status agora" (só sede).

**Excluir** (só administradores, botão no pop-up com confirmação; rota `devolucao.excluir`):
a solicitação sai da lista e da conferência de status e os itens ficam livres para outra
devolução. O registro continua no banco (`return_requests.deleted_at`/`deleted_by`, mais um
evento no histórico).

## Dispositivos > Solicitar Locação

Pedido de equipamentos locados da EMC (desktop, monitor, notebook, tablet) — regras em
`atlas/locacoes.py`, tela no blueprint `locacao` (mesmo desenho da Solicitar Devolução: uma
**vaga** por linha, pop-up da solicitação, exclusão lógica, histórico de eventos, status da vaga
que só avança). Número sequencial `LOC-000123` (`rental_requests.id`).

### Parte 1 — abertura, aprovação e envio à EMC

- **Linhas** (tipo + quantidade) e uma **vaga** (`rental_slots`) por unidade: matrícula e nome
  do colaborador (opcionais), motivo **Aquisição** ou **Troca** e, na Troca, o **patrimônio a
  substituir** — obrigatório e validado contra os itens de contrato da EMC da filial (de-para
  contrato -> filial). Vaga sem matrícula ou nome torna a **Observação** obrigatória.
- **Notebook**: perfil **Padrão**, **Intermediário** ou **Alto Desempenho** (`rental_slots.perfil`);
  toda vaga tem **justificativa** (`rental_slots.justificativa`), obrigatória no notebook
  Intermediário ou Alto Desempenho e em toda vaga pedida na **Troca** (menos o monitor gerado do desktop).
  Na Troca, a **sede edita a justificativa** no pop-up até o envio à EMC (`locacoes.edit_justificativas`;
  "Aprovar e enviar" e "Enviar à EMC" gravam junto o que foi digitado; o texto anterior fica no histórico,
  evento "Justificativa editada"). Perfil e justificativa vão na tabela de vagas do e-mail à EMC.
- **1 desktop = 1 monitor**, salvo quando o solicitante desmarca **"Enviar monitor junto"** na vaga do
  desktop (vem marcado; campos `<chave>__monitor_campo` + `<chave>__monitor`, sem o campo o monitor vai).
  Os desktops com monitor geram uma linha automática de monitores
  (`rental_request_lines.origem = "desktop"`), cada monitor ligado ao desktop
  (`parent_slot_id`) e com o mesmo colaborador. O monitor gerado pode ter um patrimônio a
  substituir próprio (opcional; preenchido, vira Troca). Monitores avulsos são outra linha.
- **"De Acordo"** do gerente/responsável obrigatório quando há vaga de **Aquisição** (só Troca
  dispensa; `locacoes.de_acordo_required`; no e-mail, o marcador `{{ de_acordo }}` some sem anexo): `.msg`, `.eml`, imagem (JPG, PNG, WEBP,
  GIF) ou PDF, até 20 MB, conferido pela assinatura do arquivo; guardado em
  `instance/locacao_de_acordo/<ano>/<uuid>.<ext>` (fora do git; `LOCACAO_DE_ACORDO_DIR` muda a
  pasta nos testes) e baixado pelo pop-up.
- **Perfis**: obra pede só para as obras dela e precisa da aprovação de um usuário sede;
  rejeição exige justificativa; o solicitante corrige e **reenvia** a rejeitada (mesmo número,
  evento "reenviada"). Aberta pela sede, vai direto à EMC.
- **Envio**: e-mail para os endereços de Configurações > Conexões > EMC, "Solicitações de
  locação" (vários, separados por `;`), pela conta escolhida lá, com **cópia para o
  solicitante** e o "De Acordo" anexo (`mailer.send_mail` ganhou `cc` e `attachments`, SMTP e
  Graph; registro em `email_log`, tipo "Solicitação de locação (EMC)"). Assunto padrão
  `[ATLAS LOC-000123] Solicitação de locação — <filial>`; corpo com filial, contrato, itens,
  vagas e observação, e o destaque `{{ aviso_chamado }}` pedindo o código no TICKET do
  comprovante. **O código vai sempre**: se o modelo personalizado tirar `{{ numero }}` do assunto
  ou `{{ aviso_chamado }}` do corpo, `email_subject`/`email_html` os acrescentam. O **texto do aviso**
  também é editável em cada modelo (campo próprio na tela do modelo, `locacao_aviso_template` /
  `troca_aviso_template`; marcadores simples como `{{ numero }}` e `{{ filial }}`; vazio = padrão;
  a caixa amarela é fixa). Solicitação **só de Troca** vai para o "E-mail para solicitações de
  troca" (`troca_emails`; vazio = o de locação), com a mesma conta e a mesma cópia para o
  solicitante e o aprovador (`locacoes.recipients`). Assunto e corpo são **editáveis** em Configurações > Conexões > EMC >
  "Modelo do e-mail" (mesma tela do modelo das inconformidades, `templates/email_modelo.html`):
  marcadores `{{ numero }}`, `{{ filial }}`, `{{ contrato }}`, `{{ solicitante }}`,
  `{{ solicitante_email }}`, `{{ data }}`, `{{ total }}`, `{{ aviso_chamado }}`, `{{ dados }}`, `{{ itens }}`,
  `{{ colaboradores }}` (vaga, matrícula e nome do colaborador e perfil do dispositivo), `{{ vagas }}` e
  `{{ observacao }}` (tabelas em `templates/email/locacao_emc_blocos.html`),
  pré-visualização ao vivo com um exemplo fictício ou uma solicitação existente, "Restaurar
  padrão"; vazio no banco = padrão de `locacoes.DEFAULT_SUBJECT/DEFAULT_BODY`. **Troca tem modelo
  próprio**: solicitação em que todas as vagas são Troca (`locacoes.is_troca`; monitores gerados não
  contam) usa "Modelo do e-mail de troca" (`/configuracoes/emc/troca/modelo`, colunas
  `emc_credential.troca_*`, padrão `DEFAULT_TROCA_SUBJECT/BODY`), que diz que é troca e traz
  `{{ trocas }}` (vaga, patrimônio a substituir, colaborador, perfil e justificativa do solicitante),
  `{{ patrimonios_troca }}` e `{{ justificativas }}`; com alguma vaga de Aquisição vale o da locação. "Ver e-mail para
  a EMC" no pop-up mostra o e-mail daquela solicitação sem enviar. Falhou ou falta configuração: fica "Aprovada — envio à EMC pendente" e a
  sede reenvia pelo pop-up. **Modo de teste: nada é enviado** (o fluxo segue, com evento
  avisando).

Situação da solicitação: Aguardando aprovação → Rejeitada ↔ Reenviada → (Aprovada — envio
pendente) → Enviada à EMC → Parcialmente atendida → Em entrega à obra (a EMC entregou tudo, falta chegar à
obra) → Atendida / Encerrada com saldo (só com todas as vagas concluídas).

### Parte 2 — recebimento (remessas da EMC)

A EMC não devolve número de pedido, O.S. nem NF ao registrar o pedido, e uma solicitação pode
chegar em várias NFs/O.S. A ligação é **pelo chamado do comprovante de entrega**: o e-mail à EMC
pede o código da locação (`LOC-000123`) no campo **TICKET** do comprovante (texto livre: hoje vem
"CHAMADO #56577", "CHAMDO: 59772"), e o ATLAS lê esse campo (`comprovante_pdf.TICKET_RE`).

- **Remessa** (`emc_remessas`, uma por `nNF`) e seus patrimônios (`emc_remessa_itens`):
  - **XML da NF-e por e-mail** (`atlas/nfs_emc.py`): mesmo `MailboxClient` e mesma caixa/login
    dos comprovantes (Graph Mail.Read, somente leitura; controle em `emc_nf_messages`),
    remetente/assunto próprios em Configurações > Conexões > Comprovantes EMC, "NF-e de
    remessa de locação". Só o anexo XML; só NF-e do emitente com o CNPJ configurado (vazio =
    nome do emitente com "EMC") e `natOp` "Remessa de Locação". Lê `nNF`, chave, `dhEmi`,
    `PAT: <patrimônio>` em `xProd`, e no `infCpl` `CONTRATO No`, `MOVIMENTAÇÃO`, `O.S`,
    `CONTATO:` e um eventual `LOC-xxxxxx`. Destinatário com CNPJ de filial `0001` = matriz.
    XML com DTD/entidades é recusado. Tarefa "ATLAS - NFs EMC" (`scripts/sync_fontes.py nfs
    --agendado`), botão "Ler NFs agora" e "Importar XML" (à mão) na tela Recebidos.
  - **API como reserva**: `sync_emc` grava `nf_remessa` e `data_troca` em
    `emc_contract_items`. Só **item novo no cache** (série que não existia; o primeiro sync não
    conta) com `nf_remessa` ainda sem remessa e `dataInicio` dos últimos 60 dias gera a remessa
    (origem `api`). Quando o XML chega depois, completa O.S., movimentação, contato e chave, sem
    duplicar patrimônios.
  - **Comprovante de entrega** lido (`locacoes.apply_receipt`, chamado por
    `comprovantes_emc.process_receipts`): grava O.S. e data de entrega na remessa (por O.S. ou
    patrimônio) e, por patrimônio, o chamado (`emc_comprovante_refs`), que vale também se o
    comprovante chegar antes da remessa (até 30 dias).
- **Transferência entre obras nunca abate saldo**: o item muda de contrato mas mantém
  `nfRemessa`; não é item novo no cache e a NF de remessa é do envio original.
- **Vínculo** (`locacoes.link_item` / `_apply_ref`), por patrimônio novo:
  - remessa sem comprovante → **Aguardando comprovante** (aba própria; não é pendência). Sem
    comprovante em `AGUARDANDO_DIAS` (10) dias, vira pendência;
  - chamado com o número de uma solicitação (`ticket_request_id`: "LOC-000123", "LOC 123",
    "CHAMADO: 123"; sem "LOC", só um número único) que está na EMC, é da mesma filial da remessa
    e tem vaga livre do tipo (tipo pela descrição: `device_type.rental_tipo`) → vínculo
    **automático** na primeira vaga livre do tipo;
  - qualquer outro caso (sem chamado, chamado que não é de solicitação, outra filial, sem saldo,
    solicitação encerrada) → **Recebidos sem solicitação**, com o motivo (`chamado_nota`) e
    sugestão: a solicitação citada, se estiver aberta; senão a `LOC-xxxxxx` citada no `infCpl`
    da NF ou a mais antiga da filial com saldo do tipo. O saldo sozinho **não vincula**.
  - Tela Recebidos (sede), abas **Pendências / Aguardando comprovante / Removidos**: vincular a
    qualquer solicitação aberta, corrigir o tipo, **remover da lista** (um ou vários marcados,
    motivo opcional; enquanto nem todas as obras pedem pelo ATLAS chegam muitos equipamentos sem
    solicitação) e "Voltar às pendências". Removido só volta sozinho se um comprovante citar o
    número de uma solicitação válida (aí vincula).
  - Todo vínculo, desvínculo e troca entra no histórico. Entrega parcial deixa "Parcialmente
    atendida"; a sede pode **encerrar o saldo** restante (com motivo).
- **Vaga x colaborador**: a sede reorganiza os patrimônios entre as vagas do mesmo tipo
  ("Salvar troca de patrimônios entre vagas"); a obra troca na **confirmação do recebimento**
  (marca as vagas recebidas). O andamento acompanha a máquina; a troca registra quem fez.
  Por vaga, o pop-up mostra o **usuário logado no Absolute** da máquina com aquela série (só
  conferência).

Status da vaga (só avança; desvincular é a exceção, como correção da sede):
Solicitado → Aguardando aprovação (só obra) → Enviado à EMC → Remessa emitida → **Recebido na
sede** (todo tipo: comprovante de entrega da EMC lido para o patrimônio — `receive_by_comprovante`,
com a data do comprovante —, também quando o vínculo é manual; sem comprovante, a sede confirma)
→ **Enviado à obra** (`check_progress`, na tarefa "ATLAS - EMC" e no botão de conferência: nota na
view do Protheus "Movimentação de dispositivos" com o patrimônio no `C6_DESCRI`, `ORIGEM` = `0001`,
`DESTINO` uma obra — não `0001` nem nota para a EMC, que é devolução — e `C6_DATFAT` no dia do
comprovante ou depois; destino diferente da obra da solicitação avança e avisa no histórico; ou
confirmação manual da sede) → Concluído (recebimento confirmado). O Envio à Obra (registros de
envio e comprovantes de desktop) não muda mais o status das vagas. "Dias em cada etapa" como na devolução
(`RentalSlot.stage_days`).

**Troca → devolução**: vaga de Troca concluída mostra **"Devolução pendente"** (pop-up, lista,
Início da sede e da obra) com botão que abre Solicitar Devolução já com o patrimônio marcado;
quando existe uma devolução desse patrimônio, as duas solicitações ficam ligadas (link nos dois
pop-ups) e o aviso some. A devolução nunca é criada sozinha.

**Sininho por vaga** (coluna da lista, como na Solicitar Devolução; `rental_slot_watches`): começa
desligado para todos; qualquer usuário que vê a solicitação liga/desliga
(`locacao.sininho`). Cada mudança de status da vaga, a rejeição e a exclusão entram numa fila da
sessão do banco (`locacoes._queue`) e `notify_watchers` manda um e-mail por usuário e solicitação,
pela conta de Configurações > Notificações > Avisos (a mesma das devoluções) — ao fim de cada
requisição (`after_request`) e no fim de cada execução de `scripts/sync_fontes.py`. Quem fez a
mudança não é avisado; rollback esvazia a fila; modo de teste ou usuário sem e-mail: só o sininho
do topo.

Exclusão: o solicitante enquanto não foi à EMC; administrador sempre (patrimônios já
vinculados voltam para Recebidos sem solicitação). Testes em `tests/test_locacao.py`; a NF-e de
exemplo fica em `tests/fixtures/` sem a assinatura digital.

## Sininho do topo (notificações)

Ícone de sino ao lado do megafone das Novidades (`templates/base.html`; regras em
`atlas/avisos.py`, telas no blueprint `avisos`, tabela `user_notifications`). **Todo e-mail que
o ATLAS manda** passa por `notifications._send_logged`, que grava uma notificação para cada
destinatário (para e cópia) que é usuário ativo do ATLAS — com assunto, começo do texto, o corpo
do e-mail e o caminho da tela (`link`, quando quem envia informa: locação, devolução, aprovações,
pedidos de acesso, Novidades, licenças). Grava mesmo quando o e-mail falhou; no modo de teste,
os avisos que existiriam (sininho das devoluções/locações, cópia da solicitação à EMC) ficam só
no sininho. Fora: código de verificação do login e e-mail de teste da conta.

- Número vermelho = não lidas; o menu mostra as 8 mais recentes (não lidas em destaque),
  "Marcar todas como lidas" e "Ver mais" (`/avisos/`, com filtro "Só as não lidas").
- Clicar marca como lida e abre a tela do ATLAS (ou o e-mail, `/avisos/<id>`, num iframe
  `srcdoc` com sandbox sem scripts). Cada usuário só vê as próprias (perfil Obra incluído).
- Notificações com mais de 180 dias são apagadas pela tarefa "ATLAS - E-mails".

## Nome do colaborador pela matrícula

Em toda tela com campo de matrícula (Solicitar Locação, Desbloqueio, Contratados: nova licença e
"Trocar colaborador"), o nome vem sozinho ao digitar (pausa de 600 ms, a partir de 3 caracteres)
ou ao sair do campo: `static/adminlte/js/atlas-matricula.js` (marcação `data-matricula-lookup`,
`data-matricula-nome`, `data-matricula-cc`, `data-matricula-scope`) e a rota
`colaborador.matricula` (liberada para o perfil Obra). Consulta a view de colaboradores do
Protheus (`colaboradores.find_by_matricula`); sem Protheus, o último snapshot do Faturamento
Microsoft. Só troca um nome vazio ou preenchido pela própria busca (nome digitado à mão fica);
matrícula com mais de um registro fica com o ativo e oferece os outros como sugestão.

## Login e sessão

Login é exigido sempre que o ATLAS é reaberto — antes, navegadores que restauram a sessão
(ou continuam rodando em segundo plano) entravam direto com o login antigo:

- A sessão é "permanente" com validade curta renovada a cada requisição
  (`PERMANENT_SESSION_LIFETIME = SESSION_IDLE_MINUTES`, padrão 30 min; env
  `ATLAS_SESSION_IDLE_MINUTES`) — ou seja, expira por inatividade.
- A sessão é amarrada a um `BOOT_ID` gerado a cada início do servidor
  (`atlas/auth.py::enforce_fresh_session`): reiniciar o servidor derruba todas as sessões.
  Efeito colateral em desenvolvimento: com `debug=True`, o auto-reload a cada arquivo
  salvo também pede login de novo.
- Sem "lembrar de mim" (`remember=False`); `Cache-Control: no-store` em todas as páginas
  (voltar/reabrir a aba depois de sair não mostra dados); formulário de login com
  `autocomplete="off"` e `next` aceitando só caminho relativo do próprio ATLAS.

### Login com conta Microsoft e pedidos de acesso

`atlas/entra_login.py`, configurado em Configurações > Geral > Login Microsoft (`MicrosoftLoginConfig`;
aplicativo de Conexões > SharePoint ou um próprio):

- Botão "Entrar com conta Microsoft" no login. Dois fluxos, escolhidos sozinhos pelo endereço:
  **redirecionamento** (authorization code + PKCE, retorno em `/login/microsoft/retorno`) quando
  `ATLAS_BASE_URL` é `https://` ou o ATLAS é aberto em localhost — o Entra ID só aceita retorno
  HTTPS —; senão **código de dispositivo** (microsoft.com/devicelogin), com a tela consultando o
  andamento a cada poucos segundos.
- Perfil lido em `GET /me` (permissão delegada `User.Read`); só membros do tenant (convidados
  recusados). O `id_token` vem direto do endpoint de token: confere `aud`, `iss` do tenant, `exp`
  e `nonce`, sem validar a assinatura (OpenID Connect Core 3.1.3.7).
- Vínculo: `users.entra_oid`; sem vínculo, pelo e-mail do cadastro (UPN ou mail), mantendo login e
  histórico. Sem cadastro: o usuário é criado como **pedido de acesso** (`access_status` =
  `pendente`, inativo, sem senha utilizável), os administradores recebem e-mail (conta de aviso
  da configuração) e o menu Usuários mostra o contador. Em Usuários: **Aprovar** (abre o cadastro
  para perfil e permissões; avisa o usuário por e-mail) ou **Recusar**.
- Chave "Exigir conta Microsoft": desliga o login por usuário e senha (e "Alterar senha"). Só liga
  quem já entrou uma vez pela Microsoft. Recuperação:
  `venv\Scripts\python -m flask --app run.py login-microsoft --desligar`.
- Administradores iniciais (ajuste único `admins_login_microsoft_2026_11` em
  `atlas/db_migrations.py`): luis.kara@milplan.com.br e maikon.bonomi@milplan.com.br.
- O Widget de Licenças também entra com a conta Microsoft (pelo navegador — ver "Login do widget"
  em Microsoft > Movimentações de Licenças); com **Exigir conta Microsoft**, só por ela.

### Verificação em duas etapas (código por e-mail)

`atlas/mfa.py`, ligada em Configurações > Contas de E-mail > "Verificação em duas etapas"
(`MfaConfig`, desligada por padrão; precisa de uma conta de envio ativa):

- Depois de usuário e senha corretos, o ATLAS envia um código de 6 dígitos ao e-mail do
  cadastro (`/login/verificacao`). O código vale 10 min, aceita 5 tentativas erradas e um
  novo só pode ser pedido após 60 s; no banco fica só o HMAC (`mfa_codes`).
- Confirmado o código, o navegador fica confiável pelo prazo configurado (padrão **90 dias**):
  cookie `atlas_mfa_<id do usuário>` com token aleatório, só o hash no banco
  (`mfa_trusted_devices`). Outro navegador/computador ou prazo vencido pede o código de novo.
  Mudar o prazo vale na hora para os navegadores já liberados.
- Trocar a senha (pela própria pessoa: os outros navegadores dela; pelo cadastro: todos) ou o
  e-mail encerra os navegadores liberados. No cadastro: "Exigir nova verificação".
- Usuário sem e-mail no cadastro não entra com a verificação ligada (a tela de configuração
  lista quem está nessa situação). Falha no envio também bloqueia — nunca entra sem código.
  Todo envio fica no log de e-mails (tipo "Código de verificação (login)"; o código não vai no assunto).
- Recuperação (conta de envio parou e ninguém entra):
  `venv\Scripts\python -m flask --app run.py mfa --desligar` (sem `--desligar`, mostra o estado).
- Não vale para o Widget de Licenças: no widget, a proteção extra é o login com conta Microsoft.

## Filtros das listagens

`atlas/table_filters.py` + macros em `templates/_filters.html`:

- **Texto** ("contém") para valores livres: nome da máquina, série, usuário, patrimônio.
- **Opções** (caixas de marcar, várias ao mesmo tempo; nenhuma = sem filtro) para colunas
  com valores conhecidos — cada blueprint declara em `CHOICE_COLUMNS` e monta as opções com
  `choice_options()`: Filial (filiais cadastradas + as que aparecem; "Sem filial mapeada"),
  Última ação (Bloqueio/Desbloqueio solicitado, Falha — repetir, "Nenhuma ação"), S.O.
  (Módulo 4), e no Registro Módulo (do catálogo), Ação, Status e Analista (usuários do ATLAS
  + quem já aparece no log). A querystring repete o parâmetro por opção
  (`?f_status=success&f_status=failed`); o valor comparado é o bruto (ex. `modulo1`), não o
  rótulo. "Sem valor" = `NONE_CHOICE` (`__none__`).
- Links de exportação que carregam filtros devem repassar a querystring inteira
  (`request.query_string`), não `**request.args` — este último perde as opções repetidas.

## Migrações de banco

Sem Alembic por ora — `db.create_all()` (rodado a cada `create_app()`) cria tabelas novas
(ex.: `dispatch_items`) mas não altera as existentes.
Colunas novas em models já existentes (ex.: `devices.os_name`/`os_build` para o Módulo 4)
entram em `atlas/db_migrations.py::_COLUMNS` e são adicionadas via `ALTER TABLE` idempotente,
rodado automaticamente a cada `create_app()`. Se a lista de migrações crescer muito, vale
migrar para Alembic de verdade.

## Próximos passos sugeridos

1. Cadastrar em Configurações a filial correspondente a cada número de contrato
   observado no cache real da EMC — sem isso a coluna Filial fica em branco mesmo
   com os dados sincronizados (Patrimônio não depende desse mapeamento, vem direto
   do `imobilizado` da EMC).
2. Rodar uma atualização de dados após o deploy do Módulo 4 — dispositivos sincronizados
   antes dele não têm `os_name` preenchido e não aparecerão na lista de Windows 10 até
   a próxima sincronização.
3. Implementar a leitura da view do Protheus (`pyodbc`) e o cache/CSV combinado
   Absolute+Protheus (seção 7.1 da especificação) — pré-requisito dos Módulos 2 e 3.
4. Módulo 2 (usuário logado x colaborador) e Módulo 3 (máquina sem registro) — reaproveitando
   `atlas/data_sync.py::sync_all`, `atlas/emc_lookup.py` (`build_emc_columns_by_device`),
   `atlas/table_filters.py`, `atlas/block_actions.py` (`latest_audit_by_device`,
   `last_action_label`) e `Device.active_query()`; ligar o módulo em `atlas/catalog.py`
   (preencher `endpoint`) e registrar o blueprint em `atlas/__init__.py`.
5. Decidir se/como "máquina ainda contratada" (ausência no cache da EMC) vira critério
   de auditoria ou coluna nas listagens.
6. Job/rotina de retenção de logs (seção 8: ex. 1 ano) — a tela Registro existe, mas
   ainda não há expurgo automático do `audit_log`.
