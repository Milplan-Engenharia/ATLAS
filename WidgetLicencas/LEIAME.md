# Widget de Licenças M365

Card flutuante na área de trabalho com **Total / Usado / Disp.** de cada licença Microsoft 365,
no mesmo formato do card "Quantidade de Licenças em Uso" do MSLicenses.pbix.

- Lê as licenças pelo ATLAS, que consulta o Microsoft Graph (`/subscribedSkus`, a mesma fonte do
  `Export-M365LicenseUsage.ps1`) no máximo uma vez por minuto, por mais widgets que estejam abertos.
- Atualiza periodicamente, ao voltar da suspensão e pelo botão ⟳. A periodicidade padrão vem de
  Configurações > Microsoft > Widget de Licenças, no ATLAS; cada analista pode trocá-la em **Atualizar a cada** (menu da bandeja ou
  clique direito no widget): 1, 2, 5, 10, 15, 30 minutos ou 1 hora. A escolha fica salva para o usuário, e
  "Padrão do ATLAS" volta a seguir o padrão.
- Fica na bandeja do relógio; o ícone é uma lupa e o aro muda de cor: azul = ok, âmbar = alguma licença sem folga,
  vermelho com "!" = saldo negativo, cinza = sem login ou falha.
- **Saldo negativo** (mais usuários atribuídos do que licenças compradas): a linha fica vermelha, um aviso
  aparece abaixo da tabela e o Windows mostra uma notificação.
- Notificações só quando uma licença **piora** (passa a ter saldo negativo ou chega ao limite de alerta).
- Sem conexão, mostra os últimos dados obtidos e o horário em que foram atualizados.

## Login (ATLAS)

O widget é o cliente do módulo **Microsoft > Movimentações de Licenças** do ATLAS: não fala mais com a Microsoft.
Cada analista entra com a **conta Microsoft da Milplan** ("Entrar com conta Microsoft": o widget abre o
navegador, a pessoa entra na tela da Microsoft e o widget continua sozinho — exige o ATLAS em HTTPS) ou com o
**usuário e a senha do ATLAS** (some quando o ATLAS exige conta Microsoft). A senha não fica guardada — só o token de sessão
devolvido pelo ATLAS, criptografado (DPAPI) em `%LOCALAPPDATA%\WidgetLicencasM365\sessao-atlas.dat`.
"Sair da conta" (menu da bandeja) encerra a sessão. Sessões abertas aparecem (e podem ser encerradas) em
Configurações > Microsoft > Widget de Licenças, no ATLAS.

Só entram usuários marcados ali como **solicitante** e/ou **responsável pelo provisionamento**. O acesso ao
Microsoft 365 (aplicativo do Entra ID com `Organization.Read.All`) é configurado uma única vez no ATLAS, em
Configurações > Microsoft > Licenças M365.

## Solicitações de licenças

- **Solicitante**: botão **Solicitar** (ou "Solicitar licenças…" no menu) → licença, quantidade e para quem/motivo.
  A solicitação aparece na lista do widget com **Reenviar** (avisa de novo os responsáveis; liberado a cada 5 min)
  e a **lixeira**, que exclui a solicitação enquanto pendente (só quem a fez; os responsáveis são avisados).
  Quando um responsável confirma, o Windows avisa e a linha fica verde, "Atendida por …" — **OK** tira da lista.
- **Responsável pelo provisionamento**: cada solicitação nova (ou reenviada) gera uma notificação do Windows e
  fica destacada na lista, com o botão **Atendida** (pede uma observação opcional para o solicitante). O ícone da
  bandeja ganha um ponto âmbar enquanto houver solicitação a atender.
- As solicitações são conferidas a cada 30 segundos; as licenças, na periodicidade escolhida.
- Histórico, indicadores e linha do tempo das quantidades ficam no ATLAS (menu do widget › "Abrir no ATLAS").

## Solicitações de bloqueio (analistas da sede)

- Usuários de perfil **Sede** do ATLAS também entram no widget (mesmo sem papel de licenças), para receber
  o aviso das **solicitações de bloqueio** enviadas pelas obras (Dispositivos > Bloqueio/Desbloqueio, no ATLAS).
- Cada solicitação nova gera uma notificação do Windows com a máquina, a obra e a observação; o clique abre a
  tela de aprovação no ATLAS. Enquanto houver solicitações aguardando aprovação, o ícone da bandeja ganha um
  ponto vermelho e o menu mostra **Solicitações de bloqueio (N a aprovar)…**.
- **Avisar solicitações de bloqueio** (menu da bandeja ou clique direito no widget) liga/desliga o aviso. A
  escolha fica gravada no ATLAS para o usuário, então vale em qualquer máquina em que ele use o widget.
- A aprovação em si (bloqueio pelo Absolute, com confirmação) é sempre feita no ATLAS.

## Compilar

```
powershell -ExecutionPolicy Bypass -File .\build.ps1
```

Usa o compilador C# do .NET Framework 4.8, que já vem no Windows 10/11. Gera a pasta `pacote\`.

## Instalar na máquina do analista

Copie a pasta `pacote\` para a máquina (ou para um compartilhamento) e dê dois cliques em **`instalar.cmd`**.
Se o pacote foi enviado em `.zip`, extraia tudo antes (não execute de dentro do zip).

Instala em `%LOCALAPPDATA%\Programs\WidgetLicencasM365` (sem precisar de administrador), configura para iniciar
com o Windows e abre o widget. Para atualizar, rode o `instalar.cmd` de um pacote novo.

O instalador é um `.cmd` de propósito: scripts `.ps1` vindos de outra máquina são bloqueados pela política de
execução do PowerShell ("não está assinado digitalmente"). Se o Windows exibir "O Windows protegeu o computador"
(SmartScreen) ao abrir o `instalar.cmd`, clique em *Mais informações › Executar assim mesmo*.
Para remover: menu da bandeja › desmarcar "Iniciar com o Windows" › Sair, e apagar a pasta.

## config.json

Só o endereço do ATLAS:

```json
{ "atlasUrl": "http://srvtirpa.milplan.local:8080" }
```

Título, intervalo padrão, limites de alerta e quais licenças aparecem (nome; exibir sempre / só com saldo
negativo / nunca; alerta próprio) são definidos no ATLAS, em Configurações > Microsoft > Widget de Licenças,
e valem para todos os widgets na próxima atualização.

## Testar o visual sem login

```
.\pacote\WidgetLicencas.exe --demo
```
