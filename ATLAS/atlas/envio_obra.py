"""Envio à Obra — registro manual dos notebooks enviados pela sede às obras (dez/2026).

Antes o calendário do Envio à Obra lia os mapas de movimentação (.xls) que a logística montava à
mão; agora o analista da sede registra o envio no ATLAS ("Novo registro") e o ATLAS gera o mapa
(LOG.FP-25, atlas/mapa_movimentacao_doc.py) e o salva em PDF na pasta dos mapas, por ano:
`<ATLAS_MAPAS_DIR>/<ano>/MAP0302 - 2026 - Notebook - M449.pdf`. O histórico dos .xls foi importado
uma única vez (db_migrations._import_maps_history). Os desktops seguem pelos comprovantes da EMC.

Pendentes de envio (a lista do Novo registro): notebooks dos comprovantes de entrega da EMC
(chegada à sede, `emc_receipt_items`), pela filial do contrato do item na EMC, até que:
- saiam num registro de envio (ou num mapa histórico) com data a partir da chegada à sede;
- deixem de constar na API da EMC (defeito, troca, cancelamento — saem do contrato);
- sejam dispensados pela sede (justificativa obrigatória).
Itens do contrato da sede (15932) nunca entram na lista. Itens de contrato sem filial no de-para
de Configurações aparecem num aviso à parte. Aviso no sininho (usuários da sede) quando um item
completa 7 dias na sede (`check_alerts`, tarefa "ATLAS - E-mails", a partir das 8h).

"Outro dispositivo": patrimônio digitado à mão (locado para outra obra, devolvido por uma obra...)
— precisa estar no contrato da EMC (senão o mapa é feito fora do ATLAS) e ter justificativa.
O número MAP é a sequência do ano na pasta, compartilhada com os mapas manuais (celular, chip...):
maior número da pasta do ano ou dos registros do ATLAS, mais 1.
A Solicitar Locação não é alterada: o "Enviado à obra" dela continua pela nota do Protheus; daqui
ela só é lida, para sugerir o código LOC no campo "RM - S.A" do mapa.
"""
import logging
import os
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from markupsafe import escape
from sqlalchemy.exc import IntegrityError

from atlas import device_type
from atlas.extensions import db
from atlas.mapa_movimentacao_doc import Mapa, MapaItem, descricao_mapa, pdf_bytes
from atlas.mapas_movimentacao import normalize_patrimonio
from atlas.models import (
    DispatchItem,
    EmailLog,
    EmcComprovanteRef,
    EmcContractBranch,
    EmcContractItem,
    EmcReceiptItem,
    EnvioObra,
    EnvioObraEvento,
    EnvioObraItem,
    RentalRequest,
    RentalSlot,
    SyncState,
    User,
)
from atlas.timezone import now_brasilia, to_brasilia, today_brasilia

log = logging.getLogger(__name__)

SEDE_CONTRATO = "15932"  # contrato da EMC da sede: os itens dele não são enviados a obras
ALERTA_DIAS = 7  # aviso no sininho quando o item completa estes dias na sede
ALERTA_HORA = 8  # a partir desta hora (Brasília) a tarefa confere os avisos do dia
EMC_REFRESH_MINUTES = 5  # "Outro dispositivo": no máximo uma consulta extra à API da EMC neste intervalo
MAP_RE = re.compile(r"^\s*MAP\s*0*(\d+)", re.I)
NOTEBOOK_ORIGENS = (DispatchItem.ORIGEM_MAPA, DispatchItem.ORIGEM_REGISTRO)


class EnvioError(Exception):
    """Validação do registro (mensagem mostrada ao analista)."""


# --------------------------------------------------------------------------- consultas


def _emc_by_key() -> dict[str, EmcContractItem]:
    return {
        normalize_patrimonio(i.imobilizado): i
        for i in EmcContractItem.query.filter(EmcContractItem.imobilizado.isnot(None), EmcContractItem.imobilizado != "").all()
    }


def _branch_by_contract() -> dict[str, str]:
    return {b.numero_contrato: b.filial for b in EmcContractBranch.query.all()}


def sede_filial() -> str | None:
    """Filial do contrato da sede no de-para (ex.: "M.002") — não é destino de envio."""
    return _branch_by_contract().get(SEDE_CONTRATO)


