"""Testes da Solicitar Locação (atlas/locacoes.py, atlas/nfs_emc.py, rotas de atlas/blueprints/locacao.py).

Rodar (na pasta ATLAS):  venv\\Scripts\\python.exe -m unittest discover -s tests -v
Banco, chave e pasta do "De Acordo" temporários: não toca em instance\\. Nenhum dado real de
colaborador: usuários, matrículas, nomes e CNPJs são fictícios.
"""
import io
import os
import shutil
import sys
import tempfile
import unittest
from datetime import datetime, timedelta

from werkzeug.datastructures import FileStorage, MultiDict

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

TMP = tempfile.mkdtemp(prefix="atlas-locacao-")
os.environ["ATLAS_MODO_TESTE"] = "1"

from atlas import create_app  # noqa: E402
from atlas.config import Config  # noqa: E402

FIXTURE = os.path.join(os.path.dirname(__file__), "fixtures", "nfe_101553_remessa_locacao.xml")
EMC_CNPJ = "11222333000181"  # fictício (o mesmo da fixture)


class TestConfig(Config):
    SQLALCHEMY_DATABASE_URI = "sqlite:///" + os.path.join(TMP, "test.db")
    ENCRYPTION_KEY_PATH = os.path.join(TMP, "secret.key")
    LOCACAO_DE_ACORDO_DIR = os.path.join(TMP, "de_acordo")
    TEST_MODE = True
    TESTING = True
    BASE_URL = "https://atlas.exemplo.test"


app = create_app(TestConfig)


def _forget_cached_user():
    from flask import g

    g.pop("_login_user", None)


app.before_request_funcs.setdefault(None, []).insert(0, _forget_cached_user)

from atlas import locacoes as L  # noqa: E402
from atlas.extensions import db  # noqa: E402
from atlas.models import (  # noqa: E402
    EmcComprovanteRef,
    EmcContractBranch,
    EmcCredential,
    EmcContractItem,
    EmcRemessa,
    EmcRemessaItem,
    RentalRequest,
    RentalSlot,
    ReturnRequest,
    ReturnRequestItem,
    User,
    UserObra,
)

R, S, I = RentalRequest, RentalSlot, EmcRemessaItem


def _reset_db():
    with app.app_context():
        db.session.remove()
        db.drop_all()
        db.create_all()


def _user(username, perfil="sede", admin=False, obras=()):
    user = User(username=username, first_name=username.title(), last_name="Teste", perfil=perfil, is_admin=admin,
                email=f"{username}@exemplo.test")
    user.set_password("x")
    for filial in obras:
        user.obras.append(UserObra(filial=filial))
    db.session.add(user)
    db.session.commit()
    return user


def _pdf(name="de_acordo.pdf"):
    return FileStorage(stream=io.BytesIO(b"%PDF-1.4 teste"), filename=name, content_type="application/pdf")


def _form(lines, slots=None, observacao=""):
    """lines = [(tipo, qtd)]; slots = {"notebook-1": {"matricula": ..., "nome": ..., "motivo": ..., "patrimonio": ...}}"""
    data = MultiDict()
    for tipo, qtd in lines:
        data.add("linha_tipo", tipo)
        data.add("linha_qtd", str(qtd))
    for key, fields in (slots or {}).items():
        for name, value in fields.items():
            data.add(f"{key}__{name}", value)
    data.add("observacao", observacao)
    return data


def _full(lines):
    """Todas as vagas com colaborador (sem exigir observação)."""
    slots = {}
    for tipo, qtd in lines:
        for n in range(1, qtd + 1):
            slots[f"{tipo}-{n}"] = {"matricula": f"9{n:04d}", "nome": f"Colaborador Teste {tipo} {n}"}
    return slots


class LocacaoTestCase(unittest.TestCase):
    def setUp(self):
        _reset_db()
        self.ctx = app.test_request_context()
        self.ctx.push()
        db.session.add_all([
            EmcContractBranch(numero_contrato="23240", filial="M.450"),
            EmcContractBranch(numero_contrato="23241", filial="M.451"),
            EmcContractItem(serie="SERIE0150001", serial_key="E0150001", numero_contrato="23240", imobilizado="150001",
                            modelo="NOTEBOOK DELL LATITUDE", nf_remessa="90001", data_inicio="2025-01-10"),
            EmcContractItem(serie="SERIE0150002", serial_key="E0150002", numero_contrato="23241", imobilizado="150002",
                            modelo="NOTEBOOK DELL LATITUDE", nf_remessa="90002", data_inicio="2025-01-10"),
        ])
        db.session.commit()
        self.obra = _user("obra1", perfil="obra", obras=["M.450"])
        self.sede = _user("sede1")

    def tearDown(self):
        db.session.remove()
        self.ctx.pop()

    def login(self, client, user):
        with client.session_transaction() as session:
            session["_user_id"] = str(user.id)
            session["_fresh"] = True
            session["boot_id"] = app.config["BOOT_ID"]
            session.permanent = True

    def create(self, user, lines, slots=None, observacao="", filial="M.450", allowed=None):
        data = L.read_form(_form(lines, _full(lines) if slots is None else slots, observacao))
        allowed = allowed if allowed is not None else (user.obra_filiais if user.is_obra else ["M.450", "M.451"])
        req = L.create_request(filial, data, _pdf(), user, allowed)
        db.session.commit()
        return req

    def sent(self, user=None, lines=(("notebook", 1),), filial="M.450"):
        """Solicitação aberta pela sede e enviada à EMC (modo de teste: sem e-mail de verdade)."""
        req = self.create(user or self.sede, list(lines), filial=filial)
        outcome = L.send_to_emc(req, "teste")
        self.assertTrue(outcome.ok, outcome.message)
        return req


# --- Parte 1 -------------------------------------------------------------------------------------


class AberturaTests(LocacaoTestCase):
    def test_desktop_gera_monitor(self):
        req = self.create(self.sede, [("desktop", 2), ("monitor", 1)])
        tipos = [s.tipo for s in req.slots]
        self.assertEqual(tipos.count("desktop"), 2)
        self.assertEqual(tipos.count("monitor"), 3)  # 2 dos desktops + 1 avulso
        lines = {(l.tipo, l.origem): l.quantidade for l in req.lines}
        self.assertEqual(lines[("monitor", "desktop")], 2)
        self.assertEqual(lines[("monitor", "pedido")], 1)
        desktops = [s for s in req.slots if s.tipo == "desktop"]
        for d in desktops:
            monitor = next(s for s in req.slots if s.parent_slot_id == d.id)
            self.assertEqual((monitor.matricula, monitor.nome), (d.matricula, d.nome))  # herda a vaga

    def test_observacao_obrigatoria_com_vaga_vazia(self):
        slots = {"notebook-1": {"matricula": "90001", "nome": ""}}
        with self.assertRaises(L.LocacaoError) as ctx:
            self.create(self.obra, [("notebook", 1)], slots=slots)
        self.assertTrue(any("Observação" in e for e in ctx.exception.errors))
        req = self.create(self.obra, [("notebook", 1)], slots=slots, observacao="Colaborador ainda em contratação.")
        self.assertEqual(req.status, R.STATUS_AGUARDANDO)

    def test_troca_exige_patrimonio_a_substituir(self):
        base = {"matricula": "90001", "nome": "Colaborador Teste"}
        with self.assertRaises(L.LocacaoError) as ctx:
            self.create(self.obra, [("notebook", 1)], slots={"notebook-1": {**base, "motivo": "troca"}})
        self.assertTrue(any("patrimônio a substituir" in e for e in ctx.exception.errors))
        # Patrimônio de outra filial não vale.
        with self.assertRaises(L.LocacaoError) as ctx:
            self.create(self.obra, [("notebook", 1)], slots={"notebook-1": {**base, "motivo": "troca", "patrimonio": "150002"}})
        self.assertTrue(any("não é um item de contrato" in e for e in ctx.exception.errors))
        req = self.create(self.obra, [("notebook", 1)],
                          slots={"notebook-1": {**base, "motivo": "troca", "patrimonio": "150001",
                                "justificativa": "Tela quebrada."}})
        self.assertEqual(req.slots[0].patrimonio_substituir, "150001")

    def test_obra_so_pede_para_as_proprias_obras(self):
        with self.assertRaises(L.LocacaoError):
            self.create(self.obra, [("notebook", 1)], filial="M.451")
        client = app.test_client()
        self.login(client, self.obra)
        form = _form([("notebook", 1)], _full([("notebook", 1)]))
        form.add("filial", "M.451")
        form.add("de_acordo", (io.BytesIO(b"%PDF-1.4"), "ok.pdf"))
        response = client.post("/locacao/nova", data=form, content_type="multipart/form-data")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(RentalRequest.query.count(), 0)
        # A obra também não aprova (rota da sede).
        req = self.create(self.obra, [("notebook", 1)])
        response = client.post(f"/locacao/{req.id}/aprovar")
        self.assertEqual(response.status_code, 302)
        db.session.refresh(req)
        self.assertEqual(req.status, R.STATUS_AGUARDANDO)

    def test_de_acordo_obrigatorio_e_tipo(self):
        data = L.read_form(_form([("notebook", 1)], _full([("notebook", 1)])))
        with self.assertRaises(L.LocacaoError):
            L.create_request("M.450", data, None, self.obra, ["M.450"])
        bad = FileStorage(stream=io.BytesIO(b"MZ..."), filename="x.exe")
        with self.assertRaises(L.LocacaoError):
            L.create_request("M.450", data, bad, self.obra, ["M.450"])
        fake_pdf = FileStorage(stream=io.BytesIO(b"nao sou pdf"), filename="x.pdf")
        with self.assertRaises(L.LocacaoError):
            L.create_request("M.450", data, fake_pdf, self.obra, ["M.450"])
        eml = FileStorage(stream=io.BytesIO(b"From: gerente@exemplo.test\r\nSubject: De acordo\r\n\r\nDe acordo."),
                          filename="de acordo.eml")
        req = L.create_request("M.450", data, eml, self.obra, ["M.450"])
        db.session.commit()
        self.assertTrue(os.path.isfile(L.de_acordo_path(req)))
        self.assertTrue(L.de_acordo_path(req).startswith(os.path.join(TMP, "de_acordo")))

    def test_numero_sequencial(self):
        a = self.create(self.sede, [("tablet", 1)])
        b = self.create(self.sede, [("tablet", 1)])
        self.assertEqual(a.numero, f"LOC-{a.id:06d}")
        self.assertEqual(b.id, a.id + 1)
        self.assertRegex(L.email_subject(a), r"^\[ATLAS LOC-\d{6}\] Solicitação de locação — M\.450$")


