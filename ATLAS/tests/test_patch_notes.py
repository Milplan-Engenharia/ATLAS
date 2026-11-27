"""Testes das Novidades (patch notes): filtro de envio, emojis, fallback, IA simulada,
permissões, OBRA_ENDPOINTS, importação idempotente, leituras e aviso no Teams.

Rodar (na pasta ATLAS):  venv\\Scripts\\python.exe -m unittest discover -s tests -v
Banco e chave temporários: não toca em instance\\sami.db.
"""
import json
import os
import re
import shutil
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta
from unittest import mock

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

TMP = tempfile.mkdtemp(prefix="atlas-test-")
os.environ["ATLAS_MODO_TESTE"] = "1"

from atlas import create_app  # noqa: E402
from atlas.config import Config  # noqa: E402


class TestConfig(Config):
    SQLALCHEMY_DATABASE_URI = "sqlite:///" + os.path.join(TMP, "test.db")
    ENCRYPTION_KEY_PATH = os.path.join(TMP, "secret.key")
    TEST_MODE = True
    TESTING = True
    BASE_URL = "https://atlas.exemplo.test"
    NOVIDADES_ATIVAS = True  # descontinuadas (desligadas por padrão); os testes religam


app = create_app(TestConfig)


def _forget_cached_user():
    # O contexto aberto em setUp é reaproveitado pelas requisições do cliente de teste: sem
    # isto, o Flask-Login manteria em `g` o usuário da requisição anterior.
    from flask import g

    g.pop("_login_user", None)


app.before_request_funcs.setdefault(None, []).insert(0, _forget_cached_user)

from atlas import patch_notes as pn  # noqa: E402
from atlas.extensions import db  # noqa: E402
from atlas.models import (  # noqa: E402
    PatchNoteEdition,
    PatchNoteImplementation,
    PatchNoteLog,
    PatchNoteRead,
    User,
    UserObra,
)
from atlas.obras import OBRA_ENDPOINTS  # noqa: E402
from atlas.security import encrypt_secret  # noqa: E402

FORBIDDEN = [
    re.compile(r"[\w.+-]+@[\w-]+\.[\w.]+"),  # e-mail
    re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}\b"),  # IP
    re.compile(r"\\\\"),  # UNC
    re.compile(r"[A-Za-z]:\\"),  # caminho local
    re.compile(r"srv\w+", re.I),  # servidor
    re.compile(r"svc[.\-_]\w+", re.I),  # conta de serviço
    re.compile(r"AIza\w+|sk-\w+|[A-Za-z0-9]{32,}"),  # tokens/chaves
    re.compile(r"\.py\b|\.ps1\b|\.html\b|\.md\b"),  # arquivos
    re.compile(r"https?://", re.I),
    re.compile(r"\bAPI\b", re.I),
    re.compile(r"\w+_\w+"),  # identificadores
    re.compile(r"CONTEXTO|DEPLOY"),
]

COMMIT_BODY = """- Solicitar Devolução: a obra pode excluir a solicitação (devolucoes.can_delete) enquanto está na primeira etapa.
- Token da API em C:\\ATLAS\\instance\\secret.key e servidor SRVTIRPA (10.10.1.20:8080) com svc.sami
- Sininho avisa luis.kara@milplan.com.br pelo endpoint /v3/actions/freeze

Obra: Agora você pode excluir uma solicitação de devolução enquanto ela ainda está na primeira etapa.
Obra: Cada dispositivo mostra há quantos dias está na etapa atual. 🎉

Co-Authored-By: Alguém <x@y.com>"""


def _reset_db():
    with app.app_context():
        db.session.remove()
        db.drop_all()
        db.create_all()


def _user(username, perfil="sede", admin=False, editor=False, email=True, obras=()):
    user = User(username=username, first_name=username.title(), last_name="Teste", perfil=perfil, is_admin=admin,
                can_patch_notes=editor, email=f"{username}@exemplo.test" if email else None)
    user.set_password("x")
    for filial in obras:
        user.obras.append(UserObra(filial=filial))
    db.session.add(user)
    db.session.commit()
    return user