def obras_destino() -> list[str]:
    sede = sede_filial()
    return sorted({f for f in _branch_by_contract().values() if f and f != sede})


def is_notebook(modelo: str | None, descricao: str | None = None) -> bool:
    """Notebook pela descrição da EMC; se ela não for conclusiva, pela do comprovante."""
    tipo = device_type.from_description(modelo) or device_type.from_description(descricao)
    return tipo == device_type.NOTEBOOK


def _sent_dates() -> dict[str, date]:
    """Último dia de envio de cada patrimônio (mapas históricos e registros do ATLAS)."""
    latest: dict[str, date] = {}
    rows = db.session.query(DispatchItem.patrimonio, db.func.max(DispatchItem.data_modificacao)).filter(
        DispatchItem.origem.in_(NOTEBOOK_ORIGENS)).group_by(DispatchItem.patrimonio).all()
    for patrimonio, when in rows:
        key = normalize_patrimonio(patrimonio)
        if key and when and (key not in latest or when.date() > latest[key]):
            latest[key] = when.date()
    return latest


def _loc_by_key() -> dict[str, str]:
    """Código da Solicitar Locação (LOC-000123) de cada patrimônio, quando há — sugestão do RM - S.A.
    A vaga da locação com o patrimônio vale mais que o TICKET do comprovante."""
    codes: dict[str, str] = {}
    existing = {r.id for r in db.session.query(RentalRequest.id).all()}
    for ref in EmcComprovanteRef.query.filter(EmcComprovanteRef.request_id.isnot(None)).order_by(EmcComprovanteRef.id).all():
        if ref.request_id in existing:
            codes[ref.patrimonio_key] = f"LOC-{ref.request_id:06d}"
    for slot in RentalSlot.query.filter(RentalSlot.patrimonio.isnot(None)).order_by(RentalSlot.id).all():
        key = normalize_patrimonio(slot.patrimonio)
        if key and slot.request is not None:
            codes[key] = slot.request.numero
    return codes


@dataclass
class Pendente:
    item: EmcReceiptItem
    emc: EmcContractItem
    filial: str | None
    dias: int
    rm_sugerido: str = ""

    @property
    def descricao(self) -> str:
        return descricao_mapa(self.emc.modelo or self.item.descricao)

    @property
    def serie(self) -> str:
        return self.emc.serial_key or ""

    @property
    def alerta(self) -> bool:
        return self.dias >= ALERTA_DIAS

    def as_dict(self) -> dict:
        return {
            "id": self.item.id,
            "patrimonio": self.item.patrimonio,
            "descricao": self.descricao,
            "serie": self.serie,
            "os": self.item.os_numero or "",
            "recebido": self.item.recebido_em.strftime("%d/%m/%Y"),
            "dias": self.dias,
            "rm": self.rm_sugerido,
            "filial": self.filial or "",
        }


def pendentes(today: date | None = None) -> list[Pendente]:
    """Notebooks na sede pendentes de envio (todas as obras), mais antigos primeiro."""
    today = today or today_brasilia()
    latest: dict[str, EmcReceiptItem] = {}
    for item in EmcReceiptItem.query.order_by(EmcReceiptItem.recebido_em, EmcReceiptItem.id).all():
        latest[item.patrimonio_key] = item  # a chegada mais recente vale (o item pode voltar à sede)
    emc = _emc_by_key()
    branch = _branch_by_contract()
    sent = _sent_dates()
    locs = _loc_by_key()
    result = []
    for key, item in latest.items():
        if item.dispensado_em is not None:
            continue
        emc_item = emc.get(key)
        if emc_item is None or (emc_item.numero_contrato or "") == SEDE_CONTRATO:
            continue  # saiu do contrato da EMC, ou é da sede
        if not is_notebook(emc_item.modelo, item.descricao):
            continue
        last_sent = sent.get(key)
        if last_sent and last_sent >= item.recebido_em.date():
            continue
        result.append(Pendente(item, emc_item, branch.get(emc_item.numero_contrato), (today - item.recebido_em.date()).days,
                               locs.get(key, "")))
    result.sort(key=lambda p: (p.item.recebido_em, p.item.patrimonio))
    return result


