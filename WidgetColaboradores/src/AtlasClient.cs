using System;
using System.Collections;
using System.Collections.Generic;
using System.Globalization;
using System.IO;
using System.Net;
using System.Security.Cryptography;
using System.Text;
using System.Web.Script.Serialization;

namespace WidgetColaboradores
{
    class LoginNecessarioException : Exception
    {
        public LoginNecessarioException() : base("Login necessário.") { }
        public LoginNecessarioException(string mensagem) : base(mensagem) { }
    }

    class AtlasException : Exception
    {
        public AtlasException(string mensagem) : base(mensagem) { }
        public AtlasException(string mensagem, Exception interna) : base(mensagem, interna) { }
    }

    // config.json (junto do .exe): só o endereço do ATLAS.
    class AppConfig
    {
        public string AtlasUrl;

        public static AppConfig Carregar()
        {
            string caminho = Path.Combine(AppDomain.CurrentDomain.BaseDirectory, "config.json");
            var raiz = Json.Objeto(Json.Ler(File.ReadAllText(caminho, Encoding.UTF8)));
            var c = new AppConfig();
            c.AtlasUrl = (Json.Texto(raiz, "atlasUrl") ?? "").Trim().TrimEnd('/');
            if (string.IsNullOrEmpty(c.AtlasUrl))
                throw new FormatException("Informe \"atlasUrl\" (endereço do ATLAS, ex.: http://srvtirpa.milplan.local:8080).");
            return c;
        }
    }

    // Um registro da view de colaboradores do Protheus. Por pessoa (CPF), o ATLAS devolve só os
    // registros ativos (DEMISSA em branco) ou, se todos estiverem desligados, o de demissão mais recente.
    class Colaborador
    {
        // Situação: ativo, férias e afastado têm DEMISSA em branco (coluna SITUACAO da view).
        public const string Ativo = "ativo", Ferias = "ferias", Afastado = "afastado", Desligado_ = "desligado";

        public string Nome, Cpf, Filial, Matricula, Cargo, Situacao = Ativo;
        public DateTime? Admissao, Demissao;
        public bool Desligado;

        public static Colaborador De(Dictionary<string, object> o)
        {
            var c = new Colaborador();
            c.Nome = Json.Texto(o, "nome");
            c.Cpf = Json.Texto(o, "cpf");
            c.Filial = Json.Texto(o, "filial");
            c.Matricula = Json.Texto(o, "matricula");
            c.Cargo = Json.Texto(o, "cargo");
            c.Admissao = Json.Dia(o, "admissao");
            c.Demissao = Json.Dia(o, "demissao");
            c.Desligado = Json.Booleano(o, "desligado", c.Demissao.HasValue);
            c.Situacao = Json.Texto(o, "situacao") ?? (c.Desligado ? Desligado_ : Ativo);
            return c;
        }
    }

    class Resultado
    {
        public string Busca, Tipo;
        public bool Mais;
        public DateTime Quando = DateTime.Now;
        public List<Colaborador> Colaboradores = new List<Colaborador>();
    }

    // Cliente da API do widget no ATLAS (atlas/blueprints/colaboradores_api.py).
    // Login com o usuário e a senha do ATLAS ou com a conta Microsoft (pelo navegador); a senha
    // não fica guardada — só o token de sessão, cifrado com DPAPI (só o usuário Windows atual lê).
    class AtlasClient
    {
        const string Api = "/api/colaboradores";
        static readonly byte[] Entropia = Encoding.UTF8.GetBytes("WidgetColaboradores-ATLAS");

        readonly string baseUrl;
        readonly string arquivoSessao;
        string token;

        public AtlasClient(string baseUrl)
        {
            this.baseUrl = baseUrl.TrimEnd('/');
            arquivoSessao = Path.Combine(Armazenamento.Pasta, "sessao-atlas.dat");
            token = LerSessao();
        }

        public string BaseUrl { get { return baseUrl; } }
        public bool TemSessao { get { return token != null; } }

        public Dictionary<string, object> Entrar(string usuario, string senha)
        {
            var corpo = new Dictionary<string, object>();
            corpo["usuario"] = usuario;
            corpo["senha"] = senha;
            corpo["maquina"] = Environment.MachineName;
            var r = Requisitar("POST", Api + "/login", corpo, false);
            token = Json.Texto(r, "token");
            if (string.IsNullOrEmpty(token)) throw new AtlasException("O ATLAS não devolveu a sessão.");
            SalvarSessao(token);
            return r;
        }