class AprovacaoTests(LocacaoTestCase):
    def test_sede_nao_precisa_de_aprovacao(self):
        req = self.create(self.sede, [("notebook", 1)])
        self.assertEqual(req.status, R.STATUS_APROVADA)
        self.assertTrue(L.send_to_emc(req, "sede1").ok)
        self.assertEqual(req.status, R.STATUS_ENVIADA)
        self.assertTrue(all(s.status == S.STATUS_ENVIADO_EMC for s in req.slots))

    def test_copia_para_solicitante_e_aprovador(self):
        req = self.create(self.obra, [("notebook", 1)])
        self.assertEqual(L.email_cc(req), [self.obra.email])
        L.approve(req, self.sede)
        self.assertEqual(L.email_cc(req), [self.obra.email, self.sede.email])
        # Sede abre e se aprova: o e-mail dela vai uma vez só.
        req2 = self.create(self.sede, [("notebook", 1)])
        self.assertEqual(L.email_cc(req2), [self.sede.email])

    def test_rejeicao_exige_justificativa(self):
        req = self.create(self.obra, [("notebook", 1)])
        with self.assertRaises(L.LocacaoError):
            L.reject(req, self.sede, "   ")
        self.assertEqual(req.status, R.STATUS_AGUARDANDO)
        L.reject(req, self.sede, "Falta o De Acordo do gerente correto.")
        self.assertEqual(req.status, R.STATUS_REJEITADA)
        self.assertIn("gerente correto", req.rejection_reason)
        with self.assertRaises(L.LocacaoError):
            L.reject(req, self.obra, "obra não rejeita")

    def test_reenvio_mantem_numero(self):
        req = self.create(self.obra, [("notebook", 1)])
        numero = req.numero
        L.reject(req, self.sede, "Peça 2 notebooks.")
        db.session.commit()
        data = L.read_form(_form([("notebook", 2)], _full([("notebook", 2)])))
        L.resubmit(req, data, None, self.obra, ["M.450"])
        db.session.commit()
        self.assertEqual(req.numero, numero)
        self.assertEqual(req.status, R.STATUS_REENVIADA)
        self.assertEqual(len(req.slots), 2)
        self.assertIn("reenviada", [e.status for e in req.events])
        L.approve(req, self.sede)
        self.assertTrue(L.send_to_emc(req, "sede1").ok)
        self.assertEqual(req.status, R.STATUS_ENVIADA)

    def test_email_tem_numero_tabela_e_colaborador(self):
        req = self.create(self.sede, [("desktop", 1)])
        html = L.email_html(req)
        self.assertIn(req.numero, html)
        self.assertIn("23240", html)
        self.assertIn("Colaborador Teste desktop 1", html)


class ModeloEmailTests(LocacaoTestCase):
    def test_modelo_personalizado_vale_no_envio(self):
        req = self.create(self.sede, [("notebook", 1)], observacao="Urgente <b>já</b>")
        cred = db.session.get(EmcCredential, 1) or EmcCredential(id=1)
        cred.locacao_subject_template = "Pedido {{ numero }} / {{ filial }}"
        cred.locacao_body_template = "<p>Olá EMC, {{ total }} item(ns).</p>{{ vagas }}{{ observacao }}{{ desconhecido }}"
        db.session.add(cred)
        db.session.commit()
        self.assertEqual(L.email_subject(req), f"Pedido {req.numero} / M.450")
        html = L.email_html(req)
        self.assertIn("1 item(ns)", html)
        self.assertIn("Colaborador Teste notebook 1", html)
        self.assertIn("Urgente &lt;b&gt;já&lt;/b&gt;", html)  # observação escapada
        self.assertIn("{{ desconhecido }}", html)  # marcador desconhecido fica como está
        # Modelo sem {{ aviso_chamado }}: o aviso do TICKET volta sozinho no começo do corpo.
        self.assertTrue(html.startswith(str(L.email_values(req)["aviso_chamado"])))
        self.assertIn("TICKET (chamado)", html)
        cred.locacao_subject_template = "Pedido de locação {{ filial }}"  # sem o número
        self.assertEqual(L.email_subject(req), f"[ATLAS {req.numero}] Pedido de locação M.450")
        cred.locacao_body_template = None
        padrao = L.email_html(req)
        self.assertIn("Solicitamos a locação", padrao)  # vazio = padrão
        self.assertEqual(padrao.count("TICKET (chamado)"), 1)  # o padrão já tem o aviso: não repete

    def test_tela_do_modelo_salva_e_mostra_previa(self):
        admin = _user("admin1", admin=True)
        req = self.create(self.sede, [("desktop", 1)])
        client = app.test_client()
        self.login(client, admin)
        self.assertEqual(client.get("/configuracoes/emc/locacao/modelo").status_code, 200)
        exemplo = client.post("/configuracoes/emc/locacao/modelo/previa",
                              data={"subject": L.DEFAULT_SUBJECT, "body": L.DEFAULT_BODY}).get_json()
        self.assertEqual(exemplo["subject"], "[ATLAS LOC-000123] Solicitação de locação — Filial de exemplo")
        self.assertIn("Colaborador Exemplo", exemplo["html"])
        real = client.post("/configuracoes/emc/locacao/modelo/previa",
                           data={"subject": "X {{ numero }}", "body": "{{ itens }}", "filial": str(req.id)}).get_json()
        self.assertEqual(real["subject"], f"X {req.numero}")
        self.assertIn("junto dos desktops", real["html"])
        client.post("/configuracoes/emc/locacao/modelo", data={"subject": "Novo {{ numero }}", "body": "<p>Corpo</p>"})
        cred = db.session.get(EmcCredential, 1)
        db.session.refresh(cred)
        self.assertEqual(cred.locacao_subject_template, "Novo {{ numero }}")
        self.assertEqual(cred.locacao_template_updated_by, "admin1")
        client.post("/configuracoes/emc/locacao/modelo", data={"action": "restore"})
        db.session.refresh(cred)
        self.assertIsNone(cred.locacao_subject_template)
        self.assertIsNone(cred.locacao_body_template)


# --- Parte 2 -------------------------------------------------------------------------------------


def _remessa(nf, contrato="23240", patrimonios=("162101",), descricao="NOTEBOOK LENOVO E14", loc=None):
    nfe = L.NfeData(nf_numero=nf, nat_op="Remessa de Locação", emitente_cnpj=EMC_CNPJ, emitente_nome="EMC TECNOLOGIA LTDA",
                    contrato=contrato, info=f"CONTRATO No {contrato}" + (f" {loc}" if loc else ""),
                    loc_citados=[loc] if loc else [], emitida_em=datetime.utcnow(),
                    itens=[L.NfeItem(p, descricao) for p in patrimonios])
    return L.register_nfe(nfe)


def _comprovante(patrimonios, ticket=None, contrato="23240", os_numero="300001"):
    """Comprovante de entrega lido (como em comprovantes_emc.process_receipts)."""
    linked = L.apply_receipt(os_numero, list(patrimonios), datetime.utcnow().date(), ticket=ticket, contrato=contrato)
    db.session.commit()
    return linked


class ParserTests(unittest.TestCase):
    def test_chamado_do_comprovante(self):
        from atlas.comprovante_pdf import TICKET_RE

        texto = "GESTOR: Fulano de Teste\nDEPARTAMENTO: TI\nTICKET: CHAMDO: LOC-000123\nNº ITEM MODELO"
        self.assertEqual(TICKET_RE.search(texto).group(1).strip(), "CHAMDO: LOC-000123")
        self.assertEqual(L.ticket_request_id("CHAMDO: LOC-000123"), 123)
        self.assertEqual(L.ticket_request_id("LOC 7"), 7)
        self.assertEqual(L.ticket_request_id("CHAMADO: 000045"), 45)
        self.assertEqual(L.ticket_request_id("CHAMADO #56577"), 56577)  # número que não é de solicitação
        self.assertIsNone(L.ticket_request_id("CHAMADOS 12 E 13"))  # ambíguo
        self.assertIsNone(L.ticket_request_id(""))
        self.assertIsNone(L.ticket_request_id("ENTREGA URGENTE"))

    def test_nfe_real_de_exemplo(self):
        with open(FIXTURE, "rb") as fh:
            nfe = L.parse_nfe_xml(fh.read())
        self.assertEqual(nfe.nf_numero, "101553")
        self.assertEqual(nfe.contrato, "23240")
        self.assertEqual(nfe.os_numero, "130266")
        self.assertEqual(nfe.movimentacao, "130311")
        self.assertEqual(nfe.contato, "FULANO DE TESTE")
        self.assertEqual([i.patrimonio for i in nfe.itens], ["162101"])
        self.assertNotIn("PAT", nfe.itens[0].descricao)
        self.assertEqual(nfe.chave, "31261111222333000181550010001015531000000000")
        self.assertEqual(nfe.emitida_em, datetime(2026, 11, 10, 12, 15))  # UTC
        self.assertTrue(nfe.destino_matriz)
        self.assertTrue(L.is_remessa_locacao(nfe, EMC_CNPJ))
        self.assertTrue(L.is_remessa_locacao(nfe, None))  # sem CNPJ: nome com "EMC"
        self.assertFalse(L.is_remessa_locacao(nfe, "00000000000000"))

    def test_rejeita_entidades(self):
        evil = b'<?xml version="1.0"?><!DOCTYPE x [<!ENTITY a "aaaa">]><nfeProc>&a;</nfeProc>'
        with self.assertRaises(L.NfeError):
            L.parse_nfe_xml(evil)


