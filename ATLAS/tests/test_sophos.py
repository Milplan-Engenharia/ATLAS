"""Testes do Endpoint de Segurança (Sophos): atlas/sophos.py, atlas/sophos_client.py, atlas/mac_address.py.

Rodar (na pasta ATLAS):  venv\\Scripts\\python.exe -m unittest discover -s tests -v
Banco temporário; nenhuma chamada real à API do Sophos. Máquinas fictícias.
"""
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from unittest import mock

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

TMP = tempfile.mkdtemp(prefix="atlas-sophos-")
os.environ["ATLAS_MODO_TESTE"] = "1"

from atlas import create_app  # noqa: E402
from atlas.config import Config  # noqa: E402


class TestConfig(Config):
    SQLALCHEMY_DATABASE_URI = "sqlite:///" + os.path.join(TMP, "test.db")
    ENCRYPTION_KEY_PATH = os.path.join(TMP, "secret.key")
    MAPAS_DIR = os.path.join(TMP, "mapas")
    TEST_MODE = True
    TESTING = True
    WTF_CSRF_ENABLED = False


app = create_app(TestConfig)


def _forget_cached_user():
    from flask import g

    g.pop("_login_user", None)


app.before_request_funcs.setdefault(None, []).insert(0, _forget_cached_user)

from atlas import sophos as S  # noqa: E402
from atlas.extensions import db  # noqa: E402
from atlas.mac_address import is_virtual_mac, macs_from, normalize_mac  # noqa: E402
from atlas.models import (  # noqa: E402
    Device, EasyInventoryComputer, EmcContractBranch, EmcContractItem, InconformityReportBranch, SophosEndpoint,
    AuditLog, SophosStatusPeriod, SophosSyncLog, SyncState, User,
)
from atlas.sophos_client import SophosApiError, SophosClient  # noqa: E402

MAC_A, MAC_B, MAC_C = "10:20:30:40:50:01", "10:20:30:40:50:02", "10:20:30:40:50:03"
DOCK = "10:20:30:40:50:99"  # dock station: aparece em duas máquinas


def endpoint(eid, hostname, macs=(), **extra):
    item = {"id": eid, "type": "computer", "hostname": hostname, "macAddresses": list(macs),
            "health": {"overall": "good", "threats": {"status": "good"},
                       "services": {"status": "good", "serviceDetails": [{"name": "Sophos MCS Agent", "status": "running"}]}},
            "tamperProtectionEnabled": True, "lastSeenAt": datetime.utcnow().isoformat() + "Z",
            "assignedProducts": [{"code": "coreAgent", "version": "2026.2.1", "status": "installed"}],
            "group": {"id": "g1", "name": "Obras"}}
    item.update(extra)
    return item