def resumo_por_obra(lista: list[Pendente]) -> list[dict]:
    """[{filial, total, alerta}] das obras com pendentes (sem filial no de-para fica de fora)."""
    by: dict[str, dict] = {}
    for p in lista:
        if not p.filial:
            continue
        entry = by.setdefault(p.filial, {"filial": p.filial, "total": 0, "alerta": 0})
        entry["total"] += 1
        entry["alerta"] += int(p.alerta)
    return sorted(by.values(), key=lambda e: e["filial"])


def pending_by_filial(filiais: list[str]) -> dict[str, int]:
    """Quantidade de pendentes por obra (card "Pendentes de envio à obra" do Início)."""
    counts = {f: 0 for f in filiais}
    for p in pendentes():
        if p.filial in counts:
            counts[p.filial] += 1
    return counts


@dataclass
class Consulta:
    patrimonio: str
    serie: str
    descricao: str
    filial: str | None
    contrato: str | None
    data_inicio: str | None
    emc: EmcContractItem

    def as_dict(self) -> dict:
        return {"patrimonio": self.patrimonio, "serie": self.serie, "descricao": self.descricao,
                "filial": self.filial or "", "contrato": self.contrato or "", "data_inicio": self.data_inicio or ""}


def _refresh_emc() -> None:
    """Patrimônio fora do cache: consulta a API da EMC de novo (no máximo a cada poucos minutos)."""
    from atlas.data_sync import sync_emc

    state = SyncState.query.filter_by(source="emc").first()
    if state and state.last_synced_at and datetime.utcnow() - state.last_synced_at < timedelta(minutes=EMC_REFRESH_MINUTES):
        return
    count, _removed, error = sync_emc("Envio à Obra (consulta de patrimônio)")
    if error:
        db.session.rollback()
        log.warning("Envio à Obra: consulta à API da EMC falhou (%s)", error)
        return
    db.session.commit()


def consultar(patrimonio: str, refresh: bool = True) -> Consulta:
    """"Outro dispositivo": o item no contrato da EMC (cache; se não estiver, consulta a API)."""
    patrimonio = (patrimonio or "").strip()
    key = normalize_patrimonio(patrimonio)
    if not key:
        raise EnvioError("Informe o patrimônio.")
    emc_item = _emc_by_key().get(key)
    if emc_item is None and refresh:
        _refresh_emc()
        emc_item = _emc_by_key().get(key)
    if emc_item is None:
        raise EnvioError(f"O patrimônio {patrimonio} não está no contrato com a EMC. O ATLAS registra só o envio de "
                         "itens locados: faça o mapa de movimentação deste item fora do ATLAS.")
    if device_type.from_description(emc_item.modelo) == device_type.COMPUTADOR:
        raise EnvioError(f"O patrimônio {patrimonio} é um desktop ({emc_item.modelo}). Por enquanto o registro é só de "
                         "notebooks: os desktops seguem pelos comprovantes de entrega da EMC.")
    return Consulta(patrimonio, emc_item.serial_key or "", descricao_mapa(emc_item.modelo), _branch_by_contract().get(
        emc_item.numero_contrato), emc_item.numero_contrato, emc_item.data_inicio, emc_item)


# --------------------------------------------------------------------------- numeração e arquivo


def proximo_numero(pasta: str, ano: int) -> int:
    """Próximo número MAP do ano: maior da pasta do ano (qualquer tipo de mapa) ou dos registros do ATLAS, + 1."""
    maior = db.session.query(db.func.max(EnvioObra.numero)).filter(EnvioObra.ano == ano).scalar() or 0
    folder = os.path.join(pasta, str(ano))
    if os.path.isdir(folder):
        for name in os.listdir(folder):
            m = MAP_RE.match(name)
            if m:
                maior = max(maior, int(m.group(1)))
    return maior + 1


def _display_name(user) -> str:
    return (getattr(user, "full_name", "") or "").strip() or user.username