class VinculoTests(LocacaoTestCase):
    def test_vinculo_pelo_chamado_do_comprovante(self):
        req = self.sent()
        with open(FIXTURE, "rb") as fh:
            result = L.register_nfe(L.parse_nfe_xml(fh.read()))
        self.assertEqual((result.linked, result.waiting), (0, 1))
        item = EmcRemessaItem.query.one()
        self.assertEqual(item.vinculo, I.VINCULO_AGUARDANDO)  # remessa sem comprovante: espera
        self.assertNotIn(item, L.pending_items())
        self.assertIn(item, L.waiting_items())
        self.assertIsNone(req.slots[0].patrimonio)  # saldo sozinho não vincula mais
        self.assertEqual(_comprovante(["162101"], ticket=f"CHAMADO: {req.numero}"), 1)
        slot = req.slots[0]
        self.assertEqual(slot.patrimonio, "162101")
        self.assertEqual(slot.status, S.STATUS_RECEBIDO_SEDE)  # o comprovante é a chegada à sede
        self.assertIn("comprovante de entrega", slot.received_sede_by)
        self.assertEqual(req.status, R.STATUS_EM_ENTREGA)  # sem saldo, mas ainda não chegou à obra
        self.assertEqual((item.vinculo, item.chamado), (I.VINCULO_AUTO, f"CHAMADO: {req.numero}"))
        rem = EmcRemessa.query.one()
        self.assertEqual((rem.filial, rem.os_numero, rem.movimentacao), ("M.450", "130266", "130311"))
        self.assertIsNotNone(rem.comprovante_em)
        note = [e for e in req.events if e.status == "vinculo"][-1].note
        self.assertIn("chamado do comprovante", note)
        self.assertEqual(_comprovante(["162101"], ticket=f"CHAMADO: {req.numero}"), 0)  # lido de novo: nada muda
        self.assertEqual(EmcComprovanteRef.query.count(), 1)

    def test_comprovante_antes_da_remessa(self):
        req = self.sent()
        self.assertEqual(_comprovante(["162101"], ticket=req.numero), 0)  # ainda não há remessa
        result = _remessa("200005")
        self.assertEqual(result.linked, 1)
        self.assertEqual(req.slots[0].patrimonio, "162101")

    def test_chamado_que_nao_e_de_solicitacao_vai_para_pendencias(self):
        old = self.sent()
        new = self.sent()
        _remessa("200001")
        _comprovante(["162101"], ticket="CHAMADO #56577")
        item = EmcRemessaItem.query.one()
        self.assertEqual(item.vinculo, I.VINCULO_SUGERIDO)
        self.assertEqual(item.suggested_request_id, old.id)  # a mais antiga com saldo
        self.assertIn("não é de nenhuma solicitação", item.chamado_nota)
        self.assertIn(item, L.pending_items())
        self.assertIsNone(item.slot_id)
        L.confirm_link(item, new, self.sede)  # a sede escolhe outra
        self.assertEqual(new.slots[0].patrimonio, "162101")
        self.assertEqual(new.slots[0].status, S.STATUS_RECEBIDO_SEDE)  # o comprovante já tinha chegado
        self.assertEqual(item.vinculo, I.VINCULO_MANUAL)
        with self.assertRaises(L.LocacaoError):
            L.confirm_link(item, old, self.obra)

    def test_loc_no_infcpl_so_sugere(self):
        self.sent()
        cited = self.sent()
        _remessa("200002", loc=cited.numero)
        _comprovante(["162101"])  # comprovante sem TICKET
        item = EmcRemessaItem.query.one()
        self.assertEqual(item.vinculo, I.VINCULO_SUGERIDO)
        self.assertEqual(item.suggested_request_id, cited.id)
        self.assertIn("não tem chamado", item.chamado_nota)
        self.assertIsNone(item.slot_id)
        self.assertTrue(all(s.patrimonio is None for s in cited.slots))

    def test_chamado_de_outra_filial_ou_sem_saldo_nao_vincula(self):
        outra = self.sent(filial="M.451")
        _remessa("200004", contrato="23240")  # remessa de M.450
        _comprovante(["162101"], ticket=outra.numero)
        item = EmcRemessaItem.query.one()
        self.assertIsNone(item.slot_id)
        self.assertIn("é da filial M.451", item.chamado_nota)
        self.assertIn(item, L.pending_items())
        desktop = self.sent(lines=(("desktop", 1),))  # saldo de desktop/monitor, não de notebook
        _remessa("200006", patrimonios=("162102",))
        _comprovante(["162102"], ticket=desktop.numero, os_numero="300002")
        item2 = EmcRemessaItem.query.filter_by(patrimonio="162102").one()
        self.assertEqual((item2.vinculo, item2.suggested_request_id), (I.VINCULO_SUGERIDO, desktop.id))
        self.assertIn("não tem saldo de notebook", item2.chamado_nota)

    def test_remover_da_lista_de_pendencias(self):
        _remessa("200003")
        _remessa("200007", patrimonios=("162109",))
        _comprovante(["162101", "162109"])
        items = EmcRemessaItem.query.order_by(EmcRemessaItem.id).all()
        self.assertTrue(all(i.vinculo == I.VINCULO_SEM for i in items))
        self.assertEqual(len(L.pending_items()), 2)
        with self.assertRaises(L.LocacaoError):
            L.remove_items(items, "", self.obra)  # só a sede
        self.assertEqual(L.remove_items(items, "", self.sede), 2)  # em lote, motivo opcional
        self.assertEqual(L.pending_items(), [])
        self.assertEqual(items[0].fora_motivo, L.REMOVIDO_PADRAO)
        self.assertEqual(L.removed_count(), 2)
        L.restore_item(items[1], self.sede)
        self.assertEqual(L.pending_items(), [items[1]])
        # Removido continua fora com comprovante sem chamado, mas volta (vinculado) se o chamado for de uma solicitação.
        _comprovante(["162101"], os_numero="300003")
        self.assertEqual(items[0].vinculo, I.VINCULO_FORA)
        req = self.sent()
        _comprovante(["162101"], ticket=req.numero, os_numero="300004")
        self.assertEqual(req.slots[0].patrimonio, "162101")

    def test_aguardando_comprovante_vira_pendencia(self):
        self.sent()
        _remessa("200008")
        item = EmcRemessaItem.query.one()
        self.assertEqual(L.pending_items(), [])
        item.created_at -= timedelta(days=L.AGUARDANDO_DIAS + 1)
        db.session.commit()
        self.assertEqual(L.pending_items(), [item])
        self.assertEqual(L.waiting_items(), [])

    def test_tela_recebidos_e_remocao(self):
        _remessa("200009")
        _comprovante(["162101"], ticket="CHAMADO #56577")
        item = EmcRemessaItem.query.one()
        client = app.test_client()
        self.login(client, self.sede)
        page = client.get("/locacao/recebidos").get_data(as_text=True)
        self.assertIn("CHAMADO #56577", page)
        self.assertIn("Remover da lista", page)
        for aba in ("aguardando", "removidos"):
            self.assertEqual(client.get(f"/locacao/recebidos?aba={aba}").status_code, 200)
        client.post("/locacao/recebidos/remover", data={"item_id": [str(item.id)], "motivo": "Pedido feito fora do ATLAS"})
        db.session.refresh(item)
        self.assertEqual((item.vinculo, item.fora_motivo), (I.VINCULO_FORA, "Pedido feito fora do ATLAS"))
        self.assertIn("162101", client.get("/locacao/recebidos?aba=removidos").get_data(as_text=True))
        client.post(f"/locacao/item/{item.id}/restaurar")
        db.session.refresh(item)
        self.assertEqual(item.vinculo, I.VINCULO_SEM)
        obra = app.test_client()
        self.login(obra, self.obra)
        self.assertIn(obra.post("/locacao/recebidos/remover", data={"item_id": [str(item.id)]}).status_code, (302, 403))
        db.session.refresh(item)
        self.assertEqual(item.vinculo, I.VINCULO_SEM)

    def test_solicitacao_de_outra_filial_nao_e_candidata(self):
        self.sent(filial="M.451")
        _remessa("200004", contrato="23240")
        _comprovante(["162101"])
        self.assertEqual(EmcRemessaItem.query.one().vinculo, I.VINCULO_SEM)

    def test_transferencia_entre_obras_nao_abate_saldo(self):
        from atlas import data_sync

        req = self.sent(filial="M.451")
        today = datetime.utcnow().date().isoformat()
        api_items = [
            # Item já no cache (M.450) que a EMC transferiu para M.451: mesma nfRemessa, outro contrato.
            {"serie": "SERIE0150001", "numeroContrato": "23241", "imobilizado": "150001", "modelo": "NOTEBOOK DELL LATITUDE",
             "nfRemessa": 90001, "dataInicio": today, "cnpj": "x"},
            {"serie": "SERIE0150002", "numeroContrato": "23241", "imobilizado": "150002", "modelo": "NOTEBOOK DELL LATITUDE",
             "nfRemessa": 90002, "dataInicio": "2025-01-10", "cnpj": "x"},
        ]
        self._sync_with(data_sync, api_items)
        self.assertEqual(EmcRemessa.query.count(), 0)
        self.assertEqual(req.saldo_total, 1)
        # Já um item novo de verdade (série nova, NF nova) gera remessa pela API e o comprovante liga.
        api_items.append({"serie": "SERIE0170000", "numeroContrato": "23241", "imobilizado": "170000",
                          "modelo": "NOTEBOOK LENOVO E14", "nfRemessa": 101700, "dataInicio": today, "cnpj": "x"})
        self._sync_with(data_sync, api_items)
        rem = EmcRemessa.query.one()
        self.assertEqual((rem.nf_numero, rem.origem, rem.filial), ("101700", EmcRemessa.ORIGEM_API, "M.451"))
        _comprovante(["170000"], ticket=req.numero, contrato="23241")
        db.session.refresh(req)
        self.assertEqual(req.slots[0].patrimonio, "170000")
        # Depois o item novo é transferido de volta: continua a mesma NF, nada muda no saldo de M.450.
        m450 = self.sent(filial="M.450")
        api_items[-1]["numeroContrato"] = "23240"
        self._sync_with(data_sync, api_items)
        self.assertEqual(m450.saldo_total, 1)
        self.assertEqual(EmcRemessaItem.query.count(), 1)

    def _sync_with(self, data_sync, api_items):
        from unittest import mock

        from atlas.security import encrypt_secret

        if db.session.get(EmcCredential, 1) is None:
            db.session.add(EmcCredential(id=1, cnpj="x", api_key_encrypted=encrypt_secret("k")))
            db.session.commit()
        with mock.patch.object(data_sync.EmcClient, "list_contract_items", return_value=[dict(i) for i in api_items]), \
                mock.patch.object(data_sync.EmcClient, "__init__", return_value=None):
            count, _removed, error = data_sync.sync_emc("teste")
        self.assertIsNone(error)
        db.session.commit()

    def test_xml_completa_remessa_da_api(self):
        req = self.sent()
        today = datetime.utcnow().date()
        ci = EmcContractItem(serie="SERIE0162101", serial_key="E0162101", numero_contrato="23240", imobilizado="162101",
                             modelo="NOTEBOOK LENOVO E14", nf_remessa="101553", data_inicio=today.isoformat())
        db.session.add(ci)
        L.register_api_items([ci])
        db.session.commit()
        _comprovante(["162101"], ticket=req.numero)
        self.assertEqual(req.slots[0].patrimonio, "162101")
        with open(FIXTURE, "rb") as fh:
            result = L.register_nfe(L.parse_nfe_xml(fh.read()))
        self.assertEqual(result.new_items, 0)  # patrimônio já estava: não duplica nem abate de novo
        rem = EmcRemessa.query.one()
        self.assertEqual((rem.origem, rem.os_numero, rem.contato), (EmcRemessa.ORIGEM_XML, "130266", "FULANO DE TESTE"))

    def test_entrega_parcial_e_encerrar_saldo(self):
        req = self.sent(lines=(("notebook", 3),))
        _remessa("200010", patrimonios=("170001",))
        _comprovante(["170001"], ticket=req.numero)
        self.assertEqual(req.status, R.STATUS_PARCIAL)
        with self.assertRaises(L.LocacaoError):
            L.close_saldo(req, self.sede, "")
        self.assertEqual(L.close_saldo(req, self.sede, "EMC informou que não vai atender."), 2)
        self.assertEqual(req.status, R.STATUS_EM_ENTREGA)  # o notebook entregue ainda não chegou à obra
        L.confirm_receipt(req, [req.slots[0].id], self.obra)
        self.assertEqual(req.status, R.STATUS_ENCERRADA)
        _remessa("200011", patrimonios=("170002",))
        _comprovante(["170002"], ticket=req.numero, os_numero="300009")
        item = EmcRemessaItem.query.filter_by(patrimonio="170002").one()
        self.assertEqual(item.vinculo, I.VINCULO_SEM)  # o chamado é de uma solicitação encerrada
        self.assertIn("Encerrada", item.chamado_nota)


