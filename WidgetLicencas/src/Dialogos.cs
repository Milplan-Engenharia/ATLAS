using System;
using System.Collections.Generic;
using System.Drawing;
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

    class LoginForm : Dialogo
    {
        readonly AtlasClient atlas;
        readonly TextBox usuario, senha;
        public Dictionary<string, object> Resposta;

        public LoginForm(AtlasClient atlas, string usuarioAnterior, string aviso) : base(WidgetForm.AppNome + " — Entrar", "Entrar")
        {
            this.atlas = atlas;
            Rotulo("Entre com seu usuário e senha do ATLAS.");
            Rotulo(atlas.BaseUrl, true).Margin = new Padding(0, 0, 0, 4);
            Rotulo("Usuário");
            usuario = Campo(new TextBox { Text = usuarioAnterior ?? "" });
            Rotulo("Senha");
            senha = Campo(new TextBox { UseSystemPasswordChar = true });
            Finalizar();
            if (!string.IsNullOrEmpty(aviso)) MostrarErro(aviso);
            Shown += delegate { (string.IsNullOrEmpty(usuario.Text) ? usuario : senha).Focus(); };
        }

        public string Usuario { get { return usuario.Text.Trim(); } }

        protected override void Confirmar()
        {
            if (Usuario.Length == 0 || senha.Text.Length == 0) { MostrarErro("Informe o usuário e a senha."); return; }
            Executar(delegate { Resposta = atlas.Entrar(Usuario, senha.Text); });
            senha.Text = "";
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