        // Formas de login que valem agora ({senha, microsoft, motivo_microsoft}); null se o ATLAS não respondeu.
        public Dictionary<string, object> OpcoesLogin()
        {
            try { return Requisitar("GET", Api + "/login/opcoes", null, false, 10000); }
            catch (AtlasException) { return null; }
        }

        // ---------- Login com conta Microsoft (pelo navegador; atlas/widget_login.py no ATLAS) ----------
        // O widget gera uma chave secreta e manda só o hash; o login acontece no navegador e o widget
        // busca o resultado com a chave. Quem vir o link do navegador não consegue o token sem ela.
        string pedidoMicrosoft, chaveMicrosoft;

        public string IniciarLoginMicrosoft()
        {
            byte[] aleatorio = new byte[32];
            using (var rng = RandomNumberGenerator.Create()) rng.GetBytes(aleatorio);
            string chave = Convert.ToBase64String(aleatorio).TrimEnd('=').Replace('+', '-').Replace('/', '_');
            string hash;
            using (var sha = SHA256.Create())
                hash = BitConverter.ToString(sha.ComputeHash(Encoding.UTF8.GetBytes(chave))).Replace("-", "").ToLowerInvariant();

            var corpo = new Dictionary<string, object>();
            corpo["chave_hash"] = hash;
            corpo["maquina"] = Environment.MachineName;
            var r = Requisitar("POST", Api + "/login/microsoft", corpo, false);
            string pedido = Json.Texto(r, "pedido"), url = Json.Texto(r, "url");
            if (string.IsNullOrEmpty(pedido) || string.IsNullOrEmpty(url))
                throw new AtlasException("O ATLAS não devolveu o endereço do login.");
            pedidoMicrosoft = pedido;
            chaveMicrosoft = chave;
            return url;
        }

        // null enquanto a pessoa não terminou o login no navegador; a resposta (com o token, já
        // guardado) quando terminou. Falta de conexão (InnerException = WebException) mantém o pedido.
        public Dictionary<string, object> ConsultarLoginMicrosoft()
        {
            if (pedidoMicrosoft == null) throw new AtlasException("Nenhum login em andamento.");
            var corpo = new Dictionary<string, object>();
            corpo["chave"] = chaveMicrosoft;
            Dictionary<string, object> r;
            try
            {
                r = Requisitar("POST", Api + "/login/microsoft/" + Uri.EscapeDataString(pedidoMicrosoft) + "/resultado",
                               corpo, false, 15000);
            }
            catch (AtlasException ex)
            {
                if (!(ex.InnerException is WebException)) CancelarLoginMicrosoft();
                throw;
            }
            if (Json.Booleano(r, "pendente", false)) return null;
            CancelarLoginMicrosoft();
            token = Json.Texto(r, "token");
            if (string.IsNullOrEmpty(token)) throw new AtlasException("O ATLAS não devolveu a sessão.");
            SalvarSessao(token);
            return r;
        }

        public void CancelarLoginMicrosoft()
        {
            pedidoMicrosoft = null;
            chaveMicrosoft = null;
        }

        public void Sair()
        {
            if (token != null)
            {
                try { Requisitar("POST", Api + "/logout", null, true); } catch (Exception) { }
            }
            Esquecer();
        }

        void Esquecer()
        {
            token = null;
            try { File.Delete(arquivoSessao); } catch (IOException) { }
        }

        // Confere a sessão guardada (widget acabou de abrir) e devolve o usuário.
        public Dictionary<string, object> Sessao()
        {
            return Requisitar("GET", Api + "/sessao", null, true, 15000);
        }

        public Resultado Consultar(string busca)
        {
            var r = Requisitar("GET", Api + "/consulta?q=" + Uri.EscapeDataString(busca), null, true, 45000);
            var res = new Resultado { Busca = busca, Tipo = Json.Texto(r, "tipo"), Mais = Json.Booleano(r, "mais", false) };
            foreach (object item in Json.Lista(r, "colaboradores")) res.Colaboradores.Add(Colaborador.De(Json.Objeto(item)));
            return res;
        }