def _impl(hash_, subject, body="", files=(), deployed=None):
    impl = PatchNoteImplementation(hash=hash_, subject=subject, body=body, files=json.dumps(list(files)),
                                   committed_at=datetime.utcnow(), deployed_at=deployed or datetime.utcnow())
    db.session.add(impl)
    db.session.commit()
    return impl


class PatchNotesTestCase(unittest.TestCase):
    def setUp(self):
        _reset_db()
        self.ctx = app.test_request_context()
        self.ctx.push()

    def tearDown(self):
        db.session.remove()
        self.ctx.pop()

    def login(self, client, user):
        with client.session_transaction() as session:
            session["_user_id"] = str(user.id)
            session["_fresh"] = True
            session["boot_id"] = app.config["BOOT_ID"]
            session.permanent = True


class FilterTests(PatchNotesTestCase):
    def test_sanitize_drops_sensitive_lines(self):
        for line in [
            "Token da API em C:\\ATLAS\\instance\\secret.key",
            "servidor SRVTIRPA (10.10.1.20:8080) com svc.sami",
            "Sininho avisa luis.kara@milplan.com.br pelo endpoint /v3/actions/freeze",
            "Conexão com \\\\srvarquivos\\ti\\mapas via webhook",
        ]:
            result = pn.sanitize_line(line)
            if result:
                for pattern in FORBIDDEN:
                    self.assertIsNone(pattern.search(result), (line, result, pattern.pattern))

    def test_sanitize_keeps_user_text(self):
        self.assertEqual(pn.sanitize_line("Agora você vê o contador de dias de cada etapa."),
                         "Agora você vê o contador de dias de cada etapa.")
        cleaned = pn.sanitize_line("Solicitar Devolução: a obra pode excluir (devolucoes.can_delete) a solicitação.")
        self.assertNotIn("can_delete", cleaned)
        self.assertIn("excluir", cleaned)

    def test_payload_only_safe_content(self):
        impl = _impl("a" * 40, "Devoluções: exclusão pela obra em devolucoes.py", COMMIT_BODY,
                     ["ATLAS/atlas/blueprints/devolucao.py", "CONTEXTO_PROJETO.md"])
        impl.docs_diff = "== CONTEXTO_PROJETO.md ==\nservidor SRVTIRPA 10.0.0.1"
        cfg = pn.get_config()
        start, end = pn.period_for(cfg)
        selections = pn.select_implementations(cfg, start, end, "obra")
        self.assertEqual(len(selections), 1)
        payload = pn.build_payload(selections)
        values = [v for entry in payload for field in entry.values() for v in ([field] if isinstance(field, str) else field)]
        text = " | ".join(values)
        for pattern in FORBIDDEN:
            self.assertIsNone(pattern.search(text), (pattern.pattern, text))
        self.assertEqual(len(payload[0]["para_o_usuario"]), 2)  # linhas "Obra:" têm prioridade
        self.assertNotIn("detalhes", payload[0])  # com linhas Obra:, os tópicos técnicos nem vão
        self.assertIn("Dispositivos > Solicitar Devolução", payload[0]["telas"])
        system, user = pn.build_prompt(cfg, payload, start, end)
        self.assertIn("Nunca use emojis", system)
        self.assertNotIn("SRVTIRPA", system + user)

    def test_menu_path_and_common_files(self):
        # ">" entre espaços é caminho de menu (texto de usuário); grudado continua sendo código.
        line = "Sininho em cada dispositivo: quem liga recebe e-mail; conta em Configurações > Notificações > Avisos."
        self.assertEqual(pn.sanitize_line(line), line)
        self.assertIsNone(pn.sanitize_line("Agora retorna lista->dict quando a>b no cliente"))
        # Arquivos comuns (layout, scripts das tabelas) contam como "Todas as telas"; o tópico
        # que fala delas vem antes, mesmo sendo o último do commit.
        body = "\n".join(["- Após cada snapshot Microsoft, Copilot e Project espelham o contratado",
                          "- Botões \"Atualizar licenças agora\" e \"Sincronizar com Microsoft 365\"",
                          "- Lista: Setor no lugar de Status na ficha do contratado",
                          "- Licenças da Microsoft não geram pendência por vencimento",
                          "- Todas as tabelas: arrastar cabeçalho reorganiza colunas; botão escolhe as visíveis"])
        _impl("f" * 40, "Contratados e colunas reorganizáveis", body,
              ["ATLAS/atlas/blueprints/contratados.py", "ATLAS/atlas/static/adminlte/js/atlas-colunas.js",
               "ATLAS/atlas/templates/base.html"])
        cfg = pn.get_config()
        start, end = pn.period_for(cfg)
        selections = pn.select_implementations(cfg, start, end, "obra")
        self.assertEqual(len(selections), 1)
        payload = pn.build_payload(selections)[0]
        self.assertEqual(payload["telas"], ["Todas as telas (recursos comuns)"])
        self.assertTrue(payload["detalhes"][0].startswith("Todas as tabelas"))
        self.assertEqual(len(payload["detalhes"]), pn.MAX_TOPICS)

    def test_keywords_and_screens(self):
        cfg = pn.get_config()
        _impl("b" * 40, "Refatoração do cliente", "", ["ATLAS/atlas/blueprints/geral.py"])
        _impl("c" * 40, "Ajuste no faturamento", "", ["ATLAS/atlas/faturamento.py"])
        _impl("d" * 40, "Nova coluna em Geral", "", ["ATLAS/atlas/templates/geral.html"])
        start, end = pn.period_for(cfg)
        hashes = {s.implementation.hash[0] for s in pn.select_implementations(cfg, start, end, "obra")}
        self.assertEqual(hashes, {"d"})  # refatoração ignorada; faturamento não é tela de obra
        cfg.include_keywords = "faturamento"
        cfg.excluded_screens = json.dumps(["geral"])
        hashes = {s.implementation.hash[0] for s in pn.select_implementations(cfg, start, end, "obra")}
        self.assertEqual(hashes, {"c"})

    def test_period_and_already_published(self):
        cfg = pn.get_config()
        _impl("e" * 40, "Antiga", "Obra: algo antigo para a obra ver", deployed=datetime.utcnow() - timedelta(days=30))
        _impl("f" * 40, "Nova", "Obra: algo novo para a obra ver")
        start, end = pn.period_for(cfg)
        self.assertEqual([s.implementation.hash[0] for s in pn.select_implementations(cfg, start, end, "obra")], ["f"])
        db.session.add(PatchNoteEdition(audience="obra", status=PatchNoteEdition.STATUS_PUBLISHED, period_start=start,
                                        period_end=end, implementation_hashes=json.dumps(["f" * 40])))
        db.session.commit()
        self.assertEqual(pn.select_implementations(cfg, start, end, "obra"), [])


