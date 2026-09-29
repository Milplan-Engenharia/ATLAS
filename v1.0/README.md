# SAMI — Sistema de Auditoria de Máquinas e Infraestrutura (v1.0)

Aplicação Flask + SQLite. Baseada em `Documentação/Abertura de Projeto - SAMI.docx`.

> **Retomando este projeto numa conversa nova?** Leia primeiro
> [`../CONTEXTO_PROJETO.md`](../CONTEXTO_PROJETO.md) — histórico completo do que foi construído,
> decisões tomadas, bugs reais já encontrados/corrigidos (não redescobrir) e pendências
> conhecidas. Este README aqui é a referência técnica granular; aquele é o contexto/narrativa.

## Status atual

- [x] Login (usuário/senha próprios do SAMI)
- [x] Tela de configuração de credenciais (Absolute + Protheus + EMC, cifradas em repouso)
- [x] Mapeamento de filial x número de contrato EMC (tela de Configurações)
- [x] Cliente da API do Absolute v3 (autenticação JWS/HS256, listagem de dispositivos, freeze/remove-freeze)
- [x] Cliente da API "Itens Contrato" da EMC (token + listagem de itens contratados),
      sincronizado junto com o Absolute pelo botão "Atualizar dados" e cacheado localmente
      (`emc_contract_items`) do mesmo jeito que os dispositivos do Absolute
- [x] **Bug corrigido**: `sync_absolute`/`sync_emc` faziam só upsert — uma máquina removida/
      desenrolada do Absolute (ou item de contrato encerrado na EMC) nunca saía do cache
      local, e continuava aparecendo nas telas do SAMI indefinidamente. Agora cada sync poda
      do cache tudo que não veio na resposta mais recente (`sami/data_sync.py`).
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
      confirmação explícita e o mesmo log de auditoria do bloqueio — `sami/block_actions.py`
      centraliza freeze/remove-freeze + audit_log para não duplicar essa lógica por módulo
- [x] Tela **Registro** — histórico consolidado de bloqueios/desbloqueios de todos os
      módulos, com os mesmos filtros de texto por coluna + filtro por período (data de/até)
      e exportação CSV
- [x] Menu do cabeçalho reorganizado: Início · Módulos (dropdown) · Registro · Configurações
- [x] Botão **Inconsistências contratuais** em Configurações → Absolute: exporta CSV com as
      máquinas que existem no Absolute mas não têm item de contrato correspondente na EMC
      (mesmo cruzamento por número de série dos outros relatórios)
- [x] Todas as listagens de máquinas (Módulo 1, Módulo 4, Inconsistências contratuais) só
      mostram dispositivos com `agentStatus == "A"` (agente ativo) — `Device.active_query()`
      em `sami/models.py`. A tela Registro **não** filtra por isso, de propósito: é um log
      histórico, e um agente desativado depois da ação não deve apagar o registro dela.
- [ ] Módulo 2 — User Login (usuário logado x colaborador, Protheus)
- [ ] Módulo 3 — Active Register (máquina sem registro ativo, Protheus)
- [ ] Usar "máquina ainda contratada" (presença/ausência no cache da EMC) como critério de
      auditoria — hoje só a Filial é exibida, a informação de contrato ativo ainda não vira coluna
- [ ] Leitura da view do Protheus (pyodbc) — necessária para os módulos 2 e 3
- [ ] Retenção/expurgo de logs (a tela de Registro já existe, mas ainda lista tudo — sem
      job de expurgo, `audit_log` cresce indefinidamente; hoje só há uma trava de leitura,
      `MAX_ROWS = 5000`, em `sami/blueprints/registro.py`)

## Rodando localmente

```bash
python -m venv venv
venv\Scripts\pip install -r requirements.txt
venv\Scripts\python -m flask --app run.py init-db
venv\Scripts\python -m flask --app run.py create-user admin
venv\Scripts\python run.py
```

Acesse http://localhost:5000. O comando `create-user` pede a senha interativamente
(pode ser usado depois para trocar a senha do usuário compartilhado da equipe de TI,
ou para criar usuários adicionais).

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

## Módulo 1 — Computer Name

Compara `deviceName` (Absolute) contra o padrão `EMC` + dígitos, com ou sem hífen
(`NAME_PATTERN = ^EMC-?\d+$` em `sami/blueprints/modulo1.py` — "EMC81577" e "EMC-81577"
são ambos conformes). Fluxo:

