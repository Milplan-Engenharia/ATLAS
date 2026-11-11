using System;
using System.Collections;
using System.Collections.Generic;
using System.Globalization;
using System.IO;
using System.Text;
using System.Web.Script.Serialization;

namespace WidgetLicencas
{
    // config.json (junto do .exe): só o endereço do ATLAS. Título, intervalo padrão, alertas e
    // quais licenças aparecem vêm do ATLAS (Configurações > Microsoft > Widget de Licenças).
    class AppConfig
    {
        public string AtlasUrl;
        public string Titulo = "Quantidade de Licenças em Uso";
        public int IntervaloMinutos = 1;
        public int AlertaPadrao = 0;
        public bool ExibirOutrasComSaldoNegativo = true;

        public static AppConfig Carregar()
        {
            string caminho = Path.Combine(AppDomain.CurrentDomain.BaseDirectory, "config.json");
            var raiz = Json.Objeto(Json.Ler(File.ReadAllText(caminho, Encoding.UTF8)));

            var c = new AppConfig();
            // "samiUrl": config.json de instalações feitas quando o sistema se chamava SAMI.
            c.AtlasUrl = (Json.Texto(raiz, "atlasUrl") ?? Json.Texto(raiz, "samiUrl") ?? "").Trim().TrimEnd('/');
            if (string.IsNullOrEmpty(c.AtlasUrl))
                throw new FormatException("Informe \"atlasUrl\" (endereço do ATLAS, ex.: http://srvtirpa.milplan.local:8080).");
            return c;
        }

        // Padrões do ATLAS (resposta de /api/m365/estado ou o cache local).
        public void Aplicar(Dictionary<string, object> o)
        {
            if (o == null) return;
            string titulo = Json.Texto(o, "titulo");
            if (!string.IsNullOrEmpty(titulo)) Titulo = titulo;
            IntervaloMinutos = Math.Max(1, Json.Inteiro(o, "intervaloMinutos", IntervaloMinutos));
            AlertaPadrao = Json.Inteiro(o, "alertaPadrao", AlertaPadrao);
            ExibirOutrasComSaldoNegativo = Json.Booleano(o, "exibirOutrasComSaldoNegativo", ExibirOutrasComSaldoNegativo);
        }
    }

    class SkuInfo
    {
        public string Sku;
        public string Nome;
        public string Exibir = "sempre";   // "sempre", "negativo" ou "nunca"
        public int? Alerta;                // destaca quando Disp. <= Alerta (null = padrão)
        public bool Nomeado;               // tem nome no ATLAS (as sem nome só aparecem com saldo negativo)
        public int Total;
        public int Usado;
        public int Disponivel { get { return Total - Usado; } }

        public static SkuInfo De(Dictionary<string, object> o)
        {
            var s = new SkuInfo();
            s.Sku = Json.Texto(o, "sku");
            s.Nome = Json.Texto(o, "nome") ?? s.Sku;
            s.Exibir = (Json.Texto(o, "exibir") ?? "sempre").ToLowerInvariant();
            if (o.ContainsKey("alerta") && o["alerta"] != null) s.Alerta = Json.Inteiro(o, "alerta", 0);
            s.Nomeado = Json.Booleano(o, "nomeado", true);
            s.Total = Json.Inteiro(o, "total", 0);
            s.Usado = Json.Inteiro(o, "usado", 0);
            return s;
        }

        public Dictionary<string, object> ParaJson()
        {
            var d = new Dictionary<string, object>();
            d["sku"] = Sku; d["nome"] = Nome; d["exibir"] = Exibir; d["alerta"] = Alerta;
            d["nomeado"] = Nomeado; d["total"] = Total; d["usado"] = Usado;
            return d;
        }
    }

    class Snapshot
    {
        public readonly DateTime Atualizado;
        public readonly List<SkuInfo> Skus;
        public Snapshot(DateTime atualizado, List<SkuInfo> skus) { Atualizado = atualizado; Skus = skus; }
    }

    // Solicitação de licenças (Microsoft > Movimentações de Licenças no ATLAS).
    class Solicitacao
    {
        public int Id;
        public string Sku, Nome, Observacao, Status, SolicitanteNome, AtendidoPor, ObsAtendimento, CanceladoPor;
        public int Quantidade, Avisos;
        public DateTime SolicitadoEm, PodeReenviarEm;
        public DateTime? AtendidoEm, CanceladoEm;
        public bool Minha;

        public bool Pendente { get { return Status == "pendente"; } }
        public bool Atendida { get { return Status == "atendida"; } }

        public static Solicitacao De(Dictionary<string, object> o)
        {
            var s = new Solicitacao();
            s.Id = Json.Inteiro(o, "id", 0);
            s.Sku = Json.Texto(o, "sku");
            s.Nome = Json.Texto(o, "nome") ?? s.Sku;
            s.Quantidade = Json.Inteiro(o, "quantidade", 0);
            s.Observacao = Json.Texto(o, "observacao");
            s.Status = Json.Texto(o, "status");
            s.SolicitanteNome = Json.Texto(o, "solicitanteNome");
            s.SolicitadoEm = Json.Data(o, "solicitadoEm") ?? DateTime.Now;
            s.PodeReenviarEm = Json.Data(o, "podeReenviarEm") ?? DateTime.Now;
            s.Avisos = Json.Inteiro(o, "avisos", 1);
            s.AtendidoPor = Json.Texto(o, "atendidoPor");
            s.AtendidoEm = Json.Data(o, "atendidoEm");
            s.ObsAtendimento = Json.Texto(o, "obsAtendimento");
            s.CanceladoPor = Json.Texto(o, "canceladoPor");
            s.CanceladoEm = Json.Data(o, "canceladoEm");
            s.Minha = Json.Booleano(o, "minha", false);
            return s;
        }
    }