class EmojiAndFallbackTests(PatchNotesTestCase):
    def test_strip_emojis(self):
        self.assertEqual(pn.strip_emojis("Pronto 🎉 para usar ✅ :)"), "Pronto para usar")
        self.assertFalse(pn.has_emojis("Texto sem nada → seta comum"))
        self.assertTrue(pn.has_emojis("Oi 🚀"))

    def test_fallback_without_key(self):
        _impl("1" * 40, "Devoluções", COMMIT_BODY, ["ATLAS/atlas/blueprints/devolucao.py"])
        result = pn.generate_draft("obra", "tester")
        self.assertTrue(result.ok)
        edition = result.edition
        self.assertEqual(edition.origin, PatchNoteEdition.ORIGIN_FALLBACK)
        self.assertIn("modelo fixo", edition.warning)
        self.assertIsNone(edition.sent_payload)
        self.assertEqual(len(edition.items), 2)
        for item in edition.items:
            self.assertFalse(pn.has_emojis(item.title + item.body))

    def test_ai_response_is_cleaned_and_payload_stored(self):
        cfg = pn.get_config()
        cfg.api_key_encrypted = encrypt_secret("chave-falsa")
        db.session.commit()
        _impl("2" * 40, "Devoluções", COMMIT_BODY, ["ATLAS/atlas/blueprints/devolucao.py"])
        answer = {"titulo": "Semana de novidades 🎉", "introducao": "Olá! 😀",
                  "itens": [{"titulo": "Exclusão 🚀", "texto": "Agora dá. ✅", "tela": "Solicitar Devolução",
                             "imagem_sugerida": "tela de devolução"}]}
        response = mock.Mock(status_code=200)
        response.json.return_value = {"candidates": [{"content": {"parts": [{"text": json.dumps(answer)}]}}]}
        with mock.patch("atlas.patch_notes_ai.requests.post", return_value=response) as post:
            result = pn.generate_draft("obra", "tester")
        sent = post.call_args.kwargs
        self.assertEqual(sent["headers"]["x-goog-api-key"], "chave-falsa")
        self.assertNotIn("chave-falsa", post.call_args.args[0])  # chave nunca na URL
        self.assertEqual(sent["json"]["generationConfig"]["responseMimeType"], "application/json")
        edition = result.edition
        self.assertEqual(edition.origin, PatchNoteEdition.ORIGIN_AI)
        self.assertEqual(edition.title, "Semana de novidades")
        self.assertEqual(edition.items[0].title, "Exclusão")
        self.assertEqual(edition.items[0].image_hint, "[Imagem sugerida: tela de devolução]")
        self.assertIn("Agora você pode excluir", edition.sent_payload)
        self.assertNotIn("chave-falsa", edition.sent_payload)
        for pattern in FORBIDDEN[:8]:
            self.assertIsNone(pattern.search(json.loads(edition.sent_payload)["mensagem"]), pattern.pattern)

    def test_quota_falls_back(self):
        cfg = pn.get_config()
        cfg.api_key_encrypted = encrypt_secret("chave-falsa")
        db.session.commit()
        _impl("3" * 40, "Devoluções", COMMIT_BODY)
        response = mock.Mock(status_code=429)
        response.json.return_value = {"error": {"message": "quota"}}
        with mock.patch("atlas.patch_notes_ai.requests.post", return_value=response):
            result = pn.generate_draft("obra", "tester")
        self.assertEqual(result.edition.origin, PatchNoteEdition.ORIGIN_FALLBACK)
        self.assertIn("429", result.edition.warning)
        self.assertTrue(PatchNoteLog.query.filter_by(action="falha_ia").count())

    def test_regenerate_asks_before_replacing_edits(self):
        _impl("4" * 40, "Devoluções", COMMIT_BODY)
        first = pn.generate_draft("obra", "tester").edition
        first.edited = True
        db.session.commit()
        again = pn.generate_draft("obra", "tester")
        self.assertTrue(again.needs_confirm)
        replaced = pn.generate_draft("obra", "tester", replace_edited=True)
        self.assertTrue(replaced.ok)
        self.assertEqual(replaced.edition.id, first.id)
        self.assertFalse(replaced.edition.edited)


