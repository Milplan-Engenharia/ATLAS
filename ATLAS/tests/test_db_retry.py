"""Banco ocupado ("database is locked"): o snapshot do faturamento e a leitura das licenças tentam de novo
(atlas/db_retry.py) antes de desistir.

Rodar (na pasta ATLAS):  venv\\Scripts\\python.exe -m unittest discover -s tests -v
Banco temporário; a espera de cada tentativa cai para 1 s para o teste ser rápido. Outra conexão segura
o banco (BEGIN IMMEDIATE), como uma rotina gravando ao mesmo tempo.
"""
import logging
import os
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

TMP = tempfile.mkdtemp(prefix="atlas-lock-")
DB = os.path.join(TMP, "test.db")
os.environ["ATLAS_MODO_TESTE"] = "1"

from atlas import create_app  # noqa: E402
from atlas.config import Config  # noqa: E402


class TestConfig(Config):
    SQLALCHEMY_DATABASE_URI = "sqlite:///" + DB
    SQLALCHEMY_ENGINE_OPTIONS = {"connect_args": {"timeout": 1}}
    DB_LOCK_LOG = os.path.join(TMP, "banco_ocupado.log")
    ENCRYPTION_KEY_PATH = os.path.join(TMP, "secret.key")
    MAPAS_DIR = os.path.join(TMP, "mapas")
    TEST_MODE = True
    TESTING = True


app = create_app(TestConfig)

from sqlalchemy.exc import OperationalError  # noqa: E402

from atlas import db_atividade, db_retry, faturamento as fat, m365  # noqa: E402
from atlas.extensions import db  # noqa: E402
from atlas.models import M365Snapshot, M365SnapshotSite, M365Sku  # noqa: E402

logging.getLogger("atlas.db_retry").setLevel(logging.CRITICAL)


class FakeClient:
    def subscribed_skus(self):
        return [{"sku": "M365_F1_COMM", "total": 10, "consumed": 7}]


class LockTest(unittest.TestCase):
    def setUp(self):
        self.ctx = app.app_context()
        self.ctx.push()
        self.assertEqual(app.config["SQLALCHEMY_ENGINE_OPTIONS"]["connect_args"]["timeout"], 1)
        self.assertEqual(Config.SQLALCHEMY_ENGINE_OPTIONS["connect_args"]["timeout"], 30)
        self.assertEqual(db_retry.ATTEMPTS, 5)
        db.session.remove()

    def tearDown(self):
        db.session.remove()
        self.ctx.pop()

    def lock(self, seconds=None):
        """Segura a gravação do banco; solta depois de `seconds` (None: até o fim do teste)."""
        other = sqlite3.connect(DB, timeout=0, check_same_thread=False)
        other.execute("BEGIN IMMEDIATE")
        if seconds is None:
            self.addCleanup(lambda: (other.rollback(), other.close()))
        else:
            threading.Timer(seconds, lambda: (other.rollback(), other.close())).start()

    def save(self):
        return fat._save_snapshot("teste", M365Snapshot.SOURCE_GRAPH, None, None, [], [],
                                  [{"site_id": "1", "url": "https://x/sites/ObraM.440", "name": "Obra M.440",
                                    "storage_bytes": 1, "is_deleted": False, "template": None}], [], "view", None)

    def test_snapshot_grava_quando_o_banco_libera(self):
        before = M365Snapshot.query.count()
        self.lock(2.5)
        start = time.monotonic()
        snap = self.save()
        self.assertGreater(time.monotonic() - start, 2)
        self.assertEqual(M365Snapshot.query.count(), before + 1)
        self.assertEqual(M365SnapshotSite.query.filter_by(snapshot_id=snap.id).count(), 1)

    def test_snapshot_desiste_depois_de_5_tentativas(self):
        before = M365Snapshot.query.count()
        self.lock()
        start = time.monotonic()
        with self.assertRaises(OperationalError):
            self.save()
        self.assertGreaterEqual(time.monotonic() - start, 4.5)  # 5 tentativas de 1 s
        db.session.rollback()
        self.assertEqual(M365Snapshot.query.count(), before)

    def test_leitura_das_licencas_tenta_de_novo(self):
        m365.get_config()
        db.session.commit()
        self.lock(2.5)
        with mock.patch.object(m365, "client_for", return_value=FakeClient()):
            result = m365.refresh()
        self.assertFalse(result.error)
        self.assertEqual(M365Sku.query.filter_by(sku="M365_F1_COMM").one().total, 10)

    def test_widget_desiste_sem_erro_e_com_mensagem_clara(self):
        m365.get_config()
        db.session.commit()
        self.lock()
        start = time.monotonic()
        with mock.patch.object(m365, "client_for", return_value=FakeClient()), \
                mock.patch.object(m365, "is_test_mode", return_value=False):
            m365.ensure_fresh(max_age_seconds=0)  # o widget não recebe exceção
        self.assertGreaterEqual(time.monotonic() - start, 4.5)

    def test_mensagem_do_banco_ocupado(self):
        locked = OperationalError("UPDATE", {}, sqlite3.OperationalError("database is locked"))
        with mock.patch.object(m365, "refresh", side_effect=locked), \
                mock.patch.object(m365, "is_test_mode", return_value=False):
            m365.ensure_fresh(max_age_seconds=0)
        db.session.remove()
        self.assertIn("ocupado por outra gravação em 5 tentativas", m365.get_config().last_error)

    def test_log_diz_quem_segurava_o_banco(self):
        """Uma tarefa do ATLAS grava (e demora) enquanto a leitura das licenças tenta gravar."""
        m365.get_config()
        db.session.commit()
        holding, release = threading.Event(), threading.Event()

        def tarefa():
            with app.app_context():
                db_atividade.set_thread_label("Tarefa de teste do EMC")
                db.session.add(M365Sku(sku="SEGURA_O_BANCO", display_name=""))
                db.session.flush()  # primeiro INSERT: o SQLite trava a gravação aqui
                holding.set()
                release.wait(10)
                db.session.commit()
                db_atividade.set_thread_label(None)

        worker = threading.Thread(target=tarefa)
        worker.start()
        self.assertTrue(holding.wait(5))
        threading.Timer(2.5, release.set).start()
        db_atividade.set_thread_label("GET /tela/de/teste (luis)")
        try:
            with mock.patch.object(m365, "client_for", return_value=FakeClient()):
                result = m365.refresh()
        finally:
            db_atividade.set_thread_label(None)
        worker.join()
        self.assertFalse(result.error)
        for h in db_atividade.log.handlers:
            h.flush()
        with open(TestConfig.DB_LOCK_LOG, encoding="utf-8") as f:
            text = f.read()
        line = next(l for l in text.splitlines() if "Tentou gravar: " in l and "/tela/de/teste" in l)
        self.assertIn("Em andamento: ", line)
        self.assertIn("Tarefa de teste do EMC gravando m365_skus desde", line)
        self.assertIn("Leitura das licenças do Microsoft 365: banco ocupado (tentativa 1 de 5)", text)
        # Terminada a gravação, a anotação some.
        self.assertEqual([n for n in os.listdir(os.path.join(TMP, "db_atividade")) if n.endswith(".json")], [])
        print("\n" + text)

if __name__ == "__main__":
    unittest.main()
