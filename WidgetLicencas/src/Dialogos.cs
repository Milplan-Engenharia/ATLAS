using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Drawing;
using System.Net;
using System.Windows.Forms;

namespace WidgetLicencas
{
    // Janelas simples do widget: login no ATLAS, nova solicitação e confirmação de atendimento.
    // Montadas em código (sem designer), com escala pela fonte do sistema.
    abstract class Dialogo : Form
    {
        protected readonly TableLayoutPanel grade;
        protected readonly Button botaoOk, botaoCancelar;
        protected readonly Label rotuloErro;

        protected Dialogo(string titulo, string textoOk)
        {
            Text = titulo;
            Icon = Icon.ExtractAssociatedIcon(Application.ExecutablePath);
            Font = new Font("Segoe UI", 9f);
            AutoScaleMode = AutoScaleMode.Font;
            FormBorderStyle = FormBorderStyle.FixedDialog;
            MaximizeBox = MinimizeBox = false;
            ShowInTaskbar = true;
            StartPosition = FormStartPosition.CenterScreen;
            TopMost = true;
            AutoSize = true;
            AutoSizeMode = AutoSizeMode.GrowAndShrink;
            Padding = new Padding(14);

            grade = new TableLayoutPanel { ColumnCount = 1, AutoSize = true, AutoSizeMode = AutoSizeMode.GrowAndShrink, Dock = DockStyle.Fill };
            grade.ColumnStyles.Add(new ColumnStyle(SizeType.Absolute, 360));
            Controls.Add(grade);

            rotuloErro = new Label { AutoSize = true, MaximumSize = new Size(360, 0), ForeColor = Color.FromArgb(196, 43, 28), Visible = false, Margin = new Padding(0, 6, 0, 0) };
            botaoOk = new Button { Text = textoOk, AutoSize = true, MinimumSize = new Size(96, 28) };
            botaoCancelar = new Button { Text = "Cancelar", AutoSize = true, MinimumSize = new Size(96, 28), DialogResult = DialogResult.Cancel };
            botaoOk.Click += delegate { Confirmar(); };
            AcceptButton = botaoOk;
            CancelButton = botaoCancelar;
        }

        // Chamado pelas subclasses depois dos campos: erro + botões no fim.
        protected void Finalizar()
        {
            grade.Controls.Add(rotuloErro);
            var botoes = new FlowLayoutPanel { FlowDirection = FlowDirection.RightToLeft, AutoSize = true, Dock = DockStyle.Fill, Margin = new Padding(0, 12, 0, 0) };
            botoes.Controls.Add(botaoCancelar);
            botoes.Controls.Add(botaoOk);
            grade.Controls.Add(botoes);
        }

        protected Label Rotulo(string texto, bool secundario = false)
        {
            var l = new Label { Text = texto, AutoSize = true, MaximumSize = new Size(360, 0), Margin = new Padding(0, 8, 0, 3) };
            if (secundario) l.ForeColor = Color.FromArgb(105, 110, 120);
            grade.Controls.Add(l);
            return l;
        }

        protected T Campo<T>(T c) where T : Control
        {
            c.Width = 360;
            c.Margin = new Padding(0, 0, 0, 2);
            grade.Controls.Add(c);
            return c;
        }

        protected void MostrarErro(string texto)
        {
            rotuloErro.Text = texto;
            rotuloErro.Visible = !string.IsNullOrEmpty(texto);
        }

        // Executa a ação (chamada ao ATLAS); fecha com OK se der certo, mostra o erro se não.
        protected void Executar(Action acao)
        {
            MostrarErro(null);
            UseWaitCursor = true;
            botaoOk.Enabled = false;
            Application.DoEvents();
            try
            {
                acao();
                DialogResult = DialogResult.OK;
                Close();
            }
            catch (Exception ex)
            {
                MostrarErro(ex.Message);
            }
            finally
            {
                UseWaitCursor = false;
                botaoOk.Enabled = true;
            }
        }

        protected abstract void Confirmar();
    }

    // Login no ATLAS: conta Microsoft (pelo navegador) e/ou usuário e senha, conforme o ATLAS permite
    // (com "Exigir conta Microsoft" ligado no ATLAS, só a conta Microsoft aparece).
    class LoginForm : Dialogo
    {
        const string TextoBotaoMicrosoft = "Entrar com conta Microsoft";