class SophosTests(unittest.TestCase):
    def setUp(self):
        self.ctx = app.app_context()
        self.ctx.push()
        for model in (SophosEndpoint, SophosStatusPeriod, SophosSyncLog, EasyInventoryComputer, Device, SyncState,
                      EmcContractItem, EmcContractBranch, InconformityReportBranch, AuditLog):
            model.query.delete()
        db.session.commit()
        cfg = S.get_config()
        cfg.stale_days, cfg.report_days = 15, 15
        # Máquinas do Absolute (agente ativo) e seus computadores no Easy Inventory.
        for i, (name, serial) in enumerate((("NB-OBRA-01", "SER001"), ("NB-OBRA-02", "SER002"), ("DT-SEDE-03", "SER003"),
                                            ("NB-SEM-EI", "SER004"), ("NB-SEM-NADA", "SER005")), start=1):
            db.session.add(Device(device_uid=f"uid{i}", device_name=name, serial_number=serial, agent_status="A"))
        db.session.add(EasyInventoryComputer(id=1, serial_number="SER001", host_name="NB-OBRA-01", device_uid="uid1",
                                             macs=f"{MAC_A},{DOCK}"))
        db.session.add(EasyInventoryComputer(id=2, serial_number="SER002", host_name="NB-OBRA-02", device_uid="uid2",
                                             macs=f"{MAC_B},{DOCK}"))
        db.session.add(EasyInventoryComputer(id=3, serial_number="SER003", host_name="DT-SEDE-03", device_uid="uid3",
                                             macs=MAC_C))
        db.session.commit()

    def tearDown(self):
        db.session.rollback()
        self.ctx.pop()

    # --- MAC ---------------------------------------------------------------------------

    def test_mac_helpers(self):
        self.assertEqual(normalize_mac("aa-bb-cc-dd-ee-ff"), "AA:BB:CC:DD:EE:FF")
        self.assertIsNone(normalize_mac("00:00:00:00:00:00"))
        self.assertIsNone(normalize_mac("xyz"))
        self.assertTrue(is_virtual_mac("00:15:5D:01:02:03"))  # Hyper-V
        self.assertTrue(is_virtual_mac("02:11:22:33:44:55"))  # administrado localmente
        self.assertFalse(is_virtual_mac(MAC_A))
        record = {"host": "X", "mac": "10-20-30-40-50-01", "adapters": [{"name": "Wi-Fi", "mac": "10:20:30:40:50:02"},
                                                                        {"mac": "10:20:30:40:50:01"}]}
        self.assertEqual(macs_from(record), [MAC_A, MAC_B])

    # --- ligação ------------------------------------------------------------------------

    def test_link_by_mac_ignores_shared_and_virtual(self):
        eps = [
            endpoint("e1", "OUTRO-NOME-01", [MAC_A, DOCK]),  # MAC próprio + dock compartilhado
            endpoint("e2", "nb-obra-02", [DOCK, "00:15:5D:00:00:01"]),  # só dock e Hyper-V: cai para o nome
            endpoint("e3", "QUALQUER", ["00:15:5D:00:00:02"]),  # só virtual e nome desconhecido: sem ligação
            endpoint("e4", "DT-SEDE-03", [MAC_C]),
        ]
        result = S.link_endpoints(eps)
        self.assertEqual(result.by_endpoint["e1"], ("uid1", SophosEndpoint.LINK_MAC))
        self.assertEqual(result.by_endpoint["e2"], ("uid2", SophosEndpoint.LINK_HOSTNAME))
        self.assertNotIn("e3", result.by_endpoint)
        self.assertEqual(result.by_endpoint["e4"], ("uid3", SophosEndpoint.LINK_MAC))
        self.assertIn(DOCK, result.ignored_macs)

    def test_link_by_serial_on_mac(self):
        result = S.link_endpoints([endpoint("m1", "MacBook", [], serialNumber="SER004")])
        self.assertEqual(result.by_endpoint["m1"], ("uid4", SophosEndpoint.LINK_SERIAL))

    def test_ambiguous_hostname_not_linked(self):
        db.session.add(Device(device_uid="uid9", device_name="NB-OBRA-01", serial_number="SER009", agent_status="A"))
        db.session.commit()
        result = S.link_endpoints([endpoint("e1", "NB-OBRA-01", [])])
        self.assertNotIn("e1", result.by_endpoint)

    # --- sincronização e situações -------------------------------------------------------

    def _sync(self, eps, policies=None):
        with mock.patch.object(S, "fixture_endpoints", return_value=eps), \
                mock.patch.object(S, "FIXTURE_POLICIES", policies or []):
            return S.sync("teste")

    def test_situations(self):
        old = (datetime.utcnow() - timedelta(days=20)).isoformat() + "Z"
        log = self._sync([
            endpoint("e1", "NB-OBRA-01", [MAC_A]),
            endpoint("e2", "NB-OBRA-02", [MAC_B], tamperProtectionEnabled=False, lastSeenAt=old,
                     health={"overall": "bad", "threats": {"status": "good"},
                             "services": {"status": "bad", "serviceDetails": [{"name": "Sophos MCS Agent", "status": "stopped"}]}}),
            endpoint("e9", "SO-NO-SOPHOS", ["10:20:30:40:50:77"]),
        ])
        self.assertEqual(log.status, "ok", log.message)
        self.assertTrue(log.test_mode)
        self.assertEqual((log.endpoints, log.linked), (3, 2))
        current = S.situations()
        self.assertEqual(current["uid1"].situacao, S.SITUACAO_PROTEGIDA)
        self.assertEqual(current["uid2"].situacao, S.SITUACAO_PROBLEMA)
        self.assertEqual(set(current["uid2"].motivos),
                         {S.MOTIVO_SAUDE, S.MOTIVO_SERVICO, S.MOTIVO_ADULTERACAO, S.MOTIVO_SEM_COMUNICAR})
        self.assertEqual(current["uid2"].days_unseen, 20)
        self.assertEqual(current["uid3"].situacao, S.SITUACAO_SEM_SOPHOS)
        self.assertEqual(current["uid4"].situacao, S.SITUACAO_SEM_INVENTARIO)
        self.assertEqual(S.nonconforming_count(), 2)

    def test_empty_response_keeps_cache(self):
        self._sync([endpoint("e1", "NB-OBRA-01", [MAC_A])])
        log = self._sync([])
        self.assertEqual(log.status, "erro")
        self.assertEqual(SophosEndpoint.query.count(), 1)

    def test_history_and_since(self):
        self._sync([endpoint("e1", "NB-OBRA-01", [MAC_A])])
        first = S.since_by_device(S.situations())
        self.assertIn("uid3", first)
        # Dias depois a uid1 perde o Sophos: período de "Protegida" fecha e abre "Sem Sophos".
        self._sync([endpoint("e3", "DT-SEDE-03", [MAC_C])])
        periods = SophosStatusPeriod.query.filter_by(device_uid="uid1").order_by(SophosStatusPeriod.id).all()
        self.assertEqual([p.situacao for p in periods], [S.SITUACAO_PROTEGIDA, S.SITUACAO_SEM_SOPHOS])
        self.assertIsNotNone(periods[0].ended_at)
        self.assertIsNone(periods[1].ended_at)
        # uid2 continua Sem Sophos: o "desde" não muda.
        self.assertEqual(S.since_by_device(S.situations())["uid2"], first["uid2"])

    def test_policies_for_endpoint(self):
        policies = [{"id": "b", "name": "Base Policy", "type": "threat-protection", "appliesTo": {}},
                    {"id": "p1", "name": "Obras", "type": "threat-protection", "priority": 2,
                     "appliesTo": {"endpointGroups": ["g1"]}},
                    {"id": "p2", "name": "Web - Sede", "type": "web-control", "appliesTo": {"userGroups": ["outro"]}}]
        result = S.policies_for(endpoint("e1", "X"), policies)
        self.assertEqual(result, [{"name": "Obras", "type": "threat-protection", "base": False}])

    def test_inconformity_report_waits_deadline(self):
        from atlas import inconformidades as I

        db.session.add(EmcContractBranch(numero_contrato="C1", filial="M.450"))
        db.session.add(EmcContractItem(serie="SER003", serial_key="SER003", numero_contrato="C1", imobilizado="123"))
        db.session.commit()
        self._sync([endpoint("e1", "NB-OBRA-01", [MAC_A])])
        self.assertNotIn("sophos", I.collect(["sophos"]).get("M.450", {}))
        # 16 dias depois ainda Sem Sophos: entra no relatório.
        for p in SophosStatusPeriod.query.all():
            p.started_at -= timedelta(days=16)
        db.session.commit()
        rows = I.collect(["sophos"])["M.450"]["sophos"]
        self.assertEqual(len(rows), 1)
        self.assertIn("Sem Sophos", rows[0].detail)

    # --- cliente -------------------------------------------------------------------------

    def test_client_blocks_writes(self):
        client = SophosClient("id", "secret")
        with self.assertRaises(SophosApiError):
            client._request("https://api.example/endpoint/v1/policies/x", method="PATCH")

    def test_client_paginates_and_retries_429(self):
        def response(status, body=None, headers=None):
            r = mock.Mock(status_code=status, headers=headers or {})
            r.json.return_value = body or {}
            return r

        token = response(200, {"access_token": "tok", "expires_in": 3600})
        pages = [
            response(200, {"id": "tenant1", "idType": "tenant", "apiHosts": {"dataRegion": "https://api-eu01.central.sophos.com"}}),
            response(429, headers={"Retry-After": "1"}),
            response(200, {"items": [{"id": "a"}], "pages": {"nextKey": "k2"}}),
            response(200, {"items": [{"id": "b"}], "pages": {}}),
        ]
        sleeps = []
        with mock.patch("atlas.sophos_client.requests.post", return_value=token), \
                mock.patch("atlas.sophos_client.requests.get", side_effect=pages) as get:
            client = SophosClient("id", "secret", sleep=sleeps.append)
            items = client.list_endpoints()
        self.assertEqual([i["id"] for i in items], ["a", "b"])
        self.assertEqual(sleeps, [1.0])
        self.assertEqual(get.call_args_list[-1].kwargs["params"]["pageFromKey"], "k2")
        self.assertEqual(get.call_args_list[-1].kwargs["headers"]["X-Tenant-ID"], "tenant1")

    # --- tela ----------------------------------------------------------------------------

    def test_last_action_any_module_success_only(self):
        from atlas.block_actions import last_action_label, latest_audit_by_device

        now = datetime.utcnow()
        db.session.add(AuditLog(module="modulo4", action="freeze", device_uid="uid1", performed_by="ana", status="success",
                                created_at=now - timedelta(hours=2)))
        # Falha posterior em outro módulo: não muda a máquina, então não vira a "última ação".
        db.session.add(AuditLog(module="sophos", action="remove-freeze", device_uid="uid1", performed_by="bia",
                                status="failed", created_at=now - timedelta(hours=1)))
        db.session.add(AuditLog(module="modulo1", action="freeze", device_uid="uid2", performed_by="ana", status="success",
                                created_at=now - timedelta(hours=3)))
        db.session.add(AuditLog(module="sophos", action="remove-freeze", device_uid="uid2", performed_by="caio",
                                status="success", created_at=now - timedelta(hours=1)))
        db.session.commit()
        latest = latest_audit_by_device()
        self.assertEqual((latest["uid1"].module, last_action_label(latest["uid1"])), ("modulo4", "Bloqueio"))
        self.assertEqual((latest["uid2"].performed_by, last_action_label(latest["uid2"])), ("caio", "Desbloqueio"))
        self.assertNotIn("uid3", latest)

    def test_screen_and_csv(self):
        self._sync([endpoint("e1", "NB-OBRA-01", [MAC_A])])
        # Só NB-SEM-NADA (SER005) fica fora da EMC.
        for serial in ("SER001", "SER002", "SER003", "SER004"):
            db.session.add(EmcContractItem(serie="XX" + serial, serial_key=serial[-8:], numero_contrato="C1"))
        db.session.add(AuditLog(module="modulo4", action="freeze", device_uid="uid3", performed_by="ana.analista",
                                status="success"))
        db.session.commit()
        user = User.query.filter_by(username="sophos-admin").first()
        if user is None:
            user = User(username="sophos-admin", is_admin=True)
            user.set_password("x")
            db.session.add(user)
            db.session.commit()
        client = app.test_client()
        with client.session_transaction() as sess:
            sess["_user_id"] = str(user.id)
            sess["_fresh"] = True
            sess["boot_id"] = app.config["BOOT_ID"]
            sess.permanent = True
        page = client.get("/sophos/?visao=todos")
        self.assertEqual(page.status_code, 200, page.data[:500])
        html = page.get_data(as_text=True)
        self.assertIn("NB-OBRA-01", html)
        self.assertIn("Sem Sophos", html)
        self.assertIn("Sem contrato EMC", html)
        self.assertNotIn("<th>Desde</th>", html)
        self.assertNotIn("Produtos", html)
        self.assertNotIn("f_device_name", html)
        filtros = html[html.index("atlas-filterbar"):]
        self.assertLess(filtros.index("Patrimônio"), filtros.index("Número de série"))
        self.assertLess(filtros.index("Número de série"), filtros.index("Usuário"))
        self.assertLess(filtros.index("Usuário"), filtros.index("Filial / Obra"))
        # Última ação feita em outro módulo aparece aqui, com quem fez e o módulo nos detalhes.
        self.assertIn("ana.analista", html)
        self.assertIn("Bloqueada por", html)
        sem_emc = client.get("/sophos/?visao=todos&f_situacao=Sem+contrato+EMC").get_data(as_text=True)
        self.assertIn("NB-SEM-NADA", sem_emc)
        self.assertNotIn("DT-SEDE-03", sem_emc)
        self.assertIn("NB-SEM-NADA", client.get("/sophos/").get_data(as_text=True))  # entra na visão inconformidades
        geral = client.get("/geral/").get_data(as_text=True)
        self.assertIn("Bloqueada por", geral)
        self.assertNotIn("f_device_name", geral)
        for url in ("/modulo1/?visao=todos", "/modulo4/?visao=todos", "/registro/", "/registro/solicitacoes"):
            resp = client.get(url)
            self.assertEqual(resp.status_code, 200, url)
            self.assertNotIn("f_device_name", resp.get_data(as_text=True), url)
        csv_text = client.get("/sophos/exportar.csv").get_data(as_text=True)
        self.assertIn("DT-SEDE-03", csv_text)
        self.assertNotIn("NB-OBRA-01;", csv_text)  # protegida não entra na visão inconformidades
        self.assertEqual(client.get("/configuracoes/").status_code, 200)
        self.assertEqual(client.get("/").status_code, 200)


if __name__ == "__main__":
    unittest.main()