class VagaTests(LocacaoTestCase):
    def test_atendida_so_com_todas_as_vagas_concluidas(self):
        req = self.sent(lines=(("notebook", 2),))
        _remessa("200030", patrimonios=("170021", "170022"))
        _comprovante(["170021", "170022"], ticket=req.numero)
        a, b = req.slots
        self.assertEqual(req.status, R.STATUS_EM_ENTREGA)
        L.confirm_receipt(req, [a.id], self.obra)
        self.assertEqual(req.status, R.STATUS_EM_ENTREGA)
        L.confirm_receipt(req, [b.id], self.obra)
        self.assertEqual(req.status, R.STATUS_ATENDIDA)

        # Já gravada como "Atendida" pela regra antiga, com vaga a caminho: o ajuste único corrige.
        from atlas import db_migrations

        outra = self.sent()
        _remessa("200031", patrimonios=("170023",))
        _comprovante(["170023"], ticket=outra.numero)
        outra.status = R.STATUS_ATENDIDA
        db.session.commit()
        db_migrations._recompute_rental_requests()
        self.assertEqual((outra.status, req.status), (R.STATUS_EM_ENTREGA, R.STATUS_ATENDIDA))
        # E aparece no filtro padrão da lista (que esconde só as terminadas).
        client = app.test_client()
        self.login(client, self.sede)
        html = client.get("/locacao/").get_data(as_text=True)
        self.assertIn(outra.numero, html)
        self.assertNotIn(f">{req.numero}<", html)

    def test_troca_de_patrimonios_entre_vagas_e_recebimento(self):
        req = self.sent(lines=(("notebook", 2),))
        _remessa("200020", patrimonios=("170011", "170012"))
        _comprovante(["170011", "170012"], ticket=req.numero)
        a, b = req.slots
        self.assertEqual((a.patrimonio, b.patrimonio), ("170011", "170012"))
        with self.assertRaises(L.LocacaoError):  # patrimônio duplicado
            L.reassign(req, {a.id: "170011", b.id: "170011"}, self.obra)
        self.assertEqual(L.reassign(req, {a.id: "170012", b.id: "170011"}, self.obra), 2)
        self.assertEqual((a.patrimonio, b.patrimonio), ("170012", "170011"))
        self.assertEqual(b.status, S.STATUS_RECEBIDO_SEDE)  # o andamento acompanha a máquina
        troca = [e for e in req.events if e.status == "troca"][-1]
        self.assertIn("obra", troca.note)
        self.assertEqual(L.confirm_receipt(req, [a.id, b.id], self.obra), 2)
        self.assertTrue(all(s.status == S.STATUS_CONCLUIDO for s in req.slots))

    def test_troca_concluida_gera_devolucao_pendente(self):
        slots = {"notebook-1": {"matricula": "90001", "nome": "Colaborador Teste", "motivo": "troca", "patrimonio": "150001",
                                "justificativa": "Tela quebrada."}}
        req = self.create(self.sede, [("notebook", 1)], slots=slots)
        L.send_to_emc(req, "teste")
        _remessa("200030", patrimonios=("170021",))
        _comprovante(["170021"], ticket=req.numero)
        slot = req.slots[0]
        self.assertEqual(L.pending_returns(), [])  # só depois de concluída
        L.confirm_receipt(req, [slot.id], self.obra)
        db.session.commit()
        self.assertEqual(L.pending_returns(["M.450"]), [slot])
        ret = ReturnRequest(filial="M.450", filial_codigo="0450", requested_by="obra1", requested_at=datetime.utcnow())
        ret.items.append(ReturnRequestItem(patrimonio="150001"))
        db.session.add(ret)
        db.session.commit()
        self.assertEqual(L.pending_returns(), [])
        self.assertEqual(L.linked_return(slot), ret)
        self.assertEqual(L.rentals_for_return(ret), [slot])

    def test_stage_days(self):
        req = self.sent()
        for e in req.events:
            e.at = e.at - timedelta(days=3)
        req.requested_at -= timedelta(days=3)
        db.session.commit()
        days = req.slots[0].stage_days()
        self.assertEqual(days["total"], 3)
        self.assertEqual(days[S.STATUS_ENVIADO_EMC], 3)


