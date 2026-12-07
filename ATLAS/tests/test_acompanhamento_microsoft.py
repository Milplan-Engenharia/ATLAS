"""Testes de Acompanhamentos > Microsoft (atlas/acompanhamento_microsoft.py).

Rodar (na pasta ATLAS):  venv\\Scripts\\python.exe -m unittest discover -s tests -v
Banco temporário; Graph e Protheus simulados. Contas fictícias.
"""
import os
import sys
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

TMP = tempfile.mkdtemp(prefix="atlas-ms-")
os.environ["ATLAS_MODO_TESTE"] = "1"

from atlas import create_app  # noqa: E402
from atlas.config import Config  # noqa: E402


class TestConfig(Config):
    SQLALCHEMY_DATABASE_URI = "sqlite:///" + os.path.join(TMP, "test.db")
    ENCRYPTION_KEY_PATH = os.path.join(TMP, "secret.key")
    MAPAS_DIR = os.path.join(TMP, "mapas")
    TEST_MODE = True
    TESTING = True


app = create_app(TestConfig)

from atlas import acompanhamento_microsoft as A  # noqa: E402
from atlas import m365  # noqa: E402
from atlas.extensions import db  # noqa: E402
from atlas.faturamento import FaturamentoError  # noqa: E402
from atlas.models import (  # noqa: E402
    DataMigration, M365Account, M365AccountEvent as E, M365FixedAccount, M365Snapshot, M365SnapshotEmployee, M365SnapshotLicense,
    SyncState, User,
)
from atlas.sharepoint_client import SharePointError  # noqa: E402

F1, E3, KIOSK, STD, BS = ("M365_F1_COMM", "Office_365_E3_(no_Teams)", "EXCHANGEDESKLESS", "EXCHANGESTANDARD",
                          "MICROSOFT_365_BUSINESS_STANDARD_NO_TEAMS")
SKUS = (F1, E3, KIOSK, STD, BS, "FLOW_FREE")


class FakeGraph:
    def __init__(self, accounts, mailbox_error=False):
        self.accounts, self.mailbox_error = accounts, mailbox_error

    def skus(self):
        return [{"skuId": f"id-{s}", "skuPartNumber": s} for s in SKUS]

    def users(self):
        return [{"id": i, "displayName": f"{e.split('@')[0]} - Milplan Engª.", "mail": e, "userPrincipalName": e,
                 "accountEnabled": True, "assignedLicenses": [{"skuId": f"id-{s}"} for s in skus]}
                for i, e, skus in self.accounts]

    def _get_text(self, url):
        if self.mailbox_error:
            raise SharePointError("sem permissão")
        lines = ["User Principal Name,Is Deleted,Last Activity Date,Storage Used (Byte),Prohibit Send/Receive Quota (Byte)"]
        lines += [f"{e},False,2026-12-01,{A.GIB},{2 * A.GIB}" for _, e, _ in self.accounts]
        return "\n".join(lines)


def person(email, filial, admissao=date(2024, 1, 1), demissao=None):
    return {"email": email, "filial": filial, "admissao": admissao, "demissao": demissao}


class Base(unittest.TestCase):
    def setUp(self):
        self.ctx = app.app_context()
        self.ctx.push()
        for model in (M365Account, M365FixedAccount, E, M365SnapshotEmployee, M365SnapshotLicense, M365Snapshot, SyncState):
            model.query.delete()
        db.session.commit()
        m365.ensure_default_skus()

    def tearDown(self):
        db.session.rollback()
        self.ctx.pop()

    def sync(self, accounts, people, **kw):
        view = mock.Mock(side_effect=people) if isinstance(people, Exception) else mock.Mock(return_value=people)
        with mock.patch.object(A, "_graph_client", return_value=FakeGraph(accounts, **kw)), \
                mock.patch.object(A, "read_protheus_view", view):
            return A.sync_accounts("teste")

    def events(self):
        return [(e.kind, e.email.split("@")[0], e.filial_from, e.filial, e.skus) for e in E.query.order_by(E.id)]


class Regras(unittest.TestCase):
    def test_inconsistencia(self):
        for pair in ((E3, KIOSK), (E3, STD), (BS, STD), (BS, E3), (BS, KIOSK), (F1, KIOSK), (STD, KIOSK)):
            self.assertTrue(A.is_inconsistent(pair), pair)
            self.assertTrue(A.is_inconsistent(pair[::-1]), pair)
        for ok in ((), (F1,), (F1, E3), (F1, BS), (F1, STD), (KIOSK,), (E3, "FLOW_FREE")):
            self.assertFalse(A.is_inconsistent(ok), ok)

    def test_filial_e_situacao(self):
        by = A.employees_by_email([
            person("a@x", "0449", demissao=date(2026, 11, 1)), person("a@x", "0450"),
            person("b@x", "0440", demissao=date(2025, 1, 1)), person("b@x", "0448", demissao=date(2026, 1, 1)),
            person("c@x", "0449"), person("c@x", "0450")])
        self.assertEqual(A.branch_and_status({"a@x"}, by), ("M.450", "protheus", "Ativo"))
        self.assertEqual(A.branch_and_status({"a@x"}, by, on=date(2026, 10, 1))[0], "M.449")
        self.assertEqual(A.branch_and_status({"b@x"}, by), ("M.448", "protheus", "Desligado"))
        self.assertEqual(A.branch_and_status({"c@x"}, by, current="M.449")[0], "M.449")
        self.assertEqual(A.branch_and_status({"suprimentos.m446@x"}, by), ("M.446", "email", "Sem cadastro"))
        self.assertEqual(A.branch_and_status({"sala@x"}, by), (None, None, "Sem cadastro"))


