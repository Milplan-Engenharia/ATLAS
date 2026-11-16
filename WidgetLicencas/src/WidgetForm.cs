using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Drawing;
using System.Drawing.Drawing2D;
using System.Drawing.Imaging;
using System.Drawing.Text;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;
using System.Windows.Forms;
using Microsoft.Win32;

namespace WidgetLicencas
{
    class Linha
    {
        public string Nome;
        public SkuInfo Sku;
        public int Nivel;   // 0 = normal, 1 = disponíveis no limite de alerta, 2 = saldo negativo
    }

    // Área clicável de uma solicitação (botão da linha) ou da seção.
    class AcaoTela
    {
        public Rectangle Area;
        public string Tipo;          // "reenviar", "atender", "ciente", "linha"
        public Solicitacao Solicitacao;
    }

    class WidgetForm : Form
    {
        public const string AppNome = "Widget de Licenças M365";
        const string ChaveRun = @"Software\Microsoft\Windows\CurrentVersion\Run";
        const string ValorRun = "WidgetLicencasM365";

        // Paleta do card do Power BI.
        static readonly Color CorFundo = Color.White;
        static readonly Color CorBorda = Color.FromArgb(214, 218, 226);
        static readonly Color CorTitulo = Color.FromArgb(37, 37, 37);
        static readonly Color CorCabecalho = Color.FromArgb(22, 38, 77);
        static readonly Color CorFaixa = Color.FromArgb(200, 30, 45);
        static readonly Color CorTexto = Color.FromArgb(40, 40, 40);
        static readonly Color CorSecundario = Color.FromArgb(105, 110, 120);
        static readonly Color CorSeparador = Color.FromArgb(234, 236, 240);
        static readonly Color CorHover = Color.FromArgb(236, 238, 243);
        static readonly Color CorNegativo = Color.FromArgb(196, 43, 28);
        static readonly Color CorNegativoFundo = Color.FromArgb(253, 233, 235);
        static readonly Color CorNegativoBorda = Color.FromArgb(240, 180, 185);
        static readonly Color CorAlerta = Color.FromArgb(157, 93, 0);
        static readonly Color CorAlertaIcone = Color.FromArgb(214, 140, 0);
        static readonly Color CorInativo = Color.FromArgb(130, 135, 145);
        static readonly Color CorIconeOk = Color.FromArgb(0, 120, 212);
        static readonly Color CorSucesso = Color.FromArgb(16, 124, 65);
        static readonly Color CorSucessoFundo = Color.FromArgb(231, 245, 236);
        static readonly Color CorPendenteFundo = Color.FromArgb(255, 247, 230);

        // Medidas em pixels a 96 DPI (multiplicadas pela escala do monitor).
        const int Largura = 400, Margem = 14, AlturaTitulo = 42, AlturaCabecalho = 30, AlturaFaixa = 3,
                  AlturaLinha = 26, LarguraColuna = 58, AlturaAviso = 42, AlturaRodape = 30,
                  AlturaSecao = 30, AlturaSolicitacao = 42, MaxSolicitacoes = 5;

        // Consulta das solicitações (avisos do widget): mais frequente que a das licenças.
        const int IntervaloSolicitacoesMs = 30000;

        const TextFormatFlags Centro = TextFormatFlags.HorizontalCenter | TextFormatFlags.VerticalCenter |
                                       TextFormatFlags.SingleLine | TextFormatFlags.EndEllipsis | TextFormatFlags.NoPrefix;
        const TextFormatFlags Esquerda = TextFormatFlags.Left | TextFormatFlags.VerticalCenter |
                                         TextFormatFlags.SingleLine | TextFormatFlags.EndEllipsis | TextFormatFlags.NoPrefix;
        const TextFormatFlags Direita = TextFormatFlags.Right | TextFormatFlags.VerticalCenter |
                                        TextFormatFlags.SingleLine | TextFormatFlags.NoPrefix;

        readonly AppConfig config;
        readonly bool demo;
        readonly bool comTray;
        readonly AtlasClient atlas;
        readonly NotifyIcon tray;
        readonly System.Windows.Forms.Timer timer, timerSolicitacoes;
        readonly ToolTip dica = new ToolTip();
        readonly ToolStripMenuItem itemMostrar, itemFixar, itemIniciar, itemConta, itemSolicitar, itemAbrirAtlas,
                                   itemAvisoBloqueios, itemVerBloqueios;
        readonly Font fonteTitulo, fonteCabecalho, fonteLinha, fonteLinhaNegrito, fontePequena, fonteIcone;
        readonly float escala;

        Snapshot dados;
        List<Linha> linhas = new List<Linha>();
        Dictionary<string, int> niveis = new Dictionary<string, int>(StringComparer.OrdinalIgnoreCase);
        string erro, dicaAtual;
        bool precisaLogin, atualizando, avisouSessao, avisouOcultar, encerrando, iniciado;
        bool iniciarVisivel = true, primeiraExibicao = true;
        Point? posicaoSalva;
        Point posMouse = new Point(-1, -1);
        Rectangle rAtualizar, rFixar, rOcultar, rEntrar, rRodape, rSolicitar, rMais;
        IntPtr hIcone = IntPtr.Zero;

        // Usuário do ATLAS e solicitações de licenças.
        string usuarioLogin, usuarioNome, ultimoUsuario, urlModulo;
        bool ehSolicitante, ehResponsavel;
        long? ultimoEvento;   // último evento de solicitação já visto (null = ainda não consultado)

        // Solicitações de bloqueio das obras (analistas da sede): aviso do Windows a cada nova,
        // se o analista não desligou em "Avisar solicitações de bloqueio" (preferência no ATLAS).
        bool aprovaBloqueios, avisarBloqueios = true;
        long? ultimoBloqueio;  // última solicitação de bloqueio já vista (null = ainda não consultado)
        int bloqueiosPendentes;
        string urlBloqueios, urlBalao;  // urlBalao: o clique no aviso abre esta página do ATLAS
        List<Solicitacao> solicitacoes = new List<Solicitacao>();
        List<OpcaoLicenca> solicitaveis = new List<OpcaoLicenca>();
        List<string> responsaveis = new List<string>();
        List<AcaoTela> acoes = new List<AcaoTela>();
        HashSet<int> emAndamento = new HashSet<int>();