class EnvioObraTests(LocacaoTestCase):
    """"Enviado à obra" pela nota de movimentação da sede (0001) para a obra na view do Protheus."""

    def _mov(self, dia, descri, origem="0001", destino="0450", fornecedor="MILPLAN ENGENHARIA S.A", nota="21922/01"):
        from atlas.devolucoes import Movement

        return Movement(data=dia, nota=nota, descri=descri, fornecedor=fornecedor, origem=origem, destino=destino)

    def test_movimentacao_da_sede_para_a_obra(self):
        req = self.sent()
        _remessa("200040", patrimonios=("191175",))
        _comprovante(["191175"], ticket=req.numero)
        slot = req.slots[0]
        self.assertEqual(slot.status, S.STATUS_RECEBIDO_SEDE)
        hoje = L._received_day(slot)
        descri = "NOTEBOOK DELL PRO 14 - PAT: 191175 - NFE: 89036"
        ignoradas = [
            self._mov(hoje - timedelta(days=2), descri),  # antes do comprovante
            self._mov(hoje, descri, origem="0450", destino="0001"),  # obra -> sede (devolução)
            self._mov(hoje, descri, destino="0001", fornecedor="EMC TECNOLOGIA LTDA"),  # devolução à EMC
            self._mov(hoje, "NOTEBOOK DELL PRO 14 - PAT: 1911750 - NFE: 191175"),  # outro patrimônio / número da NF
        ]
        result = L.check_progress(ignoradas)
        self.assertEqual((result.checked, result.advanced), (1, 0))
        self.assertEqual(slot.status, S.STATUS_RECEBIDO_SEDE)
        result = L.check_progress(ignoradas + [self._mov(hoje, descri)])  # mesmo dia do comprovante vale
        self.assertEqual(result.advanced, 1)
        self.assertEqual(slot.status, S.STATUS_ENVIADO_OBRA)
        self.assertEqual(slot.sent_obra_source, f"Nota 21922/01 de {hoje:%d/%m/%Y} (0001 → 0450)")

    def test_destino_diferente_da_obra_avisa_no_historico(self):
        req = self.sent()
        _remessa("200041", patrimonios=("191176",))
        _comprovante(["191176"], ticket=req.numero)
        dia = L._received_day(req.slots[0]) + timedelta(days=1)
        L.check_progress([self._mov(dia, "NOTEBOOK - PAT: 191176", destino="0452")])
        self.assertEqual(req.slots[0].status, S.STATUS_ENVIADO_OBRA)
        note = [e for e in req.events if e.status == S.STATUS_ENVIADO_OBRA][-1].note
        self.assertIn("destino 0452", note)

    def test_sem_comprovante_nao_confere_e_confirmacao_manual(self):
        req = self.sent()
        _remessa("200042", patrimonios=("191177",))
        item = EmcRemessaItem.query.one()
        L.confirm_link(item, req, self.sede)  # vinculado à mão, sem comprovante
        slot = req.slots[0]
        self.assertEqual(slot.status, S.STATUS_REMESSA)
        self.assertEqual(L.check_progress([]).checked, 0)  # só vagas recebidas na sede
        L.confirm_received_sede(slot, self.sede)  # vale para qualquer tipo
        self.assertEqual(slot.status, S.STATUS_RECEBIDO_SEDE)
        _comprovante(["191177"], ticket=req.numero)  # comprovante depois: não muda nada
        self.assertEqual(slot.status, S.STATUS_RECEBIDO_SEDE)

    def test_comprovante_depois_do_vinculo_manual_marca_a_sede(self):
        req = self.sent(lines=(("desktop", 1),))
        _remessa("200043", patrimonios=("191178",), descricao="COMPUTADOR DELL OPTIPLEX")
        item = EmcRemessaItem.query.one()
        L.confirm_link(item, req, self.sede)
        _comprovante(["191178"], os_numero="300050")  # sem TICKET: o vínculo manual fica, a vaga chega à sede
        slot = next(sl for sl in req.slots if sl.patrimonio == "191178")
        self.assertEqual(slot.status, S.STATUS_RECEBIDO_SEDE)
        self.assertIn("O.S. 300050", slot.received_sede_by)

    def test_nome_do_campo_no_protheus(self):
        from atlas.protheus import FEATURES

        self.assertEqual(FEATURES["devolucao"].label, "Movimentação de dispositivos")


