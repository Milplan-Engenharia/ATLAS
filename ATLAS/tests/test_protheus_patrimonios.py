"""Testes do registro dos patrimônios na ZZ4 do Protheus: atlas/protheus_patrimonios.py,
atlas/protheus_api.py, a aprovação do termo (unlock_requests.approve) e as telas.

Rodar (na pasta ATLAS):  venv\\Scripts\\python.exe -m unittest discover -s tests -v
Banco temporário; nenhuma chamada real ao Protheus (requests.post/get e a consulta da matrícula
são simulados). Colaboradores e máquinas fictícios.
"""
import json
import os
import sys
import tempfile
import unittest
import uuid
from datetime import datetime, timedelta
from unittest import mock

import requests

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

TMP = tempfile.mkdtemp(prefix="atlas-protheus-zz4-")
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

from atlas import db_migrations, protheus_api  # noqa: E402
from atlas import protheus_patrimonios as P  # noqa: E402
from atlas.colaboradores import ColaboradoresError  # noqa: E402
from atlas.extensions import db  # noqa: E402
from atlas.models import (  # noqa: E402
    Device, EmcContractItem, ProtheusApiConfig, ProtheusAssetSend, UnlockRequest, UnlockRequestLog, User,
)
from atlas.security import encrypt_secret  # noqa: E402
from atlas.unlock_requests import approve  # noqa: E402

S = ProtheusAssetSend
FULANO = {"nome": "FULANO DE TAL D ABREU", "filial": "M.447", "demitido": False, "matricula": "900100",
             "codigo_filial": "0447"}


def colaboradores(*people):
    return mock.patch("atlas.colaboradores.find_by_matricula", return_value=list(people))


def live():
    """Fora do modo de teste (o ATLAS dos testes roda em modo de teste, que não envia nada)."""
    return mock.patch("atlas.protheus_patrimonios.is_test_mode", return_value=False)


def response(status, body=None):
    resp = mock.Mock(status_code=status)
    resp.text = json.dumps(body) if isinstance(body, dict) else (body or "")
    if isinstance(body, dict):
        resp.json.return_value = body
    else:
        resp.json.side_effect = ValueError("sem JSON")
    return resp