        public WidgetForm(AppConfig config, bool demo, bool comTray)
        {
            this.config = config;
            this.demo = demo;
            this.comTray = comTray;
            atlas = new AtlasClient(config.AtlasUrl);

            Text = AppNome;
            FormBorderStyle = FormBorderStyle.None;
            ShowInTaskbar = false;
            StartPosition = FormStartPosition.Manual;
            AutoScaleMode = AutoScaleMode.None;
            BackColor = CorFundo;
            SetStyle(ControlStyles.AllPaintingInWmPaint | ControlStyles.OptimizedDoubleBuffer |
                     ControlStyles.UserPaint | ControlStyles.ResizeRedraw, true);

            using (var g = Graphics.FromHwnd(IntPtr.Zero)) escala = g.DpiX / 96f;

            fonteTitulo = new Font("Segoe UI Semibold", 11.5f);
            fonteCabecalho = new Font("Segoe UI", 9f, FontStyle.Bold);
            fonteLinha = new Font("Segoe UI", 9f);
            fonteLinhaNegrito = new Font("Segoe UI", 9f, FontStyle.Bold);
            fontePequena = new Font("Segoe UI", 8.25f);
            fonteIcone = new Font("Segoe MDL2 Assets", 9.5f);

            var menu = new ContextMenuStrip();
            itemMostrar = new ToolStripMenuItem("Mostrar widget", null, delegate { AlternarVisibilidade(); });
            var itemAtualizar = new ToolStripMenuItem("Atualizar agora", null, delegate { Atualizar(false); });
            itemSolicitar = new ToolStripMenuItem("Solicitar licenças…", null, delegate { NovaSolicitacao(); });
            itemAbrirAtlas = new ToolStripMenuItem("Abrir no ATLAS", null, delegate { AbrirAtlas(); });
            itemVerBloqueios = new ToolStripMenuItem("Solicitações de bloqueio…", null, delegate { Abrir(urlBloqueios); });
            itemAvisoBloqueios = new ToolStripMenuItem("Avisar solicitações de bloqueio", null, delegate { AlternarAvisoBloqueios(); });
            itemFixar = new ToolStripMenuItem("Sempre visível", null, delegate { DefinirFixo(!TopMost); });
            itemIniciar = new ToolStripMenuItem("Iniciar com o Windows", null, delegate { AlternarInicio(); });
            itemConta = new ToolStripMenuItem("Sair da conta", null, delegate { TrocarConta(); });
            var itemSair = new ToolStripMenuItem("Sair", null, delegate { Encerrar(); });

            var itemPeriodicidade = new ToolStripMenuItem("Atualizar a cada");
            var itemPadrao = new ToolStripMenuItem("", null, delegate { DefinirIntervalo(null); });
            itemPeriodicidade.DropDownItems.Add(itemPadrao);
            itemPeriodicidade.DropDownItems.Add(new ToolStripSeparator());
            var itensIntervalo = new List<ToolStripMenuItem>();
            foreach (int minutos in OpcoesIntervalo)
            {
                int m = minutos;
                var item = new ToolStripMenuItem(DescreverIntervalo(m), null, delegate { DefinirIntervalo(m); });
                item.Tag = m;
                itensIntervalo.Add(item);
                itemPeriodicidade.DropDownItems.Add(item);
            }

            menu.Items.AddRange(new ToolStripItem[] {
                itemMostrar, itemAtualizar, itemPeriodicidade, new ToolStripSeparator(),
                itemSolicitar, itemAbrirAtlas, new ToolStripSeparator(),
                itemVerBloqueios, itemAvisoBloqueios, new ToolStripSeparator(),
                itemFixar, itemIniciar, new ToolStripSeparator(),
                itemConta, itemSair });
            menu.Opening += delegate
            {
                itemPadrao.Text = "Padrão do ATLAS (" + DescreverIntervalo(config.IntervaloMinutos) + ")";
                itemPadrao.Checked = !intervaloEscolhido.HasValue;
                foreach (var item in itensIntervalo)
                    item.Checked = intervaloEscolhido.HasValue && intervaloEscolhido.Value == (int)item.Tag;
                itemMostrar.Checked = Visible;
                itemFixar.Checked = TopMost;
                itemIniciar.Checked = IniciaComWindows();
                itemIniciar.Enabled = !demo;
                itemSolicitar.Visible = ehSolicitante && !precisaLogin;
                itemAbrirAtlas.Enabled = !demo;
                bool bloqueios = aprovaBloqueios && !precisaLogin;
                itemVerBloqueios.Visible = itemAvisoBloqueios.Visible = bloqueios;
                itemVerBloqueios.Text = "Solicitações de bloqueio" + (bloqueiosPendentes > 0 ? " (" + bloqueiosPendentes + " a aprovar)" : "") + "…";
                itemVerBloqueios.Enabled = !demo && urlBloqueios != null;
                itemAvisoBloqueios.Checked = avisarBloqueios;
                itemAvisoBloqueios.Enabled = !demo && !atualizando;
                bool logado = demo || (atlas.TemSessao && !precisaLogin);
                itemConta.Text = logado ? "Sair da conta" + (usuarioLogin != null ? " (" + usuarioLogin + ")" : "") : "Entrar…";
                itemConta.Enabled = !demo && !atualizando;
            };

            tray = new NotifyIcon();
            tray.ContextMenuStrip = menu;
            tray.MouseClick += (s, e) => { if (e.Button == MouseButtons.Left) AlternarVisibilidade(); };
            tray.BalloonTipClicked += delegate
            {
                string url = urlBalao;
                urlBalao = null;
                if (url != null) Abrir(url);
                else if (precisaLogin) Entrar(null);
                else Mostrar();
            };
            tray.BalloonTipClosed += delegate { urlBalao = null; };

            timer = new System.Windows.Forms.Timer();
            timer.Tick += delegate { timer.Interval = IntervaloNormal; Atualizar(false); };
            timerSolicitacoes = new System.Windows.Forms.Timer();
            timerSolicitacoes.Interval = IntervaloSolicitacoesMs;
            timerSolicitacoes.Tick += delegate { if (!precisaLogin && !atualizando) Consultar(false); };

            if (comTray)
            {
                LerEstado();
                timer.Interval = IntervaloNormal;
                if (!demo)
                {
                    dados = Armazenamento.LerCache(config);
                    if (dados != null) Recalcular(false);
                    precisaLogin = !atlas.TemSessao;
                }
                SystemEvents.PowerModeChanged += AoMudarEnergia;
                AtualizarIcone();
                tray.Visible = true;
            }

            AjustarTamanho();
            PosicionarInicial();
        }

        static readonly int[] OpcoesIntervalo = { 1, 2, 5, 10, 15, 30, 60 };

        // Escolha do analista (menu "Atualizar a cada"); null = padrão definido no ATLAS.
        int? intervaloEscolhido;

        int IntervaloMinutos { get { return intervaloEscolhido ?? config.IntervaloMinutos; } }
        int IntervaloNormal { get { return IntervaloMinutos * 60000; } }

        static string DescreverIntervalo(int minutos)
        {
            if (minutos == 1) return "1 minuto";
            if (minutos % 60 == 0) return minutos == 60 ? "1 hora" : (minutos / 60) + " horas";
            return minutos + " minutos";
        }

        void DefinirIntervalo(int? minutos)
        {
            intervaloEscolhido = minutos;
            // Reinicia a contagem com o novo intervalo a partir de agora.
            timer.Stop();
            timer.Interval = IntervaloNormal;
            timer.Start();
            SalvarEstado();
            Invalidate();
        }

        int S(int valor) { return (int)Math.Round(valor * escala); }

        // ---------- Janela ----------

        protected override CreateParams CreateParams
        {
            get
            {
                var cp = base.CreateParams;
                cp.ClassStyle |= 0x00020000;   // CS_DROPSHADOW
                cp.ExStyle |= 0x00000080;      // WS_EX_TOOLWINDOW: fora do Alt+Tab
                return cp;
            }
        }

        protected override bool ShowWithoutActivation { get { return true; } }

        protected override void SetVisibleCore(bool value)
        {
            if (primeiraExibicao)
            {
                primeiraExibicao = false;
                if (!iniciarVisivel)
                {
                    if (!IsHandleCreated) CreateHandle();
                    value = false;
                }
            }
            base.SetVisibleCore(value);
        }

        protected override void OnHandleCreated(EventArgs e)
        {
            base.OnHandleCreated(e);
            try
            {
                int arredondado = 2;   // DWMWCP_ROUND (Windows 11)
                DwmSetWindowAttribute(Handle, 33, ref arredondado, sizeof(int));
            }
            catch (Exception) { }

            if (comTray && !iniciado)
            {
                iniciado = true;
                timer.Start();
                timerSolicitacoes.Start();
                if (demo || !precisaLogin) Atualizar(false);
            }
        }

        protected override void OnFormClosing(FormClosingEventArgs e)
        {
            if (!encerrando && e.CloseReason == CloseReason.UserClosing)
            {
                e.Cancel = true;
                Ocultar();
                return;
            }
            base.OnFormClosing(e);
        }

        protected override void OnResizeEnd(EventArgs e)
        {
            base.OnResizeEnd(e);
            SalvarEstado();
        }

        protected override void Dispose(bool disposing)
        {
            if (disposing)
            {
                if (comTray) SystemEvents.PowerModeChanged -= AoMudarEnergia;
                timer.Dispose();
                timerSolicitacoes.Dispose();
                tray.Dispose();
                dica.Dispose();
                fonteTitulo.Dispose(); fonteCabecalho.Dispose(); fonteLinha.Dispose();
                fonteLinhaNegrito.Dispose(); fontePequena.Dispose(); fonteIcone.Dispose();
            }
            if (hIcone != IntPtr.Zero) { DestroyIcon(hIcone); hIcone = IntPtr.Zero; }
            base.Dispose(disposing);
        }

        bool MostraSolicitacoes { get { return !precisaLogin && (ehSolicitante || solicitacoes.Count > 0); } }
        int SolicitacoesVisiveis { get { return Math.Min(solicitacoes.Count, MaxSolicitacoes); } }

        int AlturaSecaoSolicitacoes()
        {
            if (!MostraSolicitacoes) return 0;
            int h = S(10) + S(AlturaSecao) + SolicitacoesVisiveis * S(AlturaSolicitacao);
            if (solicitacoes.Count > MaxSolicitacoes) h += S(22);
            return h;
        }

        void AjustarTamanho()
        {
            int corpo = linhas.Count > 0 ? linhas.Count * AlturaLinha : 3 * AlturaLinha;
            int altura = 8 + AlturaTitulo + AlturaCabecalho + AlturaFaixa + corpo +
                         (Negativas() > 0 ? 8 + AlturaAviso : 0) + AlturaRodape + 6;
            Size = new Size(S(Largura), S(altura) + AlturaSecaoSolicitacoes());

            if (IsHandleCreated)
            {
                Rectangle area = Screen.FromControl(this).WorkingArea;
                if (Bottom > area.Bottom) Top = Math.Max(area.Top, area.Bottom - Height);
            }
        }

        void PosicionarInicial()
        {
            Rectangle area = Screen.PrimaryScreen.WorkingArea;
            Point p = new Point(area.Right - Width - S(16), area.Bottom - Height - S(16));
            if (posicaoSalva.HasValue)
            {
                // Só reaproveita a posição salva se o topo da janela continuar em algum monitor.
                Point alca = new Point(posicaoSalva.Value.X + S(40), posicaoSalva.Value.Y + S(10));
                foreach (Screen tela in Screen.AllScreens)
                    if (tela.WorkingArea.Contains(alca)) { p = posicaoSalva.Value; break; }
            }
            Location = p;
        }

