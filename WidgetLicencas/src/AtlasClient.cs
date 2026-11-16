using System;
using System.Collections.Generic;
using System.IO;
using System.Net;
using System.Security.Cryptography;
using System.Text;

namespace WidgetLicencas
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

    // Cliente da API do Widget de Licenças no ATLAS (atlas/blueprints/m365_api.py).
    // O login é com o usuário e a senha do ATLAS ou com a conta Microsoft (pelo navegador); a senha
    // não fica guardada — só o token de
    // sessão devolvido pelo ATLAS, cifrado com DPAPI (só o usuário Windows atual consegue ler).
    class AtlasClient
    {
        static readonly byte[] Entropia = Encoding.UTF8.GetBytes("WidgetLicencasM365-ATLAS");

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
            var r = Requisitar("POST", "/api/m365/login", corpo, false);
            token = Json.Texto(r, "token");
            if (string.IsNullOrEmpty(token)) throw new AtlasException("O ATLAS não devolveu a sessão.");
            SalvarSessao(token);
            return r;
        }

        // Formas de login que valem agora ({senha, microsoft, motivo_microsoft}); null se o ATLAS não
        // respondeu (ou é anterior ao login Microsoft no widget).
        public Dictionary<string, object> OpcoesLogin()
        {
            try { return Requisitar("GET", "/api/m365/login/opcoes", null, false, 10000); }
            catch (AtlasException) { return null; }
        }

        // ---------- Login com conta Microsoft (pelo navegador; atlas/widget_login.py no ATLAS) ----------
        // O widget gera uma chave secreta e manda só o hash; o login acontece no navegador e o widget
        // busca o resultado com a chave. Quem vir o link do navegador não consegue o token sem ela.
        string pedidoMicrosoft, chaveMicrosoft;

        // Inicia e devolve o endereço a abrir no navegador.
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
            var r = Requisitar("POST", "/api/m365/login/microsoft", corpo, false);
            string pedido = Json.Texto(r, "pedido"), url = Json.Texto(r, "url");
            if (string.IsNullOrEmpty(pedido) || string.IsNullOrEmpty(url))
                throw new AtlasException("O ATLAS não devolveu o endereço do login.");
            pedidoMicrosoft = pedido;
            chaveMicrosoft = chave;
            return url;
        }

        // Resultado do login no navegador: null enquanto a pessoa não terminou; a resposta do ATLAS
        // (com o token, já guardado) quando terminou. Erro de login vira AtlasException e encerra o pedido;
        // falta de conexão (InnerException = WebException) mantém o pedido para tentar de novo.
        public Dictionary<string, object> ConsultarLoginMicrosoft()
        {
            if (pedidoMicrosoft == null) throw new AtlasException("Nenhum login em andamento.");
            var corpo = new Dictionary<string, object>();
            corpo["chave"] = chaveMicrosoft;
            Dictionary<string, object> r;
            try
            {
                r = Requisitar("POST", "/api/m365/login/microsoft/" + Uri.EscapeDataString(pedidoMicrosoft) + "/resultado",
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
                try { Requisitar("POST", "/api/m365/logout", null, true); } catch (Exception) { }
            }
            Esquecer();
        }

        void Esquecer()
        {
            token = null;
            try { File.Delete(arquivoSessao); } catch (IOException) { }
        }

        // atualizar = pede ao ATLAS para reler as licenças na Microsoft (se a última leitura tiver mais de 1 min).
        // desde = id do último evento já visto (null na primeira consulta: o ATLAS só devolve o id atual).
        // desdeBloqueio = id da última solicitação de bloqueio já vista (mesma ideia; só analistas da sede).
        public Dictionary<string, object> Estado(bool atualizar, long? desde, long? desdeBloqueio)
        {
            string q = "/api/m365/estado?atualizar=" + (atualizar ? "1" : "0");
            if (desde.HasValue) q += "&desde=" + desde.Value;
            if (desdeBloqueio.HasValue) q += "&desde_bloqueio=" + desdeBloqueio.Value;
            return Requisitar("GET", q, null, true);
        }

        // Liga/desliga o aviso de novas solicitações de bloqueio (preferência do usuário no ATLAS).
        public bool AvisarBloqueios(bool ativo)
        {
            var corpo = new Dictionary<string, object>();
            corpo["ativo"] = ativo;
            var r = Requisitar("POST", "/api/m365/bloqueios/notificacoes", corpo, true);
            return Json.Booleano(r, "notificar", ativo);
        }

        public Dictionary<string, object> Solicitar(string sku, int quantidade, string observacao)
        {
            var corpo = new Dictionary<string, object>();
            corpo["sku"] = sku;
            corpo["quantidade"] = quantidade;
            corpo["observacao"] = observacao;
            return Requisitar("POST", "/api/m365/solicitacoes", corpo, true);
        }

        public void Reenviar(int id) { Requisitar("POST", "/api/m365/solicitacoes/" + id + "/reenviar", null, true); }
        public void Ciente(int id) { Requisitar("POST", "/api/m365/solicitacoes/" + id + "/ciente", null, true); }
        public void Excluir(int id) { Requisitar("POST", "/api/m365/solicitacoes/" + id + "/excluir", null, true); }

        public void Atender(int id, string observacao)
        {
            var corpo = new Dictionary<string, object>();
            corpo["observacao"] = observacao;
            Requisitar("POST", "/api/m365/solicitacoes/" + id + "/atender", corpo, true);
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
            req.UserAgent = "WidgetLicencasM365/2.0";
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
}
