"""Testes do Envio à Obra com registro manual dos notebooks (atlas/envio_obra.py, rotas em
atlas/blueprints/modulo5.py, mapa em atlas/mapa_movimentacao_doc.py).

Rodar (na pasta ATLAS):  venv\\Scripts\\python.exe -m unittest discover -s tests -v
Banco, chave e pasta dos mapas temporários: não toca em instance\\ nem na pasta real dos mapas.
Patrimônios, nomes e contratos fictícios.
"""
import io
import os
import shutil
import sys
import tempfile
import unittest
import zipfile
from datetime import date, datetime, timedelta

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

TMP = tempfile.mkdtemp(prefix="atlas-envio-")
MAPAS = os.path.join(TMP, "MAPA EQUIPAMENTOS SUP")
os.environ["ATLAS_MODO_TESTE"] = "1"

from atlas import create_app  # noqa: E402
from atlas.config import Config  # noqa: E402


class TestConfig(Config):
    SQLALCHEMY_DATABASE_URI = "sqlite:///" + os.path.join(TMP, "test.db")
    ENCRYPTION_KEY_PATH = os.path.join(TMP, "secret.key")
    LOCACAO_DE_ACORDO_DIR = os.path.join(TMP, "de_acordo")
    MAPAS_DIR = MAPAS
    TEST_MODE = True
    TESTING = True
    BASE_URL = "https://atlas.exemplo.test"


app = create_app(TestConfig)


def _forget_cached_user():
    from flask import g

    g.pop("_login_user", None)


app.before_request_funcs.setdefault(None, []).insert(0, _forget_cached_user)

from atlas import envio_obra as E  # noqa: E402
from atlas.comprovante_pdf import Receipt, ReceiptItem  # noqa: E402
from atlas.comprovantes_emc import _save_items  # noqa: E402
from atlas.extensions import db  # noqa: E402
from atlas.mapa_movimentacao_doc import descricao_mapa  # noqa: E402
from atlas.models import (  # noqa: E402
    DispatchItem,
    EmcComprovanteRef,
    EmcContractBranch,
    EmcContractItem,
    EmcReceipt,
    EmcReceiptItem,
    EnvioObra,
    EnvioObraEvento,
    EnvioObraItem,
    RentalRequest,
    User,
    UserNotification,
    UserObra,
)

TODAY = date.today()


def _user(username, perfil="sede", admin=False, obras=()):
    user = User(username=username, first_name=username.title(), last_name="Teste", perfil=perfil, is_admin=admin,
                email=f"{username}@exemplo.test")
    user.set_password("x")
    for filial in obras:
        user.obras.append(UserObra(filial=filial))
    db.session.add(user)
    db.session.commit()
    return user


def _emc(patrimonio, contrato="23240", modelo="NOTEBOOK DELL LATITUDE 3420 FHD"):
    db.session.add(EmcContractItem(serie=f"SERIEX{patrimonio}", serial_key=f"X{patrimonio}"[-8:], numero_contrato=contrato,
                                   imobilizado=patrimonio, modelo=modelo, data_inicio="10/11/2026"))


def _chegada(patrimonio, dias=1, descricao="NOTEBOOK DELL LATITUDE 3420", ticket="CHAMADO 123"):
    receipt = EmcReceipt(message_id=f"msg-{patrimonio}-{dias}", status=EmcReceipt.STATUS_OK, items_total=1, items_saved=True)
    db.session.add(receipt)
    db.session.flush()
    item = EmcReceiptItem(receipt_id=receipt.id, patrimonio=patrimonio, patrimonio_key=patrimonio.lstrip("0"),
                          descricao=descricao, contrato="23240", os_numero="9001", ticket=ticket,
                          recebido_em=datetime.combine(TODAY - timedelta(days=dias), datetime.min.time()).replace(hour=9))
    db.session.add(item)
    db.session.commit()
    return item


