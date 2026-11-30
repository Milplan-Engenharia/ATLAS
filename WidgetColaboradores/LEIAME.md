# Widget Consulta de Colaboradores

Card flutuante na área de trabalho, no mesmo formato do Widget de Licenças, para conferir se um
colaborador está **registrado e ativo** na empresa.

- Digite o **nome** (ao menos 3 letras; todas as palavras, em qualquer parte do nome, sem
  diferenciar acentos) ou o **CPF completo** (com ou sem pontuação) e tecle **Enter**.
- Para cada registro: **nome completo**, **filial** (com a matrícula) e **CPF**; para o desligado, também a
  **data de demissão**. Textos curtos e letras maiores, pensados para quem usa pouco o computador.
- **Ninguém encontrado** aparece num aviso vermelho grande ("NINGUÉM ENCONTRADO"), repetindo o que foi digitado
  e pedindo para conferir e tentar de novo.
- **Um registro por pessoa (CPF):** só o registro **ativo** (`DEMISSA` em branco). Se todos os registros da pessoa
  estiverem com `DEMISSA` preenchida, vem só o de **demissão mais recente**. (Mais de um só quando a pessoa tem
  matrículas diferentes ativas ao mesmo tempo; linhas repetidas da view contam uma vez.)
- Situação pela cor do cartão: **verde = ativo**, **azul = férias**, **amarelo = afastado** (os dois pela coluna
  `SITUACAO` da view) e **vermelho = desligado**, com a **data de demissão**. Com uma pessoa só no resultado, uma
  faixa no topo diz COLABORADOR ATIVO, ATIVO · EM FÉRIAS, ATIVO · AFASTADO ou DESLIGADO.
- Até 50 registros por consulta; com mais que isso, o widget pede para refinar a busca.
- **Esc** limpa a consulta (e, com a consulta vazia, oculta o widget). Os resultados nunca são gravados no disco.
- O widget **aparece na tela sempre que o programa é aberto** (atalho, `instalar.cmd` ou início do Windows), já
  pronto para digitar. Se ele estiver escondido na bandeja, abrir o `WidgetColaboradores.exe` de novo traz o widget
  de volta para a frente (não abre um segundo).

## De onde vêm os dados

Do ATLAS (`/api/colaboradores`, `atlas/blueprints/colaboradores_api.py`), que consulta na hora a view de
colaboradores do Protheus configurada em Configurações > Conexões > Protheus ("Cadastro de colaboradores",
`VIEW_BI_TI_SRA`): colunas `FILIAL`, `MAT`, `NOME`, `RA_CIC` (CPF), `FUNCAO`, `ADMISSA`, `DEMISSA` e `SITUACAO`.
Desligado = `DEMISSA` preenchida; com ela em branco, `SITUACAO` "FÉRIAS" ou "AFASTADO" muda a cor. Cada consulta fica registrada no ATLAS (tabela `employee_lookup_log`: usuário,
nome pesquisado ou CPF mascarado e quantidade de resultados).

## Quem usa

Entram usuários do ATLAS ativos de perfil **Sede** (e administradores) e de perfil **Widget**. O perfil Widget
(cadastro de usuários, ao lado de Sede e Obra) não acessa nenhuma tela do ATLAS pelo navegador — só os widgets.
Perfil Obra não entra.

Login como no Widget de Licenças: **conta Microsoft da Milplan** (o widget abre o navegador; exige o ATLAS em
HTTPS) ou **usuário e senha do ATLAS** (some quando o ATLAS exige conta Microsoft). Só o token de sessão fica na
máquina, criptografado (DPAPI) em `%LOCALAPPDATA%\WidgetColaboradoresAtlas\sessao-atlas.dat`. As sessões abertas
aparecem (e podem ser encerradas) em Configurações > Microsoft > Widget de Licenças, coluna **Widget**.

## Compilar

```
powershell -ExecutionPolicy Bypass -File .\build.ps1
```

Usa o compilador C# do .NET Framework 4.8, que já vem no Windows 10/11. Gera a pasta `pacote\`.
Os ícones (`icones\`) são gerados por `icones\gerar_icones.py` (só é preciso rodar de novo para mudar o desenho).

## Instalar na máquina do usuário

Copie a pasta `pacote\` para a máquina (ou para um compartilhamento) e dê dois cliques em **`instalar.cmd`**.
Se o pacote foi enviado em `.zip`, extraia tudo antes (não execute de dentro do zip).

Instala em `%LOCALAPPDATA%\Programs\WidgetColaboradoresAtlas` (sem precisar de administrador), configura para
iniciar com o Windows e abre o widget. Para atualizar, rode o `instalar.cmd` de um pacote novo. Se o Windows exibir
"O Windows protegeu o computador" (SmartScreen), clique em *Mais informações › Executar assim mesmo*.
Para remover: menu da bandeja › desmarcar "Iniciar com o Windows" › Sair, e apagar a pasta.

## config.json

Só o endereço do ATLAS:

```json
{ "atlasUrl": "http://srvtirpa.milplan.local:8080" }
```

## Testar o visual sem login

```
.\pacote\WidgetColaboradores.exe --demo
.\pacote\WidgetColaboradores.exe --snapshot exemplo.png
```
