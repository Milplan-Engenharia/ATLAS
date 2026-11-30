using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Drawing;
using System.Drawing.Drawing2D;
using System.Drawing.Imaging;
using System.Runtime.InteropServices;
using System.Threading;
using System.Windows.Forms;
using Microsoft.Win32;

namespace WidgetColaboradores
{
    // Card flutuante "Consulta de Colaboradores": nome ou CPF -> registros da view de
    // colaboradores do Protheus, pelo ATLAS. Mesmo visual do Widget de Licenças (título, faixa
    // azul-marinho com a busca, filete vermelho, rodapé com o status) e o mesmo comportamento
    // de janela (bandeja, sempre visível, arrastar, posição salva, iniciar com o Windows).
    class WidgetForm : Form
    {
        public const string AppNome = "Consulta de Colaboradores";
        const string ChaveRun = @"Software\Microsoft\Windows\CurrentVersion\Run";
        const string ValorRun = "WidgetColaboradoresAtlas";

        // Paleta do Widget de Licenças.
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
        static readonly Color CorInativo = Color.FromArgb(130, 135, 145);
        static readonly Color CorSucesso = Color.FromArgb(16, 124, 65);
        static readonly Color CorSucessoFundo = Color.FromArgb(231, 245, 236);
        static readonly Color CorSucessoBorda = Color.FromArgb(170, 215, 186);

        // Medidas em pixels a 96 DPI (multiplicadas pela escala do monitor).
        const int Largura = 430, Margem = 14, AlturaTitulo = 42, AlturaBusca = 48, AlturaFaixa = 3,
                  AlturaVazio = 96, AlturaNaoEncontrado = 212, AlturaResumo = 28, AlturaBanner = 54, AlturaCartao = 64,
                  AlturaLinhaDemissao = 24, EspacoCartao = 6, AlturaListaMaxima = 330, AlturaMais = 22, AlturaRodape = 30;

        const TextFormatFlags Centro = TextFormatFlags.HorizontalCenter | TextFormatFlags.VerticalCenter |
                                       TextFormatFlags.SingleLine | TextFormatFlags.EndEllipsis | TextFormatFlags.NoPrefix;
        const TextFormatFlags Esquerda = TextFormatFlags.Left | TextFormatFlags.VerticalCenter |
                                         TextFormatFlags.SingleLine | TextFormatFlags.EndEllipsis | TextFormatFlags.NoPrefix;
        const TextFormatFlags Direita = TextFormatFlags.Right | TextFormatFlags.VerticalCenter |
                                        TextFormatFlags.SingleLine | TextFormatFlags.NoPrefix;
        const TextFormatFlags Quebra = TextFormatFlags.HorizontalCenter | TextFormatFlags.VerticalCenter |
                                       TextFormatFlags.WordBreak | TextFormatFlags.NoPrefix;

        // Glifos da fonte Segoe MDL2 Assets.
        const string GPin = "", GPinado = "", GOcultar = "", GBuscar = "", GLimpar = "",
                     GOk = "", GAviso = "", GPessoa = "";

        readonly AppConfig config;
        readonly bool demo, comTray;
        readonly AtlasClient atlas;
        readonly NotifyIcon tray;
        readonly ToolTip dica = new ToolTip();
        readonly TextBox caixa;
        readonly ToolStripMenuItem itemMostrar, itemFixar, itemIniciar, itemConta;
        readonly Font fonteTitulo, fonteCabecalho, fonteLinha, fonteLinhaNegrito, fontePequena, fonteIcone, fonteIconeGrande,
                      fonteBusca, fonteBanner, fonteCartao, fonteCartaoNegrito, fonteAviso, fonteAvisoTitulo;
        readonly float escala;

        Resultado resultado;
        string erro, dicaAtual, usuarioLogin, ultimoUsuario;
        string naoEncontrado;   // texto buscado que não achou ninguém (aviso grande)
        bool precisaLogin, consultando, encerrando, avisouOcultar;
        int sequencia, rolagem;
        Point? posicaoSalva;
        Point posMouse = new Point(-1, -1);
        Rectangle rFixar, rOcultar, rBuscar, rLimpar, rCaixa, rEntrar, rRodape, rLista;
        IntPtr hIcone = IntPtr.Zero;