class PerfilDeAcordoTests(LocacaoTestCase):
    def _data(self, lines, slots, observacao=""):
        return L.read_form(_form(lines, slots, observacao))

    def test_desktop_sem_monitor(self):
        lines = [("desktop", 2)]
        slots = _full(lines)
        slots["desktop-1"].update({"monitor_campo": "1", "monitor": "1"})
        slots["desktop-2"].update({"monitor_campo": "1"})  # caixa desmarcada: não vem no formulário
        req = self.create(self.sede, lines, slots=slots)
        self.assertEqual([s.tipo for s in req.slots], ["desktop", "monitor", "desktop"])
        self.assertEqual(req.slots[1].parent_slot_id, req.slots[0].id)
        self.assertEqual([(l.tipo, l.quantidade, l.origem) for l in req.lines],
                         [("desktop", 2, "pedido"), ("monitor", 1, "desktop")])
        values = L.form_values(req)["values"]
        self.assertEqual((values["desktop-1__monitor"], values["desktop-2__monitor"]), ("1", "0"))
        # Nenhum desktop com monitor: não há linha automática de monitores.
        slots["desktop-1"].pop("monitor")
        req2 = self.create(self.sede, lines, slots=slots)
        self.assertEqual([s.tipo for s in req2.slots], ["desktop", "desktop"])
        self.assertEqual([l.tipo for l in req2.lines], ["desktop"])
        # Sem o campo (formulário antigo): o monitor vai.
        req3 = self.create(self.sede, [("desktop", 1)])
        self.assertEqual([s.tipo for s in req3.slots], ["desktop", "monitor"])

    def test_perfil_do_notebook_e_justificativa(self):
        lines = [("notebook", 2), ("tablet", 1)]
        slots = _full(lines)
        slots["notebook-1"]["perfil"] = "alto_desempenho"
        slots["notebook-2"]["perfil"] = "padrao"
        data = self._data(lines, slots)
        errors = L.validate("M.450", data, self.sede, ["M.450"])
        self.assertEqual(len(errors), 1)
        self.assertIn("Alto Desempenho, a justificativa é obrigatória", errors[0])
        slots["notebook-1"]["justificativa"] = "Modelagem 3D e renderização."
        slots["tablet-1"]["justificativa"] = "Uso em campo."
        slots["tablet-1"]["perfil"] = "alto_desempenho"  # perfil só vale para notebook: ignorado
        req = self.create(self.sede, lines, slots=slots)
        n1, n2, tab = req.slots
        self.assertEqual((n1.perfil, n1.justificativa), ("alto_desempenho", "Modelagem 3D e renderização."))
        self.assertEqual((n2.perfil, n2.justificativa), ("padrao", None))
        self.assertEqual((tab.perfil, tab.justificativa), (None, "Uso em campo."))
        html = L.email_html(req)
        self.assertIn("Alto Desempenho", html)
        self.assertIn("Modelagem 3D", html)
        slots["notebook-1"]["perfil"] = "intermediario"
        slots["notebook-1"]["justificativa"] = ""
        errors = L.validate("M.450", self._data(lines, slots), self.sede, ["M.450"])
        self.assertIn("Intermediário, a justificativa é obrigatória", errors[0])
        slots["notebook-1"]["perfil"] = "turbo"
        self.assertIn("escolha o perfil", L.validate("M.450", self._data(lines, slots), self.sede, ["M.450"])[0])

    def test_de_acordo_dispensado_so_na_troca(self):
        slots = {"notebook-1": {"matricula": "90001", "nome": "Colaborador Teste", "motivo": "troca", "patrimonio": "150001",
                                "justificativa": "Tela quebrada."}}
        data = self._data([("notebook", 1)], slots)  # 150001 já é item de contrato da M.450 (setUp)
        req = L.create_request("M.450", data, None, self.sede, ["M.450"])  # Troca: sem De Acordo
        db.session.commit()
        self.assertIsNone(req.de_acordo_file)
        self.assertNotIn("segue anexo", L.email_html(req))
        self.assertTrue(L.send_to_emc(req, "teste").ok)
        with self.assertRaises(L.LocacaoError) as ctx:  # Aquisição: obrigatório
            L.create_request("M.450", self._data([("notebook", 1)], _full([("notebook", 1)])), None, self.sede, ["M.450"])
        self.assertIn("De Acordo", str(ctx.exception))
        db.session.rollback()
        req2 = self.create(self.sede, [("notebook", 1)])
        self.assertIn("segue anexo", L.email_html(req2))

    def test_uma_modalidade_por_solicitacao(self):
        mixed = _full([("notebook", 2)])
        mixed["notebook-1"].update({"motivo": "troca", "patrimonio": "150001"})
        data = self._data([("notebook", 2)], mixed)
        self.assertIsNone(data.modalidade)
        self.assertIn(L.MODALIDADE_MISTA, L.validate("M.450", data, self.sede, ["M.450"]))
        with self.assertRaises(L.LocacaoError) as ctx:
            L.create_request("M.450", data, _pdf(), self.sede, ["M.450"])
        self.assertIn("uma só modalidade", str(ctx.exception))
        db.session.rollback()
        # Campo `modalidade` do formulário vale para todas as vagas (o motivo de cada uma é ignorado).
        form = _form([("notebook", 1), ("desktop", 1)], _full([("notebook", 1), ("desktop", 1)]))
        form.setlist("modalidade", ["troca"])
        form.setlist("notebook-1__patrimonio", ["150001"])
        data = L.read_form(form)
        self.assertEqual(data.modalidade, "troca")
        self.assertEqual({s.motivo for s in data.slots if not s.generated}, {"troca"})
        self.assertIn("Desktop 1: na Troca, informe o patrimônio a substituir.",
                      L.validate("M.450", data, self.sede, ["M.450"]))
        # Aquisição: patrimônio (inclusive do monitor do desktop) é descartado.
        form.setlist("modalidade", ["aquisicao"])
        form.setlist("desktop-1-monitor__patrimonio", ["150001"])
        data = L.read_form(form)
        self.assertEqual({(s.motivo, s.patrimonio_substituir) for s in data.slots}, {("aquisicao", "")})
        self.assertEqual(L.validate("M.450", data, self.sede, ["M.450"]), [])
        # Formulário mostra a escolha.
        client = app.test_client()
        self.login(client, self.sede)
        page = client.get("/locacao/nova?filial=M.450").get_data(as_text=True)
        self.assertIn('name="modalidade"', page)
        self.assertNotIn("__motivo", page)

    def test_email_da_troca_usa_modelo_proprio(self):
        slots = {"notebook-1": {"matricula": "90001", "nome": "Colaborador Teste", "motivo": "troca",
                                "patrimonio": "150001", "perfil": "alto_desempenho",
                                "justificativa": "Tela quebrada e máquina lenta."}}
        req = L.create_request("M.450", self._data([("notebook", 1)], slots), None, self.sede, ["M.450"])
        db.session.commit()
        self.assertTrue(L.is_troca(req))
        self.assertIsNone(req.slots[0].perfil)  # na Troca, o perfil enviado é ignorado
        self.assertNotIn("Perfil do dispositivo", L.email_html(req, "{{ trocas }}"))
        # Troca de notebook sem perfil: não é exigido (a justificativa é).
        sem_perfil = {"notebook-1": {"matricula": "90001", "nome": "Colaborador Teste", "patrimonio": "150001",
                                     "justificativa": "Tela quebrada."}}
        form = _form([("notebook", 1)], sem_perfil)
        form.setlist("modalidade", ["troca"])
        self.assertEqual(L.validate("M.450", L.read_form(form), self.sede, ["M.450"]), [])
        self.assertRegex(L.email_subject(req), r"^\[ATLAS LOC-\d{6}\] Solicitação de troca de equipamento — M\.450$")
        html = L.email_html(req)
        self.assertIn("<strong>troca</strong>", html)
        self.assertIn("150001", html)
        self.assertIn("Tela quebrada e máquina lenta.", html)
        self.assertIn("Notebook 1", html)
        self.assertIn("TICKET (chamado)", html)
        # Modelo da troca editado à parte: o da locação não muda o e-mail da troca, e vice-versa.
        cred = db.session.get(EmcCredential, 1) or EmcCredential(id=1)
        cred.locacao_body_template = "<p>LOCACAO</p>"
        cred.troca_body_template = "<p>TROCA {{ patrimonios_troca }}</p><p>{{ justificativas }}</p>"
        db.session.add(cred)
        db.session.commit()
        html = L.email_html(req)
        self.assertIn("TROCA 150001", html)
        self.assertIn("Notebook 1 (150001): Tela quebrada e máquina lenta.", html)
        self.assertNotIn("LOCACAO", html)
        aquisicao = self.create(self.sede, [("notebook", 1)])
        self.assertFalse(L.is_troca(aquisicao))
        self.assertIn("LOCACAO", L.email_html(aquisicao))

    def test_marcador_colaboradores(self):
        req = self.create(self.sede, [("notebook", 1), ("desktop", 1)])
        html = L.email_html(req, "{{ colaboradores }}")
        self.assertIn("Perfil do dispositivo", html)
        self.assertIn("Notebook 1", html)
        self.assertIn("Monitor do Desktop 1", html)
        self.assertIn("Colaborador Teste notebook 1", html)
        self.assertIn("Padrão", html)
        self.assertIn("{{ colaboradores }}", L.DEFAULT_BODY)

    def test_tela_do_modelo_da_troca(self):
        admin = _user("admin1", admin=True)
        client = app.test_client()
        self.login(client, admin)
        self.assertEqual(client.get("/configuracoes/emc/troca/modelo").status_code, 200)
        exemplo = client.post("/configuracoes/emc/locacao/modelo/previa?tipo=troca",
                              data={"subject": L.DEFAULT_TROCA_SUBJECT, "body": L.DEFAULT_TROCA_BODY}).get_json()
        self.assertIn("Solicitação de troca", exemplo["subject"])
        self.assertIn("100001", exemplo["html"])
        self.assertIn("modelagem 3D", exemplo["html"])
        client.post("/configuracoes/emc/troca/modelo", data={"subject": "Troca {{ numero }}", "body": "<p>Corpo</p>"})
        cred = db.session.get(EmcCredential, 1)
        db.session.refresh(cred)
        self.assertEqual(cred.troca_subject_template, "Troca {{ numero }}")
        self.assertIsNone(cred.locacao_subject_template)
        client.post("/configuracoes/emc/troca/modelo", data={"action": "restore"})
        db.session.refresh(cred)
        self.assertIsNone(cred.troca_subject_template)

    def _troca(self):
        slots = {"notebook-1": {"matricula": "90001", "nome": "Colaborador Teste", "motivo": "troca", "patrimonio": "150001",
                                "justificativa": "Tela quebrada."}}
        req = L.create_request("M.450", self._data([("notebook", 1)], slots), None, self.sede, ["M.450"])
        db.session.commit()
        return req

    def test_troca_exige_justificativa(self):
        slots = {"notebook-1": {"matricula": "90001", "nome": "Colaborador Teste", "motivo": "troca",
                                "patrimonio": "150001", "justificativa": "  "}}
        self.assertEqual(L.validate("M.450", self._data([("notebook", 1)], slots), self.sede, ["M.450"]),
                         ["Notebook 1: na Troca, a justificativa é obrigatória."])

    def test_troca_exige_patrimonio_do_mesmo_tipo(self):
        db.session.add_all([
            EmcContractItem(serie="SERIE0150003", serial_key="E0150003", numero_contrato="23240", imobilizado="150003",
                            modelo="MONITOR DELL 24", nf_remessa="90001", data_inicio="2025-01-10"),
            EmcContractItem(serie="SERIE0150004", serial_key="E0150004", numero_contrato="23240", imobilizado="150004",
                            modelo="NOBREAK SMS 1200VA", nf_remessa="90001", data_inicio="2025-01-10"),
            EmcContractItem(serie="SERIE0150005", serial_key="E0150005", numero_contrato="23240", imobilizado="150005",
                            modelo="WS MOBILE DELL PRECISION 3591T", nf_remessa="90001", data_inicio="2025-01-10"),
        ])
        db.session.commit()

        def errors(patrimonio, tipo="notebook", extra=None):
            slots = {f"{tipo}-1": {"matricula": "90001", "nome": "Colaborador Teste", "motivo": "troca",
                                   "patrimonio": patrimonio, "justificativa": "Tela quebrada."}, **(extra or {})}
            return L.validate("M.450", self._data([(tipo, 1)], slots), self.sede, ["M.450"])

        self.assertEqual(errors("150003"), ["Notebook 1: o patrimônio 150003 é um monitor (MONITOR DELL 24); "
                                            "informe um patrimônio de notebook."])
        self.assertIn("não tem o tipo identificado", errors("150004")[0])
        self.assertEqual(errors("150005"), [])  # workstation móvel é notebook
        self.assertEqual(errors("150001"), [])
        # Monitor do desktop na Troca: só patrimônio de monitor.
        self.assertTrue(any("Monitor 1 (monitor do desktop): o patrimônio 150001 é um notebook" in e
                            for e in errors("150003", "desktop", {"desktop-1-monitor": {"patrimonio": "150001"}})))

    def test_sede_corrige_patrimonio_a_substituir(self):
        # Troca de notebook já enviada à EMC com o patrimônio de um monitor (antes da validação por tipo).
        db.session.add_all([
            EmcContractItem(serie="SERIE0150003", serial_key="E0150003", numero_contrato="23240", imobilizado="150003",
                            modelo="MONITOR DELL 24", nf_remessa="90001", data_inicio="2025-01-10"),
            EmcContractItem(serie="SERIE0150006", serial_key="E0150006", numero_contrato="23240", imobilizado="150006",
                            modelo="NOTEBOOK DELL LATITUDE", nf_remessa="90001", data_inicio="2025-01-10"),
        ])
        db.session.commit()
        req = self.create(self.sede, [("notebook", 1)], slots={"notebook-1": {
            "matricula": "90001", "nome": "Colaborador Teste", "motivo": "troca", "patrimonio": "150001",
            "justificativa": "Tela quebrada."}})
        self.assertTrue(L.send_to_emc(req, "teste").ok)
        slot = req.slots[0]
        slot.patrimonio_substituir = "150003"
        db.session.commit()
        url, campo = f"/locacao/{req.id}/patrimonios-substituir", f"pat_{slot.id}"

        obra, sede = app.test_client(), app.test_client()
        self.login(obra, self.obra)
        self.login(sede, self.sede)
        self.assertNotIn(campo, obra.get(f"/locacao/{req.id}/detalhe").get_data(as_text=True))
        obra.post(url, data={campo: "150006"})
        db.session.refresh(slot)
        self.assertEqual(slot.patrimonio_substituir, "150003")
        self.assertIn(campo, sede.get(f"/locacao/{req.id}/detalhe").get_data(as_text=True))

        self.assertEqual(L.edit_patrimonios_substituir(req, {slot.id: "150003 "}, self.sede), 0)  # sem mudança
        with self.assertRaises(L.LocacaoError) as ctx:  # mesmas regras da solicitação
            L.edit_patrimonios_substituir(req, {slot.id: "150002"}, self.sede)
        self.assertIn("não é um item de contrato", ctx.exception.errors[0])

        # Patrimônio antigo numa devolução aberta: exclua a devolução antes.
        ret = ReturnRequest(filial="M.450", filial_codigo="0450", requested_by="obra1", requested_at=datetime.utcnow())
        ret.items.append(ReturnRequestItem(patrimonio="150003"))
        db.session.add(ret)
        db.session.commit()
        sede.post(url, data={campo: "150006"})
        db.session.refresh(slot)
        self.assertEqual(slot.patrimonio_substituir, "150003")
        ret.deleted_at = datetime.utcnow()
        db.session.commit()

        sede.post(url, data={campo: "150006"})
        db.session.refresh(slot)
        self.assertEqual(slot.patrimonio_substituir, "150006")
        evento = req.events[-1]
        self.assertEqual((evento.status, evento.slot_id), ("patrimonio_substituir", slot.id))
        self.assertIn("de 150003 para 150006", evento.note)
        self.assertEqual(L.edit_patrimonios_substituir(req, {slot.id: "150006"}, self.sede), 0)

    def test_sede_edita_justificativa_da_troca(self):
        slots = {"notebook-1": {"matricula": "90001", "nome": "Colaborador Teste", "motivo": "troca",
                                "patrimonio": "150001", "justificativa": "Ruim."}}
        req = self.create(self.obra, [("notebook", 1)], slots=slots)
        slot, campo = req.slots[0], f"just_{req.slots[0].id}"
        url = f"/locacao/{req.id}"
        obra, sede = app.test_client(), app.test_client()
        self.login(obra, self.obra)
        self.login(sede, self.sede)
        self.assertNotIn(campo, obra.get(f"{url}/detalhe").get_data(as_text=True))
        obra.post(f"{url}/justificativas", data={campo: "Obra mudou"})
        db.session.refresh(slot)
        self.assertEqual(slot.justificativa, "Ruim.")
        self.assertIn(campo, sede.get(f"{url}/detalhe").get_data(as_text=True))
        sede.post(f"{url}/justificativas", data={campo: "Tela quebrada."})
        db.session.refresh(slot)
        self.assertEqual(slot.justificativa, "Tela quebrada.")
        eventos = [e for e in RentalRequest.query.get(req.id).events if e.status == "justificativa"]
        self.assertEqual(len(eventos), 1)
        self.assertIn("Antes: Ruim.", eventos[0].note)
        # Em branco: recusa e não aprova.
        sede.post(f"{url}/aprovar", data={campo: " "})
        db.session.refresh(req)
        self.assertEqual((req.status, req.slots[0].justificativa), (R.STATUS_AGUARDANDO, "Tela quebrada."))
        # Aprovar grava o que foi digitado, e o e-mail já sai com o texto novo.
        sede.post(f"{url}/aprovar", data={campo: "Tela e teclado quebrados."})
        db.session.refresh(req)
        self.assertEqual(req.status, R.STATUS_ENVIADA)
        self.assertIn("Tela e teclado quebrados.", L.email_html(req))
        # Já enviada à EMC: não edita mais.
        self.assertNotIn(campo, sede.get(f"{url}/detalhe").get_data(as_text=True))
        sede.post(f"{url}/justificativas", data={campo: "Tarde demais"})
        db.session.refresh(slot)
        self.assertEqual(slot.justificativa, "Tela e teclado quebrados.")

    def test_troca_vai_ao_email_das_trocas(self):
        troca, locacao = self._troca(), self.create(self.sede, [("notebook", 1)])
        cred = db.session.get(EmcCredential, 1) or EmcCredential(id=1)
        cred.locacao_emails = "locacao@emc.com.br"
        db.session.add(cred)
        db.session.commit()
        self.assertEqual(L.recipients(troca), ["locacao@emc.com.br"])  # sem e-mail de troca: vai ao de locação
        cred.troca_emails = "trocas@emc.com.br; outro@emc.com.br"
        self.assertEqual(L.recipients(troca), ["trocas@emc.com.br", "outro@emc.com.br"])
        self.assertEqual(L.recipients(locacao), ["locacao@emc.com.br"])
        # Tela: salva o e-mail de troca e recusa endereço inválido.
        admin = _user("admin1", admin=True)
        client = app.test_client()
        self.login(client, admin)
        self.assertIn('name="troca_emails"', client.get("/configuracoes/").get_data(as_text=True))
        client.post("/configuracoes/emc/locacao", data={"locacao_emails": "locacao@emc.com.br", "troca_emails": "nada"})
        db.session.refresh(cred)
        self.assertEqual(cred.troca_emails, "trocas@emc.com.br; outro@emc.com.br")
        client.post("/configuracoes/emc/locacao", data={"locacao_emails": "locacao@emc.com.br", "troca_emails": "t@emc.com.br"})
        db.session.refresh(cred)
        self.assertEqual(cred.troca_emails, "t@emc.com.br")

    def test_assinatura_fixa_com_link_para_a_locacao(self):
        troca, locacao = self._troca(), self.create(self.sede, [("notebook", 1)])
        base = app.config["BASE_URL"].rstrip("/")
        for req in (troca, locacao):
            html = L.email_html(req)
            self.assertTrue(html.endswith(f'<a href="{base}/locacao/?abrir={req.id}" style="color:#0d6efd;">'
                                          "ATLAS — MILPLAN ENGENHARIA S.A.</a></td></tr></table>"))
            self.assertEqual(html.count("Atenciosamente"), 1)
            self.assertIn(f'<img src="{L.LOGO_PATH}"', html)  # prévia/sininho: arquivo do ATLAS
            self.assertIn('<img src="cid:atlas-logo"', L.email_html(req, inline_logo=True))  # envio: embutida
        # Modelo salvo com a assinatura antiga: ela sai, para não repetir a fixa.
        cred = db.session.get(EmcCredential, 1) or EmcCredential(id=1)
        cred.troca_body_template = "<p>Corpo</p>\n<p>Atenciosamente,<br>ATLAS — MILPLAN ENGENHARIA S.A.</p>\n"
        db.session.add(cred)
        db.session.commit()
        html = L.email_html(troca)
        self.assertEqual(html.count("Atenciosamente"), 1)
        self.assertIn(f"abrir={troca.id}", html)
        # Tela do modelo: o corpo aparece e é salvo sem a assinatura; a prévia do exemplo leva à lista.
        admin = _user("admin1", admin=True)
        client = app.test_client()
        self.login(client, admin)
        self.assertNotIn("Atenciosamente,&lt;br&gt;ATLAS", client.get("/configuracoes/emc/troca/modelo").get_data(as_text=True))
        client.post("/configuracoes/emc/troca/modelo", data={"subject": "T {{ numero }}", "body": cred.troca_body_template})
        db.session.refresh(cred)
        self.assertEqual(cred.troca_body_template, "<p>Corpo</p>")
        previa = client.post("/configuracoes/emc/locacao/modelo/previa", data={"subject": "x", "body": "y"}).get_json()
        self.assertIn(f'href="{base}/locacao/"', previa["html"])

    def test_texto_do_aviso_editavel_por_modelo(self):
        troca, locacao = self._troca(), self.create(self.sede, [("notebook", 1)])
        self.assertIn("TICKET (chamado)", L.email_html(troca))  # padrão
        admin = _user("admin1", admin=True)
        client = app.test_client()
        self.login(client, admin)
        self.assertIn('name="aviso"', client.get("/configuracoes/emc/troca/modelo").get_data(as_text=True))
        previa = client.post("/configuracoes/emc/locacao/modelo/previa?tipo=troca",
                             data={"subject": "x", "body": "{{ aviso_chamado }}", "aviso": "Use o código {{ numero }} <b>{{ filial }}</b>"}
                             ).get_json()
        self.assertIn("Use o código LOC-000123 <b>Filial de exemplo</b>", previa["html"])
        client.post("/configuracoes/emc/troca/modelo",
                    data={"subject": L.DEFAULT_TROCA_SUBJECT, "body": L.DEFAULT_TROCA_BODY, "aviso": "Código {{ numero }} no chamado."})
        cred = db.session.get(EmcCredential, 1)
        db.session.refresh(cred)
        self.assertEqual(cred.troca_aviso_template, "Código {{ numero }} no chamado.")
        self.assertIsNone(cred.locacao_aviso_template)
        html = L.email_html(troca)
        self.assertIn(f"Código {troca.numero} no chamado.", html)
        self.assertEqual(html.count(f"Código {troca.numero} no chamado."), 1)
        self.assertIn("TICKET (chamado)", L.email_html(locacao))  # o da locação segue o padrão
        # Modelo sem {{ aviso_chamado }}: o aviso personalizado volta sozinho no começo.
        self.assertTrue(L.email_html(troca, "<p>Corpo</p>").startswith('<p style="padding'))
        client.post("/configuracoes/emc/troca/modelo", data={"action": "restore"})
        db.session.refresh(cred)
        self.assertIsNone(cred.troca_aviso_template)

    def test_tela_do_formulario(self):
        client = app.test_client()
        self.login(client, self.sede)
        page = client.get("/locacao/nova?filial=M.450").get_data(as_text=True)
        self.assertIn("Alto Desempenho", page)
        self.assertIn("Justificativa", page)
        self.assertIn("a Troca dispensa", page)


