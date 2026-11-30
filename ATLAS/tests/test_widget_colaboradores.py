"""Testes da Consulta de Colaboradores (widget) e do perfil Widget.

atlas/blueprints/colaboradores_api.py, atlas/colaboradores.py (search_people/parse_search),
perfil Widget em atlas/auth.py e atlas/blueprints/usuarios.py.

Rodar (na pasta ATLAS):  venv\\Scripts\\python.exe -m unittest discover -s tests -v
Banco e chave temporários: não toca em instance\\. Nenhum dado real: nomes e CPFs fictícios
(o Protheus não é consultado — search_people é substituída nos testes da API).
"""
import os
import sys
import tempfile
import unittest
from datetime import date

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

TMP = tempfile.mkdtemp(prefix="atlas-widget-colab-")
os.environ["ATLAS_MODO_TESTE"] = "1"

from atlas import create_app  # noqa: E402
from atlas.config import Config  # noqa: E402


class TestConfig(Config):
    SQLALCHEMY_DATABASE_URI = "sqlite:///" + os.path.join(TMP, "test.db")
    ENCRYPTION_KEY_PATH = os.path.join(TMP, "secret.key")
    TEST_MODE = True
    TESTING = True
    BASE_URL = "https://atlas.exemplo.test"


app = create_app(TestConfig)


def _forget_cached_user():
    from flask import g

    g.pop("_login_user", None)


app.before_request_funcs.setdefault(None, []).insert(0, _forget_cached_user)

from atlas import colaboradores as C  # noqa: E402
from atlas import login_throttle  # noqa: E402
from atlas.blueprints import colaboradores_api  # noqa: E402
from atlas.extensions import db  # noqa: E402
from atlas.models import EmployeeLookupLog, M365ApiToken, User  # noqa: E402

ROWS = [
    # João: ativo na M.450 (a mesma linha repetida pela view) e desligado na M.451 -> só o ativo.
    {"EMPRESA": "01", "FILIAL": "0450", "MAT": "000101", "NOME": "JOAO TESTE DA SILVA", "RA_CIC": "11122233344",
     "FUNCAO": "ENCARREGADO", "ADMISSA": "20240110", "DEMISSA": "", "SITUACAO": "ATIVO"},
    {"EMPRESA": "02", "FILIAL": "0450", "MAT": "000101", "NOME": "JOAO TESTE DA SILVA", "RA_CIC": "11122233344",
     "FUNCAO": "ENCARREGADO", "ADMISSA": "20240110", "DEMISSA": "", "SITUACAO": "ATIVO"},
    {"EMPRESA": "01", "FILIAL": "0451", "MAT": "000077", "NOME": "JOAO TESTE DA SILVA", "RA_CIC": "11122233344",
     "FUNCAO": "AUXILIAR", "ADMISSA": "20200301", "DEMISSA": "20240109", "SITUACAO": "DEMITIDO"},
    # Maria: só desligada, em dois registros -> o de demissão mais recente.
    {"EMPRESA": "01", "FILIAL": "0002", "MAT": "000555", "NOME": "MARIA FICTICIA", "RA_CIC": "99988877766",
     "FUNCAO": "ANALISTA", "ADMISSA": "20190505", "DEMISSA": "20250630", "SITUACAO": "DEMITIDO"},
    {"EMPRESA": "01", "FILIAL": "0450", "MAT": "000444", "NOME": "MARIA FICTICIA", "RA_CIC": "99988877766",
     "FUNCAO": "AUXILIAR", "ADMISSA": "20150101", "DEMISSA": "20181231", "SITUACAO": "DEMITIDO"},
    # Férias e afastado (DEMISSA em branco).
    {"EMPRESA": "01", "FILIAL": "0448", "MAT": "000812", "NOME": "ANA EXEMPLO", "RA_CIC": "55544433322",
     "FUNCAO": "TECNICA", "ADMISSA": "20230801", "DEMISSA": "", "SITUACAO": "FÉRIAS"},
    {"EMPRESA": "01", "FILIAL": "0448", "MAT": "000813", "NOME": "ANA MODELO", "RA_CIC": "55544433311",
     "FUNCAO": "SERVENTE", "ADMISSA": "20220801", "DEMISSA": "", "SITUACAO": "AFASTADO"},
]