        void Mostrar()
        {
            if (!Visible) Show();
            SalvarEstado();
        }

        void Ocultar()
        {
            Hide();
            SalvarEstado();
            if (!avisouOcultar && comTray)
            {
                avisouOcultar = true;
                tray.ShowBalloonTip(5000, AppNome, "O widget continua ativo aqui na bandeja. Clique no ícone para exibi-lo novamente.", ToolTipIcon.Info);
            }
        }

        void AlternarVisibilidade()
        {
            if (Visible) Ocultar(); else Mostrar();
        }

        void DefinirFixo(bool fixo)
        {
            TopMost = fixo;
            Invalidate();
            SalvarEstado();
        }

        void TrocarConta()
        {
            if (atualizando || demo) return;
            if (atlas.TemSessao && !precisaLogin)
            {
                // "Sair da conta": encerra a sessão no ATLAS e volta para a tela de login.
                atlas.Sair();
                precisaLogin = true;
                LimparUsuario();
                AtualizarIcone();
                AjustarTamanho();
                Invalidate();
            }
            Entrar(null);
        }

        void LimparUsuario()
        {
            usuarioLogin = usuarioNome = null;
            ehSolicitante = ehResponsavel = false;
            ultimoEvento = null;
            solicitacoes = new List<Solicitacao>();
            aprovaBloqueios = false;
            avisarBloqueios = true;
            ultimoBloqueio = null;
            bloqueiosPendentes = 0;
            urlBloqueios = null;
        }

        void Encerrar()
        {
            SalvarEstado();
            encerrando = true;
            tray.Visible = false;
            Close();
        }

        void LerEstado()
        {
            var e = Armazenamento.LerEstado();
            iniciarVisivel = Json.Booleano(e, "visivel", true);
            TopMost = Json.Booleano(e, "sempreVisivel", true);
            if (e.ContainsKey("x") && e.ContainsKey("y"))
                posicaoSalva = new Point(Json.Inteiro(e, "x", 0), Json.Inteiro(e, "y", 0));
            int minutos = Json.Inteiro(e, "intervaloMinutos", 0);
            if (minutos > 0) intervaloEscolhido = minutos;
            ultimoUsuario = Json.Texto(e, "usuario");
        }

        void SalvarEstado()
        {
            if (demo || !comTray) return;
            var e = new Dictionary<string, object>();
            e["x"] = Left;
            e["y"] = Top;
            e["visivel"] = Visible;
            e["sempreVisivel"] = TopMost;
            if (intervaloEscolhido.HasValue) e["intervaloMinutos"] = intervaloEscolhido.Value;
            if (ultimoUsuario != null) e["usuario"] = ultimoUsuario;
            Armazenamento.SalvarEstado(e);
        }

        static bool IniciaComWindows()
        {
            using (var k = Registry.CurrentUser.OpenSubKey(ChaveRun))
                return k != null && k.GetValue(ValorRun) != null;
        }

        void AlternarInicio()
        {
            bool ativar = !IniciaComWindows();
            using (var k = Registry.CurrentUser.CreateSubKey(ChaveRun))
            {
                if (ativar) k.SetValue(ValorRun, "\"" + Application.ExecutablePath + "\"");
                else k.DeleteValue(ValorRun, false);
            }
        }

        void AoMudarEnergia(object sender, PowerModeChangedEventArgs e)
        {
            if (e.Mode != PowerModes.Resume || !IsHandleCreated) return;
            // Ao voltar da suspensão, aguarda a rede e atualiza logo em seguida.
            BeginInvoke(new MethodInvoker(delegate
            {
                timer.Stop();
                timer.Interval = 15000;
                timer.Start();
            }));
        }

        void AbrirAtlas()
        {
            Abrir(urlModulo ?? config.AtlasUrl);
        }

        void Abrir(string url)
        {
            if (string.IsNullOrEmpty(url)) return;
            try { Process.Start(url); }
            catch (Exception ex) { MessageBox.Show(this, ex.Message, AppNome, MessageBoxButtons.OK, MessageBoxIcon.Warning); }
        }

        // Menu "Avisar solicitações de bloqueio": grava a escolha no ATLAS (vale em qualquer máquina).
        void AlternarAvisoBloqueios()
        {
            if (demo || precisaLogin) return;
            bool ativo = !avisarBloqueios;
            ThreadPool.QueueUserWorkItem(delegate
            {
                bool? gravado = null;
                Exception falha = null;
                try { gravado = atlas.AvisarBloqueios(ativo); }
                catch (Exception ex) { falha = ex; }
                try
                {
                    BeginInvoke(new MethodInvoker(delegate
                    {
                        if (gravado.HasValue)
                        {
                            avisarBloqueios = gravado.Value;
                            urlBalao = null;
                            tray.ShowBalloonTip(5000, avisarBloqueios ? "Avisos de bloqueio ligados" : "Avisos de bloqueio desligados",
                                avisarBloqueios ? "O Windows vai avisar cada nova solicitação de bloqueio das obras."
                                                : "As solicitações de bloqueio continuam no ATLAS (Início e Dispositivos), sem aviso aqui.",
                                ToolTipIcon.Info);
                        }
                        else
                        {
                            urlBalao = null;
                            tray.ShowBalloonTip(8000, "Não foi possível alterar o aviso", falha.Message, ToolTipIcon.Warning);
                        }
                    }));
                }
                catch (InvalidOperationException) { }
            });
        }

        // ---------- Login ----------

        // Abre a janela de login do ATLAS; ao entrar, consulta tudo de novo.
        void Entrar(string aviso)
        {
            if (demo || atualizando) return;
            Mostrar();
            using (var f = new LoginForm(atlas, ultimoUsuario, aviso))
            {
                if (f.ShowDialog(this) != DialogResult.OK) return;
                ultimoUsuario = f.Usuario;
            }
            precisaLogin = false;
            avisouSessao = false;
            erro = null;
            LimparUsuario();
            SalvarEstado();
            Consultar(true);
        }

        // ---------- Dados ----------

        // Licenças + solicitações. interativo = clique do analista (pede login se precisar).
        void Atualizar(bool interativo)
        {
            if (!demo && (precisaLogin || !atlas.TemSessao))
            {
                precisaLogin = true;
                if (interativo) Entrar(null);
                else { AtualizarIcone(); Invalidate(); }
                return;
            }
            Consultar(true, interativo);
        }

        // licencas = pede ao ATLAS para reler as licenças (se a última leitura tiver mais de 1 min).
        void Consultar(bool licencas, bool interativo = false)
        {
            if (atualizando) return;
            atualizando = true;
            if (interativo) erro = null;
            Invalidate();
            long? desde = ultimoEvento;
            long? desdeBloqueio = ultimoBloqueio;

            ThreadPool.QueueUserWorkItem(delegate
            {
                Dictionary<string, object> r = null;
                Exception falha = null;
                try
                {
                    r = demo ? EstadoDemo() : atlas.Estado(licencas, desde, desdeBloqueio);
                }
                catch (Exception ex)
                {
                    falha = ex;
                }
                try { BeginInvoke(new MethodInvoker(delegate { Concluir(r, falha); })); }
                catch (InvalidOperationException) { }
            });
        }

        void Concluir(Dictionary<string, object> r, Exception falha)
        {
            atualizando = false;
            if (r != null)
            {
                precisaLogin = false;
                avisouSessao = false;
                AplicarEstado(r);
            }
            else if (falha is LoginNecessarioException)
            {
                bool tinhaSessao = usuarioLogin != null || dados != null;
                precisaLogin = true;
                erro = null;
                LimparUsuario();
                if (tinhaSessao && !avisouSessao)
                {
                    avisouSessao = true;
                    string msg = falha.Message == "Login necessário." ? "Clique aqui para entrar novamente com seu usuário do ATLAS." : falha.Message;
                    tray.ShowBalloonTip(10000, "Sessão do ATLAS encerrada", msg, ToolTipIcon.Warning);
                }
            }
            else
            {
                erro = falha.Message;
            }
            AtualizarIcone();
            AjustarTamanho();
            Invalidate();
        }