class Leitura(Base):
    def test_primeira_leitura_sem_ocorrencias_e_repeticao(self):
        accounts = [("1", "ana@milplan.com.br", [F1]), ("9", "fora_gmail.com#EXT#@milplan.com.br", [])]
        people = [person("ana@milplan.com.br", "0449")]
        self.assertEqual(self.sync(accounts, people).accounts, 1)
        self.sync(accounts, people)
        self.assertEqual(self.events(), [])
        acc = M365Account.query.one()
        self.assertEqual((acc.quota_gb, acc.used_pct, acc.last_activity, acc.filial, acc.situacao),
                         (2.0, 50.0, date(2026, 12, 1), "M.449", "Ativo"))

    def test_alteracoes(self):
        ana, bia, leo = "ana@milplan.com.br", "bia@milplan.com.br", "leo@milplan.com.br"
        self.sync([("1", ana, [KIOSK]), ("2", bia, [F1, E3])], [person(ana, "0449"), person(bia, "0002")])
        self.sync([("1", ana, [F1]), ("3", leo, [F1])],
                  [person(ana, "0449", demissao=date(2026, 12, 1)), person(ana, "0450"), person(leo, "0451")])
        self.assertEqual(self.events(), [
            (E.TRANSFERENCIA, "ana", "M.449", "M.450", None),
            (E.LICENCA_INCLUIDA, "ana", None, "M.450", F1),
            (E.LICENCA_REMOVIDA, "ana", None, "M.450", KIOSK),
            (E.CONTA_INCLUIDA, "leo", None, "M.451", None),
            (E.LICENCA_INCLUIDA, "leo", None, "M.451", F1),
            (E.CONTA_EXCLUIDA, "bia", None, "M.002", f"{F1};{E3}"),
        ])
        self.assertEqual(M365Account.query.count(), 2)

    def test_fontes_fora_do_ar_mantem_dados(self):
        accounts = [("1", "ana@milplan.com.br", [F1])]
        self.sync(accounts, [person("ana@milplan.com.br", "0449")])
        result = self.sync(accounts, FaturamentoError("fora"), mailbox_error=True)
        self.assertEqual(len(result.warnings), 2)
        acc = M365Account.query.one()
        self.assertEqual((acc.filial, acc.situacao, acc.quota_gb), ("M.449", "Ativo", 2.0))
        # Saiu da view: fica a última filial; voltou em outra: transferência.
        self.sync(accounts, [person("outro@milplan.com.br", "0002")])
        self.assertEqual((acc.filial, acc.situacao), ("M.449", "Sem cadastro"))
        self.sync(accounts, [person("ana@milplan.com.br", "0450")])
        self.assertEqual(self.events(), [(E.TRANSFERENCIA, "ana", "M.449", "M.450", None)])

    def test_graph_vazio_nao_exclui_ninguem(self):
        self.sync([("1", "ana@milplan.com.br", [F1])], [])
        with self.assertRaises(A.MicrosoftPanelError):
            self.sync([], [])
        self.assertEqual(M365Account.query.count(), 1)