class ImportTests(PatchNotesTestCase):
    def test_import_is_idempotent(self):
        path = os.path.join(TMP, "CHANGELOG_PACOTE.json")
        data = {"pacote": "20261119-abc1234", "commits": [
            {"hash": "abc1234" + "0" * 33, "data": "2026-11-18T11:11:58-03:00", "autor": "X", "assunto": "A",
             "corpo": "Obra: algo", "arquivos": ["ATLAS/atlas/geral.py"]},
            {"hash": "def5678" + "0" * 33, "data": "2026-11-18T12:00:00-03:00", "autor": "X", "assunto": "B",
             "corpo": "", "arquivos": []},
        ], "documentacao": {"README.md": "+ linha"}}
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f)
        self.assertEqual(pn.import_changelog(path), (2, 0))
        self.assertEqual(pn.import_changelog(path), (0, 2))
        self.assertEqual(PatchNoteImplementation.query.count(), 2)
        impl = db.session.get(PatchNoteImplementation, "abc1234" + "0" * 33)
        self.assertEqual(impl.committed_at, datetime(2026, 11, 18, 14, 11, 58))  # gravado em UTC
        self.assertEqual(PatchNoteLog.query.filter_by(action="importacao").count(), 1)


class MarkdownTests(unittest.TestCase):
    def test_render_escapes_html(self):
        html = str(pn.render_markdown("**Oi** <script>alert(1)</script>\n- [x](javascript:alert(1))\n- [y](https://a.b)"))
        self.assertNotIn("<script>", html)
        self.assertNotIn('href="javascript', html)
        self.assertIn("<strong>Oi</strong>", html)
        self.assertIn('href="https://a.b"', html)