        void AplicarEstado(Dictionary<string, object> r)
        {
            var u = Json.SubObjeto(r, "usuario");
            usuarioLogin = Json.Texto(u, "login");
            usuarioNome = Json.Texto(u, "nome");
            ehSolicitante = Json.Booleano(u, "solicitante", false);
            ehResponsavel = Json.Booleano(u, "responsavel", false);
            urlModulo = Json.Texto(r, "urlModulo");
            config.Aplicar(Json.SubObjeto(r, "config"));

            // Licenças (o ATLAS devolve o que tem no banco, mesmo quando a última leitura na Microsoft falhou).
            var lic = Json.SubObjeto(r, "licencas");
            var skus = new List<SkuInfo>();
            foreach (object item in Json.Lista(lic, "skus")) skus.Add(SkuInfo.De(Json.Objeto(item)));
            DateTime? atualizado = Json.Data(lic, "atualizado");
            string erroAtlas = Json.Texto(lic, "erro");
            if (atualizado.HasValue || skus.Count > 0)
            {
                dados = new Snapshot(atualizado ?? DateTime.Now, skus);
                if (!demo && erroAtlas == null) Armazenamento.SalvarCache(dados, config);
                Recalcular(true);
            }
            erro = erroAtlas != null ? "ATLAS: " + erroAtlas : null;

            var lista = new List<Solicitacao>();
            foreach (object item in Json.Lista(r, "solicitacoes")) lista.Add(Solicitacao.De(Json.Objeto(item)));
            // Ordem: o que espera ação deste usuário primeiro, depois as mais antigas.
            lista.Sort(delegate(Solicitacao a, Solicitacao b)
            {
                int c = PrioridadeAcao(a).CompareTo(PrioridadeAcao(b));
                return c != 0 ? c : a.SolicitadoEm.CompareTo(b.SolicitadoEm);
            });
            solicitacoes = lista;

            solicitaveis = new List<OpcaoLicenca>();
            foreach (object item in Json.Lista(r, "solicitaveis"))
            {
                var o = Json.Objeto(item);
                var op = new OpcaoLicenca { Sku = Json.Texto(o, "sku"), Nome = Json.Texto(o, "nome") };
                if (dados != null)
                    foreach (var s in dados.Skus)
                        if (string.Equals(s.Sku, op.Sku, StringComparison.OrdinalIgnoreCase))
                            op.Detalhe = "disp. " + FormatarDisp(s.Disponivel) + " de " + s.Total;
                solicitaveis.Add(op);
            }
            responsaveis = new List<string>();
            foreach (object item in Json.Lista(r, "responsaveis")) responsaveis.Add(Convert.ToString(item));

            Notificar(Json.Lista(r, "eventos"));
            long ultimo;
            if (long.TryParse(Json.Texto(r, "ultimoEvento") ?? "0", out ultimo)) ultimoEvento = ultimo;

            aprovaBloqueios = Json.Booleano(u, "aprovaBloqueios", false);
            var bl = Json.SubObjeto(r, "bloqueios");
            if (bl != null)
            {
                avisarBloqueios = Json.Booleano(bl, "notificar", true);
                bloqueiosPendentes = Json.Inteiro(bl, "pendentes", 0);
                urlBloqueios = Json.Texto(bl, "url");
                if (avisarBloqueios) NotificarBloqueios(Json.Lista(bl, "novas"));
                long ultimoBl;
                if (long.TryParse(Json.Texto(bl, "ultimo") ?? "0", out ultimoBl)) ultimoBloqueio = ultimoBl;
            }
            else
            {
                bloqueiosPendentes = 0;
            }
        }

        // Aviso do Windows para as solicitações de bloqueio novas; o clique abre a tela de aprovação no ATLAS.
        void NotificarBloqueios(System.Collections.IEnumerable novas)
        {
            var textos = new List<string>();
            foreach (object item in novas)
            {
                var o = Json.Objeto(item);
                string maquina = Json.Texto(o, "maquina") ?? ("patrimônio " + Json.Texto(o, "patrimonio"));
                string obra = Json.Texto(o, "obra");
                string obs = Json.Texto(o, "observacao") ?? "";
                if (obs.Length > 90) obs = obs.Substring(0, 87) + "...";
                textos.Add(maquina + (obra != null ? " (" + obra + ")" : "") + ": " + obs);
            }
            if (textos.Count == 0 || !comTray) return;
            string titulo = textos.Count == 1 ? "Nova solicitação de bloqueio" : textos.Count + " novas solicitações de bloqueio";
            string texto = string.Join("\n", textos.GetRange(0, Math.Min(2, textos.Count)).ToArray());
            if (textos.Count > 2) texto += "\n…";
            texto += "\nClique para analisar no ATLAS.";
            if (texto.Length > 250) texto = texto.Substring(0, 247) + "...";
            urlBalao = urlBloqueios;
            tray.ShowBalloonTip(20000, titulo, texto, ToolTipIcon.Warning);
        }

        // 0 = espera o atendimento deste usuário, 1 = resposta para ele dar OK, 2 = aguardando outra pessoa.
        int PrioridadeAcao(Solicitacao s)
        {
            if (s.Pendente && ehResponsavel) return 0;
            if (!s.Pendente && s.Minha) return 1;
            return 2;
        }

        void Notificar(System.Collections.IEnumerable eventos)
        {
            var titulos = new List<string>();
            var textos = new List<string>();
            bool atendida = false;
            foreach (object item in eventos)
            {
                var o = Json.Objeto(item);
                titulos.Add(Json.Texto(o, "titulo"));
                textos.Add(Json.Texto(o, "texto"));
                if (Json.Texto(o, "tipo") == "atendida") atendida = true;
            }
            if (textos.Count == 0 || !comTray) return;
            string titulo = textos.Count == 1 ? titulos[0] : textos.Count + " avisos de solicitações de licenças";
            string texto = string.Join("\n", textos.GetRange(0, Math.Min(3, textos.Count)).ToArray());
            if (textos.Count > 3) texto += "\n…";
            if (texto.Length > 250) texto = texto.Substring(0, 247) + "...";
            urlBalao = null;
            tray.ShowBalloonTip(15000, titulo, texto, atendida ? ToolTipIcon.Info : ToolTipIcon.Warning);
        }

        void Recalcular(bool notificar)
        {
            var novas = new List<Linha>();
            foreach (var s in dados.Skus)
            {
                string nome;
                int alerta = config.AlertaPadrao;
                if (s.Nomeado)
                {
                    if (s.Exibir == "nunca") continue;
                    if (s.Exibir == "negativo" && s.Disponivel >= 0) continue;
                    nome = s.Nome;
                    if (s.Alerta.HasValue) alerta = s.Alerta.Value;
                }
                else
                {
                    // SKUs sem nome no ATLAS só aparecem quando há mais atribuições do que licenças.
                    if (!config.ExibirOutrasComSaldoNegativo || s.Exibir == "nunca" || s.Disponivel >= 0) continue;
                    nome = s.Sku;
                }

                var l = new Linha();
                l.Nome = nome;
                l.Sku = s;
                l.Nivel = s.Disponivel < 0 ? 2 : (s.Disponivel <= alerta ? 1 : 0);
                novas.Add(l);
            }

            novas.Sort(delegate(Linha a, Linha b)
            {
                int c = b.Sku.Total.CompareTo(a.Sku.Total);
                return c != 0 ? c : string.Compare(a.Nome, b.Nome, StringComparison.CurrentCultureIgnoreCase);
            });

            // Notifica apenas quando uma licença piora de nível, para não repetir o aviso a cada consulta.
            var negativas = new List<string>();
            var alertas = new List<string>();
            var atuais = new Dictionary<string, int>(StringComparer.OrdinalIgnoreCase);
            foreach (var l in novas)
            {
                atuais[l.Sku.Sku] = l.Nivel;
                int anterior;
                if (!niveis.TryGetValue(l.Sku.Sku, out anterior)) anterior = 0;
                if (l.Nivel > anterior)
                    (l.Nivel == 2 ? negativas : alertas).Add(l.Nome + " (" + FormatarDisp(l.Sku.Disponivel) + ")");
            }
            niveis = atuais;
            linhas = novas;

            if (notificar && comTray && negativas.Count + alertas.Count > 0)
            {
                var sb = new StringBuilder();
                if (negativas.Count > 0) sb.AppendLine("Saldo negativo: " + string.Join(", ", negativas.ToArray()));
                if (alertas.Count > 0) sb.AppendLine("Disponibilidade baixa: " + string.Join(", ", alertas.ToArray()));
                string texto = sb.ToString().Trim();
                if (texto.Length > 250) texto = texto.Substring(0, 247) + "...";
                tray.ShowBalloonTip(15000,
                    negativas.Count > 0 ? "Licenças com saldo negativo" : "Licenças esgotando",
                    texto, negativas.Count > 0 ? ToolTipIcon.Error : ToolTipIcon.Warning);
            }
        }

        int Negativas()
        {
            int n = 0;
            foreach (var l in linhas) if (l.Nivel == 2) n++;
            return n;
        }

        int Alertas()
        {
            int n = 0;
            foreach (var l in linhas) if (l.Nivel == 1) n++;
            return n;
        }

        // Pendentes que este usuário (responsável) precisa atender.
        int ParaAtender()
        {
            if (!ehResponsavel) return 0;
            int n = 0;
            foreach (var s in solicitacoes) if (s.Pendente) n++;
            return n;
        }

        static string FormatarDisp(int v)
        {
            return v < 0 ? "−" + (-v) : v.ToString();
        }

        static string Hora(DateTime t)
        {
            return t.Date == DateTime.Today ? "às " + t.ToString("HH:mm") : "em " + t.ToString("dd/MM 'às' HH:mm");
        }