class ProtheusZZ4Tests(unittest.TestCase):
    def setUp(self):
        self.ctx = app.app_context()
        self.ctx.push()
        for model in (ProtheusAssetSend, UnlockRequestLog, UnlockRequest, EmcContractItem, Device, ProtheusApiConfig):
            model.query.delete()
        db.session.add_all([
            # Lenovo: série completa na EMC, 8 últimos dígitos no Absolute e na ZZ4.
            EmcContractItem(serie="1S20YD000YBOPE09L698", serial_key="PE09L698", imobilizado="145228",
                            modelo="NOTEBOOK LENOVO E14", numero_contrato="C1"),
            EmcContractItem(serie="7XK34G3", serial_key="7XK34G3", imobilizado="127720",
                            modelo="COMPUTADOR DELL OPTIPLEX 7070SFF", numero_contrato="C1"),
            EmcContractItem(serie="9WSMOB1", serial_key="9WSMOB1", imobilizado="200001",
                            modelo="WS MOBILE DELL PRECISION 3591T", numero_contrato="C1"),
            EmcContractItem(serie="MON0001", serial_key="MON0001", imobilizado="300001",
                            modelo="MONITOR DELL P2018H", numero_contrato="C1"),
            Device(device_uid="uid-nb", device_name="NB-OBRA-01", serial_number="PE09L698", agent_status="A",
                   chassis_type=10),
            Device(device_uid="uid-dt", device_name="DT-OBRA-02", serial_number="7XK34G3", agent_status="A",
                   chassis_type=3),
            Device(device_uid="uid-ws", device_name="WS-OBRA-03", serial_number="9WSMOB1", agent_status="A",
                   chassis_type=10),
            Device(device_uid="uid-mon", device_name="MON-04", serial_number="MON0001", agent_status="A"),
            ProtheusApiConfig(id=1, enabled=False, base_url="https://protheus.test/rest04/WSZZ4PAT",
                              endpoint_path="/api/v1/patrimonio", username="luis.kara",
                              password_encrypted=encrypt_secret("segredo"), tenant_id="04,0001"),
        ])
        db.session.commit()

    def tearDown(self):
        db.session.rollback()
        self.ctx.pop()

    # --- apoio ---------------------------------------------------------------------------------

    def unlock_request(self, patrimonio="145228", serie="PE09L698", device_uid="uid-nb", origem=UnlockRequest.ORIGEM_ATLAS,
                       matricula="900100", nome="Fulano de Tal D'Abreu", **extra):
        req = UnlockRequest(
            sp_item_id=f"atlas-{uuid.uuid4().hex}", origem=origem, patrimonio=patrimonio, serie=serie,
            matricula=matricula, colaborador_nome=nome, device_uid=device_uid, device_name="NB-OBRA-01",
            submitted_by="ti.obra@milplan.test", status=UnlockRequest.STATUS_PENDING,
            # 01:30 UTC de 11/12 = 22:30 de 10/12 em Brasília: a data de início é 10/12.
            submitted_at=datetime(2026, 12, 11, 1, 30), unlocked_at=datetime(2026, 12, 11, 1, 31), **extra)
        db.session.add(req)
        db.session.commit()
        return req

    def enable(self):
        cfg = db.session.get(ProtheusApiConfig, 1)
        cfg.enabled = True
        db.session.commit()

    def events(self, req):
        return [log.event for log in UnlockRequestLog.query.filter_by(request_id=req.id).order_by(UnlockRequestLog.id)]

    # --- montagem do registro --------------------------------------------------------------------

    def test_payload_notebook(self):
        req = self.unlock_request()
        req.decided_by, req.decided_at = "ana.analista", datetime(2026, 12, 11, 12, 0)
        with colaboradores(FULANO):
            payload = P.build_payload(req, "ana.analista")
        # Formato que a API do Protheus espera: só os campos da ZZ4, nesta forma.
        self.assertEqual(payload, {
            "ZZ4_MAT": "900100",
            "ZZ4_NUMPAT": "145228",
            "ZZ4_DESCPT": "NOTEBOOK LENOVO E14",
            "ZZ4_DTINI": "2026-12-10",
            "ZZ4_NUMSER": "PE09L698",
            "ZZ4_TPEQPT": "N",
            "ZZ4_LOCADO": "S",
            "ZZ4_OPERAD": "N",
        })

    def test_tipo_desktop_workstation_and_unknown(self):
        with colaboradores(FULANO):
            desktop = P.build_payload(self.unlock_request("127720", "7XK34G3", "uid-dt"), "x")
            self.assertEqual(desktop["ZZ4_TPEQPT"], "D")
            self.assertEqual(desktop["ZZ4_DESCPT"], "COMPUTADOR DELL OPTIPLEX 7070SFF")
            # "WS MOBILE" não decide pela descrição: vale o Absolute (gabinete 10 = notebook).
            self.assertEqual(P.build_payload(self.unlock_request("200001", "9WSMOB1", "uid-ws"), "x")["ZZ4_TPEQPT"], "N")
            with self.assertRaises(P.RecordError) as err:
                P.build_payload(self.unlock_request("300001", "MON0001", "uid-mon"), "x")
            self.assertFalse(err.exception.retry)
            self.assertIn("tipo do equipamento não identificado", str(err.exception))
            # Patrimônio com outra série na EMC: não monta.
            with self.assertRaises(P.RecordError):
                P.build_payload(self.unlock_request("145228", "7XK34G3", "uid-nb"), "x")

    def test_colaborador_rules(self):
        req = self.unlock_request()
        desligado = dict(FULANO, demitido=True, codigo_filial="0414", filial="M.414")
        with colaboradores(desligado), self.assertRaises(P.RecordError) as err:
            P.build_payload(req, "x")
        self.assertIn("não tem cadastro ativo", str(err.exception))
        self.assertFalse(err.exception.retry)
        with colaboradores(), self.assertRaises(P.RecordError) as err:
            P.build_payload(req, "x")
        self.assertIn("não foi encontrada", str(err.exception))
        # Transferido: o cadastro desligado fica de fora, vale o ativo.
        with colaboradores(FULANO, desligado):
            self.assertEqual(P.build_payload(req, "x")["ZZ4_MAT"], "900100")
        # Mesma matrícula ativa em duas filiais: decide o nome da solicitação (sem acento e caixa).
        outro = {"nome": "BELTRANO DE SOUZA", "filial": "M.002", "demitido": False, "matricula": "900100",
                 "codigo_filial": "0002"}
        with colaboradores(outro, FULANO):
            self.assertEqual(P.build_payload(req, "x")["ZZ4_MAT"], "900100")
        req.colaborador_nome = "Outra Pessoa"
        with colaboradores(outro, FULANO), self.assertRaises(P.RecordError) as err:
            P.build_payload(req, "x")
        self.assertIn("mais de uma filial", str(err.exception))
        # Protheus fora do ar na consulta: passageiro, tenta de novo sozinho.
        with mock.patch("atlas.colaboradores.find_by_matricula", side_effect=ColaboradoresError("sem conexão")), \
                self.assertRaises(P.RecordError) as err:
            P.build_payload(req, "x")
        self.assertTrue(err.exception.retry)

    # --- aprovação e fila ---------------------------------------------------------------------------

    def test_approve_in_test_mode_keeps_pending(self):
        self.enable()
        req = self.unlock_request()
        with mock.patch("atlas.protheus_api.requests.post") as post:
            outcome = approve(req, "ana.analista")
        post.assert_not_called()
        self.assertEqual(req.status, UnlockRequest.STATUS_APPROVED)
        self.assertEqual(outcome.status, S.STATUS_PENDING)
        self.assertIn("modo de teste", outcome.text)
        self.assertEqual(P.send_for(req.id).status, S.STATUS_PENDING)

    def test_approve_with_sending_off_waits_for_it(self):
        req = self.unlock_request()
        with live(), mock.patch("atlas.protheus_api.requests.post") as post:
            outcome = approve(req, "ana.analista")
            post.assert_not_called()
            self.assertEqual(outcome.status, S.STATUS_PENDING)
            self.assertIn("desligado", outcome.text)
            self.assertEqual(self.events(req), [UnlockRequestLog.EVENT_APPROVED, UnlockRequestLog.EVENT_PROTHEUS_PENDING])
            # Desligado, a tarefa não mexe em nada; ligado, envia na rodada seguinte.
            self.assertEqual(P.retry_pending()["tentados"], 0)
            self.enable()
            post.return_value = response(201, {"message": "ok"})
            with colaboradores(FULANO):
                counts = P.retry_pending()
        self.assertEqual(counts["tentados"], 1)
        self.assertEqual(counts[S.STATUS_SENT], 1)
        row = P.send_for(req.id)
        self.assertEqual(row.status, S.STATUS_SENT)
        self.assertEqual(row.created_by, "ana.analista")

    def test_approve_sends_and_logs(self):
        self.enable()
        req = self.unlock_request()
        with live(), colaboradores(FULANO), \
                mock.patch("atlas.protheus_api.requests.post", return_value=response(201, {
                    "status": "OK", "mensagem": "Patrimonio vinculado com sucesso.", "matricula": "900100",
                    "patrimonio": "145228", "seq": "010", "tpeqpt": "N", "operad": ""})) as post:
            outcome = approve(req, "ana.analista")
        self.assertEqual(outcome.status, S.STATUS_SENT)
        self.assertEqual(outcome.category, "success")
        self.assertIn("Notebook 145228 (série PE09L698) para a matrícula 900100", outcome.text)
        (url,), kwargs = post.call_args
        self.assertEqual(url, "https://protheus.test/rest04/WSZZ4PAT/api/v1/patrimonio")
        self.assertEqual(kwargs["headers"]["tenantId"], "04,0001")
        self.assertTrue(kwargs["headers"]["Authorization"].startswith("Basic "))
        sent = json.loads(kwargs["data"].decode("utf-8"))
        self.assertEqual(sent["ZZ4_MAT"], "900100")
        self.assertEqual(sent["ZZ4_TPEQPT"], "N")
        row = P.send_for(req.id)
        self.assertEqual((row.status, row.attempts, row.response_status), (S.STATUS_SENT, 1, 201))
        self.assertIsNotNone(row.sent_at)
        self.assertIsNone(row.next_attempt_at)
        self.assertEqual(row.item["ZZ4_TPEQPT"], "N")
        self.assertEqual(self.events(req), [UnlockRequestLog.EVENT_APPROVED, UnlockRequestLog.EVENT_PROTHEUS_SENT])
        log = UnlockRequestLog.query.filter_by(request_id=req.id, event=UnlockRequestLog.EVENT_PROTHEUS_SENT).one()
        self.assertEqual(log.performed_by, "ana.analista")
        self.assertIn("matrícula 900100", log.details)

    def test_sharepoint_request_is_not_registered(self):
        self.enable()
        req = self.unlock_request(origem=UnlockRequest.ORIGEM_SHAREPOINT, matricula=None, nome=None)
        with live(), mock.patch("atlas.protheus_api.requests.post") as post:
            self.assertIsNone(approve(req, "ana.analista"))
        post.assert_not_called()
        self.assertIsNone(P.send_for(req.id))

    def test_server_error_retries_later_without_repeating_the_log(self):
        self.enable()
        req = self.unlock_request()
        with live(), colaboradores(FULANO), \
                mock.patch("atlas.protheus_api.requests.post", return_value=response(503, "<html>indisponível</html>")) as post:
            outcome = approve(req, "ana.analista")
            self.assertEqual(outcome.status, S.STATUS_PENDING)
            self.assertIn("HTTP 503", outcome.message)
            row = P.send_for(req.id)
            self.assertEqual(row.attempts, 1)
            self.assertGreater(row.next_attempt_at, datetime.utcnow() + timedelta(minutes=4))
            # Antes da hora, a tarefa não tenta.
            self.assertEqual(P.retry_pending()["tentados"], 0)
            row.next_attempt_at = datetime.utcnow() - timedelta(seconds=1)
            db.session.commit()
            self.assertEqual(P.retry_pending()["tentados"], 1)
            row = P.send_for(req.id)
            self.assertEqual(row.attempts, 2)
            self.assertGreater(row.next_attempt_at, datetime.utcnow() + timedelta(minutes=9))  # espera dobra
            self.assertEqual(post.call_count, 2)
            # A mesma falha não entra de novo no log.
            self.assertEqual(self.events(req).count(UnlockRequestLog.EVENT_PROTHEUS_PENDING), 1)
            row.next_attempt_at = datetime.utcnow() - timedelta(seconds=1)
            db.session.commit()
            post.return_value = response(200, {"message": "ok"})
            self.assertEqual(P.retry_pending()[S.STATUS_SENT], 1)
        self.assertEqual(P.send_for(req.id).status, S.STATUS_SENT)

    def test_rejection_is_error_until_resent(self):
        self.enable()
        req = self.unlock_request()
        with live(), colaboradores(FULANO), mock.patch(
                "atlas.protheus_api.requests.post",
                return_value=response(400, {"code": 400, "message": "Matricula 900100 nao encontrada na SRA"})) as post:
            outcome = approve(req, "ana.analista")
            self.assertEqual(outcome.status, S.STATUS_ERROR)
            self.assertEqual(outcome.category, "danger")
            self.assertIn("Matricula 900100 nao encontrada na SRA", outcome.text)
            self.assertIn("Reenviar", outcome.text)
            row = P.send_for(req.id)
            self.assertEqual(row.status, S.STATUS_ERROR)
            self.assertIsNone(row.next_attempt_at)
            self.assertEqual(P.retry_pending()["tentados"], 0)  # erro não volta sozinho
            post.return_value = response(201, {"message": "ok"})
            self.assertEqual(P.resend(row, "luis").status, S.STATUS_SENT)
        self.assertEqual(self.events(req), [UnlockRequestLog.EVENT_APPROVED, UnlockRequestLog.EVENT_PROTHEUS_ERROR,
                                            UnlockRequestLog.EVENT_PROTHEUS_SENT])

    def test_2xx_with_status_not_ok_is_error(self):
        self.enable()
        req = self.unlock_request()
        with live(), colaboradores(FULANO), mock.patch(
                "atlas.protheus_api.requests.post",
                return_value=response(200, {"status": "ERRO", "mensagem": "Patrimonio nao encontrado"})):
            outcome = approve(req, "ana.analista")
        self.assertEqual(outcome.status, S.STATUS_ERROR)
        self.assertIn("status ERRO", outcome.message)
        self.assertIn("Patrimonio nao encontrado", outcome.message)

    @staticmethod
    def conflict(matricula):
        inner = json.dumps({"status": "ERRO", "mensagem":
                            f"Patrimonio 145228 ja esta vinculado em aberto na matricula {matricula}."})
        return response(409, {"errorCode": 409, "errorMessage": inner})

    def test_409_same_matricula_counts_as_registered(self):
        self.enable()
        req = self.unlock_request()
        with live(), colaboradores(FULANO), \
                mock.patch("atlas.protheus_api.requests.post", return_value=self.conflict("900100")):
            outcome = approve(req, "ana.analista")
        self.assertEqual(outcome.status, S.STATUS_SENT)
        row = P.send_for(req.id)
        self.assertEqual((row.status, row.response_status), (S.STATUS_SENT, 409))
        self.assertIn("já estava vinculado", row.message)

    def test_409_other_matricula_is_error_with_inner_message(self):
        self.enable()
        req = self.unlock_request()
        with live(), colaboradores(FULANO), \
                mock.patch("atlas.protheus_api.requests.post", return_value=self.conflict("900999")):
            outcome = approve(req, "ana.analista")
        self.assertEqual(outcome.status, S.STATUS_ERROR)
        self.assertIn("HTTP 409", outcome.message)
        self.assertIn("vinculado em aberto na matricula 900999", outcome.message)
        self.assertNotIn("errorCode", outcome.message)

    def test_data_error_does_not_call_protheus(self):
        self.enable()
        req = self.unlock_request("300001", "MON0001", "uid-mon")
        with live(), colaboradores(FULANO), mock.patch("atlas.protheus_api.requests.post") as post:
            outcome = approve(req, "ana.analista")
        post.assert_not_called()
        self.assertEqual(outcome.status, S.STATUS_ERROR)
        self.assertIn("tipo do equipamento não identificado", outcome.message)

    def test_no_answer_stops_the_round(self):
        self.enable()
        first, second = self.unlock_request(), self.unlock_request("127720", "7XK34G3", "uid-dt")
        for req in (first, second):
            P.enqueue(req, "ana.analista")
        ProtheusAssetSend.query.update({ProtheusAssetSend.next_attempt_at: datetime.utcnow() - timedelta(minutes=1)})
        db.session.commit()
        with live(), colaboradores(FULANO), mock.patch(
                "atlas.protheus_api.requests.post", side_effect=requests.ConnectionError("recusada")) as post:
            counts = P.retry_pending()
        self.assertEqual(post.call_count, 1)
        self.assertEqual(counts["tentados"], 1)
        self.assertIn("sem resposta", P.send_for(first.id).message)
        self.assertEqual(P.send_for(second.id).attempts, 0)  # fica para a próxima rodada
        self.assertEqual(P.queue_counts(), {S.STATUS_PENDING: 2, S.STATUS_SENT: 0, S.STATUS_ERROR: 0})

    def test_unexpected_failure_never_breaks_the_approval(self):
        self.enable()
        req = self.unlock_request()
        with live(), mock.patch("atlas.protheus_patrimonios.build_payload", side_effect=RuntimeError("bug")):
            outcome = approve(req, "ana.analista")
        self.assertEqual(outcome.status, S.STATUS_PENDING)
        self.assertEqual(db.session.get(UnlockRequest, req.id).status, UnlockRequest.STATUS_APPROVED)
        self.assertEqual(P.send_for(req.id).status, S.STATUS_PENDING)  # a tarefa tenta de novo

    # --- conexão e migração -------------------------------------------------------------------------

    def test_connection_404_is_failure_and_405_is_ok(self):
        cfg = protheus_api.get_config()
        with mock.patch("atlas.protheus_api.requests.get", return_value=response(404, "Not found")):
            with self.assertRaises(protheus_api.ProtheusApiError) as err:
                protheus_api.test_connection(cfg)
        self.assertIn("HTTP 404", str(err.exception))
        with mock.patch("atlas.protheus_api.requests.get", return_value=response(405, "")):
            self.assertIn("endpoint encontrado", protheus_api.test_connection(cfg))
        with mock.patch("atlas.protheus_api.requests.get", return_value=response(401, "")):
            with self.assertRaises(protheus_api.ProtheusApiError):
                protheus_api.test_connection(cfg)

    def test_old_license_endpoint_becomes_the_assets_one(self):
        cfg = protheus_api.get_config()
        cfg.endpoint_path = "/api/atlas/v1/softwares"
        db.session.commit()
        db_migrations._protheus_api_to_assets()
        db.session.commit()
        self.assertEqual(protheus_api.get_config().endpoint_path, ProtheusApiConfig.DEFAULT_ENDPOINT)
        self.assertEqual(ProtheusApiConfig.DEFAULT_ENDPOINT, "/api/v1/patrimonio")
        cfg.endpoint_path = "/api/atlas/v1/patrimonio"  # primeira rota padrão, que não existe
        db.session.commit()
        db_migrations._protheus_api_to_assets()
        db.session.commit()
        self.assertEqual(protheus_api.get_config().endpoint_path, "/api/v1/patrimonio")
        cfg.endpoint_path = "/api/outra/rota"
        db.session.commit()
        db_migrations._protheus_api_to_assets()
        self.assertEqual(protheus_api.get_config().endpoint_path, "/api/outra/rota")
        # No banco, a coluna continua com o nome antigo (uma versão anterior ainda abre o banco).
        column = db.session.execute(db.text("SELECT licenses_path FROM protheus_api_config WHERE id = 1")).scalar()
        self.assertEqual(column, "/api/outra/rota")

    # --- telas --------------------------------------------------------------------------------------

    def client(self):
        user = User.query.filter_by(username="zz4-admin").first()
        if user is None:
            user = User(username="zz4-admin", is_admin=True)
            user.set_password("x")
            db.session.add(user)
            db.session.commit()
        client = app.test_client()
        with client.session_transaction() as sess:
            sess["_user_id"] = str(user.id)
            sess["_fresh"] = True
            sess["boot_id"] = app.config["BOOT_ID"]
            sess.permanent = True
        return client

    def test_screens(self):
        self.enable()
        req = self.unlock_request()
        with live(), colaboradores(FULANO), mock.patch(
                "atlas.protheus_api.requests.post", return_value=response(422, {"message": "Serie invalida"})):
            approve(req, "ana.analista")
        client = self.client()
        lista = client.get("/geral/?visao=solicitacoes")
        self.assertEqual(lista.status_code, 200)
        html = lista.get_data(as_text=True)
        self.assertIn("<th>Protheus</th>", html)
        self.assertIn("Serie invalida", html)
        self.assertIn(f"/geral/solicitacoes/{req.id}/protheus", html)
        detalhe = client.get(f"/desbloqueio/{req.id}").get_data(as_text=True)
        self.assertIn("Registro no Protheus", detalhe)
        self.assertIn("Serie invalida", detalhe)
        with live(), colaboradores(FULANO), mock.patch(
                "atlas.protheus_api.requests.post", return_value=response(201, {"message": "ok"})):
            resp = client.post(f"/geral/solicitacoes/{req.id}/protheus",
                               data={"voltar": "/geral/?visao=solicitacoes&f_status=Aprovada"})
        self.assertEqual(resp.status_code, 302)
        self.assertTrue(resp.headers["Location"].endswith("/geral/?visao=solicitacoes&f_status=Aprovada#solicitacoes"))
        self.assertEqual(P.send_for(req.id).status, S.STATUS_SENT)
        # "voltar" de fora da tela é ignorado.
        resp = client.post(f"/geral/solicitacoes/{req.id}/protheus", data={"voltar": "https://exemplo.com/"})
        self.assertTrue(resp.headers["Location"].endswith("/geral/?visao=solicitacoes#solicitacoes"))
        registro = client.get("/registro/solicitacoes").get_data(as_text=True)
        self.assertIn("Registrado no Protheus (ZZ4)", registro)
        self.assertIn("Erro no registro no Protheus", registro)
        config = client.get("/configuracoes/").get_data(as_text=True)
        self.assertIn("API REST do Protheus — Patrimônios (ZZ4)", config)
        self.assertIn("Endpoint dos patrimônios", config)
        self.assertIn("1 registrado(s)", config)
        self.assertNotIn("Endpoint das licenças", config)

    def test_settings_save(self):
        req = self.unlock_request()
        P.enqueue(req, "ana.analista")
        client = self.client()
        resp = client.post("/configuracoes/protheus/api", data={
            "api_base_url": "https://protheus.test/rest04/", "api_endpoint_path": "api/v1/patrimonio",
            "api_auth_type": "basic", "api_username": "luis.kara", "api_password": "", "api_tenant_id": "04, 0001",
            "api_timeout": "30", "api_verify_tls": "1", "api_enabled": "1",
        }, follow_redirects=True)
        self.assertEqual(resp.status_code, 200)
        cfg = protheus_api.get_config()
        self.assertEqual((cfg.base_url, cfg.endpoint_path, cfg.tenant_id, cfg.enabled),
                         ("https://protheus.test/rest04", "/api/v1/patrimonio", "04,0001", True))
        self.assertIn("1 registro(s) pendente(s)", resp.get_data(as_text=True))


if __name__ == "__main__":
    unittest.main()