        public WidgetForm(AppConfig config, bool demo, bool comTray)
        {
            this.config = config;
            this.demo = demo;
            this.comTray = comTray;
            atlas = new AtlasClient(config.AtlasUrl);

            Text = AppNome;
            Icon = Icon.ExtractAssociatedIcon(Application.ExecutablePath);
            FormBorderStyle = FormBorderStyle.None;
            ShowInTaskbar = false;
            StartPosition = FormStartPosition.Manual;
            AutoScaleMode = AutoScaleMode.None;
            BackColor = CorFundo;
            KeyPreview = true;
            SetStyle(ControlStyles.AllPaintingInWmPaint | ControlStyles.OptimizedDoubleBuffer |
                     ControlStyles.UserPaint | ControlStyles.ResizeRedraw, true);

            using (var g = Graphics.FromHwnd(IntPtr.Zero)) escala = g.DpiX / 96f;

            fonteTitulo = new Font("Segoe UI Semibold", 11.5f);
            fonteCabecalho = new Font("Segoe UI", 9f, FontStyle.Bold);
            fonteLinha = new Font("Segoe UI", 9f);
            fonteLinhaNegrito = new Font("Segoe UI", 10.5f, FontStyle.Bold);
            fontePequena = new Font("Segoe UI", 8.25f);
            fonteIcone = new Font("Segoe MDL2 Assets", 9.5f);
            fonteIconeGrande = new Font("Segoe MDL2 Assets", 15f);
            fonteBusca = new Font("Segoe UI", 10.5f);
            fonteBanner = new Font("Segoe UI", 11.5f, FontStyle.Bold);
            fonteCartao = new Font("Segoe UI", 10f);
            fonteCartaoNegrito = new Font("Segoe UI", 10f, FontStyle.Bold);
            fonteAviso = new Font("Segoe UI", 10.5f);
            fonteAvisoTitulo = new Font("Segoe UI", 15f, FontStyle.Bold);

            caixa = new TextBox { BorderStyle = BorderStyle.None, Font = fonteBusca, MaxLength = 120, BackColor = Color.White };
            caixa.KeyDown += AoTeclar;
            caixa.TextChanged += delegate { Invalidate(rLimpar); Invalidate(rBuscar); };
            Controls.Add(caixa);

            var menu = new ContextMenuStrip();
            itemMostrar = new ToolStripMenuItem("Mostrar widget", null, delegate { AlternarVisibilidade(); });
            var itemNova = new ToolStripMenuItem("Nova consulta", null, delegate { NovaConsulta(); });
            itemFixar = new ToolStripMenuItem("Sempre visível", null, delegate { DefinirFixo(!TopMost); });
            itemIniciar = new ToolStripMenuItem("Iniciar com o Windows", null, delegate { AlternarInicio(); });
            itemConta = new ToolStripMenuItem("Sair da conta", null, delegate { TrocarConta(); });
            var itemSair = new ToolStripMenuItem("Sair", null, delegate { Encerrar(); });
            menu.Items.AddRange(new ToolStripItem[] {
                itemMostrar, itemNova, new ToolStripSeparator(),
                itemFixar, itemIniciar, new ToolStripSeparator(),
                itemConta, itemSair });
            menu.Opening += delegate
            {
                itemMostrar.Checked = Visible;
                itemFixar.Checked = TopMost;
                itemIniciar.Checked = IniciaComWindows();
                itemIniciar.Enabled = !demo;
                bool logado = demo || (atlas.TemSessao && !precisaLogin);
                itemConta.Text = logado ? "Sair da conta" + (usuarioLogin != null ? " (" + usuarioLogin + ")" : "") : "Entrar…";
                itemConta.Enabled = !demo && !consultando;
            };

            tray = new NotifyIcon();
            tray.ContextMenuStrip = menu;
            tray.MouseClick += (s, e) => { if (e.Button == MouseButtons.Left) AlternarVisibilidade(); };
            tray.BalloonTipClicked += delegate { if (precisaLogin) Entrar(null); else NovaConsulta(); };

            if (comTray)
            {
                LerEstado();
                precisaLogin = !demo && !atlas.TemSessao;
                AtualizarIcone();
                tray.Visible = true;
            }

            AjustarTamanho();
            PosicionarInicial();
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

        // Ao abrir o programa o widget aparece na frente, pronto para digitar.
        protected override void OnShown(EventArgs e)
        {
            base.OnShown(e);
            if (comTray) Mostrar();
        }

        // Rodar o .exe de novo com o widget já aberto (Program.cs avisa por este evento): mostra o
        // widget em vez de não acontecer nada.
        public void EscutarPedidoParaMostrar(EventWaitHandle pedido)
        {
            var t = new Thread(delegate ()
            {
                while (true)
                {
                    pedido.WaitOne();
                    try { BeginInvoke(new MethodInvoker(Mostrar)); }
                    catch (InvalidOperationException) { return; }
                }
            });
            t.IsBackground = true;
            t.Start();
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
            SendMessage(caixa.Handle, 0x1501, (IntPtr)1, "Nome ou CPF do colaborador");   // EM_SETCUEBANNER
            if (comTray && !demo && !precisaLogin) ConferirSessao();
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
                tray.Dispose();
                dica.Dispose();
                fonteTitulo.Dispose(); fonteCabecalho.Dispose(); fonteLinha.Dispose(); fonteLinhaNegrito.Dispose();
                fontePequena.Dispose(); fonteIcone.Dispose(); fonteIconeGrande.Dispose(); fonteBusca.Dispose(); fonteBanner.Dispose();
                fonteCartao.Dispose(); fonteCartaoNegrito.Dispose(); fonteAviso.Dispose(); fonteAvisoTitulo.Dispose();
            }
            if (hIcone != IntPtr.Zero) { DestroyIcon(hIcone); hIcone = IntPtr.Zero; }
            base.Dispose(disposing);
        }

        // ---------- Tamanho ----------

        List<Colaborador> Itens { get { return resultado != null ? resultado.Colaboradores : new List<Colaborador>(); } }

        // Todos os registros são da mesma pessoa (mesmo CPF): mostra a situação dela em destaque.
        bool UmaPessoa
        {
            get
            {
                var itens = Itens;
                if (itens.Count == 0) return false;
                string cpf = itens[0].Cpf;
                if (string.IsNullOrEmpty(cpf)) return itens.Count == 1;
                foreach (var c in itens) if (c.Cpf != cpf) return false;
                return true;
            }
        }

        // Cartão: nome, filial e CPF; o desligado ganha mais uma linha com a demissão.
        int AlturaDe(Colaborador c) { return S(AlturaCartao) + (c.Desligado ? S(AlturaLinhaDemissao) : 0); }

        int AlturaListaCompleta
        {
            get
            {
                int h = 0;
                foreach (var c in Itens) h += AlturaDe(c) + S(EspacoCartao);
                return h;
            }
        }

        int AlturaListaVisivel { get { return Math.Max(0, Math.Min(AlturaListaCompleta, S(AlturaListaMaxima))); } }

        int AlturaCorpo()
        {
            if (naoEncontrado != null && !consultando) return S(AlturaNaoEncontrado);
            if (Itens.Count == 0) return S(AlturaVazio);
            int h = S(8) + S(AlturaResumo);
            if (UmaPessoa) h += S(AlturaBanner) + S(8);
            h += AlturaListaVisivel;
            if (resultado.Mais) h += S(AlturaMais);
            return h;
        }