        static string Ha(DateTime t)
        {
            TimeSpan d = DateTime.Now - t;
            if (d.TotalMinutes < 1) return "agora";
            if (d.TotalHours < 1) return "há " + (int)d.TotalMinutes + " min";
            if (d.TotalHours < 48) return "há " + (int)d.TotalHours + " h";
            return "há " + (int)d.TotalDays + " dias";
        }

        // ---------- Ações das solicitações ----------

        void NovaSolicitacao()
        {
            if (demo) { MessageBox.Show(this, "Indisponível na demonstração.", AppNome); return; }
            if (!ehSolicitante || precisaLogin) return;
            if (solicitaveis.Count == 0)
            {
                MessageBox.Show(this, "Nenhuma licença disponível para solicitação. Os nomes das licenças são definidos no ATLAS " +
                    "(Configurações > Microsoft > Widget de Licenças).", AppNome, MessageBoxButtons.OK, MessageBoxIcon.Information);
                return;
            }
            Mostrar();
            using (var f = new SolicitacaoForm(atlas, solicitaveis, responsaveis))
            {
                if (f.ShowDialog(this) != DialogResult.OK) return;
                tray.ShowBalloonTip(6000, "Solicitação enviada", "Solicitação nº " + f.NovoId +
                    (responsaveis.Count > 0 ? " registrada e enviada aos responsáveis pelo provisionamento." : " registrada no ATLAS."), ToolTipIcon.Info);
            }
            Consultar(false);
        }

        void Atender(Solicitacao s)
        {
            if (demo) { MessageBox.Show(this, "Indisponível na demonstração.", AppNome); return; }
            using (var f = new AtenderForm(atlas, s))
                if (f.ShowDialog(this) != DialogResult.OK) return;
            solicitacoes.Remove(s);
            AjustarTamanho();
            Invalidate();
            Consultar(false);
        }

        void Reenviar(Solicitacao s)
        {
            if (DateTime.Now < s.PodeReenviarEm)
            {
                tray.ShowBalloonTip(5000, "Aguarde para reenviar", "A notificação foi enviada " + Ha(s.SolicitadoEm > s.PodeReenviarEm.AddMinutes(-5) ? s.SolicitadoEm : s.PodeReenviarEm.AddMinutes(-5)) +
                    ". Você pode reenviar " + Hora(s.PodeReenviarEm) + ".", ToolTipIcon.Info);
                return;
            }
            Executar(s, delegate { atlas.Reenviar(s.Id); }, "Notificação reenviada",
                     "Os responsáveis pelo provisionamento foram avisados de novo sobre " + s.Quantidade + " × " + s.Nome + ".");
        }

        void Ciente(Solicitacao s)
        {
            solicitacoes.Remove(s);   // some na hora; se falhar, volta na próxima consulta
            AjustarTamanho();
            Invalidate();
            Executar(s, delegate { atlas.Ciente(s.Id); }, null, null);
        }

        void Excluir(Solicitacao s)
        {
            if (demo) { MessageBox.Show(this, "Indisponível na demonstração.", AppNome); return; }
            if (emAndamento.Contains(s.Id)) return;
            Mostrar();
            if (MessageBox.Show(this, "Excluir a solicitação nº " + s.Id + " (" + s.Quantidade + " × " + s.Nome + ")?\n\n" +
                    "Os responsáveis pelo provisionamento são avisados de que não é mais preciso provisionar.",
                    AppNome, MessageBoxButtons.YesNo, MessageBoxIcon.Question, MessageBoxDefaultButton.Button2) != DialogResult.Yes)
                return;
            solicitacoes.Remove(s);   // some na hora; se falhar, volta na próxima consulta
            AjustarTamanho();
            Invalidate();
            Executar(s, delegate { atlas.Excluir(s.Id); }, "Solicitação excluída",
                     "Solicitação nº " + s.Id + " (" + s.Quantidade + " × " + s.Nome + ") excluída.");
        }

        // Chamada ao ATLAS em segundo plano; depois consulta de novo as solicitações.
        void Executar(Solicitacao s, Action trabalho, string tituloOk, string textoOk)
        {
            if (demo) return;
            if (emAndamento.Contains(s.Id)) return;
            emAndamento.Add(s.Id);
            Invalidate();
            ThreadPool.QueueUserWorkItem(delegate
            {
                Exception falha = null;
                try { trabalho(); } catch (Exception ex) { falha = ex; }
                try
                {
                    BeginInvoke(new MethodInvoker(delegate
                    {
                        emAndamento.Remove(s.Id);
                        if (falha != null)
                            tray.ShowBalloonTip(8000, "Não foi possível concluir", falha.Message, ToolTipIcon.Warning);
                        else if (tituloOk != null)
                            tray.ShowBalloonTip(5000, tituloOk, textoOk, ToolTipIcon.Info);
                        if (falha is LoginNecessarioException) { Concluir(null, falha); return; }
                        Invalidate();
                        Consultar(false);
                    }));
                }
                catch (InvalidOperationException) { }
            });
        }

        // ---------- Demonstração ----------

        static Dictionary<string, object> EstadoDemo()
        {
            var skus = new List<object>();
            object[,] valores = {
                { "M365_F1_COMM", "M365 F1", 1079, 1073 }, { "Office_365_E3_(no_Teams)", "Office 365 E3 (no Teams)", 621, 618 },
                { "MICROSOFT_365_BUSINESS_STANDARD_NO_TEAMS", "M365 Business Standard", 300, 300 }, { "EXCHANGEDESKLESS", "Exchange Kiosk", 180, 173 },
                { "PROJECTPROFESSIONAL", "MSProject Pro", 83, 83 }, { "MICROSOFT_365_COPILOT_FOR_BUSINESS", "M365 Copilot For Business", 61, 61 },
                { "EXCHANGESTANDARD", "Exchange Standard", 38, 30 }, { "POWER_BI_PRO", "Power BI Pro", 8, 9 }, { "POWERAPPS_PER_USER", "Power Apps PER USER", 1, 1 },
                { "PBI_PREMIUM_PER_USER", "Power BI Premium", 1, 1 }, { "POWER_BI_STANDARD", null, 1000000, 223 }, { "FLOW_FREE", null, 10000, 277 } };
            for (int i = 0; i < valores.GetLength(0); i++)
            {
                var d = new Dictionary<string, object>();
                d["sku"] = valores[i, 0];
                d["nome"] = valores[i, 1] ?? valores[i, 0];
                d["nomeado"] = valores[i, 1] != null;
                d["exibir"] = valores[i, 1] != null ? "sempre" : "negativo";
                d["total"] = valores[i, 2];
                d["usado"] = valores[i, 3];
                skus.Add(d);
            }
            var lic = new Dictionary<string, object>();
            lic["atualizado"] = DateTime.UtcNow.ToString("yyyy-MM-ddTHH:mm:ssZ");
            lic["skus"] = skus;

            Func<int, string, int, string, string, bool, string, Dictionary<string, object>> sol =
                delegate(int id, string nome, int qtd, string quem, string status, bool minha, string obs)
                {
                    var d = new Dictionary<string, object>();
                    d["id"] = id; d["sku"] = nome; d["nome"] = nome; d["quantidade"] = qtd; d["status"] = status;
                    d["solicitanteNome"] = quem; d["minha"] = minha; d["observacao"] = obs; d["avisos"] = 2;
                    d["solicitadoEm"] = DateTime.UtcNow.AddHours(-3).ToString("yyyy-MM-ddTHH:mm:ssZ");
                    d["podeReenviarEm"] = DateTime.UtcNow.AddHours(-1).ToString("yyyy-MM-ddTHH:mm:ssZ");
                    if (status == "atendida")
                    {
                        d["atendidoPor"] = "Responsável";
                        d["atendidoEm"] = DateTime.UtcNow.AddMinutes(-20).ToString("yyyy-MM-ddTHH:mm:ssZ");
                    }
                    return d;
                };
            var usuario = new Dictionary<string, object>();
            usuario["login"] = "demo"; usuario["nome"] = "Analista de demonstração";
            usuario["solicitante"] = true; usuario["responsavel"] = true;

            var r = new Dictionary<string, object>();
            r["usuario"] = usuario;
            r["licencas"] = lic;
            r["solicitacoes"] = new List<object> {
                sol(12, "Power BI Pro", 2, "Ana Souza", "pendente", false, "Novos analistas do financeiro"),
                sol(11, "M365 F1", 5, "Analista de demonstração", "pendente", true, "Obra M.450"),
                sol(9, "Exchange Standard", 1, "Analista de demonstração", "atendida", true, null) };
            r["solicitaveis"] = new List<object>();
            r["responsaveis"] = new List<object> { "Responsável" };
            r["ultimoEvento"] = 0;
            return r;
        }

        // ---------- Ícone da bandeja ----------