def mapa_de(envio: EnvioObra) -> Mapa:
    cancelado = None
    if envio.cancelado:
        quando = to_brasilia(envio.cancelado_em)
        cancelado = (f"CANCELADO em {quando:%d/%m/%Y %H:%M} por {envio.cancelado_por} — {envio.cancelamento_motivo}"
                     if quando else "CANCELADO")
    return Mapa(
        numero=envio.numero,
        destinatario=f"{envio.filial} - {envio.destinatario}",
        data_envio=envio.data_envio,
        remetente=envio.remetente,
        centro_custo=envio.filial,
        items=[MapaItem(i.descricao, i.patrimonio, i.rm) for i in envio.items],
        titulo_arquivo=envio.nome_arquivo,
        cancelado=cancelado,
    )


def salvar_pdf(envio: EnvioObra, pasta: str) -> bool:
    """Grava o PDF do mapa na pasta do ano (cria a pasta na virada do ano). Não faz commit."""
    try:
        folder = os.path.join(pasta, str(envio.ano))
        os.makedirs(folder, exist_ok=True)
        path = os.path.join(folder, f"{envio.nome_arquivo}.pdf")
        tmp = f"{path}.{os.getpid()}.tmp"
        with open(tmp, "wb") as f:
            f.write(pdf_bytes(mapa_de(envio)))
        os.replace(tmp, path)
    except OSError as exc:
        envio.arquivo_erro = f"{datetime.utcnow():%d/%m/%Y %H:%M} UTC: {exc}"[:1000]
        log.warning("Envio à Obra: mapa %s não salvo na pasta (%s)", envio.nome_arquivo, exc)
        return False
    envio.arquivo = os.path.relpath(path, pasta)
    envio.arquivo_erro = None
    return True


def _event(acao: str, user: str, envio_id: int | None = None, patrimonio: str | None = None, detalhe: str = "") -> None:
    db.session.add(EnvioObraEvento(acao=acao, envio_id=envio_id, patrimonio=patrimonio, performed_by=user,
                                   detalhe=detalhe or None))


# --------------------------------------------------------------------------- ações


@dataclass
class Entrada:
    patrimonio: str
    rm: str
    receipt_item_id: int | None = None
    justificativa: str = ""

    @property
    def outro(self) -> bool:
        return self.receipt_item_id is None