class Importacao(Base):
    def test_historico_do_power_bi(self):
        contas, auditoria = Path(TMP, "contas.csv"), Path(TMP, "auditoria.csv")
        contas.write_text("DisplayName;UserPrincipalName;Mail;AccountEnabled;Licenses;MailboxUsedGB;MailboxQuotaGB;MailboxUsedPct;LastActivityDate\n"
                          "Ana - Milplan Engª.;ana@milplan.com.br;ana@milplan.com.br;True;M365_F1_COMM;0,68;2,00;33,9;2026-12-05\n",
                          encoding="utf-8-sig")
        auditoria.write_text("DataOcorrencia;TipoOcorrencia;Nome;Email;Licenca\n"
                             "10/08/2026 15:39;Conta excluida;Velho;velho@milplan.com.br;\n"
                             "11/11/2026 09:00:00;Licenca removida;Bia;bia@milplan.com.br;EXCHANGEDESKLESS\n"
                             "12/11/2026 09:00:00;Conta excluida;Bia;bia@milplan.com.br;\n",
                             encoding="utf-8-sig")
        snap = M365Snapshot(taken_at=datetime(2026, 11, 10, 21), taken_by="t", collected_on=date(2026, 11, 10))
        db.session.add(snap)
        db.session.flush()
        for sku in (F1, KIOSK):
            db.session.add(M365SnapshotLicense(snapshot_id=snap.id, user_id="2", mail="bia@milplan.com.br",
                                               upn="bia@milplan.com.br", sku=sku))
        db.session.add(M365SnapshotEmployee(snapshot_id=snap.id, filial="0449", email="bia@milplan.com.br",
                                            admissao=date(2024, 1, 1)))
        A.import_history(auditoria, contas)
        db.session.commit()
        self.assertEqual(self.events(), [
            (E.CONTA_EXCLUIDA, "velho", None, None, None),  # antes dos snapshots: não há como saber
            (E.LICENCA_REMOVIDA, "bia", None, "M.449", KIOSK),
            (E.CONTA_EXCLUIDA, "bia", None, "M.449", F1),
        ])
        # A primeira leitura compara com o estado importado (casado pelo UPN).
        self.sync([("1", "ana@milplan.com.br", [F1, E3])], [person("ana@milplan.com.br", "0450")])
        self.assertEqual(self.events()[-1], (E.LICENCA_INCLUIDA, "ana", None, "M.450", E3))
        self.assertEqual(M365Account.query.one().user_id, "1")

    def test_migracao_registrada(self):
        self.assertIsNotNone(db.session.get(DataMigration, "m365_contas_historico_2026_12"))


class Tela(Base):
    def test_painel(self):
        self.sync([("1", "ana@milplan.com.br", [F1, KIOSK, "FLOW_FREE"])], [person("ana@milplan.com.br", "0449")])
        self.sync([("1", "ana@milplan.com.br", [F1, KIOSK])], [person("ana@milplan.com.br", "0450")])
        panel = A.build_panel()
        conta = panel["contas"][0]
        self.assertEqual((conta["n"], conta["f"], conta["x"], len(conta["l"])), ("ana", "M.450", True, 2))
        # Licença gratuita não aparece no histórico; a transferência, sim.
        self.assertEqual([(h["t"], h["de"], h["f"], h["k"]) for h in panel["historico"]],
                         [(E.TRANSFERENCIA, "M.449", "M.450", conta["k"])])

    def test_email_com_centro_de_custo_fixo(self):
        ana, sala = "ana@milplan.com.br", "sala@milplan.com.br"
        self.sync([("1", ana, [F1]), ("2", sala, [F1])], [person(ana, "0449")])
        self.sync([("1", ana, [E3]), ("2", sala, [E3])], [person(ana, "0450")])
        db.session.add_all([M365FixedAccount(email=ana, cost_center="M.002"), M365FixedAccount(email=sala, cost_center="M.447")])
        db.session.commit()
        panel = A.build_panel()
        self.assertEqual({c["e"]: (c["f"], c["fx"]) for c in panel["contas"]}, {ana: ("M.002", True), sala: ("M.447", True)})
        for h in panel["historico"]:
            expected = ("M.449", "M.450") if h["t"] == E.TRANSFERENCIA else ("", "M.002" if h["e"] == ana else "M.447")
            self.assertEqual((h["de"], h["f"]), expected, h)
        # Nova leitura não vira transferência; sem a configuração, volta a filial do Protheus.
        self.assertEqual(self.sync([("1", ana, [E3]), ("2", sala, [E3])], [person(ana, "0450")]).events, 0)
        M365FixedAccount.query.delete()
        db.session.commit()
        self.assertEqual({c["e"]: (c["f"], c["fx"]) for c in A.build_panel()["contas"]}, {ana: ("M.450", False), sala: ("", False)})

    def test_filtro_de_inconsistencias_so_com_inconsistencia(self):
        user = User.query.filter_by(username="admin").first()
        if user is None:
            user = User(username="admin", is_admin=True)
            user.set_password("teste12345")
            db.session.add(user)
            db.session.commit()
        client = app.test_client()
        with client.session_transaction() as session:
            session["_user_id"], session["_fresh"], session["boot_id"] = str(user.id), True, app.config["BOOT_ID"]

        def page():
            response = client.get("/acompanhamento/microsoft/")
            self.assertEqual(response.status_code, 200)
            return response.get_data(as_text=True)

        people = [person("ana@milplan.com.br", "0449")]
        self.sync([("1", "ana@milplan.com.br", [F1, E3])], people)
        self.assertNotIn('id="fb-x-1"', page())
        self.sync([("1", "ana@milplan.com.br", [F1, KIOSK])], people)
        self.assertIn('id="fb-x-1"', page())

    def test_perfil_obra_barrado(self):
        from atlas.obras import OBRA_ENDPOINTS, OBRA_MODULES

        self.assertNotIn("acompanhamento_microsoft", OBRA_MODULES)
        self.assertNotIn("acompanhamento_microsoft.*", OBRA_ENDPOINTS)
        self.assertEqual(app.test_client().get("/acompanhamento/microsoft/").status_code, 302)


if __name__ == "__main__":
    unittest.main()
