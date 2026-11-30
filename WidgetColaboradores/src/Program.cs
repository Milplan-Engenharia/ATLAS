using System;
using System.Net;
using System.Runtime.InteropServices;
using System.Threading;
using System.Windows.Forms;

namespace WidgetColaboradores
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

            // Uma única instância por usuário.
            bool primeira;
            using (var mutex = new Mutex(true, demo ? "Local\\WidgetColaboradoresAtlasDemo" : "Local\\WidgetColaboradoresAtlas", out primeira))
            {
                if (!primeira) return 0;
                Application.Run(new WidgetForm(config, demo, true));
            }
            return 0;
        }
    }
}