def registrar(filial: str, destinatario: str, entradas: list[Entrada], user, pasta: str,
              now_local: datetime | None = None) -> EnvioObra:
    """Registra o envio, grava os itens no calendário e salva o PDF do mapa na pasta. Faz commit."""
    if not getattr(user, "is_sede", False):
        raise EnvioError("Só a sede registra envios à obra.")
    filial = (filial or "").strip()
    destinatario = " ".join((destinatario or "").split())
    if filial not in obras_destino():
        raise EnvioError("Escolha a obra de destino.")
    if not destinatario:
        raise EnvioError("Informe o destinatário.")
    if len(destinatario) > 150:
        raise EnvioError("O destinatário pode ter no máximo 150 caracteres.")
    if not entradas:
        raise EnvioError("Selecione ao menos um notebook.")
    if not os.path.isdir(pasta):
        raise EnvioError(f"A pasta dos mapas de movimentação não está acessível pelo ATLAS ({pasta}). "
                         "O envio não foi registrado.")

    pend_by_id = {p.item.id: p for p in pendentes()}
    branch = _branch_by_contract()
    seen = set()
    linhas = []  # (entrada, emc_item, descricao, receipt_item)
    for e in entradas:
        e.rm = " ".join((e.rm or "").split())
        key = normalize_patrimonio(e.patrimonio)
        if key in seen:
            raise EnvioError(f"O patrimônio {e.patrimonio} está duas vezes no envio.")
        seen.add(key)
        if not e.rm:
            raise EnvioError(f"Preencha o RM - S.A do patrimônio {e.patrimonio}.")
        if len(e.rm) > 60:
            raise EnvioError(f"O RM - S.A do patrimônio {e.patrimonio} pode ter no máximo 60 caracteres.")
        if e.outro:
            e.justificativa = " ".join((e.justificativa or "").split())
            if not e.justificativa:
                raise EnvioError(f"Preencha a justificativa do patrimônio {e.patrimonio} (Outro dispositivo).")
            consulta = consultar(e.patrimonio, refresh=False)
            linhas.append((e, consulta.emc, consulta.descricao, None))
        else:
            p = pend_by_id.get(e.receipt_item_id)
            if p is None or normalize_patrimonio(p.item.patrimonio) != key:
                raise EnvioError(f"O patrimônio {e.patrimonio} não está mais pendente de envio. Atualize a lista.")
            if p.filial != filial:
                raise EnvioError(f"O patrimônio {e.patrimonio} é do contrato de {p.filial or 'outra obra'}: "
                                 "use \"Outro dispositivo\", com justificativa.")
            linhas.append((e, p.emc, p.descricao, p.item))

    now_local = now_local or now_brasilia()
    for attempt in range(3):
        envio = EnvioObra(ano=now_local.year, numero=proximo_numero(pasta, now_local.year), filial=filial,
                          destinatario=destinatario, remetente=_display_name(user)[:200], created_by=user.username,
                          data_envio=now_local.date())
        for position, (e, emc_item, descricao, receipt_item) in enumerate(linhas, start=1):
            envio.items.append(EnvioObraItem(
                position=position, patrimonio=e.patrimonio.strip()[:50], numero_serie=emc_item.serial_key,
                numero_contrato=emc_item.numero_contrato, filial_contrato=branch.get(emc_item.numero_contrato),
                descricao=descricao[:255], rm=e.rm, receipt_item_id=receipt_item.id if receipt_item else None,
                outro=e.outro, justificativa=e.justificativa[:500] if e.outro else None))
        db.session.add(envio)
        try:
            db.session.flush()
            break
        except IntegrityError:  # outro registro levou o mesmo número ao mesmo tempo
            db.session.rollback()
            if attempt == 2:
                raise EnvioError("Não foi possível reservar o número do mapa. Tente de novo.")

    for it in envio.items:
        db.session.add(DispatchItem(
            origem=DispatchItem.ORIGEM_REGISTRO, envio_id=envio.id, patrimonio=it.patrimonio,
            numero_serie=it.numero_serie, numero_contrato=it.numero_contrato, data_modificacao=now_local.replace(microsecond=0),
            status=DispatchItem.STATUS_OK, multiplos_patrimonios=False, celula_original=it.patrimonio,
            descricao=it.descricao, arquivo=f"{envio.nome_arquivo}.pdf", linha=it.position))
        if it.outro:
            _event(EnvioObraEvento.ACAO_OUTRO, user.username, envio.id, it.patrimonio,
                   f"Contrato {it.numero_contrato} ({it.filial_contrato or 'sem filial'}) enviado a {filial}. "
                   f"Justificativa: {it.justificativa}")
    _event(EnvioObraEvento.ACAO_REGISTRO, user.username, envio.id, None,
           f"{envio.codigo}/{envio.ano} para {filial} ({destinatario}): "
           + ", ".join(f"{i.patrimonio} [{i.rm}]" for i in envio.items))
    salvar_pdf(envio, pasta)
    db.session.commit()
    return envio


def cancelar(envio: EnvioObra, motivo: str, user, pasta: str) -> None:
    """Cancela o envio: os itens saem do calendário e voltam a ficar pendentes; o número não é
    reaproveitado e o PDF da pasta é regravado com a marca "CANCELADO". Faz commit."""
    if not getattr(user, "is_sede", False):
        raise EnvioError("Só a sede cancela envios.")
    if envio.cancelado:
        raise EnvioError(f"O envio {envio.codigo} já está cancelado.")
    motivo = " ".join((motivo or "").split())
    if not motivo:
        raise EnvioError("Informe o motivo do cancelamento.")
    envio.status = EnvioObra.STATUS_CANCELADO
    envio.cancelado_em = datetime.utcnow()
    envio.cancelado_por = user.username
    envio.cancelamento_motivo = motivo[:500]
    DispatchItem.query.filter_by(origem=DispatchItem.ORIGEM_REGISTRO, envio_id=envio.id).delete(synchronize_session=False)
    _event(EnvioObraEvento.ACAO_CANCELAMENTO, user.username, envio.id, None, motivo)
    if os.path.isdir(pasta):
        salvar_pdf(envio, pasta)
    else:
        envio.arquivo_erro = f"Pasta dos mapas inacessível no cancelamento: {pasta}"[:1000]
    db.session.commit()


