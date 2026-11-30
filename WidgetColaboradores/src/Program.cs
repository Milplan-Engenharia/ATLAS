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

        [DllImport("user32.dll")]
        static extern bool AllowSetForegroundWindow(int processId);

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

            // Uma única instância por usuário. Rodar o .exe de novo mostra o widget que já está aberto.
            string nome = demo ? "Local\\WidgetColaboradoresAtlasDemo" : "Local\\WidgetColaboradoresAtlas";
            bool primeira;
            using (var mutex = new Mutex(true, nome, out primeira))
            using (var pedido = new EventWaitHandle(false, EventResetMode.AutoReset, nome + "Mostrar"))
            {
                if (!primeira)
                {
                    AllowSetForegroundWindow(-1);   // ASFW_ANY: deixa a outra instância vir para a frente
                    pedido.Set();
                    return 0;
                }
                var form = new WidgetForm(config, demo, true);
                form.EscutarPedidoParaMostrar(pedido);
                Application.Run(form);
            }
            return 0;
        }
    }
}