class TelaTests(LocacaoTestCase):
    def test_telas_abrem(self):
        req = self.sent(lines=(("desktop", 1),))
        _remessa("200040", patrimonios=("180001",), descricao="COMPUTADOR DELL OPTIPLEX")
        client = app.test_client()
        self.login(client, self.sede)
        for url in ("/locacao/", "/locacao/nova?filial=M.450", f"/locacao/{req.id}/detalhe", "/locacao/recebidos",
                    f"/locacao/{req.id}/email", "/"):
            self.assertEqual(client.get(url).status_code, 200, url)
        obra = app.test_client()
        self.login(obra, self.obra)
        self.assertEqual(obra.get(f"/locacao/{req.id}/detalhe").status_code, 200)
        self.assertEqual(obra.get("/locacao/recebidos").status_code, 302)  # rota da sede
        self.assertEqual(obra.get("/").status_code, 200)



# --- Sininho do topo, sininho das vagas e nome pela matrícula -------------------------------------


class AvisosTests(LocacaoTestCase):
    def _notes(self, user):
        from atlas.models import UserNotification

        return UserNotification.query.filter_by(user_id=user.id).order_by(UserNotification.id).all()

    def test_todo_email_para_usuario_vai_para_o_sininho(self):
        from atlas.models import EmailLog
        from atlas.notifications import _send_logged

        _send_logged(EmailLog.KIND_INCONFORMIDADES, None, ["OBRA1@exemplo.test", "fora@fornecedor.test"],
                     "ATLAS | Inconformidades da filial M.450", "<p>Olá <b>obra</b></p>", "teste",
                     cc=["sede1@exemplo.test"], link="/geral/")
        obra, sede = self._notes(self.obra), self._notes(self.sede)
        self.assertEqual(len(obra), 1)
        self.assertEqual(len(sede), 1)  # quem vai em cópia também
        self.assertEqual(obra[0].title, "Inconformidades da filial M.450")
        self.assertEqual(obra[0].summary, "Olá obra")
        self.assertEqual(obra[0].email_status, "erro")  # sem conta de envio: aviso fica mesmo assim
        # Código de verificação do login nunca vai para o sininho.
        _send_logged(EmailLog.KIND_VERIFICACAO, None, ["obra1@exemplo.test"], "Código 123456", "<p>123456</p>", "teste")
        self.assertEqual(len(self._notes(self.obra)), 1)

    def test_sininho_da_vaga_avisa_quem_pediu(self):
        req = self.create(self.obra, [("notebook", 1)])
        self.assertEqual(L.watched_slot_ids(self.obra), set())  # começa desligado para todos
        self.assertTrue(L.toggle_watch(req.slots[0], self.obra))  # quem quer ser avisado liga
        L.notify_watchers()  # a própria abertura não avisa quem abriu
        self.assertEqual(self._notes(self.obra), [])
        L.approve(req, self.sede)
        db.session.commit()
        self.assertTrue(L.send_to_emc(req, "sede1").ok)
        L.notify_watchers()
        kinds = [n.kind for n in self._notes(self.obra)]
        self.assertEqual(sorted(kinds), ["locacao", "locacao_aviso"])  # cópia do e-mail à EMC + aviso da vaga
        notes = [n for n in self._notes(self.obra) if n.kind == "locacao_aviso"]
        self.assertIn(req.numero, notes[0].title)
        self.assertIn("Enviado à EMC", notes[0].title)
        self.assertEqual(notes[0].email_status, "teste")
        self.assertEqual(notes[0].link, f"/locacao/?abrir={req.id}")
        # Quem aprovou só recebe a cópia do e-mail à EMC; o aviso da vaga não vai para quem fez a mudança.
        self.assertEqual([n.kind for n in self._notes(self.sede)], ["locacao"])

    def test_rejeicao_avisa_e_sininho_desligado_nao(self):
        req = self.create(self.obra, [("notebook", 1)])
        L.toggle_watch(req.slots[0], self.obra)
        L.reject(req, self.sede, "Falta o De Acordo.")
        db.session.commit()
        L.notify_watchers()
        notes = self._notes(self.obra)
        self.assertEqual(len(notes), 1)
        self.assertIn("rejeitada", notes[0].title)
        self.assertIn("Falta o De Acordo", notes[0].html)
        self.assertFalse(L.toggle_watch(req.slots[0], self.obra))  # desliga
        L.delete_request(req, self.sede)
        L.notify_watchers()
        self.assertEqual(len(self._notes(self.obra)), 1)

    def test_rollback_esvazia_a_fila(self):
        req = self.create(self.obra, [("notebook", 1)])
        L.reject(req, self.sede, "x")
        self.assertGreater(L.pending_notifications(), 0)
        db.session.rollback()
        self.assertEqual(L.pending_notifications(), 0)

    def test_telas_do_sininho(self):
        from atlas import avisos

        req = self.create(self.obra, [("notebook", 1)])
        avisos.record_users("locacao_aviso", [self.obra], "ATLAS | Aviso A", "<p>A</p>", link=f"/locacao/?abrir={req.id}")
        avisos.record_users("locacao_aviso", [self.sede], "ATLAS | Aviso da sede", "<p>B</p>")
        db.session.commit()
        note = self._notes(self.obra)[0]
        client = app.test_client()
        self.login(client, self.obra)
        page = client.get("/").get_data(as_text=True)
        self.assertIn("Aviso A", page)  # lista do sininho no topo
        self.assertNotIn("Aviso da sede", page)
        self.assertEqual(client.get("/avisos/").status_code, 200)
        response = client.get(f"/avisos/{note.id}/abrir")
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.headers["Location"].endswith(f"/locacao/?abrir={req.id}"))
        db.session.refresh(note)
        self.assertIsNotNone(note.read_at)
        detail = client.get(f"/avisos/{note.id}").get_data(as_text=True)
        self.assertIn('sandbox="allow-popups', detail)
        self.assertIn("&lt;p&gt;A&lt;/p&gt;", detail)  # corpo escapado dentro do srcdoc
        other = self._notes(self.sede)[0]
        self.assertEqual(client.get(f"/avisos/{other.id}").status_code, 404)  # só as próprias
        # Sininho da vaga pela tela (obra).
        toggled = client.post(f"/locacao/vaga/{req.slots[0].id}/sininho").get_json()
        self.assertTrue(toggled["ok"])
        self.assertTrue(toggled["on"])  # estava desligado: liga

    def test_nome_pela_matricula(self):
        from unittest import mock

        from atlas.colaboradores import ColaboradoresError

        client = app.test_client()
        self.login(client, self.obra)  # perfil obra também consulta
        found = [{"nome": "COLABORADOR FICTICIO", "filial": "M.450", "demitido": False}]
        with mock.patch("atlas.blueprints.colaborador.find_by_matricula", return_value=found):
            data = client.get("/colaborador/matricula?matricula=12345").get_json()
        self.assertTrue(data["ok"])
        self.assertEqual(data["colaboradores"][0]["nome"], "COLABORADOR FICTICIO")
        with mock.patch("atlas.blueprints.colaborador.find_by_matricula", side_effect=ColaboradoresError("fora")),                 mock.patch("atlas.blueprints.colaborador._from_snapshot", return_value=[]):
            data = client.get("/colaborador/matricula?matricula=12345").get_json()
        self.assertFalse(data["ok"])
        self.assertIn("não encontrada", data["message"])