class AccessTests(PatchNotesTestCase):
    def test_obra_endpoints(self):
        self.assertIn("novidades.*", OBRA_ENDPOINTS)
        self.assertFalse(any(e.startswith("novidades_editor") for e in OBRA_ENDPOINTS))

    def test_disabled_hides_everything(self):
        # Descontinuadas: com NOVIDADES_ATIVAS desligado nada aparece nem roda; os dados ficam.
        admin = _user("admin9", admin=True)
        edition = PatchNoteEdition(audience="obra", status=PatchNoteEdition.STATUS_PUBLISHED, period_start=date.today(),
                                   period_end=date.today(), title="Edição", published_at=datetime.utcnow())
        db.session.add(edition)
        db.session.commit()
        app.config["NOVIDADES_ATIVAS"] = False
        try:
            self.assertFalse(pn.shows_megaphone(admin))
            self.assertEqual(pn.pending_drafts_count(admin), 0)
            self.assertEqual(pn.run_scheduled(datetime.now()), [])
            client = app.test_client()
            self.login(client, admin)
            for url in ["/novidades/", f"/novidades/edicao/{edition.id}", "/novidades/editor/",
                        "/registro/novidades", "/registro/novidades/exportar.csv"]:
                self.assertEqual(client.get(url).status_code, 404, url)
            self.assertEqual(client.post("/configuracoes/patch-notes", data={}).status_code, 404)
            for url in ["/configuracoes/", "/registro/", "/usuarios/novo"]:
                page = client.get(url)
                if page.status_code == 200:
                    html = page.get_data(as_text=True)
                    for marker in ("tab-patch-notes", "/novidades", "perm_patch_notes"):
                        self.assertNotIn(marker, html, (url, marker))
            self.assertIsNotNone(db.session.get(PatchNoteEdition, edition.id))
        finally:
            app.config["NOVIDADES_ATIVAS"] = True

    def test_permissions(self):
        obra = _user("obra1", perfil="obra", obras=["M.450"])
        sede = _user("sede1")
        editor = _user("editor1", editor=True)
        admin = _user("admin1", admin=True)
        self.assertIn("patch_notes", User.PERMISSIONS)
        self.assertEqual(User.PERMISSIONS["patch_notes"][0], "Editor")
        cases = [
            (obra, "/novidades/", 200), (obra, "/novidades/editor/", 302),
            (sede, "/novidades/editor/", 302), (editor, "/novidades/editor/", 200),
            (admin, "/novidades/editor/", 200), (editor, "/configuracoes/", 302),
            (admin, "/configuracoes/", 200),
        ]
        for user, url, status in cases:
            client = app.test_client()
            self.login(client, user)
            self.assertEqual(client.get(url).status_code, status, (user.username, url))
        client = app.test_client()
        self.login(client, editor)
        self.assertEqual(client.post("/configuracoes/patch-notes", data={}).status_code, 302)
        self.assertEqual(pn.get_config().updated_by, None)  # editor não altera a configuração

    def test_reads_tracking_and_report_visibility(self):
        obra = _user("obra2", perfil="obra", obras=["M.450"])
        _user("obra3", perfil="obra", email=False)
        editor = _user("editor2", editor=True)
        edition = PatchNoteEdition(audience="obra", status=PatchNoteEdition.STATUS_PUBLISHED, period_start=date.today(),
                                   period_end=date.today(), title="Edição", published_at=datetime.utcnow())
        db.session.add(edition)
        db.session.commit()
        client = app.test_client()
        self.login(client, obra)
        self.assertEqual(pn.unread_count(obra), 1)
        self.assertEqual(client.get("/novidades/").status_code, 200)
        self.assertEqual(pn.unread_count(obra), 0)
        read = PatchNoteRead.query.filter_by(user_id=obra.id).one()
        self.assertIsNone(read.read_at)
        client.post(f"/novidades/{edition.id}/lida")
        db.session.refresh(read)
        self.assertIsNotNone(read.read_at)
        report = pn.readers_report(edition)  # todos os ativos: obra2, obra3 e editor2
        self.assertEqual((report["audience_total"], report["opened"], report["read"]), (3, 1, 1))
        sede = _user("sede2")
        self.assertTrue(pn.shows_megaphone(sede))
        self.assertEqual(pn.unread_count(sede), 1)  # conteúdo focado na obra, mas a sede também lê
        sede_client = app.test_client()
        self.login(sede_client, sede)
        self.assertIn("Edição", sede_client.get("/novidades/").get_data(as_text=True))
        self.assertEqual(client.get(f"/novidades/editor/{edition.id}/leituras").status_code, 302)  # obra não vê
        editor_client = app.test_client()
        self.login(editor_client, editor)
        page = editor_client.get(f"/novidades/editor/{edition.id}/leituras")
        self.assertEqual(page.status_code, 200)
        self.assertIn("Não abriu", page.get_data(as_text=True))

    def test_publish_strips_emojis_and_blocks_teams_in_test_mode(self):
        _user("obra4", perfil="obra")
        _user("obra5", perfil="obra", email=False)
        editor = _user("editor3", editor=True)
        _impl("5" * 40, "Devoluções", COMMIT_BODY)
        edition = pn.generate_draft("obra", "tester").edition
        edition.title = "Título 🎉"
        db.session.commit()
        client = app.test_client()
        self.login(client, editor)
        page = client.get(f"/novidades/editor/{edition.id}").get_data(as_text=True)
        self.assertIn("Obra5", page)  # pop-up lista quem está sem e-mail
        response = client.post(f"/novidades/editor/{edition.id}/publicar")
        self.assertEqual(response.status_code, 302)
        db.session.refresh(edition)
        self.assertEqual(edition.status, PatchNoteEdition.STATUS_PUBLISHED)
        self.assertEqual(edition.title, "Título")
        self.assertEqual(edition.notice_status, "bloqueado")
        self.assertEqual(edition.notice_message, pn.TEST_MODE_TEAMS_MESSAGE)
        payload = pn.teams_payload(edition)
        self.assertEqual(sorted(payload["destinatarios"]), ["editor3@exemplo.test", "obra4@exemplo.test"])  # todos os ativos
        self.assertTrue(payload["url"].startswith("https://atlas.exemplo.test/novidades/"))
        self.assertEqual(set(payload), {"titulo", "periodo_inicio", "periodo_fim", "resumo", "url", "destinatarios"})
        # Publicado é imutável.
        client.post(f"/novidades/editor/{edition.id}/salvar", data={"title": "Outro"})
        db.session.refresh(edition)
        self.assertEqual(edition.title, "Título")
        # Despublicar: só administrador.
        client.post(f"/novidades/editor/{edition.id}/despublicar")
        db.session.refresh(edition)
        self.assertTrue(edition.is_published)


def tearDownModule():
    with app.app_context():
        db.session.remove()
        db.engine.dispose()
    shutil.rmtree(TMP, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