def _fake_search(text):
    kind, value = C.parse_search(text)
    return C.rank_people([r for r in ROWS if C._matches(r, kind, value)])


def _user(username, perfil="sede", admin=False):
    user = User(username=username, first_name=username.title(), last_name="Teste", perfil=perfil, is_admin=admin,
                email=f"{username}@exemplo.test")
    user.set_password("senha-teste-123")
    db.session.add(user)
    db.session.commit()
    return user


class WidgetColaboradoresTestCase(unittest.TestCase):
    def setUp(self):
        with app.app_context():
            db.session.remove()
            db.drop_all()
            db.create_all()
        self.ctx = app.test_request_context()
        self.ctx.push()
        self.widget = _user("widget1", perfil="widget")
        self.sede = _user("sede1")
        self.obra = _user("obra1", perfil="obra")
        self.client = app.test_client()
        self._orig = colaboradores_api.search_people
        colaboradores_api.search_people = _fake_search
        for name in ("widget1", "sede1", "obra1"):
            login_throttle.clear(name)

    def tearDown(self):
        colaboradores_api.search_people = self._orig
        db.session.remove()
        self.ctx.pop()

    def _login(self, username):
        return self.client.post("/api/colaboradores/login", json={"usuario": username, "senha": "senha-teste-123", "maquina": "PC-TESTE"})

    def _token(self, username):
        response = self._login(username)
        self.assertEqual(response.status_code, 200, response.get_json())
        return {"Authorization": "Bearer " + response.get_json()["token"]}

    # --- busca ---------------------------------------------------------------------------

    def test_parse_search(self):
        self.assertEqual(C.parse_search("111.222.333-44"), ("cpf", "11122233344"))
        self.assertEqual(C.parse_search("  joão   silva "), ("nome", ["JOAO", "SILVA"]))
        for invalid in ("", "123", "1112223334", "jo"):
            with self.assertRaises(C.ColaboradoresError):
                C.parse_search(invalid)

    def test_so_o_registro_ativo(self):
        people, more = _fake_search("joao silva")
        self.assertFalse(more)
        self.assertEqual(len(people), 1)  # repetido e desligado ficam de fora
        ativo = people[0]
        self.assertEqual(ativo["filial"], "M.450")
        self.assertEqual(ativo["situacao"], "ativo")
        self.assertEqual(ativo["cpf"], "111.222.333-44")
        self.assertEqual(ativo["cargo"], "ENCARREGADO")
        self.assertEqual(ativo["admissao"], date(2024, 1, 10))
        self.assertIsNone(ativo["demissao"])

    def test_todos_desligados_vem_o_mais_recente(self):
        people, _ = _fake_search("99988877766")
        self.assertEqual(len(people), 1)
        self.assertEqual(people[0]["situacao"], "desligado")
        self.assertEqual(people[0]["demissao"], date(2025, 6, 30))
        self.assertEqual(people[0]["filial"], "M.002")

    def test_ferias_e_afastado(self):
        people, _ = _fake_search("ana")
        self.assertEqual({p["nome"]: p["situacao"] for p in people}, {"ANA EXEMPLO": "ferias", "ANA MODELO": "afastado"})
        self.assertFalse(any(p["desligado"] for p in people))

    # --- API -------------------------------------------------------------------------------

    def test_consulta_por_cpf_e_nome(self):
        headers = self._token("widget1")
        r = self.client.get("/api/colaboradores/consulta?q=99988877766", headers=headers).get_json()
        self.assertTrue(r["ok"])
        self.assertEqual(r["tipo"], "cpf")
        self.assertEqual(len(r["colaboradores"]), 1)
        maria = r["colaboradores"][0]
        self.assertTrue(maria["desligado"])
        self.assertEqual(maria["demissao"], "2025-06-30")
        self.assertEqual(maria["admissao"], "2019-05-05")
        self.assertEqual(maria["filial"], "M.002")

        self.assertEqual(maria["situacao"], "desligado")

        r = self.client.get("/api/colaboradores/consulta?q=Jo%C3%A3o", headers=headers).get_json()
        self.assertEqual(len(r["colaboradores"]), 1)
        self.assertEqual(r["colaboradores"][0]["situacao"], "ativo")

        logs = EmployeeLookupLog.query.order_by(EmployeeLookupLog.id).all()
        self.assertEqual([(l.username, l.kind, l.term, l.results) for l in logs],
                         [("widget1", "cpf", "999.***.***-66", 1), ("widget1", "nome", "JOAO", 1)])

    def test_busca_invalida(self):
        headers = self._token("widget1")
        response = self.client.get("/api/colaboradores/consulta?q=123", headers=headers)
        self.assertEqual(response.status_code, 400)
        self.assertIn("CPF completo", response.get_json()["erro"])

    def test_quem_entra(self):
        self.assertEqual(self._login("sede1").status_code, 200)
        response = self._login("obra1")
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.get_json()["codigo"], "sem_papel")
        # Widget de Licenças: perfil Widget sem papel de licenças não entra (nem aprova bloqueios).
        response = self.client.post("/api/m365/login", json={"usuario": "widget1", "senha": "senha-teste-123"})
        self.assertEqual(response.status_code, 403)

    def test_token_de_um_widget_nao_vale_no_outro(self):
        headers = self._token("sede1")
        self.assertEqual(M365ApiToken.query.one().app, "colaboradores")
        self.assertEqual(self.client.get("/api/m365/estado", headers=headers).status_code, 401)
        self.assertEqual(self.client.get("/api/colaboradores/sessao", headers=headers).status_code, 200)
        self.client.post("/api/colaboradores/logout", headers=headers)
        self.assertEqual(self.client.get("/api/colaboradores/sessao", headers=headers).status_code, 401)

    def test_sem_token(self):
        self.assertEqual(self.client.get("/api/colaboradores/consulta?q=joao").status_code, 401)

    # --- perfil Widget no ATLAS (navegador) --------------------------------------------------

    def test_widget_nao_entra_no_atlas(self):
        response = self.client.post("/login", data={"username": "widget1", "password": "senha-teste-123"})
        self.assertEqual(response.status_code, 200)
        self.assertIn("apenas aos widgets", response.get_data(as_text=True))
        with self.client.session_transaction() as session:
            self.assertNotIn("_user_id", session)

    def test_sessao_aberta_cai_ao_virar_widget(self):
        with self.client.session_transaction() as session:
            session["_user_id"] = str(self.sede.id)
            session["_fresh"] = True
            session["boot_id"] = app.config["BOOT_ID"]
        self.assertEqual(self.client.get("/").status_code, 200)
        self.sede.perfil = "widget"
        db.session.commit()
        response = self.client.get("/")
        self.assertEqual(response.status_code, 302)
        self.assertIn("/login", response.headers["Location"])

    def test_cadastro_perfil_widget(self):
        admin = _user("admin1", admin=True)
        with self.client.session_transaction() as session:
            session["_user_id"] = str(admin.id)
            session["_fresh"] = True
            session["boot_id"] = app.config["BOOT_ID"]
        self.sede.can_faturamento = True
        db.session.commit()
        response = self.client.post(f"/usuarios/{self.sede.id}", data={
            "first_name": "Sede1", "last_name": "Teste", "email": "sede1@exemplo.test", "active": "on",
            "perfil": "widget", "perm_faturamento": "on",
        })
        self.assertEqual(response.status_code, 302, response.get_data(as_text=True)[:500])
        user = db.session.get(User, self.sede.id)
        self.assertEqual(user.perfil, "widget")
        self.assertTrue(user.is_widget_only)
        self.assertFalse(user.can_faturamento)

        response = self.client.post(f"/usuarios/{self.sede.id}", data={
            "first_name": "Sede1", "last_name": "Teste", "email": "sede1@exemplo.test", "active": "on",
            "perfil": "widget", "is_admin": "on",
        })
        self.assertIn("perfil Widget não pode ser administrador", response.get_data(as_text=True))


if __name__ == "__main__":
    unittest.main()