        // Lupa em pixel art (recursos bandeja_*.png, de icones/): os pixels magenta são o aro, que
        // recebe a cor do status. Cinza também tira a cor do resto, para deixar claro que está inativo.
        static Bitmap DesenharLupa(int t, Color cor, bool negativo, bool cinza)
        {
            int b = t <= 16 ? 16 : t <= 20 ? 20 : t <= 24 ? 24 : 32;
            string nome = (negativo ? "bandeja_neg_" : "bandeja_") + b + ".png";
            using (var fonte = typeof(WidgetForm).Assembly.GetManifestResourceStream(nome))
            using (var original = new Bitmap(fonte))
            using (var lupa = new Bitmap(b, b, PixelFormat.Format32bppArgb))
            {
                for (int y = 0; y < b; y++)
                    for (int x = 0; x < b; x++)
                    {
                        Color c = original.GetPixel(x, y);
                        if (c.A == 0) continue;
                        if (c.R == 255 && c.G == 0 && c.B == 255) c = cor;
                        else if (cinza)
                        {
                            int l = (c.R * 30 + c.G * 59 + c.B * 11) / 100;
                            c = Color.FromArgb(c.A, l, l, l);
                        }
                        lupa.SetPixel(x, y, c);
                    }

                var bmp = new Bitmap(t, t, PixelFormat.Format32bppArgb);
                using (var g = Graphics.FromImage(bmp))
                {
                    g.InterpolationMode = InterpolationMode.NearestNeighbor;
                    g.PixelOffsetMode = PixelOffsetMode.Half;
                    g.DrawImage(lupa, new Rectangle(0, 0, t, t));
                }
                return bmp;
            }
        }

        void AtualizarIcone()
        {
            int neg = Negativas(), ale = Alertas(), atender = ParaAtender();
            Color cor = precisaLogin || erro != null || dados == null ? CorInativo
                      : neg > 0 ? CorNegativo
                      : ale > 0 ? CorAlertaIcone
                      : CorIconeOk;

            int t = SystemInformation.SmallIconSize.Width;
            using (var bmp = DesenharLupa(t, cor, neg > 0, cor == CorInativo))
            {
                if (aprovaBloqueios && bloqueiosPendentes > 0 && !precisaLogin)
                {
                    // Ponto vermelho embaixo: solicitações de bloqueio aguardando um analista da sede.
                    using (var g = Graphics.FromImage(bmp))
                    {
                        g.SmoothingMode = SmoothingMode.AntiAlias;
                        int d = Math.Max(6, t * 7 / 16);
                        var r = new Rectangle(t - d, t - d, d - 1, d - 1);
                        using (var br = new SolidBrush(Color.FromArgb(220, 53, 69))) g.FillEllipse(br, r);
                        using (var p = new Pen(Color.White, 1f)) g.DrawEllipse(p, r);
                    }
                }
                if (atender > 0)
                {
                    // Ponto âmbar: há solicitações esperando atendimento deste responsável.
                    using (var g = Graphics.FromImage(bmp))
                    {
                        g.SmoothingMode = SmoothingMode.AntiAlias;
                        int d = Math.Max(6, t * 7 / 16);
                        var r = new Rectangle(t - d, 0, d - 1, d - 1);
                        using (var br = new SolidBrush(Color.FromArgb(255, 185, 0))) g.FillEllipse(br, r);
                        using (var p = new Pen(Color.White, 1f)) g.DrawEllipse(p, r);
                    }
                }
                IntPtr h = bmp.GetHicon();
                tray.Icon = Icon.FromHandle(h);
                if (hIcone != IntPtr.Zero) DestroyIcon(hIcone);
                hIcone = h;
            }

            string texto = precisaLogin ? "Licenças M365 · login necessário"
                         : erro != null ? "Licenças M365 · falha ao atualizar"
                         : dados == null ? "Licenças M365 · carregando"
                         : neg > 0 ? "Licenças M365 · " + neg + " com saldo negativo"
                         : ale > 0 ? "Licenças M365 · " + ale + " sem folga"
                         : "Licenças M365 · OK";
            if (atender > 0) texto += " · " + atender + " solicitação(ões) a atender";
            if (aprovaBloqueios && bloqueiosPendentes > 0 && !precisaLogin) texto += " · " + bloqueiosPendentes + " bloqueio(s) a aprovar";
            tray.Text = texto.Length > 63 ? texto.Substring(0, 63) : texto;
        }

        // ---------- Desenho ----------

        protected override void OnPaint(PaintEventArgs e)
        {
            Graphics g = e.Graphics;
            g.SmoothingMode = SmoothingMode.AntiAlias;
            g.Clear(CorFundo);
            rEntrar = rSolicitar = rMais = Rectangle.Empty;
            acoes = new List<AcaoTela>();

            int x0 = S(Margem), larg = Width - 2 * S(Margem), y = S(8);

            // Título e botões
            int hTit = S(AlturaTitulo), b = S(28), by = y + (hTit - b) / 2;
            rOcultar = new Rectangle(x0 + larg - b, by, b, b);
            rFixar = new Rectangle(rOcultar.X - b - S(2), by, b, b);
            rAtualizar = new Rectangle(rFixar.X - b - S(2), by, b, b);
            TextRenderer.DrawText(g, config.Titulo, fonteTitulo, new Rectangle(x0, y, rAtualizar.X - x0 - S(4), hTit), CorTitulo, Esquerda);
            DesenharBotao(g, rAtualizar, "", atualizando ? CorCabecalho : CorSecundario);
            DesenharBotao(g, rFixar, TopMost ? "" : "", TopMost ? CorCabecalho : CorSecundario);
            DesenharBotao(g, rOcultar, "", CorSecundario);
            y += hTit;

            // Cabeçalho da tabela
            int hCab = S(AlturaCabecalho), wc = S(LarguraColuna), wNome = larg - 3 * wc;
            using (var br = new SolidBrush(CorCabecalho)) g.FillRectangle(br, x0, y, larg, hCab);
            using (var p = new Pen(Color.FromArgb(90, 255, 255, 255)))
                for (int i = 0; i < 3; i++)
                {
                    int xs = x0 + wNome + i * wc;
                    g.DrawLine(p, xs, y + S(6), xs, y + hCab - S(6));
                }
            DesenharCelulas(g, y, hCab, "Licenças", "Total", "Usado", "Disp.", fonteCabecalho, Color.White, Color.White, fonteCabecalho);
            y += hCab;
            using (var br = new SolidBrush(CorFaixa)) g.FillRectangle(br, x0, y, larg, S(AlturaFaixa));
            y += S(AlturaFaixa);

            // Linhas
            int hl = S(AlturaLinha);
            if (linhas.Count == 0)
            {
                DesenharVazio(g, new Rectangle(x0, y, larg, 3 * hl));
                y += 3 * hl;
            }
            else
            {
                foreach (var l in linhas)
                {
                    if (l.Nivel == 2)
                        using (var br = new SolidBrush(CorNegativoFundo)) g.FillRectangle(br, x0, y, larg, hl);
                    using (var p = new Pen(CorSeparador)) g.DrawLine(p, x0, y + hl - 1, x0 + larg - 1, y + hl - 1);
                    if (l.Nivel == 2)
                        TextRenderer.DrawText(g, "", fonteIcone, new Rectangle(x0 + S(4), y, S(20), hl), CorNegativo, Centro);

                    Color corDisp = l.Nivel == 2 ? CorNegativo : l.Nivel == 1 ? CorAlerta : CorTexto;
                    DesenharCelulas(g, y, hl, l.Nome, l.Sku.Total.ToString(), l.Sku.Usado.ToString(), FormatarDisp(l.Sku.Disponivel),
                        fonteLinha, l.Nivel == 2 ? CorNegativo : CorTexto, corDisp, l.Nivel > 0 ? fonteLinhaNegrito : fonteLinha);
                    y += hl;
                }
            }

            // Aviso de saldo negativo
            int neg = Negativas();
            if (neg > 0)
            {
                y += S(8);
                var ra = new Rectangle(x0, y, larg, S(AlturaAviso));
                using (var caminho = Arredondado(ra, S(6)))
                using (var br = new SolidBrush(CorNegativoFundo))
                using (var p = new Pen(CorNegativoBorda))
                {
                    g.FillPath(br, caminho);
                    g.DrawPath(p, caminho);
                }
                TextRenderer.DrawText(g, "", fonteIcone, new Rectangle(ra.X + S(6), ra.Y, S(22), ra.Height), CorNegativo, Centro);
                string aviso = (neg == 1 ? "1 licença com saldo negativo" : neg + " licenças com saldo negativo") +
                               ": há mais usuários atribuídos do que licenças compradas.";
                TextRenderer.DrawText(g, aviso, fontePequena, new Rectangle(ra.X + S(32), ra.Y + S(3), ra.Width - S(40), ra.Height - S(6)), CorNegativo,
                    TextFormatFlags.Left | TextFormatFlags.VerticalCenter | TextFormatFlags.WordBreak | TextFormatFlags.NoPrefix);
                y += ra.Height;
            }

            // Solicitações de licenças
            if (MostraSolicitacoes)
            {
                y += S(10);
                y = DesenharSolicitacoes(g, x0, y, larg);
            }

            // Rodapé
            rRodape = new Rectangle(x0, y + S(2), larg, S(AlturaRodape) - S(4));
            string status;
            Color corStatus = CorSecundario;
            if (precisaLogin && dados != null) { status = atualizando ? "Entrando…" : "Sessão encerrada · clique aqui para entrar"; corStatus = CorAlerta; }
            else if (precisaLogin) status = atualizando ? "Entrando…" : "Login necessário";
            else if (erro != null)
            {
                status = dados != null ? "Falha ao atualizar · dados de " + Hora(dados.Atualizado) + " (detalhes)" : "Falha ao atualizar (clique para detalhes)";
                corStatus = CorAlerta;
            }
            else if (dados == null) status = "Carregando…";
            else status = "Atualizado " + Hora(dados.Atualizado) +
                          (atualizando ? " · atualizando…" : " · a cada " + DescreverIntervalo(IntervaloMinutos));

            string direita = demo ? "DEMONSTRAÇÃO" : (!precisaLogin ? usuarioLogin : null);
            Rectangle rStatus = rRodape;
            if (!string.IsNullOrEmpty(direita))
            {
                int w = TextRenderer.MeasureText(g, direita, fontePequena).Width;
                TextRenderer.DrawText(g, direita, fontePequena, rRodape, demo ? CorAlerta : CorInativo, Direita);
                rStatus.Width -= w + S(8);
            }
            TextRenderer.DrawText(g, status, fontePequena, rStatus, corStatus, Esquerda);

            using (var p = new Pen(CorBorda)) g.DrawRectangle(p, 0, 0, Width - 1, Height - 1);
        }