class EnvioObraTestCase(unittest.TestCase):
    def setUp(self):
        shutil.rmtree(MAPAS, ignore_errors=True)
        os.makedirs(os.path.join(MAPAS, str(TODAY.year)))
        # Mapas manuais da logística no ano: o próximo número é o maior + 1, de qualquer tipo de mapa.
        for name in ("MAP0299 - 2026 - Chip - M447.xlsx", "MAP0301 - 2026 - Notebook - M449.xls",
                     "MAP0300- 2026 - Celular  - M450.xls"):
            open(os.path.join(MAPAS, str(TODAY.year), name), "wb").close()
        with app.app_context():
            db.session.remove()
            db.drop_all()
            db.create_all()
        self.ctx = app.test_request_context()
        self.ctx.push()
        db.session.add_all([
            EmcContractBranch(numero_contrato="23240", filial="M.450"),
            EmcContractBranch(numero_contrato="23241", filial="M.451"),
            EmcContractBranch(numero_contrato=E.SEDE_CONTRATO, filial="M.002"),
        ])
        _emc("150001")
        _emc("150002")
        _emc("150003", contrato="23241")  # outra obra
        _emc("150004", modelo="COMPUTADOR DELL OPTIPLEX 7010")  # desktop
        _emc("150005", contrato=E.SEDE_CONTRATO)  # da sede
        _emc("150006", contrato="99999")  # contrato sem filial no de-para
        db.session.commit()
        self.sede = _user("sede1")
        self.obra = _user("obra1", perfil="obra", obras=["M.450"])

    def tearDown(self):
        db.session.remove()
        self.ctx.pop()

    def login(self, client, user):
        with client.session_transaction() as session:
            session["_user_id"] = str(user.id)
            session["_fresh"] = True
            session["boot_id"] = app.config["BOOT_ID"]
            session.permanent = True

    def _registrar(self, entradas, filial="M.450", destinatario="Fulano de Tal", **kw):
        return E.registrar(filial, destinatario, entradas, self.sede, MAPAS, **kw)

    # ------------------------------------------------------------------ pendentes

    def test_pendentes_regras(self):
        _chegada("150001", dias=3)
        _chegada("150003", dias=2)
        _chegada("150004", dias=2, descricao="COMPUTADOR DELL OPTIPLEX")  # desktop: fora
        _chegada("150005", dias=2)  # contrato da sede: fora
        _chegada("150006", dias=2)  # sem filial: aparece sem filial
        _chegada("159999", dias=2)  # não está mais na API da EMC: fora
        lista = E.pendentes()
        by = {p.item.patrimonio: p for p in lista}
        self.assertEqual(set(by), {"150001", "150003", "150006"})
        self.assertEqual(by["150001"].filial, "M.450")
        self.assertEqual(by["150003"].filial, "M.451")
        self.assertIsNone(by["150006"].filial)
        self.assertEqual(by["150001"].dias, 3)
        self.assertEqual(by["150001"].descricao, "Notebook Dell Latitude 3420 FHD")
        resumo = E.resumo_por_obra(lista)
        self.assertEqual([r["filial"] for r in resumo], ["M.450", "M.451"])
        self.assertNotIn("M.002", E.obras_destino())

    def test_mapa_historico_depois_da_chegada_tira_da_lista(self):
        item = _chegada("150001", dias=5)
        db.session.add(DispatchItem(origem=DispatchItem.ORIGEM_MAPA, patrimonio="150001", data_modificacao=item.recebido_em
                                    - timedelta(days=30), status="OK", arquivo="MAP0100.xls", linha=8))
        db.session.commit()
        self.assertEqual(len(E.pendentes()), 1)  # envio antigo (antes desta chegada) não conta
        db.session.add(DispatchItem(origem=DispatchItem.ORIGEM_MAPA, patrimonio="150001", data_modificacao=item.recebido_em
                                    + timedelta(days=1), status="OK", arquivo="MAP0200.xls", linha=8))
        db.session.commit()
        self.assertEqual(E.pendentes(), [])

    def test_item_que_sai_do_contrato_sai_da_lista(self):
        _chegada("150001")
        self.assertEqual(len(E.pendentes()), 1)
        EmcContractItem.query.filter_by(imobilizado="150001").delete()
        db.session.commit()
        self.assertEqual(E.pendentes(), [])

    def test_dispensar_exige_justificativa(self):
        item = _chegada("150001")
        with self.assertRaises(E.EnvioError):
            E.dispensar(item.id, "  ", self.sede)
        with self.assertRaises(E.EnvioError):
            E.dispensar(item.id, "furtado", self.obra)
        E.dispensar(item.id, "Furtado na sede (BO 123)", self.sede)
        self.assertEqual(E.pendentes(), [])
        self.assertEqual(EnvioObraEvento.query.filter_by(acao=EnvioObraEvento.ACAO_DISPENSA).count(), 1)
        # Nova chegada do mesmo patrimônio (voltou à sede): volta a ficar pendente.
        _chegada("150001", dias=0)
        self.assertEqual(len(E.pendentes()), 1)

    def test_sugestao_do_codigo_loc(self):
        req = RentalRequest(filial="M.450", requested_by="obra1")
        db.session.add(req)
        db.session.flush()
        db.session.add(EmcComprovanteRef(patrimonio_key="150001", ticket=req.numero, request_id=req.id))
        db.session.commit()
        _chegada("150001")
        self.assertEqual(E.pendentes()[0].rm_sugerido, req.numero)

    # ------------------------------------------------------------------ registro

    def test_registrar_gera_numero_pdf_e_calendario(self):
        a, b, c = _chegada("150001"), _chegada("150002"), _chegada("150003")
        envio = self._registrar([E.Entrada("150001", "LOC-000041", a.id), E.Entrada("150002", "#62393", b.id)])
        self.assertEqual(envio.numero, 302)  # maior da pasta (MAP0301) + 1
        self.assertEqual(envio.nome_arquivo, f"MAP0302 - {TODAY.year} - Notebook - M450")
        path = os.path.join(MAPAS, str(TODAY.year), envio.nome_arquivo + ".pdf")
        self.assertTrue(os.path.isfile(path))
        with open(path, "rb") as f:
            self.assertTrue(f.read(5).startswith(b"%PDF"))
        self.assertEqual(envio.arquivo, os.path.join(str(TODAY.year), envio.nome_arquivo + ".pdf"))
        self.assertEqual(envio.remetente, "Sede1 Teste")
        self.assertEqual(envio.data_envio, TODAY)
        dispatch = DispatchItem.query.filter_by(origem=DispatchItem.ORIGEM_REGISTRO).all()
        self.assertEqual(sorted(d.patrimonio for d in dispatch), ["150001", "150002"])
        self.assertTrue(all(d.envio_id == envio.id and d.numero_serie for d in dispatch))
        self.assertEqual([p.item.patrimonio for p in E.pendentes()], ["150003"])
        # O próximo continua a sequência (sem reaproveitar).
        self.assertEqual(self._registrar([E.Entrada("150003", "X", c.id)], filial="M.451").numero, 303)

    def test_registrar_validacoes(self):
        a = _chegada("150001")
        casos = [
            ("M.450", "", [E.Entrada("150001", "X", a.id)]),  # sem destinatário
            ("", "Fulano", [E.Entrada("150001", "X", a.id)]),  # sem obra
            ("M.002", "Fulano", [E.Entrada("150001", "X", a.id)]),  # sede não é destino
            ("M.450", "Fulano", []),  # sem itens
            ("M.450", "Fulano", [E.Entrada("150001", " ", a.id)]),  # sem RM
            ("M.451", "Fulano", [E.Entrada("150001", "X", a.id)]),  # pendente de outra obra sem "Outro dispositivo"
            ("M.450", "Fulano", [E.Entrada("150001", "X", a.id), E.Entrada("150001", "Y")]),  # repetido
        ]
        for filial, dest, entradas in casos:
            with self.subTest(filial=filial, dest=dest, n=len(entradas)):
                with self.assertRaises(E.EnvioError):
                    E.registrar(filial, dest, entradas, self.sede, MAPAS)
                db.session.rollback()
        with self.assertRaises(E.EnvioError):  # obra não registra
            E.registrar("M.450", "Fulano", [E.Entrada("150001", "X", a.id)], self.obra, MAPAS)
        with self.assertRaises(E.EnvioError):  # pasta inacessível: não registra
            E.registrar("M.450", "Fulano", [E.Entrada("150001", "X", a.id)], self.sede, os.path.join(TMP, "nao-existe"))
        self.assertEqual(EnvioObra.query.count(), 0)

    def test_outro_dispositivo(self):
        outra = _chegada("150003")  # pendente da M.451
        with self.assertRaises(E.EnvioError):  # sem justificativa
            self._registrar([E.Entrada("150003", "X")])
        with self.assertRaises(E.EnvioError):  # fora do contrato da EMC: mapa fora do ATLAS
            self._registrar([E.Entrada("777777", "X", justificativa="devolvido pela obra")])
        with self.assertRaises(E.EnvioError):  # desktop
            self._registrar([E.Entrada("150004", "X", justificativa="teste")])
        db.session.rollback()
        consulta = E.consultar("150003", refresh=False)
        self.assertEqual((consulta.filial, consulta.serie, consulta.data_inicio), ("M.451", "X150003", "10/11/2026"))
        envio = self._registrar([E.Entrada("150003", "LOC-000001", justificativa="Locado para M.451; custo será transferido")])
        item = envio.items[0]
        self.assertTrue(item.outro)
        self.assertEqual(item.filial_contrato, "M.451")
        self.assertEqual(EnvioObraEvento.query.filter_by(acao=EnvioObraEvento.ACAO_OUTRO).count(), 1)
        self.assertNotIn(outra.id, [p.item.id for p in E.pendentes()])  # saiu dos pendentes da M.451

    def test_virada_do_ano_cria_pasta_e_reinicia_numeracao(self):
        a = _chegada("150001")
        ano = TODAY.year + 1
        envio = self._registrar([E.Entrada("150001", "X", a.id)], now_local=datetime(ano, 1, 4, 9, 0))
        self.assertEqual((envio.ano, envio.numero), (ano, 1))
        self.assertTrue(os.path.isfile(os.path.join(MAPAS, str(ano), f"MAP0001 - {ano} - Notebook - M450.pdf")))

    def test_cancelar(self):
        a = _chegada("150001")
        envio = self._registrar([E.Entrada("150001", "X", a.id)])
        path = os.path.join(MAPAS, envio.arquivo)
        before = os.path.getsize(path)
        with self.assertRaises(E.EnvioError):
            E.cancelar(envio, "", self.sede, MAPAS)
        E.cancelar(envio, "Obra errada", self.sede, MAPAS)
        self.assertTrue(envio.cancelado)
        self.assertEqual(DispatchItem.query.filter_by(envio_id=envio.id).count(), 0)
        self.assertEqual(len(E.pendentes()), 1)  # voltou para os pendentes
        self.assertNotEqual(os.path.getsize(path), before)  # PDF regravado com a marca
        with self.assertRaises(E.EnvioError):
            E.cancelar(envio, "de novo", self.sede, MAPAS)
        novo = self._registrar([E.Entrada("150001", "X", a.id)])
        self.assertEqual(novo.numero, envio.numero + 1)

    def test_excluir_so_administrador(self):
        a = _chegada("150001")
        envio = self._registrar([E.Entrada("150001", "X", a.id)])
        path = os.path.join(MAPAS, envio.arquivo)
        numero, envio_id = envio.numero, envio.id
        with self.assertRaises(E.EnvioError):
            E.excluir(envio, "teste", self.sede, MAPAS)  # sede cancela, não exclui
        admin = _user("admin1", admin=True)
        with self.assertRaises(E.EnvioError):
            E.excluir(envio, " ", admin, MAPAS)
        self.assertIsNone(E.excluir(envio, "Registro de teste", admin, MAPAS))
        self.assertIsNone(db.session.get(EnvioObra, envio_id))
        self.assertEqual(EnvioObraItem.query.count(), 0)
        self.assertEqual(DispatchItem.query.filter_by(envio_id=envio_id).count(), 0)
        self.assertFalse(os.path.exists(path))  # PDF apagado da pasta
        self.assertEqual(len(E.pendentes()), 1)  # voltou para os pendentes
        evento = EnvioObraEvento.query.filter_by(acao=EnvioObraEvento.ACAO_EXCLUSAO).one()
        self.assertIn("150001", evento.detalhe)
        self.assertIn("Registro de teste", evento.detalhe)
        novo = self._registrar([E.Entrada("150001", "X", a.id)])
        self.assertEqual(novo.numero, numero)  # era o último do ano: número livre de novo

    def test_filtrar_envios_e_csv(self):
        a = _chegada("150001")
        b = _chegada("150002")
        primeiro = self._registrar([E.Entrada("150001", "RM1", a.id)], now_local=datetime(TODAY.year, 3, 2, 10, 0))
        segundo = self._registrar([E.Entrada("150002", "RM2", b.id)], now_local=datetime(TODAY.year, 3, 9, 10, 0))
        self.assertEqual([e.id for e in E.filtrar_envios("0150002")], [segundo.id])
        self.assertEqual([e.id for e in E.filtrar_envios("1500")], [segundo.id, primeiro.id])
        self.assertEqual([e.id for e in E.filtrar_envios(de=date(TODAY.year, 3, 3))], [segundo.id])
        self.assertEqual([e.id for e in E.filtrar_envios(ate=date(TODAY.year, 3, 2))], [primeiro.id])
        self.assertEqual(E.filtrar_envios("999"), [])
        linhas = E.csv_linhas(E.filtrar_envios())
        self.assertEqual(len(linhas[0]), len(E.CSV_COLUNAS))
        self.assertEqual([l[6] for l in linhas], ["150002", "150001"])

    def test_pdf_nao_salvo_fica_registrado_para_salvar_de_novo(self):
        a = _chegada("150001")
        bloqueio = os.path.join(MAPAS, str(TODAY.year + 2))
        open(bloqueio, "w").close()  # um arquivo no lugar da pasta do ano: makedirs falha
        envio = self._registrar([E.Entrada("150001", "X", a.id)], now_local=datetime(TODAY.year + 2, 3, 1, 10, 0))
        self.assertIsNone(envio.arquivo)
        self.assertTrue(envio.arquivo_erro)
        os.remove(bloqueio)
        self.assertTrue(E.salvar_novamente(envio, self.sede, MAPAS))
        self.assertIsNone(envio.arquivo_erro)

    # ------------------------------------------------------------------ aviso de 7 dias

    def test_aviso_de_7_dias(self):
        _chegada("150001", dias=8)
        _chegada("150002", dias=3)
        _user("admin1", perfil="obra", admin=True)  # administrador recebe (é da sede)
        cedo = datetime.combine(TODAY, datetime.min.time()).replace(hour=7)
        self.assertIsNone(E.check_alerts(cedo))
        line = E.check_alerts(cedo.replace(hour=9))
        self.assertIn("1 notebook", line)
        notes = UserNotification.query.all()
        self.assertEqual({n.user_id for n in notes}, {self.sede.id, User.query.filter_by(username="admin1").one().id})
        self.assertIn("150001", notes[0].html)
        self.assertEqual(notes[0].link, "/modulo5/?novo=1")
        self.assertIsNone(E.check_alerts(cedo.replace(hour=10)))  # cada item avisa uma vez só
        self.assertEqual(UserNotification.query.count(), 2)

    # ------------------------------------------------------------------ comprovantes

    def test_comprovante_guarda_todos_os_itens(self):
        receipt = EmcReceipt(message_id="m1", status=EmcReceipt.STATUS_OK)
        db.session.add(receipt)
        db.session.flush()
        parsed = Receipt(os_numero="9100", contrato="23240", ticket="LOC-000007",
                         items=[ReceiptItem(1, "150001", "NOTEBOOK DELL LATITUDE 3420"),
                                ReceiptItem(2, "150004", "COMPUTADOR DELL OPTIPLEX")])
        _save_items(receipt, datetime(2026, 12, 1, 10, 0), parsed)
        db.session.commit()
        items = EmcReceiptItem.query.order_by(EmcReceiptItem.numero).all()
        self.assertEqual([(i.patrimonio, i.ticket, i.os_numero) for i in items],
                         [("150001", "LOC-000007", "9100"), ("150004", "LOC-000007", "9100")])
        self.assertEqual([p.item.patrimonio for p in E.pendentes()], ["150001"])  # desktop fica de fora

    def test_importacao_do_historico_nao_apaga_sem_mapas(self):
        from atlas.db_migrations import _import_maps_history

        db.session.add(DispatchItem(origem=DispatchItem.ORIGEM_MAPA, patrimonio="150001", data_modificacao=datetime(2026, 3, 1),
                                    status="OK", arquivo="MAP0010.xls", linha=8))
        db.session.commit()
        self.assertFalse(_import_maps_history())  # pasta sem .xls de notebook: tenta na próxima subida
        self.assertEqual(DispatchItem.query.filter_by(origem=DispatchItem.ORIGEM_MAPA).count(), 1)

    def test_descricao_no_padrao_dos_mapas(self):
        self.assertEqual(descricao_mapa("NOTEBOOK LENOVO E14"), "Notebook Lenovo E14")
        self.assertEqual(descricao_mapa("NOTEBOOK DELL LATITUDE 3420 FHD"), "Notebook Dell Latitude 3420 FHD")

    # ------------------------------------------------------------------ rotas

    def test_rotas(self):
        a = _chegada("150001", dias=9)
        client = app.test_client()
        self.login(client, self.sede)
        page = client.get("/modulo5/")
        self.assertEqual(page.status_code, 200)
        html = page.get_data(as_text=True)
        self.assertIn("Novo registro", html)
        self.assertIn("1 há 7+ dias", html)
        self.assertNotIn("Reimportar mapas", html)

        data = client.get("/modulo5/envio/pendentes?filial=M.450").get_json()
        self.assertEqual([i["patrimonio"] for i in data["itens"]], ["150001"])
        self.assertFalse(client.get("/modulo5/envio/consultar?patrimonio=777777").get_json()["ok"])

        resp = client.post("/modulo5/envio/registrar", data={
            "filial": "M.450", "destinatario": "Fulano", "item_patrimonio": "150001", "item_rm": "LOC-000041",
            "item_receipt": str(a.id), "item_justificativa": ""})
        self.assertEqual(resp.status_code, 302)
        envio = EnvioObra.query.one()
        self.assertIn(f"envio={envio.id}", resp.headers["Location"])
        pdf = client.get(f"/modulo5/envio/{envio.id}/mapa.pdf")
        self.assertEqual(pdf.mimetype, "application/pdf")
        self.assertTrue(pdf.data.startswith(b"%PDF"))
        xlsx = client.get(f"/modulo5/envio/{envio.id}/mapa.xlsx")
        package = zipfile.ZipFile(io.BytesIO(xlsx.data))
        sheet = "".join(package.read(n).decode("utf-8") for n in package.namelist() if n.endswith(".xml"))
        self.assertIn("M.450 - Fulano", sheet)
        self.assertIn("LOC-000041", sheet)
        page = client.get(f"/modulo5/?envio={envio.id}").get_data(as_text=True)
        self.assertIn("Planilha .XLSX", page)

        resp = client.post(f"/modulo5/envio/{envio.id}/cancelar", data={"motivo": "teste"})
        self.assertEqual(resp.status_code, 302)
        self.assertTrue(db.session.get(EnvioObra, envio.id).cancelado)

        dispensa = client.post("/modulo5/envio/dispensar", data={"receipt_item_id": a.id, "motivo": ""}).get_json()
        self.assertFalse(dispensa["ok"])

        # Lista de registros: filtros e CSV; excluir só para administrador.
        html = client.get("/modulo5/?rf_pat=150001").get_data(as_text=True)
        self.assertIn(f"{envio.codigo}/{envio.ano}", html)
        self.assertNotIn('id="envio-excluir-modal"', html)
        html = client.get("/modulo5/?rf_pat=987654").get_data(as_text=True)
        self.assertIn("Nenhum registro de envio com esses filtros", html)
        csv_resp = client.get("/modulo5/envio/registros.csv?rf_pat=150001")
        self.assertEqual(csv_resp.mimetype, "text/csv")
        texto = csv_resp.data.decode("utf-8-sig")
        self.assertTrue(texto.startswith("Mapa;Data_Envio;Obra"))
        self.assertIn("150001", texto)
        self.assertEqual(client.post(f"/modulo5/envio/{envio.id}/excluir", data={"motivo": "x"}).status_code, 403)
        admin = _user("admin1", admin=True)
        client = app.test_client()
        self.login(client, admin)
        self.assertIn('id="envio-excluir-modal"', client.get("/modulo5/").get_data(as_text=True))
        resp = client.post(f"/modulo5/envio/{envio.id}/excluir", data={"motivo": "teste"})
        self.assertEqual(resp.status_code, 302)
        self.assertIsNone(db.session.get(EnvioObra, envio.id))

    def test_rotas_so_para_a_sede(self):
        widget = _user("widget1", perfil="widget")
        for user in (self.obra, widget):
            client = app.test_client()
            self.login(client, user)
            for url in ("/modulo5/envio/pendentes?filial=M.450", "/modulo5/envio/consultar?patrimonio=1"):
                self.assertNotEqual(client.get(url).status_code, 200, (user.username, url))
            client.post("/modulo5/envio/registrar", data={"filial": "M.450", "destinatario": "x"})
            self.assertEqual(EnvioObra.query.count(), 0)


if __name__ == "__main__":
    unittest.main()
