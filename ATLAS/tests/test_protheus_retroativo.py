"""Testes da importação retroativa dos termos aprovados para a ZZ4 (atlas/protheus_retroativo.py).

Usa o banco temporário e os apoios de test_protheus_patrimonios. Nenhuma chamada real ao Protheus;
colaboradores e máquinas fictícios.
"""
import csv
import io
import json
import unittest
from datetime import datetime
from unittest import mock

import requests

import test_protheus_patrimonios as base  # banco temporário e apoios (a classe não é importada: rodaria aqui também)
from test_protheus_patrimonios import FULANO, colaboradores, live, response

from atlas import protheus_retroativo as R  # noqa: E402
from atlas.extensions import db  # noqa: E402
from atlas.models import ProtheusAssetSend, UnlockRequest, UnlockRequestLog  # noqa: E402

S = ProtheusAssetSend
HEADER = ["Data do termo", "Origem", "Patrimônio", "Número de série", "Matrícula", "Nome no termo", "Registrar",
          "Observação"]
BELTRANO = {"nome": "BELTRANO DE SOUZA", "filial": "M.451", "demitido": False, "matricula": "900200",
            "codigo_filial": "0451"}


def planilha(*rows, encoding="utf-8-sig") -> bytes:
    out = io.StringIO()
    writer = csv.writer(out, delimiter=";")
    writer.writerow(HEADER)
    writer.writerows(rows)
    return out.getvalue().encode(encoding)


def ok():
    return response(201, {"status": "OK", "mensagem": "Patrimonio vinculado com sucesso.", "seq": "001"})