        void AjustarTamanho()
        {
            int topo = S(8) + S(AlturaTitulo) + S(AlturaBusca) + S(AlturaFaixa);
            Size = new Size(S(Largura), topo + AlturaCorpo() + S(AlturaRodape) + S(6));

            // Caixa de busca dentro da faixa azul.
            int x0 = S(Margem), larg = Width - 2 * S(Margem);
            int yb = S(8) + S(AlturaTitulo);
            int wBotao = S(84);
            rCaixa = new Rectangle(x0 + S(8), yb + S(9), larg - wBotao - S(24), S(AlturaBusca) - S(18));
            rBuscar = new Rectangle(rCaixa.Right + S(8), rCaixa.Y, wBotao, rCaixa.Height);
            rLimpar = new Rectangle(rCaixa.Right - S(26), rCaixa.Y + (rCaixa.Height - S(22)) / 2, S(22), S(22));
            int hTexto = caixa.PreferredHeight;
            caixa.Bounds = new Rectangle(rCaixa.X + S(30), rCaixa.Y + (rCaixa.Height - hTexto) / 2, rCaixa.Width - S(30) - S(30), hTexto);
            rolagem = Math.Max(0, Math.Min(rolagem, AlturaListaCompleta - AlturaListaVisivel));

            if (IsHandleCreated)
            {
                Rectangle area = Screen.FromControl(this).WorkingArea;
                if (Bottom > area.Bottom) Top = Math.Max(area.Top, area.Bottom - Height);
            }
        }

        void PosicionarInicial()
        {
            Rectangle area = Screen.PrimaryScreen.WorkingArea;
            Point p = new Point(area.Right - Width - S(16), area.Top + S(16));
            if (posicaoSalva.HasValue)
            {
                // Só reaproveita a posição salva se o topo da janela continuar em algum monitor.
                Point alca = new Point(posicaoSalva.Value.X + S(40), posicaoSalva.Value.Y + S(10));
                foreach (Screen tela in Screen.AllScreens)
                    if (tela.WorkingArea.Contains(alca)) { p = posicaoSalva.Value; break; }
            }
            Location = p;
        }

        // ---------- Visibilidade, estado, conta ----------