def tearDownModule():
    with app.app_context():
        db.session.remove()
        db.engine.dispose()
    shutil.rmtree(TMP, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()


class LogoEmbutidaTests(LocacaoTestCase):
    """Logo da assinatura vai embutida (cid:) no SMTP e no Graph."""

    def test_smtp_e_graph_levam_a_logo_inline(self):
        from unittest import mock

        from atlas import mailer
        from atlas.models import EmailAccount

        inline = [L.logo_inline()]
        self.assertTrue(inline[0][2].startswith(b"\x89PNG"))
        html = '<p>x</p><img src="cid:atlas-logo">'
        smtp = EmailAccount(name="s", provider=EmailAccount.PROVIDER_SMTP, from_address="atlas@milplan.com.br",
                            smtp_host="smtp.teste", smtp_security="none", active=True)
        with mock.patch("atlas.mailer.smtplib.SMTP") as server:
            mailer.send_mail(smtp, ["emc@teste.com.br"], "Assunto", html, attachments=[("a.pdf", b"%PDF", "application/pdf")],
                             inline=inline)
        message = server.return_value.send_message.call_args[0][0]
        logo = next(p for p in message.walk() if p.get("Content-ID") == "<atlas-logo>")
        self.assertEqual(logo.get_content_type(), "image/png")
        self.assertEqual(logo.get_content_disposition(), "inline")
        self.assertIn("a.pdf", [p.get_filename() for p in message.iter_attachments()])
        graph = EmailAccount(name="g", provider=EmailAccount.PROVIDER_GRAPH, from_address="atlas@milplan.com.br",
                             graph_use_sharepoint_app=False, graph_tenant_id="t", graph_client_id="c",
                             graph_client_secret_encrypted="x", active=True)
        response = mock.Mock(status_code=202)
        with mock.patch("atlas.mailer.decrypt_secret", return_value="s"), \
                mock.patch("atlas.mailer.SharePointClient") as client, \
                mock.patch("atlas.mailer.requests.post", return_value=response) as post:
            client.return_value.access_token.return_value = "tok"
            mailer.send_mail(graph, ["emc@teste.com.br"], "Assunto", html, inline=inline)
        attachment = post.call_args.kwargs["json"]["message"]["attachments"][0]
        self.assertEqual((attachment["isInline"], attachment["contentId"]), (True, "atlas-logo"))