class ProtheusRetroativoTests(unittest.TestCase):
    setUp = base.ProtheusZZ4Tests.setUp
    tearDown = base.ProtheusZZ4Tests.tearDown
    unlock_request = base.ProtheusZZ4Tests.unlock_request
    enable = base.ProtheusZZ4Tests.enable
    events = base.ProtheusZZ4Tests.events

    def sharepoint_request(self, **extra):
        """Termo aprovado antes da integração, vindo do SharePoint: sem matrícula nem nome."""
        req = self.unlock_request(origem=UnlockRequest.ORIGEM_SHAREPOINT, matricula=None, nome=None, **extra)
        req.status = UnlockRequest.STATUS_APPROVED
        db.session.commit()
        return req

    LINHA = ["10/12/2026", "SharePoint", "145228", "PE09L698", "900100", "Fulano de Tal D'Abreu", "Sim", ""]

    def test_preview_writes_and_sends_nothing(self):
        req = self.sharepoint_request()
        with colaboradores(FULANO), mock.patch("atlas.protheus_api.requests.post") as post:
            result = R.run(planilha(self.LINHA))
        post.assert_not_called()
        (row,) = result.rows
        self.assertEqual(row.result, R.R_PREVIEW, row.detail)
        self.assertEqual((row.tipo, row.descricao, row.request_id), ("N", "NOTEBOOK LENOVO E14", req.id))
        self.assertIsNone(db.session.get(UnlockRequest, req.id).matricula)
        self.assertIsNone(P_send_for(req.id))

    def test_send_registers_sets_matricula_and_logs(self):
        self.enable()
        req = self.sharepoint_request()
        with live(), colaboradores(FULANO), mock.patch("atlas.protheus_api.requests.post", return_value=ok()) as post:
            result = R.run(planilha(self.LINHA), send=True, performed_by="importação retroativa (luis)")
        (row,) = result.rows
        self.assertEqual(row.result, R.R_SENT, row.detail)
        sent = json.loads(post.call_args.kwargs["data"].decode("utf-8"))
        self.assertEqual((sent["ZZ4_MAT"], sent["ZZ4_DTINI"], sent["ZZ4_NUMPAT"]), ("900100", "2026-12-10", "145228"))
        req = db.session.get(UnlockRequest, req.id)
        self.assertEqual((req.matricula, req.colaborador_nome), ("900100", "Fulano de Tal D'Abreu"))
        self.assertEqual(self.events(req), [UnlockRequestLog.EVENT_MATRICULA_SET, UnlockRequestLog.EVENT_PROTHEUS_SENT])
        self.assertEqual(P_send_for(req.id).created_by, "importação retroativa (luis)")

    def test_second_import_does_not_send_again(self):
        self.enable()
        self.sharepoint_request()
        with live(), colaboradores(FULANO), mock.patch("atlas.protheus_api.requests.post", return_value=ok()) as post:
            R.run(planilha(self.LINHA), send=True)
            again = R.run(planilha(self.LINHA), send=True)
        self.assertEqual(post.call_count, 1)
        self.assertEqual(again.rows[0].result, R.R_ALREADY)
        self.assertEqual(again.rows[0].tipo, "N")

    def test_rows_to_fix_and_unmatched(self):
        self.sharepoint_request()
        nao = ["09/10/2026", "SharePoint", "192002", "PE0F7XSS", "", "", "Não", "sem matrícula"]
        sem_solicitacao = ["09/10/2026", "ATLAS", "999999", "ZZZ9999", "900100", "Fulano", "Sim", ""]
        with colaboradores(FULANO):
            result = R.run(planilha(self.LINHA, nao, sem_solicitacao))
        by_pat = {r.patrimonio: r for r in result.rows}
        self.assertEqual((by_pat["192002"].result, by_pat["192002"].detail), (R.R_FIX, "sem matrícula"))
        self.assertEqual(by_pat["999999"].result, R.R_ERROR)
        self.assertIn("nenhuma solicitação aprovada", by_pat["999999"].detail)
        self.assertEqual(by_pat["145228"].result, R.R_PREVIEW)
        # Relatório: o que corrigir primeiro.
        report = R.write_report(result).decode("utf-8-sig").splitlines()
        self.assertTrue(report[1].startswith("Erro;"))
        self.assertTrue(report[2].startswith("A corrigir;"))
        self.assertEqual(result.counts(), {R.R_ERROR: 1, R.R_FIX: 1, R.R_PREVIEW: 1})

    def test_send_is_refused_in_test_mode(self):
        self.enable()
        self.sharepoint_request()
        with mock.patch("atlas.protheus_api.requests.post") as post:
            with self.assertRaises(R.ImportacaoError) as err:
                R.run(planilha(self.LINHA), send=True)
        post.assert_not_called()
        self.assertIn("modo de teste", str(err.exception))

    def test_no_answer_stops_and_leaves_the_rest(self):
        self.enable()
        self.sharepoint_request()
        self.sharepoint_request(patrimonio="127720", serie="7XK34G3", device_uid="uid-dt")
        desktop = ["11/12/2026", "SharePoint", "127720", "7XK34G3", "900100", "Fulano", "Sim", ""]
        with live(), colaboradores(FULANO), mock.patch(
                "atlas.protheus_api.requests.post", side_effect=requests.ConnectionError("recusada")) as post:
            result = R.run(planilha(desktop, self.LINHA), send=True)
        self.assertEqual(post.call_count, 1)
        by_pat = {r.patrimonio: r for r in result.rows}
        self.assertEqual(by_pat["145228"].result, R.R_PENDING)  # o mais antigo vai primeiro
        self.assertEqual(by_pat["127720"].result, R.R_SKIPPED)

    def test_same_item_two_people_goes_oldest_first(self):
        self.enable()
        old = self.sharepoint_request()
        new = self.unlock_request(matricula="900200", nome="Beltrano de Souza")
        new.status, new.submitted_at = UnlockRequest.STATUS_APPROVED, datetime(2026, 12, 20, 12, 0)
        db.session.commit()
        segunda = ["20/12/2026", "ATLAS", "145228", "PE09L698", "900200", "Beltrano de Souza", "Sim", ""]
        people = {"900100": [FULANO], "900200": [BELTRANO]}
        with live(), mock.patch("atlas.colaboradores.find_by_matricula", side_effect=lambda m: people[m]), \
                mock.patch("atlas.protheus_api.requests.post", return_value=ok()) as post:
            result = R.run(planilha(segunda, self.LINHA), send=True)
        mats = [json.loads(c.kwargs["data"].decode("utf-8"))["ZZ4_MAT"] for c in post.call_args_list]
        self.assertEqual(mats, ["900100", "900200"])
        self.assertEqual({r.request_id for r in result.rows}, {old.id, new.id})

    def test_excel_cp1252_and_missing_columns(self):
        self.sharepoint_request()
        with colaboradores(FULANO):
            result = R.run(planilha(self.LINHA, encoding="cp1252"))
        self.assertEqual(result.rows[0].result, R.R_PREVIEW)
        with self.assertRaises(R.ImportacaoError) as err:
            R.run("Patrimônio;Registrar\n145228;Sim\n".encode("utf-8"))
        self.assertIn("faltam colunas", str(err.exception))


def P_send_for(request_id):
    return ProtheusAssetSend.query.filter_by(unlock_request_id=request_id).first()


if __name__ == "__main__":
    unittest.main()