        void Mostrar()
        {
            if (!Visible) Show();
            if (WindowState == FormWindowState.Minimized) WindowState = FormWindowState.Normal;
            Activate();
            SetForegroundWindow(Handle);
            caixa.Focus();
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

        void NovaConsulta()
        {
            Mostrar();
            caixa.SelectAll();
        }

        void DefinirFixo(bool fixo)
        {
            TopMost = fixo;
            Invalidate();
            SalvarEstado();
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
            TopMost = Json.Booleano(e, "sempreVisivel", true);
            if (e.ContainsKey("x") && e.ContainsKey("y"))
                posicaoSalva = new Point(Json.Inteiro(e, "x", 0), Json.Inteiro(e, "y", 0));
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

        void TrocarConta()
        {
            if (consultando || demo) return;
            if (atlas.TemSessao && !precisaLogin)
            {
                atlas.Sair();
                precisaLogin = true;
                usuarioLogin = null;
                Limpar();
                AtualizarIcone();
            }
            Entrar(null);
        }

        // Janela de login; true se entrou.
        bool Entrar(string aviso)
        {
            if (demo || consultando) return false;
            Mostrar();
            using (var f = new LoginForm(atlas, ultimoUsuario, aviso))
            {
                if (f.ShowDialog(this) != DialogResult.OK) return false;
                ultimoUsuario = f.Usuario;
                usuarioLogin = Json.Texto(Json.SubObjeto(f.Resposta, "usuario"), "login") ?? f.Usuario;
            }
            precisaLogin = false;
            erro = null;
            SalvarEstado();
            AtualizarIcone();
            Invalidate();
            caixa.Focus();
            return true;
        }

        // Widget acabou de abrir com uma sessão guardada: confere se ainda vale e pega o usuário.
        void ConferirSessao()
        {
            ThreadPool.QueueUserWorkItem(delegate
            {
                Dictionary<string, object> r = null;
                Exception falha = null;
                try { r = atlas.Sessao(); }
                catch (Exception ex) { falha = ex; }
                try
                {
                    BeginInvoke(new MethodInvoker(delegate
                    {
                        if (r != null) usuarioLogin = Json.Texto(Json.SubObjeto(r, "usuario"), "login");
                        else if (falha is LoginNecessarioException) precisaLogin = true;
                        AtualizarIcone();
                        Invalidate();
                    }));
                }
                catch (InvalidOperationException) { }
            });
        }

        // ---------- Consulta ----------

        void AoTeclar(object sender, KeyEventArgs e)
        {
            if (e.KeyCode == Keys.Enter)
            {
                e.SuppressKeyPress = true;
                Buscar();
            }
            else if (e.KeyCode == Keys.Escape)
            {
                e.SuppressKeyPress = true;
                if (LimparVisivel) Limpar();
                else Ocultar();
            }
        }

        // Valida no widget o mesmo que o ATLAS (CPF completo ou 3 letras do nome) para responder na hora.
        static string ValidarBusca(string texto)
        {
            if (texto.Length == 0) return "Digite o nome ou o CPF da pessoa.";
            int digitos = 0, letras = 0;
            bool soNumeros = true;
            foreach (char c in texto)
            {
                if (char.IsDigit(c)) digitos++;
                else if (char.IsLetter(c)) { letras++; soNumeros = false; }
                else if (c != '.' && c != '-' && c != '/' && !char.IsWhiteSpace(c)) soNumeros = false;
            }
            if (soNumeros) return digitos == 11 ? null : "O CPF precisa ter 11 números. Você digitou " + digitos + ". Confira e digite de novo.";
            return letras >= 3 ? null : "Digite pelo menos 3 letras do nome.";
        }

        void Buscar()
        {
            string texto = caixa.Text.Trim();
            string invalido = ValidarBusca(texto);
            if (invalido != null)
            {
                resultado = null;
                naoEncontrado = null;
                erro = invalido;
                AjustarTamanho();
                Invalidate();
                return;
            }
            if (!demo && (precisaLogin || !atlas.TemSessao))
            {
                precisaLogin = true;
                if (!Entrar(null)) return;
            }
            Consultar(texto);
        }

        void Consultar(string texto)
        {
            int minha = ++sequencia;
            consultando = true;
            erro = null;
            naoEncontrado = null;
            AjustarTamanho();
            Invalidate();
            ThreadPool.QueueUserWorkItem(delegate
            {
                Resultado r = null;
                Exception falha = null;
                try { r = demo ? ResultadoDemo(texto) : atlas.Consultar(texto); }
                catch (Exception ex) { falha = ex; }
                try { BeginInvoke(new MethodInvoker(delegate { Concluir(minha, texto, r, falha); })); }
                catch (InvalidOperationException) { }
            });
        }

        void Concluir(int minha, string texto, Resultado r, Exception falha)
        {
            if (minha != sequencia) return;   // outra consulta começou depois desta
            consultando = false;
            rolagem = 0;
            if (r != null)
            {
                resultado = r.Colaboradores.Count > 0 ? r : null;
                naoEncontrado = r.Colaboradores.Count == 0 ? texto : null;
                erro = null;
            }
            else if (falha is LoginNecessarioException)
            {
                precisaLogin = true;
                resultado = null;
                AtualizarIcone();
                string aviso = falha.Message == "Login necessário." ? null : falha.Message;
                if (Entrar(aviso)) { Consultar(texto); return; }
            }
            else
            {
                resultado = null;
                erro = falha.Message;
            }
            AjustarTamanho();
            Invalidate();
        }

        void Limpar()
        {
            sequencia++;
            consultando = false;
            caixa.Text = "";
            resultado = null;
            erro = null;
            naoEncontrado = null;
            rolagem = 0;
            AjustarTamanho();
            Invalidate();
            caixa.Focus();
        }

        // ---------- Demonstração ----------

        static Resultado ResultadoDemo(string texto)
        {
            Thread.Sleep(300);
            var r = new Resultado { Busca = texto, Tipo = "nome" };
            if (texto.IndexOf("xyz", StringComparison.OrdinalIgnoreCase) >= 0) { }
            else if (texto.IndexOf("maria", StringComparison.OrdinalIgnoreCase) >= 0)
                r.Colaboradores.Add(new Colaborador { Nome = "MARIA FICTICIA SOUZA", Cpf = "999.888.777-66", Filial = "M.002", Matricula = "000555",
                    Cargo = "ANALISTA DE RH", Admissao = new DateTime(2019, 5, 5), Demissao = new DateTime(2025, 6, 30), Desligado = true,
                    Situacao = Colaborador.Desligado_ });
            else if (texto.IndexOf("ana", StringComparison.OrdinalIgnoreCase) >= 0)
                r.Colaboradores.Add(new Colaborador { Nome = "ANA EXEMPLO LIMA", Cpf = "555.444.333-22", Filial = "M.448", Matricula = "000812",
                    Cargo = "TECNICA DE SEGURANCA", Admissao = new DateTime(2023, 8, 1), Situacao = Colaborador.Ferias });
            else
            {
                r.Colaboradores.Add(new Colaborador { Nome = "JOAO TESTE DA SILVA", Cpf = "111.222.333-44", Filial = "M.450", Matricula = "000101",
                    Cargo = "ENCARREGADO DE OBRAS", Admissao = new DateTime(2024, 1, 10) });
                r.Colaboradores.Add(new Colaborador { Nome = "JOAO FICTICIO DA SILVA", Cpf = "222.333.444-55", Filial = "M.451", Matricula = "000077",
                    Cargo = "AUXILIAR ADMINISTRATIVO", Admissao = new DateTime(2020, 3, 1), Situacao = Colaborador.Afastado });
                r.Colaboradores.Add(new Colaborador { Nome = "JOAO EXEMPLO DA SILVA", Cpf = "333.444.555-66", Filial = "M.002", Matricula = "000310",
                    Cargo = "COMPRADOR", Admissao = new DateTime(2021, 7, 12), Situacao = Colaborador.Ferias });
                r.Colaboradores.Add(new Colaborador { Nome = "JOAO MODELO DA SILVA", Cpf = "444.555.666-77", Filial = "M.450", Matricula = "000021",
                    Cargo = "PEDREIRO", Admissao = new DateTime(2018, 2, 5), Demissao = new DateTime(2022, 9, 30), Desligado = true,
                    Situacao = Colaborador.Desligado_ });
            }
            return r;
        }

        // ---------- Ícone da bandeja ----------

        void AtualizarIcone()
        {
            if (!comTray) return;
            int t = SystemInformation.SmallIconSize.Width;
            int b = t <= 16 ? 16 : t <= 20 ? 20 : t <= 24 ? 24 : 32;
            bool cinza = precisaLogin;
            using (var fonte = typeof(WidgetForm).Assembly.GetManifestResourceStream("bandeja_" + b + ".png"))
            using (var original = new Bitmap(fonte))
            using (var bmp = new Bitmap(t, t, PixelFormat.Format32bppArgb))
            {
                using (var g = Graphics.FromImage(bmp))
                {
                    g.InterpolationMode = InterpolationMode.HighQualityBicubic;
                    if (cinza)
                    {
                        var m = new ColorMatrix(new float[][] {
                            new float[] { .3f, .3f, .3f, 0, 0 }, new float[] { .59f, .59f, .59f, 0, 0 },
                            new float[] { .11f, .11f, .11f, 0, 0 }, new float[] { 0, 0, 0, 1, 0 }, new float[] { .25f, .25f, .25f, 0, 1 } });
                        using (var atributos = new ImageAttributes())
                        {
                            atributos.SetColorMatrix(m);
                            g.DrawImage(original, new Rectangle(0, 0, t, t), 0, 0, b, b, GraphicsUnit.Pixel, atributos);
                        }
                    }
                    else g.DrawImage(original, new Rectangle(0, 0, t, t));
                }
                IntPtr h = bmp.GetHicon();
                tray.Icon = Icon.FromHandle(h);
                if (hIcone != IntPtr.Zero) DestroyIcon(hIcone);
                hIcone = h;
            }
            tray.Text = precisaLogin ? "Consulta de Colaboradores · login necessário" : "Consulta de Colaboradores";
        }

        // ---------- Desenho ----------

        protected override void OnPaint(PaintEventArgs e)
        {
            Graphics g = e.Graphics;
            g.SmoothingMode = SmoothingMode.AntiAlias;
            g.Clear(CorFundo);
            rEntrar = rLista = Rectangle.Empty;

            int x0 = S(Margem), larg = Width - 2 * S(Margem), y = S(8);

            // Título e botões
            int hTit = S(AlturaTitulo), b = S(28), by = y + (hTit - b) / 2;
            rOcultar = new Rectangle(x0 + larg - b, by, b, b);
            rFixar = new Rectangle(rOcultar.X - b - S(2), by, b, b);
            TextRenderer.DrawText(g, GPessoa, fonteIcone, new Rectangle(x0, y, S(20), hTit), CorCabecalho, Centro);
            TextRenderer.DrawText(g, AppNome, fonteTitulo, new Rectangle(x0 + S(24), y, rFixar.X - x0 - S(28), hTit), CorTitulo, Esquerda);
            DesenharBotao(g, rFixar, TopMost ? GPinado : GPin, TopMost ? CorCabecalho : CorSecundario);
            DesenharBotao(g, rOcultar, GOcultar, CorSecundario);
            y += hTit;

            // Faixa azul com a busca
            using (var br = new SolidBrush(CorCabecalho)) g.FillRectangle(br, x0, y, larg, S(AlturaBusca));
            using (var caminho = Arredondado(rCaixa, S(4)))
            using (var br = new SolidBrush(Color.White))
                g.FillPath(br, caminho);
            TextRenderer.DrawText(g, GBuscar, fonteIcone, new Rectangle(rCaixa.X + S(4), rCaixa.Y, S(24), rCaixa.Height), CorSecundario, Centro);
            if (LimparVisivel)
                DesenharBotao(g, rLimpar, GLimpar, CorSecundario);
            bool habilitado = !consultando;
            Color fundoBotao = !habilitado ? Color.FromArgb(70, 85, 120) : rBuscar.Contains(posMouse) ? Color.FromArgb(220, 50, 64) : CorFaixa;
            using (var caminho = Arredondado(rBuscar, S(4)))
            using (var br = new SolidBrush(fundoBotao))
                g.FillPath(br, caminho);
            TextRenderer.DrawText(g, consultando ? "Buscando…" : "Buscar", fonteCabecalho, rBuscar, Color.White, Centro);
            y += S(AlturaBusca);
            using (var br = new SolidBrush(CorFaixa)) g.FillRectangle(br, x0, y, larg, S(AlturaFaixa));
            y += S(AlturaFaixa);

            // Corpo
            if (naoEncontrado != null && !consultando)
            {
                DesenharNaoEncontrado(g, new Rectangle(x0, y, larg, S(AlturaNaoEncontrado)));
                y += S(AlturaNaoEncontrado);
            }
            else if (Itens.Count == 0) { DesenharVazio(g, new Rectangle(x0, y, larg, S(AlturaVazio))); y += S(AlturaVazio); }
            else y = DesenharResultados(g, x0, y, larg);

            // Rodapé
            rRodape = new Rectangle(x0, y + S(2), larg, S(AlturaRodape) - S(4));
            string status;
            Color corStatus = CorSecundario;
            if (precisaLogin) { status = "Login necessário · clique aqui para entrar"; corStatus = CorAlerta; }
            else if (consultando) status = "Consultando o cadastro de colaboradores…";
            else if (resultado != null) status = "Consulta " + (resultado.Quando.Date == DateTime.Today ? "às " + resultado.Quando.ToString("HH:mm") : "em " + resultado.Quando.ToString("dd/MM HH:mm")) + " · cadastro do Protheus";
            else status = "Cadastro de colaboradores do Protheus";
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

        void DesenharVazio(Graphics g, Rectangle r)
        {
            if (precisaLogin && erro == null)
            {
                TextRenderer.DrawText(g, "Para começar, clique em Entrar e use o seu usuário do ATLAS.", fonteAviso,
                    new Rectangle(r.X + S(10), r.Y + S(6), r.Width - S(20), r.Height / 2 - S(6)), CorTexto, Quebra);
                rEntrar = new Rectangle(r.X + (r.Width - S(120)) / 2, r.Y + r.Height / 2 + S(4), S(120), S(30));
                Color fundo = rEntrar.Contains(posMouse) ? Color.FromArgb(40, 62, 115) : CorCabecalho;
                using (var caminho = Arredondado(rEntrar, S(4)))
                using (var br = new SolidBrush(fundo))
                    g.FillPath(br, caminho);
                TextRenderer.DrawText(g, "Entrar", fonteCabecalho, rEntrar, Color.White, Centro);
                return;
            }
            if (consultando)
            {
                TextRenderer.DrawText(g, "Procurando… aguarde um momento.", fonteAviso, r, CorSecundario, Quebra);
                return;
            }
            if (erro != null)
            {
                var ra = Rectangle.Inflate(new Rectangle(r.X, r.Y + S(12), r.Width, r.Height - S(24)), -S(2), 0);
                using (var caminho = Arredondado(ra, S(6)))
                using (var br = new SolidBrush(Color.FromArgb(255, 247, 230)))
                using (var p = new Pen(Color.FromArgb(240, 210, 150)))
                {
                    g.FillPath(br, caminho);
                    g.DrawPath(p, caminho);
                }
                TextRenderer.DrawText(g, GAviso, fonteIcone, new Rectangle(ra.X + S(8), ra.Y, S(22), ra.Height), CorAlerta, Centro);
                TextRenderer.DrawText(g, erro, fonteAviso, new Rectangle(ra.X + S(36), ra.Y + S(4), ra.Width - S(44), ra.Height - S(8)), CorAlerta,
                    TextFormatFlags.Left | TextFormatFlags.VerticalCenter | TextFormatFlags.WordBreak | TextFormatFlags.NoPrefix);
                return;
            }
            TextRenderer.DrawText(g, "Digite o NOME ou o CPF da pessoa no campo acima e aperte ENTER (ou clique em Buscar).",
                fonteAviso, Rectangle.Inflate(r, -S(16), 0), CorTexto, Quebra);
        }

        // Ninguém encontrado: aviso grande e direto, para não haver dúvida.
        void DesenharNaoEncontrado(Graphics g, Rectangle r)
        {
            var ra = new Rectangle(r.X, r.Y + S(10), r.Width, r.Height - S(20));
            using (var caminho = Arredondado(ra, S(8)))
            using (var br = new SolidBrush(CorNegativoFundo))
            using (var p = new Pen(CorNegativo, 2f * Math.Max(1f, escala)))
            {
                g.FillPath(br, caminho);
                g.DrawPath(p, caminho);
            }
            int y = ra.Y + S(12);
            TextRenderer.DrawText(g, GAviso, fonteIconeGrande, new Rectangle(ra.X, y, ra.Width, S(28)), CorNegativo, Centro);
            y += S(30);
            TextRenderer.DrawText(g, "NINGUÉM ENCONTRADO", fonteAvisoTitulo, new Rectangle(ra.X + S(8), y, ra.Width - S(16), S(30)), CorNegativo, Centro);
            y += S(32);
            TextRenderer.DrawText(g, "Não existe colaborador no cadastro da empresa com:", fonteCartao,
                new Rectangle(ra.X + S(12), y, ra.Width - S(24), S(22)), CorTexto, Centro);
            y += S(22);
            TextRenderer.DrawText(g, "\"" + naoEncontrado + "\"", fonteBanner,
                new Rectangle(ra.X + S(12), y, ra.Width - S(24), S(26)), CorTexto, Centro);
            y += S(30);
            TextRenderer.DrawText(g, "Confira se o nome ou o CPF foi digitado certo e tente de novo.", fonteCartao,
                new Rectangle(ra.X + S(12), y, ra.Width - S(24), ra.Bottom - y - S(6)), CorTexto, Quebra);
        }

        // Cores e selo de cada situação: verde = ativo, azul = férias, amarelo = afastado, vermelho = desligado.
        class Tema
        {
            public Color Forte, Fundo, Borda, Selo, TextoSelo;
            public string Rotulo;
            public float Espessura = 1f;
        }

        static readonly Color CorFerias = Color.FromArgb(0, 103, 192);
        static readonly Color CorFeriasFundo = Color.FromArgb(232, 242, 252);
        static readonly Color CorAfastado = Color.FromArgb(150, 100, 0);
        static readonly Color CorAfastadoBorda = Color.FromArgb(232, 180, 0);
        static readonly Color CorAfastadoFundo = Color.FromArgb(255, 249, 224);

        static Tema TemaDe(string situacao)
        {
            switch (situacao)
            {
                case Colaborador.Ferias:
                    return new Tema { Forte = CorFerias, Fundo = CorFeriasFundo, Borda = CorFerias, Selo = CorFerias, TextoSelo = Color.White, Rotulo = "FÉRIAS", Espessura = 2f };
                case Colaborador.Afastado:
                    return new Tema { Forte = CorAfastado, Fundo = CorAfastadoFundo, Borda = CorAfastadoBorda, Selo = CorAfastadoBorda, TextoSelo = CorTitulo, Rotulo = "AFASTADO", Espessura = 2f };
                case Colaborador.Desligado_:
                    return new Tema { Forte = CorNegativo, Fundo = CorNegativoFundo, Borda = CorNegativoBorda, Selo = CorNegativo, TextoSelo = Color.White, Rotulo = "DESLIGADO" };
                default:
                    return new Tema { Forte = CorSucesso, Fundo = Color.White, Borda = CorBorda, Selo = CorSucesso, TextoSelo = Color.White, Rotulo = "ATIVO" };
            }
        }

        // Situação da pessoa para o destaque do topo: ativo vence férias, que vence afastado.
        static string SituacaoDaPessoa(List<Colaborador> itens)
        {
            foreach (string s in new[] { Colaborador.Ativo, Colaborador.Ferias, Colaborador.Afastado })
                if (itens.Exists(c => c.Situacao == s)) return s;
            return Colaborador.Desligado_;
        }

        int DesenharResultados(Graphics g, int x0, int y, int larg)
        {
            var itens = Itens;
            y += S(8);

            // Situação da pessoa em destaque (todos os registros com o mesmo CPF).
            if (UmaPessoa)
            {
                string sit = SituacaoDaPessoa(itens);
                DateTime? ultimaDemissao = null;
                foreach (var c in itens)
                    if (c.Demissao.HasValue && (!ultimaDemissao.HasValue || c.Demissao > ultimaDemissao)) ultimaDemissao = c.Demissao;
                var rb = new Rectangle(x0, y, larg, S(AlturaBanner));
                Color fundo, borda, cor;
                string glifo, titulo, sub;
                switch (sit)
                {
                    case Colaborador.Ferias:
                        fundo = CorFeriasFundo; borda = CorFerias; cor = CorFerias; glifo = GOk;
                        titulo = "COLABORADOR ATIVO · EM FÉRIAS"; sub = "Trabalha na empresa, mas está de férias agora";
                        break;
                    case Colaborador.Afastado:
                        fundo = CorAfastadoFundo; borda = CorAfastadoBorda; cor = CorAfastado; glifo = GAviso;
                        titulo = "COLABORADOR ATIVO · AFASTADO"; sub = "Trabalha na empresa, mas está afastado agora";
                        break;
                    case Colaborador.Desligado_:
                        fundo = CorNegativo; borda = CorNegativo; cor = Color.White; glifo = GAviso;
                        titulo = "COLABORADOR DESLIGADO";
                        sub = "NÃO trabalha mais na empresa" + (ultimaDemissao.HasValue ? " · saiu em " + ultimaDemissao.Value.ToString("dd/MM/yyyy") : "");
                        break;
                    default:
                        fundo = CorSucessoFundo; borda = CorSucessoBorda; cor = CorSucesso; glifo = GOk;
                        titulo = "COLABORADOR ATIVO"; sub = "Esta pessoa trabalha na empresa";
                        break;
                }
                using (var caminho = Arredondado(rb, S(6)))
                using (var br = new SolidBrush(fundo))
                using (var p = new Pen(borda, sit == Colaborador.Ferias || sit == Colaborador.Afastado ? 2f : 1f))
                {
                    g.FillPath(br, caminho);
                    g.DrawPath(p, caminho);
                }
                TextRenderer.DrawText(g, glifo, fonteIconeGrande, new Rectangle(rb.X + S(8), rb.Y, S(34), rb.Height), cor, Centro);
                TextRenderer.DrawText(g, titulo, fonteBanner, new Rectangle(rb.X + S(46), rb.Y + S(5), rb.Width - S(54), rb.Height / 2 - S(2)), cor, Esquerda);
                TextRenderer.DrawText(g, sub, fonteLinha, new Rectangle(rb.X + S(46), rb.Y + rb.Height / 2, rb.Width - S(54), rb.Height / 2 - S(6)), cor, Esquerda);
                y += rb.Height + S(8);
            }

            // Resumo
            var contagens = new List<string>();
            var nomes = new[,] { { Colaborador.Ativo, "ativo", "ativos" }, { Colaborador.Ferias, "em férias", "em férias" },
                                 { Colaborador.Afastado, "afastado", "afastados" }, { Colaborador.Desligado_, "desligado", "desligados" } };
            for (int i = 0; i < nomes.GetLength(0); i++)
            {
                string s = nomes[i, 0];
                int n = itens.FindAll(c => c.Situacao == s).Count;
                if (n > 0) contagens.Add(n + " " + (n == 1 ? nomes[i, 1] : nomes[i, 2]));
            }
            bool soDesligados = !itens.Exists(c => !c.Desligado);
            string resumo = itens.Count == 1 ? "1 registro encontrado" : itens.Count + " registros encontrados";
            TextRenderer.DrawText(g, resumo, fonteCabecalho, new Rectangle(x0, y, larg, S(AlturaResumo)), CorTitulo, Esquerda);
            TextRenderer.DrawText(g, string.Join(" · ", contagens.ToArray()), fontePequena, new Rectangle(x0, y, larg, S(AlturaResumo)),
                soDesligados ? CorNegativo : CorSecundario, Direita);
            y += S(AlturaResumo);

            // Cartões (rolagem com a roda do mouse quando passam de MaxCartoesVisiveis)
            rLista = new Rectangle(x0, y, larg, AlturaListaVisivel);
            var estado = g.Save();
            g.SetClip(rLista);
            int yc = y - rolagem;
            bool rolavel = AlturaListaCompleta > AlturaListaVisivel;
            int largCartao = larg - (rolavel ? S(8) : 0);
            foreach (var c in itens)
            {
                var rc = new Rectangle(x0, yc, largCartao, AlturaDe(c));
                if (rc.Bottom >= rLista.Top && rc.Top <= rLista.Bottom) DesenharCartao(g, rc, c);
                yc += AlturaDe(c) + S(EspacoCartao);
            }
            g.Restore(estado);
            if (rolavel)
            {
                int total = AlturaListaCompleta, visivel = rLista.Height;
                int hThumb = Math.Max(S(24), visivel * visivel / total);
                int yThumb = rLista.Y + (visivel - hThumb) * rolagem / Math.Max(1, total - visivel);
                using (var caminho = Arredondado(new Rectangle(x0 + larg - S(4), yThumb, S(4), hThumb), S(2)))
                using (var br = new SolidBrush(Color.FromArgb(190, 195, 205)))
                    g.FillPath(br, caminho);
            }
            y += rLista.Height;

            if (resultado.Mais)
            {
                TextRenderer.DrawText(g, "Mostrando os " + itens.Count + " primeiros · refine a busca (nome completo ou CPF).", fontePequena,
                    new Rectangle(x0, y, larg, S(AlturaMais)), CorAlerta, Esquerda);
                y += S(AlturaMais);
            }
            return y;
        }

        void DesenharCartao(Graphics g, Rectangle r, Colaborador c)
        {
            var t = TemaDe(c.Situacao);
            bool desl = c.Desligado;
            var rBorda = t.Espessura > 1f ? Rectangle.Inflate(r, -1, -1) : r;
            using (var caminho = Arredondado(rBorda, S(6)))
            using (var br = new SolidBrush(t.Fundo))
            using (var p = new Pen(t.Borda, t.Espessura * Math.Max(1f, escala)))
            {
                g.FillPath(br, caminho);
                g.DrawPath(p, caminho);
            }
            // Barra lateral na cor da situação.
            using (var br = new SolidBrush(t.Selo))
                g.FillRectangle(br, r.X + S(2), r.Y + S(6), S(4), r.Height - S(12));

            int xi = r.X + S(14), wi = r.Width - S(22), yi = r.Y + S(6);

            // Nome + situação
            int wSelo = TextRenderer.MeasureText(g, t.Rotulo, fonteCabecalho).Width + S(18);
            var rs = new Rectangle(r.Right - S(8) - wSelo, yi + S(1), wSelo, S(22));
            using (var caminho = Arredondado(rs, S(11)))
            using (var br = new SolidBrush(t.Selo))
                g.FillPath(br, caminho);
            TextRenderer.DrawText(g, t.Rotulo, fonteCabecalho, rs, t.TextoSelo, Centro);
            TextRenderer.DrawText(g, c.Nome, fonteLinhaNegrito, new Rectangle(xi, yi, wi - wSelo - S(8), S(24)), desl ? CorNegativo : CorTexto, Esquerda);
            yi += S(28);

            int meia = wi * 11 / 20;
            DesenharCampo(g, xi, yi, meia, "Filial", c.Filial + (string.IsNullOrEmpty(c.Matricula) ? "" : " · mat. " + c.Matricula), CorTexto, false);
            DesenharCampo(g, xi + meia, yi, wi - meia, "CPF", c.Cpf, CorTexto, false);
            if (desl)
            {
                yi += S(AlturaLinhaDemissao);
                DesenharCampo(g, xi, yi, wi, "Demissão", c.Demissao.HasValue ? c.Demissao.Value.ToString("dd/MM/yyyy") : null, CorNegativo, true);
            }
        }

        void DesenharCampo(Graphics g, int x, int y, int w, string rotulo, string valor, Color cor, bool negrito)
        {
            int wr = TextRenderer.MeasureText(g, rotulo, fonteLinha).Width;
            TextRenderer.DrawText(g, rotulo, fonteLinha, new Rectangle(x, y, wr + S(2), S(22)), CorSecundario, Esquerda);
            TextRenderer.DrawText(g, string.IsNullOrEmpty(valor) ? "—" : valor, negrito ? fonteCartaoNegrito : fonteCartao,
                new Rectangle(x + wr + S(2), y, w - wr - S(6), S(22)), cor, Esquerda);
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

        bool LimparVisivel { get { return caixa.Text.Length > 0 || resultado != null || erro != null || naoEncontrado != null; } }

        bool EmBotao(Point p)
        {
            return rFixar.Contains(p) || rOcultar.Contains(p) || rEntrar.Contains(p) || (rBuscar.Contains(p) && !consultando) ||
                   (LimparVisivel && rLimpar.Contains(p)) || (precisaLogin && rRodape.Contains(p));
        }

        string DicaEm(Point p)
        {
            if (rFixar.Contains(p)) return TopMost ? "Sempre visível (ativado)" : "Manter sempre visível";
            if (rOcultar.Contains(p)) return "Ocultar (continua na bandeja)";
            if (rBuscar.Contains(p)) return "Consultar no cadastro de colaboradores (Enter)";
            if (LimparVisivel && rLimpar.Contains(p)) return "Limpar a consulta (Esc)";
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
            Cursor = EmBotao(e.Location) ? Cursors.Hand : rCaixa.Contains(e.Location) ? Cursors.IBeam : Cursors.Default;
            Invalidate();
        }

        protected override void OnMouseLeave(EventArgs e)
        {
            base.OnMouseLeave(e);
            posMouse = new Point(-1, -1);
            Invalidate();
        }

        protected override void OnMouseWheel(MouseEventArgs e)
        {
            base.OnMouseWheel(e);
            int max = AlturaListaCompleta - AlturaListaVisivel;
            if (max <= 0) return;
            rolagem = Math.Max(0, Math.Min(max, rolagem - e.Delta / 120 * S(46)));
            Invalidate();
        }

        protected override void OnMouseDown(MouseEventArgs e)
        {
            base.OnMouseDown(e);
            if (e.Button != MouseButtons.Left) return;
            if (rCaixa.Contains(e.Location) && !(LimparVisivel && rLimpar.Contains(e.Location)))
            {
                caixa.Focus();
                return;
            }
            if (!EmBotao(e.Location) && !rLista.Contains(e.Location))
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
            if (rFixar.Contains(e.Location)) DefinirFixo(!TopMost);
            else if (rOcultar.Contains(e.Location)) Ocultar();
            else if (rEntrar.Contains(e.Location)) Entrar(null);
            else if (LimparVisivel && rLimpar.Contains(e.Location)) Limpar();
            else if (rBuscar.Contains(e.Location) && !consultando) Buscar();
            else if (precisaLogin && rRodape.Contains(e.Location)) Entrar(null);
        }

        // ---------- Imagem de teste ----------

        public static int GerarSnapshot(AppConfig config, string caminho)
        {
            string[] buscas = { "joao silva", "maria", "ana", "fulano xyz", null };
            string pasta = System.IO.Path.GetDirectoryName(System.IO.Path.GetFullPath(caminho));
            string nome = System.IO.Path.GetFileNameWithoutExtension(caminho);
            for (int i = 0; i < buscas.Length; i++)
            {
                using (var f = new WidgetForm(config, true, false))
                {
                    f.CreateControl();
                    if (buscas[i] != null)
                    {
                        f.caixa.Text = buscas[i];
                        f.resultado = ResultadoDemo(buscas[i]);
                        if (f.resultado.Colaboradores.Count == 0) { f.naoEncontrado = buscas[i]; f.resultado = null; }
                    }
                    f.AjustarTamanho();
                    using (var bmp = new Bitmap(f.Width, f.Height))
                    {
                        f.DrawToBitmap(bmp, new Rectangle(Point.Empty, f.Size));
                        bmp.Save(System.IO.Path.Combine(pasta, nome + (i == 0 ? "" : "-" + i) + ".png"), ImageFormat.Png);
                    }
                }
            }
            return 0;
        }

        [DllImport("user32.dll")] static extern bool ReleaseCapture();
        [DllImport("user32.dll")] static extern bool SetForegroundWindow(IntPtr hWnd);
        [DllImport("user32.dll")] static extern IntPtr SendMessage(IntPtr hWnd, int msg, IntPtr wParam, IntPtr lParam);
        [DllImport("user32.dll", CharSet = CharSet.Unicode)] static extern IntPtr SendMessage(IntPtr hWnd, int msg, IntPtr wParam, string lParam);
        [DllImport("user32.dll")] static extern bool DestroyIcon(IntPtr hIcon);
        [DllImport("dwmapi.dll")] static extern int DwmSetWindowAttribute(IntPtr hwnd, int attr, ref int value, int size);
    }
}