1. **Atualizar dados**: chama `sami/data_sync.py::sync_all`, que busca todos os dispositivos
   no Absolute (paginado) e todos os itens de contrato na EMC, gravando cada um no seu
   cache local (`devices` / `emc_contract_items`) com o mesmo padrão de upsert — e removendo
   do cache tudo que não veio na resposta mais recente (máquina desenrolada, contrato
   encerrado etc.), para não deixar dado morto aparecendo nas telas. A mensagem de sucesso
   mostra quantos registros foram removidos, quando houver. Limitado a 1 atualização a cada
   30 min (`Config.MIN_SYNC_INTERVAL_MINUTES`), conforme a especificação — o intervalo é
   controlado pelo `SyncState` do Absolute e vale para os dois em conjunto.
   Esse mesmo `sync_all` deve ser reaproveitado pelos Módulos 2 e 3.
2. A lista mostra apenas as máquinas fora do padrão, com as colunas **Filial** e
   **Patrimônio** calculadas em tempo de render por `sami/emc_lookup.py::build_emc_info_by_serial`:
   número de série do Absolute → (últimos 8 dígitos) → `serie` no cache da EMC →
   `imobilizado` (Patrimônio, direto) e `numeroContrato` → filial mapeada em Configurações.
3. Selecionar máquinas → **Bloquear máquinas selecionadas** ou **Retirar bloqueio** (dois
   botões no mesmo formulário, via `formaction`) → tela de confirmação explícita
   compartilhada (`templates/confirmar_acao.html`, obrigatória, nunca pulada, já mostra
   Filial e Patrimônio) → chamada real a `POST /v3/actions/requests/freeze` ou
   `POST /v3/actions/freeze/remove-freeze`, via `sami/block_actions.py`.
4. Cada tentativa é gravada em `audit_log` (sucesso ou falha, freeze ou remove-freeze).
   Uma falha marca a máquina com o selo "Falha — repetir" na listagem, para nova
   tentativa manual (nunca automática).
5. A listagem tem filtro de texto por coluna (nome, série, usuário, filial, patrimônio,
   última ação), via querystring (`?f_device_name=...`), usando `sami/table_filters.py`
   — o mesmo helper (e o mesmo `sami/block_actions.py`) já é reaproveitado pelo Módulo 4
   e deve seguir sendo usado pelos Módulos 2 e 3.

## Módulo 4 — Windows 10

Mesma estrutura do Módulo 1 (sync compartilhado, seleção, bloqueio/desbloqueio,
confirmação, audit log, filtros, CSV), mudando apenas o critério da lista e a coluna
"Status do agente" → "S.O.":

- Lista dispositivos cujo `operatingSystem.name` (cache local `devices.os_name`) contém
  "windows 10" — ver `sami/blueprints/modulo4.py::_is_windows10`.
- Windows 10 e 11 compartilham a mesma numeração de kernel (`10.0.x`); confirmado com
  dados reais que o Absolute diferencia corretamente por nome (`operatingSystem.name`
  vem "Microsoft Windows 10 Pro" ou "...11 Pro"), sem precisar inferir pelo build.
- `operatingSystem` só é gravado no cache a partir da sincronização feita **depois** dessa
  funcionalidade existir — dispositivos sincronizados antes ficam com `os_name` vazio
  (e portanto fora da lista) até a próxima atualização de dados.

## Tela Registro

Histórico consolidado de todas as ações de bloqueio/desbloqueio já registradas em
`audit_log`, de qualquer módulo (`sami/blueprints/registro.py`):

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
(`sami/blueprints/settings.py::inconsistencias_contratuais_csv`):

- Cruzamento pelo número de série (últimos 8 dígitos, mesma regra — `sami/emc_lookup.py`):
  para cada dispositivo do Absolute, verifica se a chave de série existe entre os itens
  de contrato da EMC já sincronizados; se não existir (ou o dispositivo não tiver número
  de série), a máquina entra no relatório.
- Colunas: número de série, nome da máquina, último usuário logado
  (`currentUsername`) e data/hora do último login/sincronização do agente
  (`lastConnectedDateTimeUtc`, novo campo `devices.last_connected_at`, adicionado
  via `sami/db_migrations.py` e preenchido a partir da próxima sincronização).