        readonly AtlasClient atlas;
        readonly TextBox usuario, senha;
        readonly Button botaoMicrosoft;
        readonly Label rotuloAguardando;
        readonly Timer consulta;
        readonly bool senhaVale;
        string urlMicrosoft, usuarioMicrosoft;
        bool aguardandoMicrosoft, consultando;
        public Dictionary<string, object> Resposta;

        public LoginForm(AtlasClient atlas, string usuarioAnterior, string aviso) : base(WidgetForm.AppNome + " — Entrar", "Entrar")
        {
            this.atlas = atlas;
            var opcoes = atlas.OpcoesLogin();
            // Sem resposta (ATLAS fora do ar): mostra as duas formas; o erro aparece ao tentar.
            senhaVale = opcoes == null || Json.Booleano(opcoes, "senha", true);
            bool microsoftVale = opcoes == null || Json.Booleano(opcoes, "microsoft", false);

            Rotulo(senhaVale ? "Entre com a sua conta Microsoft da Milplan ou com o usuário e a senha do ATLAS."
                             : "Entre com a sua conta Microsoft da Milplan.");
            Rotulo(atlas.BaseUrl, true).Margin = new Padding(0, 0, 0, 4);

            botaoMicrosoft = Campo(new Button { Text = TextoBotaoMicrosoft, Height = 34 });
            botaoMicrosoft.Margin = new Padding(0, 6, 0, 2);
            botaoMicrosoft.Click += delegate { if (aguardandoMicrosoft) AbrirNavegador(); else IniciarMicrosoft(); };
            if (!microsoftVale)
            {
                botaoMicrosoft.Enabled = false;
                Rotulo(Json.Texto(opcoes, "motivo_microsoft") ?? "Login com conta Microsoft indisponível.", true);
            }
            rotuloAguardando = Rotulo("", true);
            rotuloAguardando.Visible = false;

            if (senhaVale)
            {
                Rotulo("Ou com usuário e senha do ATLAS").Margin = new Padding(0, 14, 0, 3);
                Rotulo("Usuário");
                usuario = Campo(new TextBox { Text = usuarioAnterior ?? "" });
                Rotulo("Senha");
                senha = Campo(new TextBox { UseSystemPasswordChar = true });
            }
            else
            {
                usuario = new TextBox();
                senha = new TextBox();
                botaoOk.Visible = false;
                AcceptButton = botaoMicrosoft;
            }
            Finalizar();
            if (!string.IsNullOrEmpty(aviso)) MostrarErro(aviso);

            consulta = new Timer { Interval = 2000 };
            consulta.Tick += delegate { ConsultarMicrosoft(); };
            FormClosed += delegate
            {
                consulta.Stop();
                consulta.Dispose();
                if (aguardandoMicrosoft) atlas.CancelarLoginMicrosoft();
            };
            Shown += delegate
            {
                if (!senhaVale) botaoMicrosoft.Focus();
                else (string.IsNullOrEmpty(usuario.Text) ? usuario : senha).Focus();
            };
        }

        public string Usuario { get { return usuarioMicrosoft ?? usuario.Text.Trim(); } }

        protected override void Confirmar()
        {
            if (!senhaVale) return;
            if (usuario.Text.Trim().Length == 0 || senha.Text.Length == 0) { MostrarErro("Informe o usuário e a senha."); return; }
            PararMicrosoft();
            Executar(delegate { Resposta = atlas.Entrar(usuario.Text.Trim(), senha.Text); });
            senha.Text = "";
        }

        void IniciarMicrosoft()
        {
            MostrarErro(null);
            UseWaitCursor = true;
            botaoMicrosoft.Enabled = false;
            Application.DoEvents();
            try
            {
                urlMicrosoft = atlas.IniciarLoginMicrosoft();
            }
            catch (Exception ex)
            {
                MostrarErro(ex.Message);
                botaoMicrosoft.Enabled = true;
                return;
            }
            finally
            {
                UseWaitCursor = false;
            }
            aguardandoMicrosoft = true;
            botaoMicrosoft.Text = "Abrir o navegador de novo";
            botaoMicrosoft.Enabled = true;
            rotuloAguardando.Text = "Aguardando o login no navegador… Entre com a sua conta da Milplan; o widget continua sozinho.";
            rotuloAguardando.Visible = true;
            AbrirNavegador();
            consulta.Start();
        }

        void AbrirNavegador()
        {
            try { Process.Start(urlMicrosoft); }
            catch (Exception ex) { MostrarErro("Não foi possível abrir o navegador: " + ex.Message + " Endereço: " + urlMicrosoft); }
        }