    // Arquivos locais por usuário: cache da última leitura, sessão do ATLAS e posição da janela.
    static class Armazenamento
    {
        public static string Pasta
        {
            get
            {
                string p = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "WidgetLicencasM365");
                Directory.CreateDirectory(p);
                return p;
            }
        }

        static string ArquivoCache { get { return Path.Combine(Pasta, "cache.json"); } }
        static string ArquivoEstado { get { return Path.Combine(Pasta, "estado.json"); } }

        public static void SalvarCache(Snapshot s, AppConfig c)
        {
            var itens = new List<object>();
            foreach (var k in s.Skus) itens.Add(k.ParaJson());
            var cfg = new Dictionary<string, object>();
            cfg["titulo"] = c.Titulo;
            cfg["intervaloMinutos"] = c.IntervaloMinutos;
            cfg["alertaPadrao"] = c.AlertaPadrao;
            cfg["exibirOutrasComSaldoNegativo"] = c.ExibirOutrasComSaldoNegativo;
            var raiz = new Dictionary<string, object>();
            raiz["versao"] = 2;
            raiz["atualizado"] = s.Atualizado.ToString("o", CultureInfo.InvariantCulture);
            raiz["skus"] = itens;
            raiz["config"] = cfg;
            try { Gravar(ArquivoCache, Json.Escrever(raiz)); } catch (Exception) { }
        }

        public static Snapshot LerCache(AppConfig c)
        {
            try
            {
                if (!File.Exists(ArquivoCache)) return null;
                var raiz = Json.Objeto(Json.Ler(File.ReadAllText(ArquivoCache, Encoding.UTF8)));
                if (Json.Inteiro(raiz, "versao", 1) < 2) return null;   // cache da versão que lia direto da Microsoft
                var lista = new List<SkuInfo>();
                foreach (object item in Json.Lista(raiz, "skus")) lista.Add(SkuInfo.De(Json.Objeto(item)));
                object cfg;
                if (raiz.TryGetValue("config", out cfg)) c.Aplicar(cfg as Dictionary<string, object>);
                DateTime quando = DateTime.Parse(Json.Texto(raiz, "atualizado"), CultureInfo.InvariantCulture, DateTimeStyles.RoundtripKind);
                return new Snapshot(quando, lista);
            }
            catch (Exception)
            {
                return null;
            }
        }

        public static Dictionary<string, object> LerEstado()
        {
            try { return Json.Objeto(Json.Ler(File.ReadAllText(ArquivoEstado, Encoding.UTF8))); }
            catch (Exception) { return new Dictionary<string, object>(); }
        }

        public static void SalvarEstado(Dictionary<string, object> estado)
        {
            try { Gravar(ArquivoEstado, Json.Escrever(estado)); } catch (Exception) { }
        }

        static void Gravar(string caminho, string conteudo)
        {
            string tmp = caminho + ".tmp";
            File.WriteAllText(tmp, conteudo, new UTF8Encoding(false));
            if (File.Exists(caminho)) File.Replace(tmp, caminho, null);
            else File.Move(tmp, caminho);
        }
    }

    static class Json
    {
        static JavaScriptSerializer Novo()
        {
            var s = new JavaScriptSerializer();
            s.MaxJsonLength = int.MaxValue;
            return s;
        }

        public static object Ler(string texto) { return Novo().DeserializeObject(texto); }
        public static string Escrever(object valor) { return Novo().Serialize(valor); }

        public static Dictionary<string, object> Objeto(object valor)
        {
            var d = valor as Dictionary<string, object>;
            if (d == null) throw new FormatException("JSON inválido: objeto esperado.");
            return d;
        }

        public static Dictionary<string, object> SubObjeto(Dictionary<string, object> o, string chave)
        {
            object v;
            return o.TryGetValue(chave, out v) ? v as Dictionary<string, object> : null;
        }

        public static IEnumerable Lista(Dictionary<string, object> o, string chave)
        {
            object v;
            if (o != null && o.TryGetValue(chave, out v) && v is IEnumerable && !(v is string)) return (IEnumerable)v;
            return new object[0];
        }

        public static string Texto(Dictionary<string, object> o, string chave)
        {
            object v;
            return o != null && o.TryGetValue(chave, out v) && v != null ? Convert.ToString(v, CultureInfo.InvariantCulture) : null;
        }

        public static int Inteiro(Dictionary<string, object> o, string chave, int padrao)
        {
            object v;
            if (o == null || !o.TryGetValue(chave, out v) || v == null) return padrao;
            try { return Convert.ToInt32(v, CultureInfo.InvariantCulture); }
            catch (Exception) { return padrao; }
        }

        public static bool Booleano(Dictionary<string, object> o, string chave, bool padrao)
        {
            object v;
            return o != null && o.TryGetValue(chave, out v) && v is bool ? (bool)v : padrao;
        }

        // Datas da API do ATLAS: UTC em ISO 8601 ("2026-10-26T14:03:00Z") -> horário local.
        public static DateTime? Data(Dictionary<string, object> o, string chave)
        {
            string t = Texto(o, chave);
            DateTime d;
            if (string.IsNullOrEmpty(t) ||
                !DateTime.TryParse(t, CultureInfo.InvariantCulture, DateTimeStyles.AdjustToUniversal | DateTimeStyles.AssumeUniversal, out d))
                return null;
            return DateTime.SpecifyKind(d, DateTimeKind.Utc).ToLocalTime();
        }
    }
}