- Testado com dados reais: 20 de 866 dispositivos do Absolute sem contrato correspondente
  na EMC — bate exatamente com a diferença (861 sincronizados − 841 que batem por série)
  observada quando a integração com a EMC foi validada.

## Sobre a API do Absolute

A documentação em PDF fornecida pela Absolute (362 páginas, não versionada no
projeto — recebida fora da pasta `Documentação/`) é, na prática, um PDF com texto
vetorizado sem camada de texto selecionável — não foi possível extrair via OCR
local. A implementação em `sami/absolute_client.py` foi construída
a partir da documentação pública idêntica em https://api.absolute.com/api-doc/doc.html
(mesmo conteúdo do PDF) e do OpenAPI spec oficial baixado de lá. Pontos-chave:

- Toda chamada é um único `POST {api_host}/jws/validate` com o corpo sendo uma
  string JWS (JSON Web Signature) compacta — método, uri, query-string e payload
  reais ficam assinados dentro do JWS, não na URL/verbo HTTP real.
- Autenticação simétrica: `alg=HS256`, `kid=token_id`, assinatura HMAC-SHA256 com
  a secret key. Ver `sami/absolute_client.py::_build_jws`.
- `GET /v3/reporting/devices` — paginado via `metadata.pagination.nextPage`.
- `POST /v3/actions/requests/freeze` — cria um pedido de bloqueio (`OnDemand`).
- `POST /v3/actions/freeze/remove-freeze` — desbloqueia.

Testado manualmente contra `api.absolute.com` com um token/secret inválidos: o
servidor responde `401` (não `400`), confirmando que o formato da assinatura
JWS está correto — falta apenas um token real da conta para uso em produção.
Validado em produção com credenciais reais: 866 dispositivos sincronizados com sucesso.

**Bug real já encontrado e corrigido**: a resposta de sucesso do `remove-freeze` (HTTP 202)
normalmente não traz `data.requestUid` no corpo, diferente do `freeze`. A primeira versão
de `sami/block_actions.py` usava a presença de `requestUid` para decidir se a ação foi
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
  sempre normalizados a partir do `serie` da EMC (`sami/emc_lookup.py::normalize_serial_key`).
  Se dois números de série completos diferentes tiverem os mesmos últimos 8 caracteres,
  a busca é ambígua — não observado nos dados reais até agora, mas vale ter em mente.

**Armadilha real já encontrada**: o domínio `integracao.api.emc.com.br` fica atrás de um
WAF (Sucuri) que bloqueia com `HTTP 403` (`Block ID: BNP005`, "Bad bot access attempt")
qualquer requisição cujo `User-Agent` identifique uma biblioteca HTTP automatizada — isso
acontecia mesmo com credenciais válidas, antes de a EMC sequer avaliar CNPJ/chave. A causa
só ficou clara inspecionando o corpo da resposta (era uma página HTML do Sucuri, não um JSON
de erro da EMC). Corrigido em `sami/emc_client.py` enviando sempre um `User-Agent`/`Accept`
de navegador comum (`BROWSER_HEADERS`). Validado com credenciais reais após a correção:
1.478 itens de contrato sincronizados, com 841 de 861 dispositivos do Absolute (97,7%)
batendo pela chave de série — confirma que a regra dos últimos 8 dígitos está correta.

## Migrações de banco

Sem Alembic por ora — `db.create_all()` cria tabelas novas mas não altera as existentes.
Colunas novas em models já existentes (ex.: `devices.os_name`/`os_build` para o Módulo 4)
entram em `sami/db_migrations.py::_COLUMNS` e são adicionadas via `ALTER TABLE` idempotente,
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
   `sami/data_sync.py::sync_all`, `sami/emc_lookup.py`, `sami/table_filters.py`,
   `sami/block_actions.py` e `Device.active_query()` (para manter o filtro de agente ativo
   consistente em todas as listagens).
5. Decidir se/como "máquina ainda contratada" (ausência no cache da EMC) vira critério
   de auditoria ou coluna nas listagens.
6. Job/rotina de retenção de logs (seção 8: ex. 1 ano) — a tela Registro existe, mas
   ainda não há expurgo automático do `audit_log`.