        void ConsultarMicrosoft()
        {
            if (consultando || !aguardandoMicrosoft) return;
            consultando = true;
            try
            {
                var r = atlas.ConsultarLoginMicrosoft();
                if (r == null) return;
                consulta.Stop();
                aguardandoMicrosoft = false;
                Resposta = r;
                usuarioMicrosoft = Json.Texto(Json.SubObjeto(r, "usuario"), "login");
                DialogResult = DialogResult.OK;
                Close();
            }
            catch (AtlasException ex)
            {
                if (ex.InnerException is WebException)
                {
                    rotuloAguardando.Text = "Sem conexão com o ATLAS; tentando de novo…";
                    return;
                }
                PararMicrosoft();
                MostrarErro(ex.Message);
                Activate();
            }
            finally
            {
                consultando = false;
            }
        }

        void PararMicrosoft()
        {
            consulta.Stop();
            if (aguardandoMicrosoft) atlas.CancelarLoginMicrosoft();
            aguardandoMicrosoft = false;
            botaoMicrosoft.Text = TextoBotaoMicrosoft;
            rotuloAguardando.Visible = false;
        }
    }

    class OpcaoLicenca
    {
        public string Sku, Nome;
        public string Detalhe;
        public override string ToString() { return Detalhe == null ? Nome : Nome + "  (" + Detalhe + ")"; }
    }

    class SolicitacaoForm : Dialogo
    {
        readonly AtlasClient atlas;
        readonly ComboBox licenca;
        readonly NumericUpDown quantidade;
        readonly TextBox observacao;
        public int NovoId;

        public SolicitacaoForm(AtlasClient atlas, List<OpcaoLicenca> opcoes, List<string> responsaveis)
            : base("Solicitar licenças", "Enviar solicitação")
        {
            this.atlas = atlas;
            Rotulo("Licença");
            licenca = Campo(new ComboBox { DropDownStyle = ComboBoxStyle.DropDownList });
            foreach (var o in opcoes) licenca.Items.Add(o);
            if (licenca.Items.Count > 0) licenca.SelectedIndex = 0;
            Rotulo("Quantidade");
            quantidade = Campo(new NumericUpDown { Minimum = 1, Maximum = 1000, Value = 1 });
            quantidade.Width = 100;
            Rotulo("Para quem / motivo (opcional)");
            observacao = Campo(new TextBox { Multiline = true, Height = 64, ScrollBars = ScrollBars.Vertical, MaxLength = 2000 });
            Rotulo(responsaveis.Count == 0
                ? "Nenhum responsável pelo provisionamento definido no ATLAS — a solicitação fica registrada, mas ninguém é avisado."
                : "Avisa no widget: " + string.Join(", ", responsaveis.ToArray()) + ".", true);
            Finalizar();
        }

        protected override void Confirmar()
        {
            var o = licenca.SelectedItem as OpcaoLicenca;
            if (o == null) { MostrarErro("Escolha a licença."); return; }
            Executar(delegate
            {
                var r = atlas.Solicitar(o.Sku, (int)quantidade.Value, observacao.Text.Trim());
                NovoId = Json.Inteiro(r, "id", 0);
            });
        }
    }

    class AtenderForm : Dialogo
    {
        readonly AtlasClient atlas;
        readonly Solicitacao s;
        readonly TextBox observacao;

        public AtenderForm(AtlasClient atlas, Solicitacao s) : base("Confirmar atendimento", "Confirmar atendimento")
        {
            this.atlas = atlas;
            this.s = s;
            var l = Rotulo("Solicitação nº " + s.Id + ": " + s.Quantidade + " × " + s.Nome + ", de " + s.SolicitanteNome + ".");
            l.Font = new Font(Font, FontStyle.Bold);
            if (!string.IsNullOrEmpty(s.Observacao)) Rotulo(s.Observacao, true);
            Rotulo("Confirme só depois de provisionar as licenças: o solicitante é avisado na hora.", true);
            Rotulo("Observação para o solicitante (opcional)");
            observacao = Campo(new TextBox { Multiline = true, Height = 56, ScrollBars = ScrollBars.Vertical, MaxLength = 2000 });
            Finalizar();
        }

        protected override void Confirmar()
        {
            Executar(delegate { atlas.Atender(s.Id, observacao.Text.Trim()); });
        }
    }
}