        int DesenharSolicitacoes(Graphics g, int x0, int y, int larg)
        {
            // Cabeçalho da seção
            int hs = S(AlturaSecao);
            int atender = ParaAtender();
            string titulo = "Solicitações de licenças";
            TextRenderer.DrawText(g, titulo, fonteCabecalho, new Rectangle(x0, y, larg, hs), CorTitulo, Esquerda);
            int wt = TextRenderer.MeasureText(g, titulo, fonteCabecalho).Width;
            if (atender > 0)
            {
                string n = atender.ToString();
                var rb = new Rectangle(x0 + wt + S(4), y + (hs - S(18)) / 2, Math.Max(S(18), TextRenderer.MeasureText(n, fontePequena).Width + S(8)), S(18));
                using (var caminho = Arredondado(rb, S(9)))
                using (var br = new SolidBrush(Color.FromArgb(255, 185, 0)))
                    g.FillPath(br, caminho);
                TextRenderer.DrawText(g, n, fontePequena, rb, CorTitulo, Centro);
            }
            if (ehSolicitante)
            {
                int w = TextRenderer.MeasureText(g, "Solicitar", fontePequena).Width + S(34);
                rSolicitar = new Rectangle(x0 + larg - w, y + (hs - S(24)) / 2, w, S(24));
                DesenharBotaoTexto(g, rSolicitar, "", "Solicitar", CorCabecalho, true);
            }
            y += hs;
            using (var p = new Pen(CorSeparador)) g.DrawLine(p, x0, y - 1, x0 + larg - 1, y - 1);

            int hr = S(AlturaSolicitacao);
            for (int i = 0; i < SolicitacoesVisiveis; i++)
            {
                var s = solicitacoes[i];
                var linha = new Rectangle(x0, y, larg, hr);
                bool paraMim = s.Pendente && ehResponsavel;
                if (paraMim)
                    using (var br = new SolidBrush(CorPendenteFundo)) g.FillRectangle(br, linha);
                else if (s.Atendida && s.Minha)
                    using (var br = new SolidBrush(CorSucessoFundo)) g.FillRectangle(br, linha);
                using (var p = new Pen(CorSeparador)) g.DrawLine(p, x0, y + hr - 1, x0 + larg - 1, y + hr - 1);
                acoes.Add(new AcaoTela { Area = linha, Tipo = "linha", Solicitacao = s });

                // Botão da linha
                string tipo = null, rotulo = null, glifo = null;
                if (paraMim) { tipo = "atender"; rotulo = "Atendida"; glifo = ""; }
                else if (s.Pendente && s.Minha) { tipo = "reenviar"; rotulo = "Reenviar"; glifo = ""; }
                else if (s.Minha) { tipo = "ciente"; rotulo = "OK"; glifo = null; }
                int wBotao = 0;
                if (tipo != null)
                {
                    wBotao = TextRenderer.MeasureText(g, rotulo, fontePequena).Width + (glifo != null ? S(30) : S(18));
                    var rb = new Rectangle(x0 + larg - wBotao - S(4), y + (hr - S(24)) / 2, wBotao, S(24));
                    bool ocupado = emAndamento.Contains(s.Id);
                    bool esperando = tipo == "reenviar" && DateTime.Now < s.PodeReenviarEm;
                    DesenharBotaoTexto(g, rb, glifo, ocupado ? "…" : rotulo,
                        esperando || ocupado ? CorInativo : (tipo == "atender" ? CorSucesso : CorCabecalho), tipo == "atender");
                    acoes.Insert(0, new AcaoTela { Area = rb, Tipo = tipo, Solicitacao = s });
                    wBotao += S(8);
                }
                // Lixeira: só o próprio solicitante exclui, e só enquanto pendente.
                if (s.Pendente && s.Minha)
                {
                    var rx = new Rectangle(x0 + larg - wBotao - S(28), y + (hr - S(24)) / 2, S(24), S(24));
                    DesenharBotao(g, rx, "", emAndamento.Contains(s.Id) ? CorInativo : CorSecundario);
                    acoes.Insert(0, new AcaoTela { Area = rx, Tipo = "excluir", Solicitacao = s });
                    wBotao += S(28);
                }

                // Textos
                var r1 = new Rectangle(x0 + S(6), y + S(3), larg - wBotao - S(10), hr / 2 - S(2));
                var r2 = new Rectangle(x0 + S(6), y + hr / 2, larg - wBotao - S(10), hr / 2 - S(3));
                TextRenderer.DrawText(g, s.Quantidade + " × " + s.Nome, fonteLinhaNegrito, r1, CorTexto, Esquerda);
                string detalhe;
                Color corDetalhe = CorSecundario;
                if (s.Atendida)
                {
                    detalhe = "Atendida por " + s.AtendidoPor + (s.AtendidoEm.HasValue ? " " + Hora(s.AtendidoEm.Value) : "");
                    corDetalhe = CorSucesso;
                }
                else if (!s.Pendente)
                    detalhe = "Cancelada" + (s.CanceladoPor != null ? " por " + s.CanceladoPor : "");
                else if (s.Minha && !paraMim)
                    detalhe = "Aguardando atendimento · pedida " + Ha(s.SolicitadoEm) + (s.Avisos > 1 ? " · " + s.Avisos + " avisos" : "");
                else
                    detalhe = (s.Minha ? "Você" : s.SolicitanteNome) + " · " + Ha(s.SolicitadoEm) + (s.Avisos > 1 ? " · " + s.Avisos + " avisos" : "");
                TextRenderer.DrawText(g, detalhe, fontePequena, r2, corDetalhe, Esquerda);
                y += hr;
            }
            if (solicitacoes.Count > MaxSolicitacoes)
            {
                rMais = new Rectangle(x0, y, larg, S(22));
                TextRenderer.DrawText(g, "+" + (solicitacoes.Count - MaxSolicitacoes) + " no ATLAS (clique para abrir)", fontePequena, rMais,
                    rMais.Contains(posMouse) ? CorCabecalho : CorSecundario, Esquerda);
                y += S(22);
            }
            return y;
        }

        void DesenharBotaoTexto(Graphics g, Rectangle r, string glifo, string texto, Color cor, bool cheio)
        {
            bool hover = r.Contains(posMouse);
            using (var caminho = Arredondado(r, S(4)))
            {
                if (cheio)
                    using (var br = new SolidBrush(hover ? ControlPaint.Dark(cor, 0.1f) : cor)) g.FillPath(br, caminho);
                else
                {
                    if (hover) using (var br = new SolidBrush(CorHover)) g.FillPath(br, caminho);
                    using (var p = new Pen(Color.FromArgb(120, cor))) g.DrawPath(p, caminho);
                }
            }
            Color corTexto = cheio ? Color.White : cor;
            if (glifo != null)
            {
                TextRenderer.DrawText(g, glifo, fonteIcone, new Rectangle(r.X + S(4), r.Y, S(20), r.Height), corTexto,
                    TextFormatFlags.HorizontalCenter | TextFormatFlags.VerticalCenter | TextFormatFlags.SingleLine | TextFormatFlags.NoPadding | TextFormatFlags.NoPrefix);
                TextRenderer.DrawText(g, texto, fontePequena, new Rectangle(r.X + S(22), r.Y, r.Width - S(26), r.Height), corTexto, Centro);
            }
            else
                TextRenderer.DrawText(g, texto, fontePequena, r, corTexto, Centro);
        }