def salvar_novamente(envio: EnvioObra, user, pasta: str) -> bool:
    if not os.path.isdir(pasta):
        envio.arquivo_erro = f"Pasta dos mapas inacessível: {pasta}"[:1000]
        db.session.commit()
        return False
    ok = salvar_pdf(envio, pasta)
    if ok:
        _event(EnvioObraEvento.ACAO_ARQUIVO, user.username, envio.id, None, envio.arquivo or "")
    db.session.commit()
    return ok


def dispensar(receipt_item_id: int, motivo: str, user) -> EmcReceiptItem:
    """Tira o item da lista de pendentes de envio (justificativa obrigatória). Faz commit."""
    if not getattr(user, "is_sede", False):
        raise EnvioError("Só a sede dispensa itens pendentes.")
    motivo = " ".join((motivo or "").split())
    if not motivo:
        raise EnvioError("Informe a justificativa para dispensar o item.")
    pend = {p.item.id: p for p in pendentes()}.get(receipt_item_id)
    if pend is None:
        raise EnvioError("O item não está mais pendente de envio. Atualize a lista.")
    item = pend.item
    item.dispensado_em = datetime.utcnow()
    item.dispensado_por = user.username
    item.dispensa_motivo = motivo[:500]
    _event(EnvioObraEvento.ACAO_DISPENSA, user.username, None, item.patrimonio, motivo)
    db.session.commit()
    return item


# --------------------------------------------------------------------------- aviso de 7 dias


def sede_users() -> list[User]:
    return [u for u in User.query.filter(User.active.is_(True)).all() if u.is_sede]


def check_alerts(now_local: datetime | None = None) -> str | None:
    """Itens que completaram 7 dias na sede sem envio: um aviso no sininho de cada usuário da sede,
    com todos os itens novos do dia por obra. Cada item gera aviso uma vez só. Faz commit."""
    from atlas import avisos

    now_local = now_local or now_brasilia()
    if now_local.hour < ALERTA_HORA:
        return None
    due = [p for p in pendentes(now_local.date()) if p.alerta and p.item.alerta_em is None]
    if not due:
        return None
    by_obra: dict[str, list[Pendente]] = {}
    for p in due:
        by_obra.setdefault(p.filial or "Sem filial no de-para", []).append(p)
    resumo = " · ".join(f"{obra}: {len(itens)}" for obra, itens in sorted(by_obra.items()))
    subject = f"Envio à Obra: {len(due)} notebook(s) na sede há {ALERTA_DIAS} dias ou mais"
    rows = "".join(
        f"<tr><td>{escape(p.filial or '—')}</td><td>{escape(p.item.patrimonio)}</td><td>{escape(p.descricao)}</td>"
        f"<td>{p.item.recebido_em:%d/%m/%Y}</td><td>{p.dias} dias</td></tr>"
        for p in sorted(due, key=lambda p: (p.filial or "", -p.dias)))
    html = (f"<p>{escape(resumo)} — notebooks recebidos na sede há {ALERTA_DIAS} dias ou mais e ainda sem registro de "
            f"envio à obra. Registre o envio em Envio à Obra &gt; Novo registro, ou dispense o item com justificativa.</p>"
            f"<table border='1' cellpadding='4' cellspacing='0'><tr><th>Obra</th><th>Patrimônio</th><th>Descrição</th>"
            f"<th>Chegada à sede</th><th>Na sede há</th></tr>{rows}</table>")
    avisos.record_users(EmailLog.KIND_ENVIO_OBRA_ALERTA, sede_users(), subject, html, link="/modulo5/?novo=1")
    stamp = datetime.utcnow()
    for p in due:
        p.item.alerta_em = stamp
    db.session.commit()
    return f"Envio à Obra: aviso de {len(due)} notebook(s) na sede há {ALERTA_DIAS}+ dias ({resumo})."


def envios_recentes(limit: int = 50) -> list[EnvioObra]:
    return EnvioObra.query.order_by(EnvioObra.created_at.desc(), EnvioObra.id.desc()).limit(limit).all()


LISTA_LIMITE = 50  # registros mostrados sem filtro (com filtro, todos os que baterem)