        Dictionary<string, object> Requisitar(string metodo, string caminho, Dictionary<string, object> corpo, bool autenticado,
                                              int tempoLimite = 30000)
        {
            if (autenticado && token == null) throw new LoginNecessarioException();

            var req = (HttpWebRequest)WebRequest.Create(baseUrl + caminho);
            req.Method = metodo;
            req.Timeout = tempoLimite;
            req.ReadWriteTimeout = tempoLimite;
            req.Accept = "application/json";
            req.UserAgent = "WidgetColaboradores/1.0";
            if (autenticado) req.Headers[HttpRequestHeader.Authorization] = "Bearer " + token;
            if (metodo == "POST")
            {
                byte[] b = Encoding.UTF8.GetBytes(Json.Escrever(corpo ?? new Dictionary<string, object>()));
                req.ContentType = "application/json; charset=utf-8";
                req.ContentLength = b.Length;
                using (var s = req.GetRequestStream()) s.Write(b, 0, b.Length);
            }

            try
            {
                using (var resp = (HttpWebResponse)req.GetResponse())
                    return Json.Objeto(Json.Ler(LerCorpo(resp)));
            }
            catch (WebException ex)
            {
                var resp = ex.Response as HttpWebResponse;
                if (resp == null)
                    throw new AtlasException("Sem conexão com o ATLAS (" + baseUrl + "): " + ex.Message, ex);

                Dictionary<string, object> o = null;
                try { o = Json.Ler(LerCorpo(resp)) as Dictionary<string, object>; } catch (Exception) { }
                string erro = Json.Texto(o, "erro");
                string codigo = Json.Texto(o, "codigo");
                if (autenticado && (resp.StatusCode == HttpStatusCode.Unauthorized ||
                                    (resp.StatusCode == HttpStatusCode.Forbidden && codigo == "sem_papel")))
                {
                    Esquecer();
                    throw new LoginNecessarioException(erro ?? "Sessão encerrada. Entre novamente.");
                }
                throw new AtlasException(erro ?? ("O ATLAS respondeu " + (int)resp.StatusCode + " " + resp.StatusDescription + "."));
            }
            catch (FormatException)
            {
                throw new AtlasException("Resposta inválida do ATLAS. Confira o endereço em config.json (" + baseUrl + ").");
            }
            catch (ArgumentException)
            {
                throw new AtlasException("Resposta inválida do ATLAS. Confira o endereço em config.json (" + baseUrl + ").");
            }
        }

        static string LerCorpo(WebResponse resp)
        {
            using (var sr = new StreamReader(resp.GetResponseStream(), Encoding.UTF8)) return sr.ReadToEnd();
        }

        string LerSessao()
        {
            try
            {
                if (!File.Exists(arquivoSessao)) return null;
                byte[] b = ProtectedData.Unprotect(File.ReadAllBytes(arquivoSessao), Entropia, DataProtectionScope.CurrentUser);
                return Encoding.UTF8.GetString(b);
            }
            catch (CryptographicException) { return null; }
            catch (IOException) { return null; }
        }

        void SalvarSessao(string valor)
        {
            byte[] b = ProtectedData.Protect(Encoding.UTF8.GetBytes(valor), Entropia, DataProtectionScope.CurrentUser);
            File.WriteAllBytes(arquivoSessao, b);
        }
    }

    // Arquivos locais por usuário: sessão do ATLAS e posição da janela. Os resultados das
    // consultas (CPF etc.) nunca são gravados em disco.
    static class Armazenamento
    {
        public static string Pasta
        {
            get
            {
                string p = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "WidgetColaboradoresAtlas");
                Directory.CreateDirectory(p);
                return p;
            }
        }

        static string ArquivoEstado { get { return Path.Combine(Pasta, "estado.json"); } }

        public static Dictionary<string, object> LerEstado()
        {
            try { return Json.Objeto(Json.Ler(File.ReadAllText(ArquivoEstado, Encoding.UTF8))); }
            catch (Exception) { return new Dictionary<string, object>(); }
        }

        public static void SalvarEstado(Dictionary<string, object> estado)
        {
            try
            {
                string tmp = ArquivoEstado + ".tmp";
                File.WriteAllText(tmp, Json.Escrever(estado), new UTF8Encoding(false));
                if (File.Exists(ArquivoEstado)) File.Replace(tmp, ArquivoEstado, null);
                else File.Move(tmp, ArquivoEstado);
            }
            catch (Exception) { }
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
            return o != null && o.TryGetValue(chave, out v) ? v as Dictionary<string, object> : null;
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

        // Datas sem hora da API ("2024-01-10").
        public static DateTime? Dia(Dictionary<string, object> o, string chave)
        {
            string t = Texto(o, chave);
            DateTime d;
            if (string.IsNullOrEmpty(t) || !DateTime.TryParseExact(t, "yyyy-MM-dd", CultureInfo.InvariantCulture, DateTimeStyles.None, out d))
                return null;
            return d;
        }
    }
}