        void DesenharCelulas(Graphics g, int y, int h, string nome, string total, string usado, string disp,
                             Font fonte, Color cor, Color corDisp, Font fonteDisp)
        {
            int x0 = S(Margem), larg = Width - 2 * S(Margem), wc = S(LarguraColuna), wNome = larg - 3 * wc;
            TextRenderer.DrawText(g, nome, fonte, new Rectangle(x0 + S(22), y, wNome - S(26), h), cor, Centro);
            TextRenderer.DrawText(g, total, fonte, new Rectangle(x0 + wNome, y, wc, h), cor, Centro);
            TextRenderer.DrawText(g, usado, fonte, new Rectangle(x0 + wNome + wc, y, wc, h), cor, Centro);
            TextRenderer.DrawText(g, disp, fonteDisp, new Rectangle(x0 + wNome + 2 * wc, y, wc, h), corDisp, Centro);
        }

        void DesenharVazio(Graphics g, Rectangle r)
        {
            var quebra = TextFormatFlags.HorizontalCenter | TextFormatFlags.VerticalCenter | TextFormatFlags.WordBreak | TextFormatFlags.NoPrefix;
            if (precisaLogin && dados == null)
            {
                TextRenderer.DrawText(g, "Entre com seu usuário do ATLAS para consultar as licenças.", fonteLinha,
                    new Rectangle(r.X, r.Y + S(4), r.Width, r.Height / 2 - S(4)), CorTexto, quebra);
                if (atualizando)
                {
                    TextRenderer.DrawText(g, "Entrando…", fontePequena,
                        new Rectangle(r.X, r.Y + r.Height / 2, r.Width, S(30)), CorSecundario, Centro);
                    return;
                }
                rEntrar = new Rectangle(r.X + (r.Width - S(120)) / 2, r.Y + r.Height / 2 + S(2), S(120), S(30));
                Color fundo = rEntrar.Contains(posMouse) ? Color.FromArgb(40, 62, 115) : CorCabecalho;
                using (var caminho = Arredondado(rEntrar, S(4)))
                using (var br = new SolidBrush(fundo))
                    g.FillPath(br, caminho);
                TextRenderer.DrawText(g, "Entrar", fonteCabecalho, rEntrar, Color.White, Centro);
                return;
            }

            string msg = dados == null ? (erro ?? "Carregando licenças…") : "Nenhuma licença configurada foi encontrada no tenant.";
            TextRenderer.DrawText(g, msg, fonteLinha, Rectangle.Inflate(r, -S(10), 0), erro != null ? CorAlerta : CorSecundario, quebra);
        }

        void DesenharBotao(Graphics g, Rectangle r, string glifo, Color cor)
        {
            if (r.Contains(posMouse))
                using (var caminho = Arredondado(r, S(4)))
                using (var br = new SolidBrush(CorHover))
                    g.FillPath(br, caminho);
            TextRenderer.DrawText(g, glifo, fonteIcone, r, cor, Centro);
        }

        static GraphicsPath Arredondado(Rectangle r, int raio)
        {
            int d = raio * 2;
            var p = new GraphicsPath();
            p.AddArc(r.X, r.Y, d, d, 180, 90);
            p.AddArc(r.Right - d - 1, r.Y, d, d, 270, 90);
            p.AddArc(r.Right - d - 1, r.Bottom - d - 1, d, d, 0, 90);
            p.AddArc(r.X, r.Bottom - d - 1, d, d, 90, 90);
            p.CloseFigure();
            return p;
        }

        // ---------- Mouse ----------

        bool RodapeClicavel { get { return (erro != null || precisaLogin) && !atualizando; } }

        AcaoTela AcaoEm(Point p)
        {
            foreach (var a in acoes) if (a.Area.Contains(p)) return a;
            return null;
        }

        bool EmBotao(Point p)
        {
            var a = AcaoEm(p);
            return rAtualizar.Contains(p) || rFixar.Contains(p) || rOcultar.Contains(p) || rEntrar.Contains(p) ||
                   rSolicitar.Contains(p) || rMais.Contains(p) || (a != null && a.Tipo != "linha") ||
                   (RodapeClicavel && rRodape.Contains(p));
        }

        string DicaEm(Point p)
        {
            if (rAtualizar.Contains(p)) return "Atualizar agora";
            if (rFixar.Contains(p)) return TopMost ? "Sempre visível (ativado)" : "Manter sempre visível";
            if (rOcultar.Contains(p)) return "Ocultar (continua na bandeja)";
            if (rSolicitar.Contains(p)) return "Pedir licenças aos responsáveis pelo provisionamento";
            var a = AcaoEm(p);
            if (a != null)
            {
                var s = a.Solicitacao;
                if (a.Tipo == "atender") return "Confirmar que as licenças foram provisionadas (avisa o solicitante)";
                if (a.Tipo == "reenviar")
                    return DateTime.Now < s.PodeReenviarEm ? "Reenviar a notificação (liberado " + Hora(s.PodeReenviarEm) + ")"
                                                           : "Avisar de novo os responsáveis pelo provisionamento";
                if (a.Tipo == "ciente") return "Ok, tirar da lista";
                if (a.Tipo == "excluir") return "Excluir a solicitação (avisa os responsáveis pelo provisionamento)";
                var sb = new StringBuilder();
                sb.Append("Solicitação nº " + s.Id + " · " + s.SolicitanteNome + " · " + s.SolicitadoEm.ToString("dd/MM HH:mm"));
                if (!string.IsNullOrEmpty(s.Observacao)) sb.Append("\n" + s.Observacao);
                if (!string.IsNullOrEmpty(s.ObsAtendimento)) sb.Append("\nAtendimento: " + s.ObsAtendimento);
                return sb.ToString();
            }
            if (erro != null && rRodape.Contains(p)) return erro;
            return null;
        }

        protected override void OnMouseMove(MouseEventArgs e)
        {
            base.OnMouseMove(e);
            posMouse = e.Location;
            string d = DicaEm(e.Location);
            if (d != dicaAtual)
            {
                dicaAtual = d;
                dica.SetToolTip(this, d ?? "");
            }
            Cursor = EmBotao(e.Location) ? Cursors.Hand : Cursors.Default;
            Invalidate();
        }

        protected override void OnMouseLeave(EventArgs e)
        {
            base.OnMouseLeave(e);
            posMouse = new Point(-1, -1);
            Invalidate();
        }

        protected override void OnMouseDown(MouseEventArgs e)
        {
            base.OnMouseDown(e);
            if (e.Button == MouseButtons.Left && !EmBotao(e.Location))
            {
                // Arrasta a janela sem barra de título.
                ReleaseCapture();
                SendMessage(Handle, 0xA1, (IntPtr)2, IntPtr.Zero);
            }
        }

        protected override void OnMouseClick(MouseEventArgs e)
        {
            base.OnMouseClick(e);
            if (e.Button == MouseButtons.Right)
            {
                tray.ContextMenuStrip.Show(Cursor.Position);
                return;
            }
            if (e.Button != MouseButtons.Left) return;

            var a = AcaoEm(e.Location);
            if (rAtualizar.Contains(e.Location)) Atualizar(true);
            else if (rFixar.Contains(e.Location)) DefinirFixo(!TopMost);
            else if (rOcultar.Contains(e.Location)) Ocultar();
            else if (rEntrar.Contains(e.Location)) Entrar(null);
            else if (rSolicitar.Contains(e.Location)) NovaSolicitacao();
            else if (rMais.Contains(e.Location)) AbrirAtlas();
            else if (a != null && a.Tipo == "atender") Atender(a.Solicitacao);
            else if (a != null && a.Tipo == "reenviar") Reenviar(a.Solicitacao);
            else if (a != null && a.Tipo == "ciente") Ciente(a.Solicitacao);
            else if (a != null && a.Tipo == "excluir") Excluir(a.Solicitacao);
            else if (RodapeClicavel && rRodape.Contains(e.Location))
            {
                if (precisaLogin) Entrar(null);
                else MessageBox.Show(this, erro, AppNome, MessageBoxButtons.OK, MessageBoxIcon.Warning);
            }
        }

        // ---------- Imagem de teste ----------

        public static int GerarSnapshot(AppConfig config, string caminho)
        {
            using (var f = new WidgetForm(config, true, false))
            {
                f.AplicarEstado(EstadoDemo());
                f.AjustarTamanho();
                using (var bmp = new Bitmap(f.Width, f.Height))
                {
                    using (var g = Graphics.FromImage(bmp))
                        f.OnPaint(new PaintEventArgs(g, new Rectangle(Point.Empty, f.Size)));
                    bmp.Save(caminho, ImageFormat.Png);
                }
            }
            return 0;
        }

        [DllImport("user32.dll")] static extern bool ReleaseCapture();
        [DllImport("user32.dll")] static extern IntPtr SendMessage(IntPtr hWnd, int msg, IntPtr wParam, IntPtr lParam);
        [DllImport("user32.dll")] static extern bool DestroyIcon(IntPtr hIcon);
        [DllImport("dwmapi.dll")] static extern int DwmSetWindowAttribute(IntPtr hwnd, int attr, ref int value, int size);
    }
}
