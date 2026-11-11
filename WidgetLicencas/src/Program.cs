using System;
using System.Net;
using System.Runtime.InteropServices;
using System.Threading;
using System.Windows.Forms;

namespace WidgetLicencas
{
    static class Program
    {
        [DllImport("user32.dll")]
        static extern bool SetProcessDPIAware();

        // Argumentos:
        //   --demo               usa dados de exemplo, sem login (para testes visuais)
        //   --snapshot <png>     gera uma imagem do widget com dados de exemplo e encerra
        [STAThread]
        static int Main(string[] args)
        {
            bool demo = false;
            string snapshot = null;
            for (int i = 0; i < args.Length; i++)
            {
                if (args[i] == "--demo") demo = true;
                else if (args[i] == "--snapshot" && i + 1 < args.Length) { snapshot = args[++i]; demo = true; }
            }

            SetProcessDPIAware();
            ServicePointManager.SecurityProtocol |= SecurityProtocolType.Tls12;
            ServicePointManager.Expect100Continue = false;
            if (WebRequest.DefaultWebProxy != null)
                WebRequest.DefaultWebProxy.Credentials = CredentialCache.DefaultCredentials;

            Application.EnableVisualStyles();
            Application.SetCompatibleTextRenderingDefault(false);

            AppConfig config;
            try
            {
                config = AppConfig.Carregar();
            }
            catch (Exception ex)
            {
                MessageBox.Show("Não foi possível ler o config.json:\n\n" + ex.Message,
                    WidgetForm.AppNome, MessageBoxButtons.OK, MessageBoxIcon.Error);
                return 1;
            }

            if (snapshot != null)
                return WidgetForm.GerarSnapshot(config, snapshot);

            // Sessão da versão que entrava direto na Microsoft: não serve mais (login agora é no ATLAS).
            try { System.IO.File.Delete(System.IO.Path.Combine(Armazenamento.Pasta, "sessao.dat")); } catch (Exception) { }
            // Sessão de quando o sistema se chamava SAMI (outro arquivo e outra chave): o login é pedido de novo.
            try { System.IO.File.Delete(System.IO.Path.Combine(Armazenamento.Pasta, "sessao-sami.dat")); } catch (Exception) { }

            // Uma única instância por usuário.
            bool primeira;
            using (var mutex = new Mutex(true, demo ? "Local\\WidgetLicencasM365Demo" : "Local\\WidgetLicencasM365", out primeira))
            {
                if (!primeira) return 0;
                Application.Run(new WidgetForm(config, demo, true));
            }
            return 0;
        }
    }
}