def filtrar_envios(patrimonio: str = "", de: date | None = None, ate: date | None = None,
                   limit: int | None = LISTA_LIMITE) -> list[EnvioObra]:
    """Registros de envio pela data de envio (início/fim, inclusive) e por patrimônio (parte do número,
    sem zeros à esquerda), mais recentes primeiro."""
    query = EnvioObra.query
    if de:
        query = query.filter(EnvioObra.data_envio >= de)
    if ate:
        query = query.filter(EnvioObra.data_envio <= ate)
    key = normalize_patrimonio(patrimonio or "")
    if key:
        ids = db.session.query(EnvioObraItem.envio_id).filter(
            db.func.ltrim(EnvioObraItem.patrimonio, "0").like(f"%{key}%"))
        query = query.filter(EnvioObra.id.in_(ids))
    query = query.order_by(EnvioObra.created_at.desc(), EnvioObra.id.desc())
    return query.limit(limit).all() if limit else query.all()


def excluir(envio: EnvioObra, motivo: str, user, pasta: str) -> str | None:
    """Exclui o registro de envio (só administrador): o envio, os itens e os despachos do calendário
    saem do banco, os notebooks voltam a pendentes e o PDF que o ATLAS salvou na pasta é apagado. O
    evento de exclusão guarda o que foi apagado. Devolve um aviso se o PDF não pôde ser apagado.
    Faz commit."""
    if not getattr(user, "is_admin", False):
        raise EnvioError("Só administradores excluem registros de envio.")
    motivo = " ".join((motivo or "").split())
    if not motivo:
        raise EnvioError("Informe o motivo da exclusão.")
    aviso = None
    if envio.arquivo:
        base = os.path.abspath(pasta)
        path = os.path.abspath(os.path.join(pasta, envio.arquivo))
        dentro = os.path.commonpath([path, base]) == base
        if not os.path.isdir(pasta):
            aviso = f"pasta dos mapas inacessível; apague {envio.arquivo} à mão"
        elif dentro and path.lower().endswith(".pdf") and os.path.isfile(path):
            try:
                os.remove(path)
            except OSError as exc:
                aviso = f"o PDF da pasta não foi apagado ({exc}); apague {envio.arquivo} à mão"
    itens = ", ".join(f"{i.patrimonio} [{i.rm}]" for i in envio.items)
    detalhe = (f"{envio.codigo}/{envio.ano} {envio.filial} - {envio.destinatario}, registrado por {envio.created_by} "
               f"em {envio.data_envio:%d/%m/%Y}, situação {envio.status}; itens: {itens}; motivo: {motivo}")
    DispatchItem.query.filter_by(origem=DispatchItem.ORIGEM_REGISTRO, envio_id=envio.id).delete(synchronize_session=False)
    _event(EnvioObraEvento.ACAO_EXCLUSAO, user.username, envio.id, None, detalhe)
    db.session.delete(envio)
    db.session.commit()
    return aviso


CSV_COLUNAS = ["Mapa", "Data_Envio", "Obra", "Destinatario", "Remetente", "Situacao", "Patrimonio",
               "Numero_Serie", "Numero_Contrato", "Filial_Contrato", "Descricao", "RM", "Outro_Dispositivo",
               "Justificativa", "Arquivo", "Registrado_Em", "Cancelado_Em", "Cancelado_Por", "Motivo_Cancelamento"]


def _brt(dt: datetime | None) -> str:
    return to_brasilia(dt).strftime("%d/%m/%Y %H:%M") if dt else ""


def csv_linhas(envios: list[EnvioObra]) -> list[list]:
    """Uma linha por notebook de cada registro (exportação CSV da lista de registros)."""
    rows = []
    for ev in envios:
        for i in ev.items:
            rows.append([f"{ev.codigo}/{ev.ano}", ev.data_envio.strftime("%d/%m/%Y"), ev.filial, ev.destinatario,
                         ev.remetente, "Cancelado" if ev.cancelado else "Registrado", i.patrimonio,
                         i.numero_serie or "", i.numero_contrato or "", i.filial_contrato or "", i.descricao, i.rm,
                         "Sim" if i.outro else "Não", i.justificativa or "", ev.arquivo or "", _brt(ev.created_at),
                         _brt(ev.cancelado_em), ev.cancelado_por or "", ev.cancelamento_motivo or ""])
    return rows

