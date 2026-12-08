"""Testes do rateio de armazenamento do Faturamento Microsoft (atlas/faturamento.py): diluição do que a
sede absorve e sites com centro de custo fixo.

Rodar (na pasta ATLAS):  venv\\Scripts\\python.exe -m unittest discover -s tests -v
Banco temporário; sites fictícios.
"""
import os
import sys
import tempfile
import unittest
from datetime import date, datetime

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

TMP = tempfile.mkdtemp(prefix="atlas-fat-")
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

from atlas import faturamento as fat  # noqa: E402
from atlas.extensions import db  # noqa: E402
from atlas.models import (  # noqa: E402
    LattineBilling, LattineBillingItem, LattineCostMerge, M365FixedSite, M365Snapshot, M365SnapshotEmployee,
    M365SnapshotSite, User,
)

COMP = "2026-11"
URL = "https://exemplo.sharepoint.com/sites/"


class ArmazenamentoTest(unittest.TestCase):
    def setUp(self):
        self.ctx = app.app_context()
        self.ctx.push()
        db.drop_all()
        db.create_all()
        user = User(username="admin.teste", first_name="Admin", last_name="Teste", is_admin=True, active=True,
                    perfil=User.PERFIL_SEDE, access_status=User.ACCESS_APPROVED)
        user.set_password("x")
        snap = M365Snapshot(collected_on=date(2026, 11, 30), taken_at=datetime(2026, 11, 30, 21), taken_by="teste",
                            source=M365Snapshot.SOURCE_SCHEDULED)
        db.session.add_all([user, snap])
        db.session.flush()
        for name, path, gb in (("Obra M.440", "ObraM.440", 500), ("Obra M.447", "ObraM.447", 300),
                               ("Obra M.450", "ObraM.450", 200), ("ORC - Orçamento", "orcamento", 1000)):
            db.session.add(M365SnapshotSite(snapshot_id=snap.id, name=name, url=URL + path, storage_bytes=gb * fat.GIB))
        db.session.add(M365SnapshotEmployee(snapshot_id=snap.id, email="a@exemplo.com", filial="0447"))
        self.billing = LattineBilling(competencia=COMP, snapshot_id=snap.id)
        self.billing.items = [LattineBillingItem(linha=1, secao="MENSAL", nome="OFFICE 365 EXTRA FILE STORAGE",
                                                 quantidade=1, valor=1000)]
        db.session.add(self.billing)
        db.session.commit()
        self.client = app.test_client()
        with self.client.session_transaction() as s:
            s.update(_user_id=str(user.id), _fresh=True, boot_id=app.config.get("BOOT_ID"))

    def tearDown(self):
        db.session.remove()
        self.ctx.pop()

    def custo(self):
        db.session.expire_all()
        result = fat.calculate(self.billing)
        self.result = result
        self.assertEqual(result.total_rateado, 1000)
        return {b.filial: b.armazenamento for b in result.branches if b.armazenamento}

    def absorver(self, origem, destino):
        db.session.add(LattineCostMerge(billing_id=self.billing.id, origem=origem, destino=destino, created_by="t"))
        db.session.commit()

    def fixar(self, site, cc):
        r = self.client.post(self.rota_sites(), data={"site": site, "cost_center": cc})
        self.assertEqual(r.status_code, 302)
        self.assertTrue(r.location.endswith("#m365-sites-fixos"), r.location)

    @staticmethod
    def rota_sites():
        with app.test_request_context():
            from flask import url_for
            return url_for("settings.add_m365_fixed_site")

    def test_regra_de_sempre(self):
        self.assertEqual(self.custo(), {"M.440": 500, "M.447": 300, "M.450": 200})

    def test_absorvido_pela_sede_e_diluido(self):
        self.absorver("M.440", "M.002")
        self.assertEqual(self.custo(), {"M.447": 600, "M.450": 400})
        self.assertFalse([w for w in self.result.warnings if "Aglomeração" in w])

    def test_absorvido_por_outra_obra_soma_nela(self):
        self.absorver("M.440", "M.450")
        self.assertEqual(self.custo(), {"M.447": 300, "M.450": 700})

    def test_todas_absorvidas_pela_sede_e_pendencia(self):
        for o in ("M.440", "M.447", "M.450"):
            self.absorver(o, "M.002")
        self.assertFalse(fat.calculate(self.billing).ok)

    def test_site_fixo_que_nao_e_de_obra(self):
        self.fixar("orc -  orcamento", "447")
        self.assertEqual(self.custo(), {"M.440": 250, "M.447": 650, "M.450": 100})

    def test_site_fixo_pelo_endereco_vale_antes_do_codigo(self):
        self.fixar(URL + "ObraM.440/", "M.450")
        self.assertEqual(self.custo(), {"M.447": 300, "M.450": 700})

    def test_site_fixo_na_sede_e_diluido(self):
        self.fixar("Obra M.440", "M.018")
        self.assertEqual(self.custo(), {"M.447": 600, "M.450": 400})

    def test_site_fixo_em_filial_absorvida_pela_sede(self):
        self.fixar("Obra M.440", "M.450")
        self.absorver("M.450", "M.002")
        self.assertEqual(self.custo(), {"M.447": 1000})

    def test_site_fixo_fora_do_snapshot_avisa_e_excluir(self):
        self.fixar("Não existe", "M.450")
        self.custo()
        self.assertTrue([w for w in self.result.warnings if "NAO EXISTE" in w])
        row = M365FixedSite.query.one()
        self.client.post(f"{self.rota_sites()}/{row.id}/excluir")
        self.assertEqual(M365FixedSite.query.count(), 0)

    def test_fechado_nao_muda(self):
        self.absorver("M.440", "M.002")
        self.client.post(f"/microsoft/faturamento/{COMP}/fechar")
        self.fixar("Obra M.447", "M.450")
        self.assertEqual(self.custo(), {"M.447": 600, "M.450": 400})
        self.client.post(f"/microsoft/faturamento/{COMP}/reabrir")
        self.assertEqual(self.custo(), {"M.450": 1000})

    def test_fechado_antes_da_regra_continua_na_antiga(self):
        self.absorver("M.440", "M.002")
        self.billing.status = LattineBilling.STATUS_CLOSED
        db.session.commit()
        self.assertEqual(self.custo(), {"M.002": 500, "M.447": 300, "M.450": 200})


if __name__ == "__main__":
    unittest.main()
