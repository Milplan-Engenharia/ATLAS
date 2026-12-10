"""Locação de equipamentos da EMC: obra/sede -> aprovação -> EMC -> remessa -> obra
(Dispositivos > Solicitar Locação; tela em atlas/blueprints/locacao.py).

Parte 1 — abertura, aprovação e envio à EMC
- A solicitação tem linhas (tipo + quantidade: desktop, monitor, notebook, tablet) e uma vaga
  (RentalSlot) por unidade: colaborador (matrícula/nome, opcionais), motivo (Aquisição/Troca) e,
  na Troca, o patrimônio a substituir (obrigatório, tem de ser item de contrato da EMC da filial e do
  mesmo tipo da vaga, pelo modelo: notebook só troca por notebook).
  Vaga sem colaborador torna a Observação obrigatória.
- Cada desktop gera 1 monitor, a menos que o solicitante desmarque "Enviar monitor junto" na vaga
  do desktop (vem marcado): os monitores gerados viram uma linha automática, cada um
  ligado ao seu desktop (`parent_slot_id`) e com o mesmo colaborador/motivo. O monitor gerado
  pode ter um patrimônio a substituir próprio (opcional; preenchido, a vaga dele vira Troca).
- Notebook tem perfil (Padrão, Intermediário, Alto Desempenho); acima do Padrão a justificativa
  da vaga é obrigatória. Na Troca, a justificativa é obrigatória em toda vaga pedida (menos no
  monitor gerado); a sede pode editá-la até o envio à EMC (`edit_justificativas`), com histórico.
- "De Acordo" do gerente (.msg, .eml, imagem ou PDF) obrigatório quando há vaga de Aquisição
  (só Troca dispensa), guardado em instance/locacao_de_acordo/ com nome único e anexado no
  e-mail à EMC.
- Usuário de obra só pede para as obras dele e precisa da aprovação de um usuário sede (rejeição
  com justificativa; a obra corrige e reenvia com o mesmo número). Solicitação da sede vai direto.
- Envio: e-mail para os endereços de Configurações > Conexões > EMC com cópia para o solicitante,
  pela conta escolhida lá (mailer + email_log). Em modo de teste nada é enviado.

Parte 2 — recebimento (ver README, "Solicitar Locação")
- Remessa = NF-e "Remessa de Locação" (atlas/nfs_emc.py lê o XML do e-mail) ou, na falta dela, a
  API (`nfRemessa` de um item novo no sync da EMC). O patrimônio fica "Aguardando comprovante".
- Vínculo pelo chamado: o e-mail à EMC pede o código LOC-xxxxxx no campo TICKET do comprovante
  de entrega (atlas/comprovantes_emc.py -> `apply_receipt`, que guarda o chamado por patrimônio em
  EmcComprovanteRef, valendo também se o comprovante chegar antes da remessa). Chamado de uma
  solicitação na EMC, da mesma filial e com vaga livre do tipo = vínculo automático; senão o
  patrimônio vai para "Recebidos sem solicitação" com o motivo (e sugestão, quando houver). Sem
  comprovante em AGUARDANDO_DIAS, também vai. A sede pode tirar patrimônios dessa lista
  (`remove_items`, em lote, motivo opcional) e trazê-los de volta (`restore_item`).
- Transferência entre obras (mesma nfRemessa, outro contrato) nunca abate saldo: só item novo no
  cache gera remessa pela API, e a NF de remessa só existe no envio da EMC.
- "Recebido na sede": comprovante de entrega lido para o patrimônio (ou confirmação da sede).
  "Enviado à obra": nota de movimentação na view do Protheus "Movimentação de dispositivos" com o
  patrimônio no C6_DESCRI, ORIGEM 0001 (sede), destino uma obra (não 0001, não a EMC) e C6_DATFAT
  no dia do recebimento na sede ou depois (`check_progress`, na tarefa da EMC), ou confirmação.
- Status da vaga só avança (exceção: desvincular um patrimônio, que é correção da sede e fica
  no histórico). Troca concluída mostra "Devolução pendente" até existir uma devolução do
  patrimônio substituído (as duas solicitações ficam ligadas).

Sininho (como na Solicitar Devolução): por vaga (RentalSlotWatch), desligado de início: quem quiser
ser avisado liga. Cada mudança de status da vaga, rejeição ou exclusão entra numa fila da sessão do banco
(`_queue`); `notify_watchers` manda um e-mail por usuário e solicitação (e o aviso no sininho do
topo) — chamado ao fim de cada requisição (after_request em atlas/__init__.py) e pelas tarefas
agendadas. Quem fez a mudança não é avisado dela. Rollback esvazia a fila.
"""
import logging
import os
import re
import unicodedata
import uuid
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

from sqlalchemy import event as sa_event
from sqlalchemy.orm import Session as SaSession

from atlas import device_type
from atlas.config import INSTANCE_DIR
from atlas.emc_lookup import normalize_serial_key
from atlas.extensions import db
from atlas.mapas_movimentacao import normalize_patrimonio
from atlas.models import (
    Device,
    EmcContractBranch,
    EmcContractItem,
    EmcCredential,
    EmcComprovanteRef,
    EmcRemessa,
    EmcRemessaItem,
    RentalRequest,
    RentalRequestEvent,
    RentalRequestLine,
    RentalSlot,
    RentalSlotWatch,
    ReturnRequest,
    ReturnRequestItem,
)
from atlas.obras import can_see_filial
from atlas.timezone import now_brasilia, to_brasilia, today_brasilia

log = logging.getLogger(__name__)

TIPOS = device_type.RENTAL_TIPOS
TIPO_LABELS = device_type.RENTAL_LABELS
MAX_QTD_LINHA = 50
MAX_VAGAS = 100
SYSTEM_USER = "ATLAS (conferência automática)"
API_REMESSA_DAYS = 60  # item novo da API com dataInicio mais antigo que isso não gera remessa
AGUARDANDO_DIAS = 10  # remessa sem comprovante de entrega há mais que isso vira pendência da sede
REF_ANTES_DIAS = 30  # comprovante lido até isso antes da remessa (NF/API) ainda vale para ela
REMOVIDO_PADRAO = "Removido da lista de pendências"

DE_ACORDO_MAX_BYTES = 20 * 1024 * 1024
# Extensão -> (content type, assinaturas aceitas no início do arquivo; None = texto, sem assinatura).
DE_ACORDO_TYPES = {
    ".pdf": ("application/pdf", (b"%PDF",)),
    ".jpg": ("image/jpeg", (b"\xff\xd8\xff",)),
    ".jpeg": ("image/jpeg", (b"\xff\xd8\xff",)),
    ".png": ("image/png", (b"\x89PNG",)),
    ".webp": ("image/webp", (b"RIFF",)),
    ".gif": ("image/gif", (b"GIF8",)),
    ".msg": ("application/vnd.ms-outlook", (b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1",)),  # Outlook (OLE)
    ".eml": ("message/rfc822", None),
}
DE_ACORDO_ACCEPT = ",".join(DE_ACORDO_TYPES)

S = RentalSlot
R = RentalRequest


class LocacaoError(Exception):
    """Dado que impede a operação (nada é gravado). `errors` = todos os problemas encontrados."""

    def __init__(self, errors):
        self.errors = [errors] if isinstance(errors, str) else list(errors)
        super().__init__(" ".join(self.errors))


# --- abertura -----------------------------------------------------------------------------


@dataclass
class SlotInput:
    key: str  # "notebook-1", "desktop-2", "desktop-2-monitor" (gerado), "monitor-1" (avulso)
    tipo: str
    matricula: str = ""
    nome: str = ""
    motivo: str = S.MOTIVO_AQUISICAO
    patrimonio_substituir: str = ""
    parent_key: str | None = None  # monitor gerado: chave do desktop
    perfil: str | None = None  # só notebook (RentalSlot.PERFIL_*)
    justificativa: str = ""

    @property
    def generated(self) -> bool:
        return self.parent_key is not None


@dataclass
class RequestInput:
    lines: list[tuple[str, int]] = field(default_factory=list)  # pedidas (sem os monitores gerados)
    slots: list[SlotInput] = field(default_factory=list)
    observacao: str = ""
    # Modalidade da solicitação inteira: só Aquisição ou só Troca (None = vagas misturadas,
    # recusado em validate).
    modalidade: str | None = S.MOTIVO_AQUISICAO


MODALIDADE_MISTA = ("Cada solicitação é de uma só modalidade: só Aquisição ou só Troca. Para pedir os dois, "
                    "abra uma solicitação para cada.")


def _modalidade(slots: list[SlotInput]) -> str | None:
    motivos = {s.motivo for s in slots if not s.generated}
    return motivos.pop() if len(motivos) == 1 else (S.MOTIVO_AQUISICAO if not motivos else None)


def normalize_lines(raw: list[tuple[str, str | int]]) -> list[tuple[str, int]]:
    """Linhas do formulário somadas por tipo, na ordem em que aparecem (quantidade inválida ou 0
    é descartada; tipo desconhecido vira erro na validação)."""
    totals: dict[str, int] = {}
    for tipo, qtd in raw:
        tipo = (tipo or "").strip().lower()
        try:
            qtd = int(str(qtd).strip() or 0)
        except ValueError:
            qtd = 0
        if not tipo or qtd <= 0:
            continue
        totals[tipo] = totals.get(tipo, 0) + qtd
    return list(totals.items())


def expand_slots(lines: list[tuple[str, int]]) -> list[SlotInput]:
    """Uma vaga por unidade; cada desktop ganha o monitor dele logo depois (gerado)."""
    slots = []
    for tipo, qtd in lines:
        for n in range(1, qtd + 1):
            key = f"{tipo}-{n}"
            slots.append(SlotInput(key=key, tipo=tipo))
            if tipo == device_type.RENTAL_DESKTOP:
                slots.append(SlotInput(key=f"{key}-monitor", tipo=device_type.RENTAL_MONITOR, parent_key=key))
    return slots


def all_lines(lines: list[tuple[str, int]], slots: list[SlotInput] | None = None) -> list[tuple[str, int, str]]:
    """Linhas pedidas + a linha automática de monitores dos desktops: (tipo, qtd, origem). Com
    `slots`, conta só os monitores gerados que ficaram (desktop sem monitor não entra)."""
    result = [(t, q, RentalRequestLine.ORIGEM_PEDIDO) for t, q in lines]
    if slots is not None:
        desktops = sum(1 for s in slots if s.generated)
    else:
        desktops = sum(q for t, q in lines if t == device_type.RENTAL_DESKTOP)
    if desktops:
        result.append((device_type.RENTAL_MONITOR, desktops, RentalRequestLine.ORIGEM_DESKTOP))
    return result


def read_form(form) -> RequestInput:
    """Formulário da tela (templates/locacao_form.html): linhas `linha_tipo`/`linha_qtd` e, por
    vaga, `<chave>__matricula`, `__nome`, `__patrimonio`, `__justificativa` e, no notebook,
    `__perfil`. `modalidade` (aquisicao/troca) vale para todas as vagas; sem ela, o `__motivo` de
    cada vaga (vagas misturadas viram modalidade None, recusada em validate). No desktop,
    `__monitor_campo` + caixa `__monitor`: desmarcada, o monitor dele não é gerado (sem o campo,
    como em formulários antigos, o monitor vai)."""
    modalidade = form.get("modalidade")
    modalidade = modalidade if modalidade in S.MOTIVO_LABELS else None
    lines = normalize_lines(list(zip(form.getlist("linha_tipo"), form.getlist("linha_qtd"))))
    slots = [s for s in expand_slots([(t, q) for t, q in lines if t in TIPOS])
             if not (s.generated and form.get(f"{s.parent_key}__monitor_campo") and not form.get(f"{s.parent_key}__monitor"))]
    by_key = {s.key: s for s in slots}
    for s in slots:
        if s.generated:
            parent = by_key[s.parent_key]
            s.patrimonio_substituir = (form.get(f"{s.key}__patrimonio") or "").strip()
            continue
        s.matricula = (form.get(f"{s.key}__matricula") or "").strip()[:20]
        s.nome = (form.get(f"{s.key}__nome") or "").strip()[:200]
        motivo = modalidade or form.get(f"{s.key}__motivo") or S.MOTIVO_AQUISICAO
        s.motivo = motivo if motivo in S.MOTIVO_LABELS else S.MOTIVO_AQUISICAO
        s.patrimonio_substituir = (form.get(f"{s.key}__patrimonio") or "").strip() if s.motivo == S.MOTIVO_TROCA else ""
        s.justificativa = " ".join((form.get(f"{s.key}__justificativa") or "").split())[:500]
        # Perfil só na Aquisição: na Troca o equipamento substitui o atual (sem perfil a escolher).
        if s.tipo == device_type.RENTAL_NOTEBOOK and s.motivo == S.MOTIVO_AQUISICAO:
            s.perfil = (form.get(f"{s.key}__perfil") or S.PERFIL_PADRAO).strip()
    modalidade = modalidade or _modalidade(slots)
    for s in slots:  # monitor gerado herda colaborador do desktop
        if s.generated:
            parent = by_key[s.parent_key]
            s.matricula, s.nome = parent.matricula, parent.nome
            if modalidade == S.MOTIVO_AQUISICAO:  # na Aquisição, nada é trocado
                s.patrimonio_substituir = ""
            s.motivo = S.MOTIVO_TROCA if s.patrimonio_substituir else S.MOTIVO_AQUISICAO
    return RequestInput(lines=lines, slots=slots, observacao=(form.get("observacao") or "").strip(),
                        modalidade=modalidade)


def filial_contracts(filial: str) -> list[str]:
    return [b.numero_contrato for b in EmcContractBranch.query.filter_by(filial=filial).all()]


def contract_patrimonios(filial: str) -> dict[str, EmcContractItem]:
    """Itens de contrato da EMC da filial por patrimônio normalizado."""
    contracts = filial_contracts(filial)
    if not contracts:
        return {}
    items = EmcContractItem.query.filter(EmcContractItem.numero_contrato.in_(contracts)).all()
    return {normalize_patrimonio(i.imobilizado): i for i in items if i.imobilizado}


def validate(filial: str, data: RequestInput, user, allowed_filiais) -> list[str]:
    """Lista de problemas (vazia = pode gravar). `allowed_filiais` = filiais em que o usuário pode
    abrir solicitação (obra: as dele; sede: todas)."""
    errors = []
    if not filial:
        errors.append("Selecione a filial.")
    elif filial not in set(allowed_filiais):
        errors.append(f"Você não pode solicitar locação para a filial {filial}.")
    if not data.lines:
        errors.append("Informe ao menos um tipo de item e a quantidade.")
    unknown = [t for t, _ in data.lines if t not in TIPOS]
    if unknown:
        errors.append(f"Tipo de item inválido: {', '.join(unknown)}.")
    if any(q > MAX_QTD_LINHA for _, q in data.lines):
        errors.append(f"No máximo {MAX_QTD_LINHA} unidades por tipo em uma solicitação.")
    if len(data.slots) > MAX_VAGAS:
        errors.append(f"No máximo {MAX_VAGAS} vagas (contando os monitores dos desktops) por solicitação.")
    if data.modalidade is None or _modalidade(data.slots) is None:
        errors.append(MODALIDADE_MISTA)
    if errors:
        return errors

    by_pat = contract_patrimonios(filial)
    seen = {}
    for idx, s in enumerate(data.slots, start=1):
        label = f"{TIPO_LABELS.get(s.tipo, s.tipo)} {s.key.split('-')[1]}" + (" (monitor do desktop)" if s.generated else "")
        if s.motivo == S.MOTIVO_TROCA and not s.generated and not s.patrimonio_substituir:
            errors.append(f"{label}: na Troca, informe o patrimônio a substituir.")
        if s.motivo == S.MOTIVO_TROCA and not s.generated and not s.justificativa:
            errors.append(f"{label}: na Troca, a justificativa é obrigatória.")
        if s.patrimonio_substituir:
            key = normalize_patrimonio(s.patrimonio_substituir)
            if problem := _patrimonio_problem(s.patrimonio_substituir, s.tipo, filial, by_pat):
                errors.append(f"{label}: {problem}")
            elif key in seen:
                errors.append(f"{label}: o patrimônio {s.patrimonio_substituir} já está em outra vaga ({seen[key]}).")
            else:
                seen[key] = label
    for s in data.slots:
        if s.perfil is None:
            continue
        label = f"{TIPO_LABELS.get(s.tipo, s.tipo)} {s.key.split('-')[1]}"
        if s.perfil not in S.PERFIL_LABELS:
            errors.append(f"{label}: escolha o perfil do notebook (Padrão, Intermediário ou Alto Desempenho).")
        elif s.perfil in S.PERFIS_COM_JUSTIFICATIVA and not s.justificativa:
            errors.append(f"{label}: no perfil {S.PERFIL_LABELS[s.perfil]}, a justificativa é obrigatória.")
    if any(not (s.matricula and s.nome) for s in data.slots if not s.generated) and not data.observacao:
        errors.append("Há vaga sem matrícula ou sem nome do colaborador: explique na Observação (por exemplo, "
                      "colaborador ainda não contratado ou equipamento de uso comum).")
    return errors


def _patrimonio_problem(patrimonio: str, tipo: str, filial: str, by_pat: dict) -> str | None:
    """Patrimônio a substituir na Troca: item de contrato da EMC da filial e do mesmo tipo da vaga
    (pelo modelo do item). None = ok."""
    item = by_pat.get(normalize_patrimonio(patrimonio))
    if item is None:
        return f"o patrimônio {patrimonio} não é um item de contrato da EMC da filial {filial}."
    tipo_pat = device_type.rental_tipo(item.modelo)
    if tipo_pat == tipo:
        return None
    return (f"o patrimônio {patrimonio} "
            + (f"é um {TIPO_LABELS.get(tipo_pat, tipo_pat).lower()}" if tipo_pat else "não tem o tipo identificado")
            + f" ({item.modelo or 'sem modelo'}); informe um patrimônio de {TIPO_LABELS.get(tipo, tipo).lower()}.")


def de_acordo_required(data: RequestInput) -> bool:
    """O "De Acordo" é obrigatório quando há vaga de Aquisição; só Troca dispensa."""
    return any(s.motivo == S.MOTIVO_AQUISICAO for s in data.slots if not s.generated)


def _has_file(file_storage) -> bool:
    return bool(file_storage is not None and (getattr(file_storage, "filename", "") or "").strip())


DE_ACORDO_FALTA = ("Anexe o \"De Acordo\" do gerente ou responsável (e-mail .msg/.eml, imagem ou PDF): é obrigatório "
                   "na solicitação de Aquisição (a de Troca dispensa).")


def de_acordo_dir() -> str:
    from flask import current_app

    return current_app.config.get("LOCACAO_DE_ACORDO_DIR") or os.path.join(INSTANCE_DIR, "locacao_de_acordo")


def save_de_acordo(file_storage) -> tuple[str, str, str]:
    """Grava o "De Acordo" em de_acordo_dir()/<ano>/<id>.<ext>. (caminho relativo, nome, tipo)."""
    original = (getattr(file_storage, "filename", "") or "").strip()
    if not original:
        raise LocacaoError(DE_ACORDO_FALTA)
    ext = os.path.splitext(original)[1].lower()
    if ext not in DE_ACORDO_TYPES:
        raise LocacaoError("O \"De Acordo\" deve ser um e-mail (.msg ou .eml), uma imagem (JPG, PNG, WEBP, GIF) ou um PDF.")
    data = file_storage.read(DE_ACORDO_MAX_BYTES + 1)
    if len(data) > DE_ACORDO_MAX_BYTES:
        raise LocacaoError(f"O \"De Acordo\" passa de {DE_ACORDO_MAX_BYTES // (1024 * 1024)} MB.")
    content_type, signatures = DE_ACORDO_TYPES[ext]
    if not data or (signatures and not any(data.startswith(sig) for sig in signatures)):
        raise LocacaoError(f"O arquivo do \"De Acordo\" não é um {ext} válido.")
    relative = os.path.join(f"{datetime.utcnow():%Y}", f"{uuid.uuid4().hex}{ext}")
    path = os.path.join(de_acordo_dir(), relative)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as fh:
        fh.write(data)
    return relative.replace("\\", "/"), original[:255], content_type


def de_acordo_path(req: RentalRequest) -> str | None:
    if not req.de_acordo_file:
        return None
    base = os.path.normpath(de_acordo_dir())
    path = os.path.normpath(os.path.join(base, req.de_acordo_file))
    if not path.startswith(base + os.sep) or not os.path.isfile(path):
        return None
    return path


def _event(req, status, note, by, slot=None, at=None):
    req.events.append(RentalRequestEvent(status=status, note=(note or "")[:1000] or None, performed_by=by,
                                         at=at or datetime.utcnow(), slot_id=slot.id if slot is not None else None))


def _rank(status: str) -> int:
    return S.STATUS_ORDER.index(status)


def _advance(slot: RentalSlot, status: str, by: str, note: str | None = None, at=None) -> bool:
    """Leva a vaga ao status (só se for adiante). Grava o evento da vaga."""
    if _rank(status) <= _rank(slot.status):
        return False
    at = at or datetime.utcnow()
    old = slot.status
    slot.status, slot.status_changed_at = status, at
    _event(slot.request, status, note, by, slot=slot, at=at)
    _queue("vaga", slot.request, by, slot=slot, old=old)
    return True


def _set_request_status(req: RentalRequest, status: str, at=None) -> None:
    if req.status != status:
        req.status, req.status_changed_at = status, at or datetime.utcnow()


def _fill_slots(req: RentalRequest, data: RequestInput) -> None:
    for tipo, qtd, origem in all_lines(data.lines, data.slots):
        req.lines.append(RentalRequestLine(tipo=tipo, quantidade=qtd, origem=origem))
    keys = {}
    for pos, s in enumerate(data.slots):
        slot = RentalSlot(position=pos, tipo=s.tipo, matricula=s.matricula or None, nome=s.nome or None,
                          motivo=s.motivo, patrimonio_substituir=s.patrimonio_substituir or None,
                          perfil=s.perfil, justificativa=s.justificativa or None,
                          status=S.STATUS_SOLICITADO, status_changed_at=req.requested_at)
        req.slots.append(slot)
        keys[s.key] = slot
    db.session.flush()
    for s in data.slots:
        if s.generated:
            keys[s.key].parent_slot_id = keys[s.parent_key].id


def needs_approval(user) -> bool:
    return bool(user.is_obra)


def create_request(filial: str, data: RequestInput, de_acordo, user, allowed_filiais) -> RentalRequest:
    """Grava a solicitação. Obra: aguardando aprovação. Sede: aprovada na hora (quem chama manda
    à EMC com `send_to_emc`). LocacaoError com todos os problemas, sem gravar nada."""
    errors = validate(filial, data, user, allowed_filiais)
    if not _has_file(de_acordo) and de_acordo_required(data):
        errors.append(DE_ACORDO_FALTA)
    if errors:
        raise LocacaoError(errors)
    file_rel = file_name = file_type = None
    if _has_file(de_acordo):
        file_rel, file_name, file_type = save_de_acordo(de_acordo)
    now = datetime.utcnow()
    req = RentalRequest(
        filial=filial,
        numero_contrato=", ".join(filial_contracts(filial)) or None,
        requested_by=user.username,
        requested_by_name=user.full_name or user.username,
        requested_by_email=user.email,
        requested_by_perfil=user.perfil if user.is_obra else "sede",
        requested_at=now,
        observacao=data.observacao[:2000] or None,
        de_acordo_file=file_rel, de_acordo_name=file_name, de_acordo_type=file_type,
        status=R.STATUS_AGUARDANDO,
        status_changed_at=now,
    )
    db.session.add(req)
    _fill_slots(req, data)
    _event(req, "registrada", f"Solicitação registrada: {lines_summary(req)}.", user.username, at=now)
    for slot in req.slots:
        _event(req, S.STATUS_SOLICITADO, None, user.username, slot=slot, at=now)
    if needs_approval(user):
        for slot in req.slots:
            _advance(slot, S.STATUS_AGUARDANDO, user.username, at=now)
    else:
        _mark_approved(req, user, now, note="Aberta pela sede: não precisa de aprovação.")
    return req


def lines_summary(req: RentalRequest) -> str:
    parts = []
    for line in req.lines:
        label = TIPO_LABELS.get(line.tipo, line.tipo)
        parts.append(f"{line.quantidade} {label.lower()}" + (" (dos desktops)" if line.origem == RentalRequestLine.ORIGEM_DESKTOP else ""))
    return ", ".join(parts)


# --- aprovação / rejeição / reenvio ---------------------------------------------------------


def can_approve(req: RentalRequest, user) -> bool:
    return (not user.is_obra) and req.awaiting_approval and req.deleted_at is None


def can_edit(req: RentalRequest, user) -> bool:
    """Corrigir e reenviar: o solicitante (ou administrador), só depois da rejeição."""
    return (req.status == R.STATUS_REJEITADA and req.deleted_at is None
            and (user.is_admin or user.username == req.requested_by) and can_see_filial(req.filial, user))


def _mark_approved(req, user, now, note):
    req.approved_at, req.approved_by = now, user.username
    _set_request_status(req, R.STATUS_APROVADA, now)
    _event(req, "aprovada", note, user.username, at=now)


def approve(req: RentalRequest, user) -> None:
    if not can_approve(req, user):
        raise LocacaoError("Só um usuário da sede aprova, e só solicitações aguardando aprovação.")
    _mark_approved(req, user, datetime.utcnow(), note=f"Aprovada por {user.full_name or user.username}.")


def can_edit_justificativa(req: RentalRequest, user) -> bool:
    """Sede, na solicitação de Troca que ainda não foi à EMC (depois, o texto já saiu no e-mail)."""
    return ((not user.is_obra) and req.deleted_at is None and is_troca(req)
            and (req.awaiting_approval or req.status == R.STATUS_APROVADA))


def edit_justificativas(req: RentalRequest, values: dict[int, str], user) -> int:
    """Sede corrige a justificativa das vagas de Troca: `values` = {id da vaga: texto}. O texto
    anterior fica no histórico. Devolve quantas vagas mudaram."""
    if not values:
        return 0
    if not can_edit_justificativa(req, user):
        raise LocacaoError("A justificativa só pode ser editada pela sede, na Troca que ainda não foi enviada à EMC.")
    slots = {s.id: s for s in req.slots if not s.parent_slot_id}
    if any(sid not in slots for sid in values):
        raise LocacaoError("Vaga de outra solicitação.")
    changed = 0
    for sid, text in values.items():
        slot, new = slots[sid], " ".join((text or "").split())[:500]
        if not new:
            raise LocacaoError(f"{slot_name(slot)}: na Troca, a justificativa é obrigatória.")
        if new == (slot.justificativa or ""):
            continue
        _event(req, "justificativa", f"{slot_name(slot)}: alterada por {user.full_name or user.username}. "
               f"Antes: {slot.justificativa or '(sem justificativa)'}", user.username, slot=slot)
        slot.justificativa = new
        changed += 1
    return changed


def can_edit_patrimonio_substituir(req: RentalRequest, user) -> bool:
    """Sede corrige o patrimônio a substituir das vagas de Troca, em qualquer etapa (o e-mail à EMC
    já saiu: o acerto com ela é feito por fora; a devolução usa o patrimônio corrigido)."""
    return (not user.is_obra) and req.deleted_at is None and any(s.motivo == S.MOTIVO_TROCA for s in req.slots)


def edit_patrimonios_substituir(req: RentalRequest, values: dict[int, str], user) -> int:
    """Sede corrige o patrimônio a substituir: `values` = {id da vaga de Troca: patrimônio}. Mesmas
    regras da solicitação (item de contrato da filial, mesmo tipo da vaga, sem repetir); o
    anterior não pode estar numa devolução aberta. O anterior fica no histórico. Devolve quantas mudaram."""
    if not values:
        return 0
    if not can_edit_patrimonio_substituir(req, user):
        raise LocacaoError("Só a sede corrige o patrimônio a substituir, nas vagas de Troca.")
    slots = {s.id: s for s in req.slots if s.motivo == S.MOTIVO_TROCA}
    if any(sid not in slots for sid in values):
        raise LocacaoError("Vaga de outra solicitação ou que não é de Troca.")
    changes = {}
    for sid, value in values.items():
        slot, new = slots[sid], (value or "").strip()[:50]
        if not new:
            raise LocacaoError(f"{slot_name(slot)}: na Troca, informe o patrimônio a substituir.")
        if normalize_patrimonio(new) != normalize_patrimonio(slot.patrimonio_substituir or ""):
            changes[sid] = new
    if not changes:
        return 0
    by_pat = contract_patrimonios(req.filial)
    final = {s.id: changes.get(s.id, s.patrimonio_substituir) for s in slots.values()}
    returns = _open_returns_by_patrimonio()
    errors = []
    for sid, new in changes.items():
        slot = slots[sid]
        if problem := _patrimonio_problem(new, slot.tipo, req.filial, by_pat):
            errors.append(f"{slot_name(slot)}: {problem}")
        elif any(o != sid and p and normalize_patrimonio(p) == normalize_patrimonio(new) for o, p in final.items()):
            errors.append(f"{slot_name(slot)}: o patrimônio {new} já está em outra vaga desta solicitação.")
        elif ret := returns.get(normalize_patrimonio(slot.patrimonio_substituir or "")):
            errors.append(f"{slot_name(slot)}: o patrimônio {slot.patrimonio_substituir} já está na devolução "
                          f"{ret.numero}; exclua essa devolução antes de corrigir.")
    if errors:
        raise LocacaoError(errors)
    now = datetime.utcnow()
    for sid, new in changes.items():
        slot = slots[sid]
        _event(req, "patrimonio_substituir", f"{slot_name(slot)}: de {slot.patrimonio_substituir} para {new}, "
               f"por {user.full_name or user.username}.", user.username, slot=slot, at=now)
        slot.patrimonio_substituir = new
    return len(changes)


def reject(req: RentalRequest, user, reason: str) -> None:
    reason = (reason or "").strip()
    if not can_approve(req, user):
        raise LocacaoError("Só um usuário da sede rejeita, e só solicitações aguardando aprovação.")
    if not reason:
        raise LocacaoError("Informe a justificativa da rejeição.")
    now = datetime.utcnow()
    req.rejected_at, req.rejected_by, req.rejection_reason = now, user.username, reason[:2000]
    _set_request_status(req, R.STATUS_REJEITADA, now)
    _event(req, "rejeitada", f"Rejeitada por {user.full_name or user.username}: {reason}", user.username, at=now)
    _queue("rejeitada", req, user.username, note=reason)


def resubmit(req: RentalRequest, data: RequestInput, de_acordo, user, allowed_filiais) -> None:
    """Corrige a solicitação rejeitada (mesmo número) e volta para a aprovação. Sem arquivo novo,
    mantém o "De Acordo" anterior."""
    if not can_edit(req, user):
        raise LocacaoError("Só o solicitante corrige, e só solicitações rejeitadas.")
    errors = validate(req.filial, data, user, allowed_filiais)
    if not _has_file(de_acordo) and not req.de_acordo_file and de_acordo_required(data):
        errors.append(DE_ACORDO_FALTA)
    if errors:
        raise LocacaoError(errors)
    if _has_file(de_acordo):
        req.de_acordo_file, req.de_acordo_name, req.de_acordo_type = save_de_acordo(de_acordo)
    now = datetime.utcnow()
    for slot in list(req.slots):
        req.slots.remove(slot)
    for line in list(req.lines):
        req.lines.remove(line)
    db.session.flush()
    req.observacao = data.observacao[:2000] or None
    _fill_slots(req, data)
    _event(req, "reenviada", f"Corrigida e reenviada por {user.full_name or user.username}: {lines_summary(req)}. "
           f"Rejeição anterior: {req.rejection_reason or '—'}", user.username, at=now)
    for slot in req.slots:
        _event(req, S.STATUS_SOLICITADO, None, user.username, slot=slot, at=now)
        _advance(slot, S.STATUS_AGUARDANDO, user.username, at=now)
    _set_request_status(req, R.STATUS_REENVIADA, now)


def form_values(req: RentalRequest) -> dict:
    """Valores para reabrir o formulário (correção): linhas pedidas e campos de cada vaga."""
    lines = [(l.tipo, l.quantidade) for l in req.lines if l.origem == RentalRequestLine.ORIGEM_PEDIDO]
    values = {}
    counters: dict[str, int] = {}
    for slot in req.slots:
        if slot.parent_slot_id:
            continue
        counters[slot.tipo] = counters.get(slot.tipo, 0) + 1
        key = f"{slot.tipo}-{counters[slot.tipo]}"
        values[f"{key}__matricula"] = slot.matricula or ""
        values[f"{key}__nome"] = slot.nome or ""
        values[f"{key}__motivo"] = slot.motivo
        values[f"{key}__patrimonio"] = slot.patrimonio_substituir or ""
        values[f"{key}__justificativa"] = slot.justificativa or ""
        if slot.perfil:
            values[f"{key}__perfil"] = slot.perfil
        if slot.tipo == device_type.RENTAL_DESKTOP:
            values[f"{key}__monitor"] = "1" if any(c.parent_slot_id == slot.id for c in req.slots) else "0"
        for child in req.slots:
            if child.parent_slot_id == slot.id:
                values[f"{key}-monitor__patrimonio"] = child.patrimonio_substituir or ""
    return {"lines": lines, "values": values, "observacao": req.observacao or "",
            "modalidade": S.MOTIVO_TROCA if is_troca(req) else S.MOTIVO_AQUISICAO}


# --- envio à EMC -------------------------------------------------------------------------------


@dataclass
class SendOutcome:
    ok: bool
    message: str


# Modelos do e-mail para a EMC (Configurações > Conexões > EMC): assunto e corpo com marcadores
# {{ nome }}, como o das inconformidades. Dois modelos, editados à parte: o da locação e o da Troca
# (solicitação em que todas as vagas são Troca, `is_troca`). Vazio no banco = o padrão abaixo.
KIND_LOCACAO = "locacao"
KIND_TROCA = "troca"

DEFAULT_SUBJECT = "[ATLAS {{ numero }}] Solicitação de locação — {{ filial }}"
DEFAULT_BODY = """<p>Prezados,</p>
<p>Solicitamos a locação dos equipamentos abaixo para a filial <strong>{{ filial }}</strong>.</p>
{{ aviso_chamado }}
{{ dados }}
<p style="margin-bottom:4px;"><strong>Itens</strong></p>
{{ itens }}
<p style="margin-bottom:4px;"><strong>Colaboradores</strong></p>
{{ colaboradores }}
<p style="margin-bottom:4px;"><strong>Vagas (colaborador de cada equipamento)</strong></p>
{{ vagas }}
{{ observacao }}
{{ de_acordo }}"""

DEFAULT_TROCA_SUBJECT = "[ATLAS {{ numero }}] Solicitação de troca de equipamento — {{ filial }}"
DEFAULT_TROCA_BODY = """<p>Prezados,</p>
<p>Solicitamos a <strong>troca</strong> dos equipamentos abaixo da filial <strong>{{ filial }}</strong>:
os patrimônios indicados serão substituídos e devolvidos à EMC.</p>
{{ aviso_chamado }}
{{ dados }}
<p style="margin-bottom:4px;"><strong>Equipamentos a trocar</strong></p>
{{ trocas }}
{{ observacao }}"""

DEFAULTS = {KIND_LOCACAO: (DEFAULT_SUBJECT, DEFAULT_BODY), KIND_TROCA: (DEFAULT_TROCA_SUBJECT, DEFAULT_TROCA_BODY)}

# Pedido à EMC para devolver o código no comprovante: é o que liga a entrega à solicitação. Se o
# modelo personalizado tirar o aviso, `email_html` o põe de volta no começo do corpo.
# O texto do destaque é editável em cada modelo (cred.<kind>_aviso_template, HTML com marcadores
# {{ nome }}); a caixa amarela em volta é fixa.
AVISO_CHAMADO_PADRAO = (
    "<strong>Código da locação: {{ numero }}</strong><br>"
    "Informe este código no campo <strong>TICKET (chamado)</strong> do comprovante de entrega de todos os "
    "equipamentos desta solicitação e cite-o nas notas de remessa e nos contatos sobre ela."
)
AVISO_CHAMADO_CAIXA = '<p style="padding:8px 12px;border:1px solid #f0ad4e;background:#fff8e5;">{}</p>'
# Marcadores aceitos no texto do aviso (os simples; as tabelas não cabem na caixa).
AVISO_PLACEHOLDERS = ("numero", "filial", "contrato", "solicitante", "solicitante_email", "data", "total")

_COMMON_PLACEHOLDERS = {
    "numero": "Número da solicitação (LOC-000123) — vai sempre no assunto e no corpo",
    "aviso_chamado": "Destaque com o código e o pedido para a EMC informá-lo no TICKET do comprovante (texto editável abaixo; obrigatório: volta sozinho se faltar)",
    "filial": "Obra/filial",
    "contrato": "Contrato(s) EMC da filial",
    "solicitante": "Nome de quem pediu",
    "solicitante_email": "E-mail de quem pediu (vai em cópia)",
    "data": "Data da solicitação (dd/mm/aaaa)",
    "total": "Quantidade de equipamentos (vagas)",
    "dados": "Tabela com solicitação, filial, contrato, solicitante e data",
    "itens": "Tabela com tipo e quantidade",
    "colaboradores": "Tabela com vaga, matrícula e nome do colaborador e perfil do dispositivo (só na Aquisição)",
    "vagas": "Tabela com as vagas: tipo, colaborador, perfil, motivo, patrimônio a substituir e justificativa",
}
PLACEHOLDERS = {
    **_COMMON_PLACEHOLDERS,
    "observacao": "Parágrafo \"Observação: ...\" (vazio quando não há observação)",
    "de_acordo": "Parágrafo \"O De Acordo do responsável segue anexo.\" (vazio quando não há anexo: só Troca)",
}
PLACEHOLDERS_TROCA = {
    **_COMMON_PLACEHOLDERS,
    "trocas": "Tabela da troca: vaga, patrimônio a substituir, colaborador e justificativa do solicitante",
    "patrimonios_troca": "Patrimônios que serão trocados, separados por vírgula (ex.: 100000, 100001)",
    "justificativas": "Justificativas do solicitante, uma por vaga (\"Notebook 1 (100000): ...\")",
    "observacao": "Parágrafo \"Observação: ...\" (vazio quando não há observação)",
}
PLACEHOLDERS_BY_KIND = {KIND_LOCACAO: PLACEHOLDERS, KIND_TROCA: PLACEHOLDERS_TROCA}


def is_troca(req) -> bool:
    """Solicitação de Troca: todas as vagas pedidas (fora os monitores gerados dos desktops) são
    Troca. Com alguma Aquisição, vai o modelo da locação (a tabela de vagas mostra o motivo)."""
    primary = [s for s in req.slots if not s.parent_slot_id]
    return bool(primary) and all(s.motivo == S.MOTIVO_TROCA for s in primary)


def email_kind(req) -> str:
    return KIND_TROCA if is_troca(req) else KIND_LOCACAO


def vaga_rows(req) -> list:
    """Linhas das tabelas {{ colaboradores }} e {{ trocas }}: vaga ("Notebook 1", "Monitor do
    Desktop 1") + matrícula/nome, perfil, patrimônio a substituir e justificativa."""
    from types import SimpleNamespace as NS

    counters: dict[str, int] = {}
    names: dict = {}
    rows = []
    for s in req.slots:
        if s.parent_slot_id:
            vaga = f"Monitor do {names.get(s.parent_slot_id, 'desktop')}"
        else:
            counters[s.tipo] = counters.get(s.tipo, 0) + 1
            vaga = f"{TIPO_LABELS.get(s.tipo, s.tipo)} {counters[s.tipo]}"
            names[getattr(s, "id", None)] = vaga
        rows.append(NS(vaga=vaga, matricula=s.matricula or "", nome=s.nome or "", colaborador=s.colaborador,
                       perfil=s.perfil_label or "", motivo=s.motivo_label, patrimonio=s.patrimonio_substituir or "",
                       justificativa=s.justificativa or "", generated=bool(s.parent_slot_id)))
    return rows


def aviso_template(kind: str) -> str:
    """Texto do {{ aviso_chamado }} salvo para o modelo (vazio = padrão)."""
    cred = db.session.get(EmcCredential, 1)
    return (getattr(cred, f"{kind}_aviso_template") if cred else None) or AVISO_CHAMADO_PADRAO


def render_aviso(values: dict, template: str):
    """Caixa do aviso com o texto do modelo; texto vazio volta ao padrão."""
    from markupsafe import Markup

    from atlas.notifications import fill_placeholders

    simple = {k: values[k] for k in AVISO_PLACEHOLDERS if k in values}
    text = fill_placeholders((template or "").strip() or AVISO_CHAMADO_PADRAO, simple)
    return Markup(AVISO_CHAMADO_CAIXA.format(text))


def email_values(req, kind: str | None = None, aviso: str | None = None) -> dict:
    """Valores dos marcadores para uma solicitação (ou o exemplo fictício de example_request).
    `aviso` = texto do {{ aviso_chamado }} (pré-visualização); sem ele, o salvo no modelo do tipo."""
    from flask import get_template_attribute
    from markupsafe import Markup, escape

    blocks = "email/locacao_emc_blocos.html"
    requested = to_brasilia(req.requested_at) if req.requested_at else None
    obs = (req.observacao or "").strip()
    rows = vaga_rows(req)
    trocas = [r for r in rows if r.patrimonio]
    justificativas = [f"{escape(r.vaga)} ({escape(r.patrimonio)}): {escape(r.justificativa)}"
                      for r in trocas if r.justificativa]
    values = {
        "numero": req.numero,
        "filial": req.filial,
        "contrato": req.numero_contrato or "—",
        "solicitante": req.requested_by_name or req.requested_by,
        "solicitante_email": req.requested_by_email or "",
        "data": requested.strftime("%d/%m/%Y") if requested else "",
        "total": len(req.slots),
        "dados": Markup(get_template_attribute(blocks, "dados")(req)),
        "itens": Markup(get_template_attribute(blocks, "itens")(req, TIPO_LABELS)),
        "colaboradores": Markup(get_template_attribute(blocks, "colaboradores")(rows)),
        "vagas": Markup(get_template_attribute(blocks, "vagas")(req, TIPO_LABELS)),
        "trocas": Markup(get_template_attribute(blocks, "trocas")(trocas)),
        "patrimonios_troca": ", ".join(r.patrimonio for r in trocas) or "—",
        "justificativas": Markup("<br>".join(justificativas) or "—"),
        "observacao": Markup(f"<p><strong>Observação:</strong> {escape(obs)}</p>") if obs else Markup(""),
        "de_acordo": (Markup('<p>O "De Acordo" do responsável segue anexo.</p>') if getattr(req, "de_acordo_file", None)
                      else Markup("")),
    }
    values["aviso_chamado"] = render_aviso(values, aviso if aviso is not None
                                           else aviso_template(kind or email_kind(req)))
    return values


def _templates(kind: str = KIND_LOCACAO) -> tuple[str, str]:
    cred = db.session.get(EmcCredential, 1)
    default_subject, default_body = DEFAULTS[kind]
    subject = (getattr(cred, f"{kind}_subject_template") if cred else None) or default_subject
    body = (getattr(cred, f"{kind}_body_template") if cred else None) or default_body
    return subject, body


def email_subject(req, template: str | None = None, kind: str | None = None) -> str:
    """Assunto (modelo da Troca ou da locação, conforme a solicitação); sempre com o código da
    locação (vai no começo se o modelo o tirou)."""
    from atlas.notifications import fill_placeholders

    kind = kind or email_kind(req)
    template = template or _templates(kind)[0]
    subject = " ".join(fill_placeholders(template, email_values(req, kind), html=False).split())
    return subject if req.numero in subject else f"[ATLAS {req.numero}] {subject}".strip()


def email_html(req, template: str | None = None, kind: str | None = None, aviso: str | None = None,
               inline_logo: bool = False) -> str:
    """Corpo do e-mail (sem o invólucro de fonte de notifications._wrap). Sempre com o aviso do
    código para o TICKET do comprovante: se o modelo não tiver {{ aviso_chamado }}, vai no começo.
    `inline_logo` = logo da assinatura embutida no e-mail (cid:, envio); senão o arquivo do ATLAS
    (pré-visualização, sininho)."""
    from atlas.notifications import fill_placeholders

    kind = kind or email_kind(req)
    values = email_values(req, kind, aviso)
    body = fill_placeholders(template or _templates(kind)[1], values)
    aviso = str(values["aviso_chamado"])
    body = strip_assinatura(body if aviso in body else aviso + body)
    return body + assinatura(req, f"cid:{LOGO_CID}" if inline_logo else LOGO_PATH)


# Assinatura fixa no fim dos dois modelos (não editável): logo do ATLAS à esquerda e link para a
# solicitação no ATLAS. Tabela (não flex/float) para o Outlook alinhar.
ASSINATURA = (
    '<table cellpadding="0" cellspacing="0" border="0" style="border-collapse:collapse;margin-top:8px;"><tr>'
    '<td style="padding:0 10px 0 0;vertical-align:middle;"><a href="{url}">'
    '<img src="{logo}" width="40" height="39" alt="ATLAS" style="display:block;border:0;"></a></td>'
    '<td style="vertical-align:middle;">Atenciosamente,<br>'
    '<a href="{url}" style="color:#0d6efd;">ATLAS — MILPLAN ENGENHARIA S.A.</a></td>'
    "</tr></table>"
)
LOGO_CID = "atlas-logo"
LOGO_PATH = "/static/adminlte/img/logo.png"
# Assinatura antiga que ficou nos modelos salvos ("Atenciosamente, TI/ATLAS — MILPLAN ..."): sai,
# para não repetir a fixa.
_ASSINATURA_RE = re.compile(r"\s*<p>\s*Atenciosamente,?\s*(?:<br\s*/?>)?(?:(?!</p>).)*?MILPLAN ENGENHARIA S\.?A\.?"
                            r"(?:(?!</p>).)*</p>\s*$", re.IGNORECASE | re.DOTALL)


def strip_assinatura(body: str) -> str:
    return _ASSINATURA_RE.sub("", body or "").rstrip()


def request_url(req) -> str:
    """Endereço da solicitação no ATLAS (ATLAS_BASE_URL); o exemplo fictício vai para a lista."""
    from flask import current_app

    base = current_app.config["BASE_URL"].rstrip("/")
    request_id = getattr(req, "id", None)
    return f"{base}/locacao/?abrir={request_id}" if isinstance(request_id, int) else f"{base}/locacao/"


def assinatura(req, logo: str = LOGO_PATH) -> str:
    from markupsafe import escape

    return "\n" + ASSINATURA.format(url=escape(request_url(req)), logo=escape(logo))


def logo_inline() -> tuple[str, str, bytes, str]:
    """Logo da assinatura para mailer.send_mail(inline=...)."""
    from flask import current_app

    with open(os.path.join(current_app.static_folder, "adminlte", "img", "logo.png"), "rb") as fh:
        return (LOGO_CID, "atlas.png", fh.read(), "image/png")


def example_request(kind: str = KIND_LOCACAO):
    """Solicitação fictícia para a pré-visualização do modelo (não vai para o banco)."""
    from types import SimpleNamespace as NS

    def slot(id, tipo, matricula, nome, motivo, pat=None, parent=None, perfil=None, justificativa=None):
        return NS(id=id, tipo=tipo, matricula=matricula, nome=nome, colaborador=f"{matricula} - {nome}",
                  motivo=motivo, motivo_label=RentalSlot.MOTIVO_LABELS[motivo],
                  patrimonio_substituir=pat, parent_slot_id=parent, perfil=perfil, justificativa=justificativa,
                  perfil_label=RentalSlot.PERFIL_LABELS.get(perfil, ""))

    if kind == KIND_TROCA:
        lines = [NS(tipo="notebook", quantidade=2, origem=None)]
        slots = [slot(1, "notebook", "000001", "Colaborador Exemplo", "troca", "100000",
                      justificativa="Notebook com a tela quebrada."),
                 slot(2, "notebook", "000002", "Outro Exemplo", "troca", "100001",
                      justificativa="Máquina lenta para os softwares de modelagem 3D.")]
        de_acordo = None
    else:
        lines = [NS(tipo="notebook", quantidade=1, origem=None), NS(tipo="desktop", quantidade=1, origem=None),
                 NS(tipo="monitor", quantidade=1, origem="desktop")]
        slots = [slot(1, "notebook", "000001", "Colaborador Exemplo", "aquisicao", perfil="alto_desempenho",
                      justificativa="Uso de softwares de modelagem 3D."),
                 slot(2, "desktop", "000002", "Outro Exemplo", "aquisicao"),
                 slot(3, "monitor", "000002", "Outro Exemplo", "aquisicao", parent=2)]
        de_acordo = "exemplo.pdf"
    return NS(
        numero="LOC-000123", filial="Filial de exemplo", numero_contrato="00000",
        requested_by="fulano.teste", requested_by_name="Fulano de Teste", requested_by_email="fulano@exemplo.com.br",
        requested_at=datetime.utcnow(), observacao="Exemplo de observação.", de_acordo_file=de_acordo,
        lines=lines, slots=slots,
    )


def children_by_parent(req: RentalRequest) -> dict[int, RentalSlot]:
    return {s.parent_slot_id: s for s in req.slots if s.parent_slot_id}


def email_cc(req: RentalRequest) -> list[str]:
    """Cópia do e-mail para a EMC: o solicitante e quem aprovou (sem repetir — a sede que abre
    a solicitação é aprovada por ela mesma)."""
    from atlas.models import User

    cc = []
    approver = User.query.filter_by(username=req.approved_by).first() if req.approved_by else None
    for email in (req.requested_by_email, approver.email if approver else None):
        if email and email.lower() not in (c.lower() for c in cc):
            cc.append(email)
    return cc


def recipients(req, cred=None) -> list[str]:
    """Para quem vai o e-mail na EMC: a Troca vai ao e-mail das trocas (responsável diferente do
    das locações); sem ele preenchido, ao das locações."""
    from atlas.mailer import split_addresses

    cred = cred if cred is not None else db.session.get(EmcCredential, 1)
    if cred is None:
        return []
    troca = split_addresses(cred.troca_emails or "") if is_troca(req) else []
    return troca or split_addresses(cred.locacao_emails or "")


def send_to_emc(req: RentalRequest, triggered_by: str) -> SendOutcome:
    """Manda o e-mail da solicitação aprovada à EMC (cópia para o solicitante e o aprovador,
    "De Acordo" anexo).
    Deu certo: vagas em "Enviado à EMC". Falhou: fica "Aprovada — envio à EMC pendente" com o erro
    (a sede reenvia pelo pop-up). Faz commit."""
    from atlas.config import is_test_mode
    from atlas.mailer import invalid_addresses, split_addresses
    from atlas.models import EmailLog
    from atlas.notifications import _send_logged, _wrap

    if req.status not in (R.STATUS_APROVADA,):
        return SendOutcome(False, "A solicitação não está aprovada aguardando envio.")
    now = datetime.utcnow()
    cred = db.session.get(EmcCredential, 1)
    to = recipients(req, cred)
    kind_label = "troca" if is_troca(req) else "locação"
    subject = email_subject(req)
    error = None
    link = f"/locacao/?abrir={req.id}"
    cc = email_cc(req)
    if is_test_mode():
        note = "Modo de teste: o e-mail para a EMC não foi enviado (o conteúdo é gerado normalmente)."
        from atlas import avisos  # a cópia (solicitante e aprovador) aparece no sininho deles

        avisos.record(EmailLog.KIND_LOCACAO, cc, subject, _wrap(email_html(req)), link=link, email_status="teste")
    elif not to:
        error = f"informe o e-mail para solicitações de {kind_label} em Configurações > Conexões > EMC"
    elif invalid_addresses(to):
        error = f"endereço inválido em Configurações > Conexões > EMC: {', '.join(invalid_addresses(to))}"
    elif cred.locacao_account is None:
        error = "escolha a conta que envia as solicitações de locação em Configurações > Conexões > EMC"
    else:
        attachments = []
        path = de_acordo_path(req)
        if path:
            with open(path, "rb") as fh:
                attachments.append((req.de_acordo_name or os.path.basename(path), fh.read(),
                                    req.de_acordo_type or "application/octet-stream"))
        result = _send_logged(EmailLog.KIND_LOCACAO, cred.locacao_account, to, subject,
                              _wrap(email_html(req, inline_logo=True)), triggered_by, filial=req.filial, cc=cc,
                              attachments=attachments, link=link, inline=[logo_inline()],
                              inline_urls={LOGO_CID: LOGO_PATH})
        if result.status != "ok":
            error = result.message
        note = f"E-mail enviado para {', '.join(to)}" + (f", com cópia para {', '.join(cc)}" if cc else "") + "."
    if error:
        req.send_error = error[:2000]
        _event(req, "email_erro", f"E-mail para a EMC não enviado: {error}", triggered_by, at=now)
        db.session.commit()
        return SendOutcome(False, f"Solicitação {req.numero} aprovada, mas o e-mail para a EMC não foi enviado: {error}.")
    req.sent_at, req.send_error = now, None
    _event(req, "email", note, triggered_by, at=now)
    for slot in req.slots:
        _advance(slot, S.STATUS_ENVIADO_EMC, triggered_by, at=now)
    _set_request_status(req, R.STATUS_ENVIADA, now)
    db.session.commit()
    return SendOutcome(True, f"Solicitação {req.numero} enviada à EMC. {note}")


# --- exclusão e saldo -----------------------------------------------------------------------------


def can_delete(req: RentalRequest, user) -> bool:
    """Administrador sempre; o solicitante enquanto a solicitação não foi enviada à EMC."""
    if req.deleted_at is not None:
        return False
    if user.is_admin:
        return True
    return (user.username == req.requested_by and can_see_filial(req.filial, user)
            and req.status in (R.STATUS_AGUARDANDO, R.STATUS_REENVIADA, R.STATUS_REJEITADA, R.STATUS_APROVADA))


def delete_request(req: RentalRequest, user) -> None:
    """Exclusão lógica: some das telas e do saldo; o histórico fica. Patrimônios já vinculados
    voltam para "Recebidos sem solicitação"."""
    now = datetime.utcnow()
    for slot in req.slots:
        if slot.remessa_item_id:
            item = db.session.get(EmcRemessaItem, slot.remessa_item_id)
            if item:
                item.slot_id, item.vinculo, item.suggested_request_id = None, EmcRemessaItem.VINCULO_SEM, None
    for item in EmcRemessaItem.query.filter_by(suggested_request_id=req.id).all():
        item.suggested_request_id = None
    req.deleted_at, req.deleted_by = now, user.username
    _event(req, "excluida", f"Solicitação excluída por {user.full_name or user.username}.", user.username, at=now)
    _queue("excluida", req, user.username, note=user.full_name or user.username)
    db.session.commit()


def close_saldo(req: RentalRequest, user, reason: str) -> int:
    """Encerra as vagas ainda sem patrimônio (ex.: a EMC não vai atender). Devolve quantas."""
    reason = (reason or "").strip()
    if user.is_obra:
        raise LocacaoError("Só a sede encerra o saldo de uma solicitação.")
    if not reason:
        raise LocacaoError("Informe o motivo para encerrar o saldo.")
    open_slots = [s for s in req.slots if s.is_open]
    if req.status not in R.OPEN_AT_EMC or not open_slots:
        raise LocacaoError("A solicitação não tem saldo a receber.")
    now = datetime.utcnow()
    for slot in open_slots:
        slot.cancelled_at, slot.cancelled_reason = now, reason[:500]
    req.closed_at, req.closed_by, req.closed_reason = now, user.username, reason[:2000]
    _event(req, "saldo", f"Saldo encerrado ({len(open_slots)} vaga(s)) por {user.full_name or user.username}: {reason}",
           user.username, at=now)
    recompute_status(req, now)
    return len(open_slots)


def recompute_status(req: RentalRequest, now=None) -> None:
    """Enviada -> Parcialmente atendida -> Em entrega à obra -> Atendida / Encerrada com saldo.
    Enquanto há saldo, vale o que a EMC entregou; sem saldo, a solicitação só termina quando todas
    as vagas com patrimônio forem concluídas (recebidas na obra)."""
    if req.status not in (*R.OPEN_AT_EMC, R.STATUS_EM_ENTREGA, R.STATUS_ATENDIDA, R.STATUS_ENCERRADA) or req.deleted_at:
        return
    linked = [s for s in req.slots if s.patrimonio]
    open_slots = [s for s in req.slots if s.is_open]
    if open_slots:
        status = R.STATUS_PARCIAL if linked else R.STATUS_ENVIADA
    elif any(s.status != S.STATUS_CONCLUIDO for s in linked):
        status = R.STATUS_EM_ENTREGA
    elif any(s.is_cancelled for s in req.slots):
        status = R.STATUS_ENCERRADA
    else:
        status = R.STATUS_ATENDIDA
    _set_request_status(req, status, now)


# --- NF-e de remessa (XML) -------------------------------------------------------------------------


class NfeError(Exception):
    pass


@dataclass
class NfeItem:
    patrimonio: str
    descricao: str


@dataclass
class NfeData:
    nf_numero: str = ""
    chave: str = ""
    emitida_em: datetime | None = None  # UTC
    nat_op: str = ""
    emitente_cnpj: str = ""
    emitente_nome: str = ""
    destinatario_cnpj: str = ""
    destinatario_nome: str = ""
    info: str = ""
    contrato: str | None = None
    movimentacao: str | None = None
    os_numero: str | None = None
    contato: str | None = None
    loc_citados: list[str] = field(default_factory=list)
    itens: list[NfeItem] = field(default_factory=list)

    @property
    def destino_matriz(self) -> bool:
        """CNPJ do destinatário com filial 0001 = matriz (sede)."""
        digits = re.sub(r"\D", "", self.destinatario_cnpj)
        return len(digits) == 14 and digits[8:12] == "0001"


PAT_RE = re.compile(r"\bPAT(?:RIM[OÔ]NIO)?\s*[:.\-]?\s*(\d{3,})", re.I)
CONTRATO_RE = re.compile(r"CONTRATO\s*(?:N[ºO°.]*|NUMERO|NÚMERO)?\s*[:.\-]?\s*(\d+)", re.I)
MOVIMENTACAO_RE = re.compile(r"MOVIMENTA[CÇ][AÃ]O\s*(?:N[ºO°.]*)?\s*[:.\-]?\s*(\d+)", re.I)
OS_RE = re.compile(r"\bO\.?\s*S\.?\s*(?:N[ºO°.]*)?\s*[:.\-]?\s*(\d+)", re.I)
CONTATO_RE = re.compile(r"CONTATO\s*[:.\-]\s*([^;|\n\r]+?)(?=\s*(?:;|\||\n|\r|$|CONTRATO|MOVIMENTA|O\.?\s*S\b|PAT\b))", re.I)
LOC_RE = re.compile(r"\bLOC\s*-?\s*(\d{1,6})\b", re.I)


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _find(node, *path):
    """Primeiro descendente pelo caminho de nomes locais (ignora o namespace da NF-e)."""
    current = [node]
    for name in path:
        nxt = []
        for c in current:
            nxt.extend(ch for ch in c.iter() if ch is not c and _local(ch.tag) == name)
        if not nxt:
            return None
        current = nxt[:1]
    return current[0]


def _text(node, *path) -> str:
    found = _find(node, *path) if path else node
    return (found.text or "").strip() if found is not None and found.text else ""


def _parse_dt(value: str) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.strip())
    except ValueError:
        return None
    if dt.tzinfo is not None:
        from datetime import timezone

        return dt.astimezone(timezone.utc).replace(tzinfo=None)
    from atlas.timezone import BRASILIA
    from datetime import timezone

    return dt.replace(tzinfo=BRASILIA).astimezone(timezone.utc).replace(tzinfo=None)


def parse_nfe_xml(content: bytes) -> NfeData:
    """Lê o XML da NF-e (nfeProc ou NFe). Não resolve entidades/DTD (rejeita o arquivo)."""
    head = content[:4096].upper()
    if b"<!DOCTYPE" in head or b"<!ENTITY" in content.upper():
        raise NfeError("XML com DTD/entidades não é aceito")
    try:
        root = ET.fromstring(content)
    except ET.ParseError as exc:
        raise NfeError(f"XML inválido: {exc}") from exc
    inf = _find(root, "infNFe") if _local(root.tag) != "infNFe" else root
    if inf is None:
        raise NfeError("não é uma NF-e (infNFe não encontrado)")
    data = NfeData()
    data.chave = (inf.get("Id") or "").replace("NFe", "")[:50]
    data.nf_numero = _text(inf, "ide", "nNF").lstrip("0") or _text(inf, "ide", "nNF")
    data.nat_op = _text(inf, "ide", "natOp")
    data.emitida_em = _parse_dt(_text(inf, "ide", "dhEmi") or _text(inf, "ide", "dEmi"))
    emit, dest = _find(inf, "emit"), _find(inf, "dest")
    if emit is not None:
        data.emitente_cnpj, data.emitente_nome = _text(emit, "CNPJ"), _text(emit, "xNome")
    if dest is not None:
        data.destinatario_cnpj = _text(dest, "CNPJ") or _text(dest, "CPF")
        data.destinatario_nome = _text(dest, "xNome")
    data.info = " | ".join(t for t in (_text(inf, "infAdic", "infCpl"), _text(inf, "infAdic", "infAdFisco")) if t)
    if m := CONTRATO_RE.search(data.info):
        data.contrato = m.group(1)
    if m := MOVIMENTACAO_RE.search(data.info):
        data.movimentacao = m.group(1)
    if m := OS_RE.search(data.info):
        data.os_numero = m.group(1)
    if m := CONTATO_RE.search(data.info):
        data.contato = m.group(1).strip()[:200]
    data.loc_citados = [f"LOC-{int(n):06d}" for n in LOC_RE.findall(data.info)]
    for det in (n for n in inf.iter() if _local(n.tag) == "det"):
        xprod = _text(det, "prod", "xProd")
        extra = _text(det, "infAdProd")
        pats = PAT_RE.findall(f"{xprod} {extra}")
        for pat in pats or []:
            data.itens.append(NfeItem(patrimonio=pat.lstrip("0") or pat, descricao=PAT_RE.sub("", xprod).strip(" -;,")))
    if not data.nf_numero:
        raise NfeError("número da NF (ide/nNF) não encontrado")
    return data


def _plain(text) -> str:
    decomposed = unicodedata.normalize("NFKD", str(text or ""))
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch)).upper().strip()


def is_remessa_locacao(nfe: NfeData, emitente_cnpj: str | None) -> bool:
    """NF-e da EMC (CNPJ configurado; sem ele, nome do emitente com "EMC") de remessa de locação."""
    if "REMESSA DE LOCACAO" not in _plain(nfe.nat_op):
        return False
    wanted = re.sub(r"\D", "", emitente_cnpj or "")
    if wanted:
        return re.sub(r"\D", "", nfe.emitente_cnpj) == wanted
    return "EMC" in _plain(nfe.emitente_nome).split() or _plain(nfe.emitente_nome).startswith("EMC")


# --- remessas e vínculo com as solicitações --------------------------------------------------------


def branch_for_contract(numero_contrato: str | None) -> str | None:
    if not numero_contrato:
        return None
    b = EmcContractBranch.query.filter_by(numero_contrato=str(numero_contrato)).first()
    return b.filial if b else None


def _cache_by_patrimonio(patrimonios) -> dict[str, EmcContractItem]:
    keys = {normalize_patrimonio(p) for p in patrimonios if p}
    if not keys:
        return {}
    result = {}
    for item in EmcContractItem.query.filter(EmcContractItem.imobilizado != "").all():
        k = normalize_patrimonio(item.imobilizado)
        if k in keys:
            result[k] = item
    return result


def _new_remessa_item(remessa: EmcRemessa, patrimonio: str, descricao: str | None, cache) -> EmcRemessaItem:
    cached = cache.get(normalize_patrimonio(patrimonio))
    modelo = (cached.modelo if cached and cached.modelo else None) or descricao
    item = EmcRemessaItem(patrimonio=patrimonio[:50], serie=cached.serie if cached else None,
                          modelo=(modelo or "")[:255] or None,
                          tipo=device_type.rental_tipo(modelo) or device_type.rental_tipo(descricao))
    remessa.items.append(item)
    return item


@dataclass
class RemessaResult:
    remessa: EmcRemessa | None = None
    new_items: int = 0
    linked: int = 0
    suggested: int = 0
    unmatched: int = 0
    waiting: int = 0  # aguardando o comprovante de entrega

    def add(self, item: EmcRemessaItem) -> None:
        self.new_items += 1
        if item.vinculo == EmcRemessaItem.VINCULO_AUTO:
            self.linked += 1
        elif item.vinculo == EmcRemessaItem.VINCULO_AGUARDANDO:
            self.waiting += 1
        elif item.vinculo == EmcRemessaItem.VINCULO_SUGERIDO:
            self.suggested += 1
        else:
            self.unmatched += 1


def register_nfe(nfe: NfeData) -> RemessaResult:
    """Grava/completa a remessa da NF e liga os patrimônios novos. Faz commit."""
    result = RemessaResult()
    remessa = EmcRemessa.query.filter_by(nf_numero=nfe.nf_numero).first()
    if remessa is None:
        remessa = EmcRemessa(nf_numero=nfe.nf_numero[:20], origem=EmcRemessa.ORIGEM_XML)
        db.session.add(remessa)
    remessa.origem = EmcRemessa.ORIGEM_XML  # o XML completa (e corrige) o que veio da API
    remessa.chave_nfe = nfe.chave or remessa.chave_nfe
    remessa.emitida_em = nfe.emitida_em or remessa.emitida_em
    remessa.numero_contrato = nfe.contrato or remessa.numero_contrato
    remessa.filial = branch_for_contract(remessa.numero_contrato) or remessa.filial
    remessa.os_numero = nfe.os_numero or remessa.os_numero
    remessa.movimentacao = nfe.movimentacao or remessa.movimentacao
    remessa.contato = nfe.contato or remessa.contato
    remessa.destinatario_cnpj = nfe.destinatario_cnpj or remessa.destinatario_cnpj
    remessa.destinatario_nome = (nfe.destinatario_nome or remessa.destinatario_nome or "")[:200] or None
    remessa.destino_matriz = nfe.destino_matriz
    remessa.info_complementar = nfe.info or remessa.info_complementar
    existing = {r.loc_citado for r in [remessa] if r.loc_citado}
    remessa.loc_citado = (nfe.loc_citados[0] if nfe.loc_citados else None) or next(iter(existing), None)
    have = {normalize_patrimonio(i.patrimonio) for i in remessa.items}
    cache = _cache_by_patrimonio([i.patrimonio for i in nfe.itens])
    new = []
    for it in nfe.itens:
        if normalize_patrimonio(it.patrimonio) in have:
            continue
        have.add(normalize_patrimonio(it.patrimonio))
        new.append(_new_remessa_item(remessa, it.patrimonio, it.descricao, cache))
    db.session.flush()
    for item in new:
        link_item(item)
        result.add(item)
    result.remessa = remessa
    db.session.commit()
    return result


def _parse_api_date(value) -> date | None:
    text = str(value or "").strip()
    for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%d", "%d/%m/%Y"):
        try:
            return datetime.strptime(text[:19] if "T" in fmt else text[:10], fmt).date()
        except ValueError:
            continue
    return None


def register_api_items(new_items: list[EmcContractItem], today: date | None = None) -> RemessaResult:
    """Reserva quando o XML não chegou: itens **novos** no cache da EMC (o sync passa só os que
    não existiam) com `nf_remessa` ainda sem remessa geram a remessa (origem "api"). Item de
    remessa já conhecida entra nela só se for do mesmo contrato (outro contrato = transferência).
    Item antigo (dataInicio > API_REMESSA_DAYS) ou com nf_remessa 0 é ignorado. Não faz commit."""
    result = RemessaResult()
    today = today or today_brasilia()
    by_nf: dict[str, list[EmcContractItem]] = {}
    for item in new_items:
        nf = str(item.nf_remessa or "").strip().lstrip("0")
        if not nf or not item.imobilizado:
            continue
        started = _parse_api_date(item.data_inicio)
        if started is None or today - started > timedelta(days=API_REMESSA_DAYS):
            continue
        by_nf.setdefault(nf, []).append(item)
    for nf, items in by_nf.items():
        remessa = EmcRemessa.query.filter_by(nf_numero=nf).first()
        if remessa is None:
            started = _parse_api_date(items[0].data_inicio)
            remessa = EmcRemessa(
                nf_numero=nf, origem=EmcRemessa.ORIGEM_API, numero_contrato=items[0].numero_contrato,
                filial=branch_for_contract(items[0].numero_contrato),
                emitida_em=datetime.combine(started, datetime.min.time()) + timedelta(hours=12) if started else None,
            )
            db.session.add(remessa)
        have = {normalize_patrimonio(i.patrimonio) for i in remessa.items}
        new = []
        for ci in items:
            if normalize_patrimonio(ci.imobilizado) in have:
                continue
            if remessa.numero_contrato and ci.numero_contrato != remessa.numero_contrato:
                continue  # mesma NF em outro contrato: transferência entre obras
            have.add(normalize_patrimonio(ci.imobilizado))
            new.append(_new_remessa_item(remessa, ci.imobilizado, ci.modelo, {normalize_patrimonio(ci.imobilizado): ci}))
        db.session.flush()
        for item in new:
            link_item(item)
            result.add(item)
    return result


def candidate_requests(filial: str | None, tipo: str | None) -> list[RentalRequest]:
    """Solicitações enviadas à EMC da filial, não excluídas, com saldo do tipo (mais antiga antes)."""
    if not filial or not tipo:
        return []
    reqs = (RentalRequest.query.filter(RentalRequest.filial == filial, RentalRequest.status.in_(R.OPEN_AT_EMC),
                                       RentalRequest.deleted_at.is_(None))
            .order_by(RentalRequest.requested_at.asc(), RentalRequest.id.asc()).all())
    return [r for r in reqs if r.saldo_by_tipo().get(tipo)]


def _numero_to_id(numero: str | None) -> int | None:
    m = re.match(r"LOC-(\d+)$", numero or "")
    return int(m.group(1)) if m else None


def ticket_request_id(ticket: str | None) -> int | None:
    """Número da solicitação no campo TICKET do comprovante (texto livre digitado pela EMC):
    "LOC-000123", "LOC 123", "CHAMADO: 123", "000123". Sem LOC, só vale um único número."""
    text = ticket or ""
    if m := LOC_RE.search(text):
        return int(m.group(1)) or None
    numbers = re.findall(r"\d+", text)
    if len(numbers) == 1 and len(numbers[0]) <= 9:
        return int(numbers[0]) or None
    return None


def _ref_for(item: EmcRemessaItem) -> EmcComprovanteRef | None:
    """Comprovante mais recente do patrimônio lido depois de (ou pouco antes de) a remessa chegar."""
    since = (item.created_at or datetime.utcnow()) - timedelta(days=REF_ANTES_DIAS)
    return (EmcComprovanteRef.query.filter(EmcComprovanteRef.patrimonio_key == normalize_patrimonio(item.patrimonio),
                                           EmcComprovanteRef.created_at >= since)
            .order_by(EmcComprovanteRef.created_at.desc(), EmcComprovanteRef.id.desc()).first())


def _to_pending(item: EmcRemessaItem, nota: str | None = None, suggestion: RentalRequest | None = None) -> None:
    """Sem chamado que ligue sozinho: vai para "Recebidos sem solicitação", com sugestão quando
    houver (o chamado citado, a LOC citada na NF ou a solicitação mais antiga com saldo)."""
    if suggestion is None:
        candidates = candidate_requests(item.remessa.filial, item.tipo)
        cited = _numero_to_id(item.remessa.loc_citado)
        suggestion = next((r for r in candidates if r.id == cited), candidates[0] if candidates else None)
    item.chamado_nota = (nota or None) and nota[:300]
    if suggestion is not None:
        item.vinculo, item.suggested_request_id = EmcRemessaItem.VINCULO_SUGERIDO, suggestion.id
    else:
        item.vinculo, item.suggested_request_id = EmcRemessaItem.VINCULO_SEM, None


def _apply_ref(item: EmcRemessaItem, ref: EmcComprovanteRef, by: str) -> None:
    """Comprovante lido para o patrimônio: o chamado (= número da solicitação) liga sozinho se a
    solicitação existe, está na EMC, é da mesma filial e tem vaga livre do tipo; senão, pendência."""
    item.chamado = ref.ticket
    item.comprovante_at = item.comprovante_at or ref.created_at or datetime.utcnow()
    was_removed = item.vinculo == EmcRemessaItem.VINCULO_FORA
    req = db.session.get(RentalRequest, ref.request_id) if ref.request_id else None
    filial = item.remessa.filial or branch_for_contract(ref.numero_contrato)
    if req is None:
        if was_removed:
            return  # removido da lista e sem chamado de solicitação: continua fora
        if not ref.ticket:
            nota = "O comprovante de entrega não tem chamado (TICKET)."
        elif ref.request_id:
            nota = f"O chamado do comprovante ({ref.ticket}) não é de nenhuma solicitação do ATLAS."
        else:
            nota = f"O chamado do comprovante ({ref.ticket}) não tem o número da solicitação (LOC-000123)."
        _to_pending(item, nota)
        return
    problem = None
    if req.deleted_at:
        problem = "foi excluída"
    elif req.status not in R.OPEN_AT_EMC:
        problem = f"está como \"{req.status_label}\""
    elif filial and req.filial != filial:
        problem = f"é da filial {req.filial}, e a remessa é de {filial}"
    elif item.tipo is None:
        problem = "pede tipos de equipamento, e o tipo deste não foi identificado"
    elif not req.saldo_by_tipo().get(item.tipo):
        problem = f"não tem saldo de {TIPO_LABELS.get(item.tipo, item.tipo).lower()}"
    if problem:
        if not was_removed:
            ok = not req.deleted_at and req.status in R.OPEN_AT_EMC
            _to_pending(item, f"O comprovante cita {req.numero}, mas a solicitação {problem}.", req if ok else None)
        return
    item.chamado_nota = None
    slot = assign(item, req, EmcRemessaItem.VINCULO_AUTO, by)
    receive_by_comprovante(slot, ref)


def receive_by_comprovante(slot: RentalSlot | None, ref: EmcComprovanteRef | None) -> bool:
    """Comprovante de entrega lido para o patrimônio da vaga -> "Recebido na sede", com a data do
    comprovante (referência para a nota de movimentação para a obra). Não faz commit."""
    if slot is None or ref is None or not slot.patrimonio or slot.status != S.STATUS_REMESSA:
        return False
    when = ref.data_entrega or to_brasilia(ref.created_at or datetime.utcnow()).date()
    slot.received_sede_at = datetime.combine(when, datetime.min.time()) + timedelta(hours=15)  # ~12h Brasília
    slot.received_sede_by = f"comprovante de entrega{' O.S. ' + ref.os_numero if ref.os_numero else ''}"[:80]
    return _advance(slot, S.STATUS_RECEBIDO_SEDE, SYSTEM_USER,
                    note=f"Patrimônio {slot.patrimonio} recebido na sede: comprovante de entrega da EMC de "
                         f"{when:%d/%m/%Y}" + (f" (O.S. {ref.os_numero})." if ref.os_numero else "."))


def link_item(item: EmcRemessaItem, by: str = SYSTEM_USER) -> None:
    """Regra (README): o vínculo automático é pelo chamado do comprovante de entrega, que é o
    número da solicitação. Sem comprovante ainda: "Aguardando comprovante" (vira pendência depois
    de AGUARDANDO_DIAS); comprovante sem chamado válido: "Recebidos sem solicitação"."""
    if item.slot_id or item.vinculo == EmcRemessaItem.VINCULO_MANUAL:
        return
    ref = _ref_for(item)
    if ref is not None:
        _apply_ref(item, ref, by)
    elif item.vinculo == EmcRemessaItem.VINCULO_FORA:
        return
    elif item.comprovante_at or item.vinculo in EmcRemessaItem.PENDING:
        _to_pending(item, item.chamado_nota)
    else:
        item.vinculo, item.suggested_request_id = EmcRemessaItem.VINCULO_AGUARDANDO, None


def assign(item: EmcRemessaItem, req: RentalRequest, vinculo: str, by: str) -> RentalSlot:
    """Liga o patrimônio à primeira vaga livre do tipo (na ordem das vagas)."""
    if item.slot_id:
        raise LocacaoError(f"O patrimônio {item.patrimonio} já está vinculado.")
    slot = next((s for s in req.slots if s.is_open and s.tipo == item.tipo), None)
    if slot is None or req.status not in R.OPEN_AT_EMC or req.deleted_at:
        raise LocacaoError(f"A solicitação {req.numero} não tem saldo de {TIPO_LABELS.get(item.tipo, item.tipo or '?')}.")
    now = datetime.utcnow()
    slot.patrimonio, slot.remessa_item_id = item.patrimonio, item.id
    item.slot_id, item.vinculo, item.suggested_request_id = slot.id, vinculo, None
    item.vinculado_por, item.vinculado_em = by, now
    rem = item.remessa
    detail = f"NF {rem.nf_numero}" + (f", O.S. {rem.os_numero}" if rem.os_numero else "")
    how = (f"automático pelo chamado do comprovante ({item.chamado})" if vinculo == EmcRemessaItem.VINCULO_AUTO
           else f"por {by}")
    _event(req, "vinculo", f"Patrimônio {item.patrimonio} ({detail}) vinculado à vaga {slot_label(slot)} — {how}.",
           by, at=now)
    _advance(slot, S.STATUS_REMESSA, by, note=f"Patrimônio {item.patrimonio} — {detail}.", at=now)
    recompute_status(req, now)
    return slot


def slot_name(slot: RentalSlot) -> str:
    """"Notebook 2": tipo + ordem da vaga entre as do mesmo tipo."""
    same = [s for s in slot.request.slots if s.tipo == slot.tipo]
    n = same.index(slot) + 1 if slot in same else slot.position + 1
    return f"{TIPO_LABELS.get(slot.tipo, slot.tipo)} {n}"


def slot_label(slot: RentalSlot) -> str:
    name = slot_name(slot)
    return f"{name} ({slot.colaborador})" if slot.colaborador else name


def confirm_link(item: EmcRemessaItem, req: RentalRequest, user) -> RentalSlot:
    """Sede confirma a sugestão ou escolhe outra solicitação (também para "sem solicitação")."""
    if user.is_obra:
        raise LocacaoError("Só a sede vincula patrimônios recebidos.")
    if item.tipo is None:
        raise LocacaoError("Tipo do equipamento não identificado: informe o tipo antes de vincular.")
    slot = assign(item, req, EmcRemessaItem.VINCULO_MANUAL, user.username)
    if item.comprovante_at:  # o comprovante já tinha chegado: a vaga já está na sede
        receive_by_comprovante(slot, _ref_for(item))
    db.session.commit()
    return slot


def set_item_tipo(item: EmcRemessaItem, tipo: str, user) -> None:
    if tipo not in TIPOS:
        raise LocacaoError("Tipo inválido.")
    if item.slot_id:
        raise LocacaoError("Desvincule o patrimônio antes de mudar o tipo.")
    item.tipo = tipo
    item.vinculo = None
    link_item(item, by=user.username)
    db.session.commit()


def unlink(item: EmcRemessaItem, user) -> None:
    """Correção da sede: o patrimônio sai da vaga (que volta ao saldo) e vai para "sem solicitação"."""
    if user.is_obra:
        raise LocacaoError("Só a sede desvincula patrimônios.")
    slot = db.session.get(RentalSlot, item.slot_id) if item.slot_id else None
    if slot is None:
        raise LocacaoError("O patrimônio não está vinculado.")
    if slot.status == S.STATUS_CONCLUIDO:
        raise LocacaoError("A vaga já foi concluída pela obra: não dá para desvincular.")
    now = datetime.utcnow()
    req = slot.request
    _event(req, "desvinculo", f"Patrimônio {item.patrimonio} desvinculado da vaga {slot_label(slot)} por "
           f"{user.full_name or user.username}; a vaga volta ao saldo.", user.username, slot=slot, at=now)
    slot.patrimonio = slot.remessa_item_id = None
    slot.received_sede_at = slot.received_sede_by = slot.sent_obra_at = slot.sent_obra_source = None
    _queue("vaga", req, user.username, slot=slot, old=slot.status)
    slot.status, slot.status_changed_at = S.STATUS_ENVIADO_EMC, now  # exceção ao "só avança": correção
    item.slot_id, item.vinculo, item.vinculado_por, item.vinculado_em = None, EmcRemessaItem.VINCULO_SEM, user.username, now
    recompute_status(req, now)
    db.session.commit()


def remove_items(items: list[EmcRemessaItem], motivo: str | None, user) -> int:
    """Tira patrimônios da lista de pendências (motivo opcional). Enquanto nem todas as obras pedem
    pelo ATLAS chegam muitos equipamentos sem solicitação; removido, o patrimônio só volta sozinho
    se um comprovante citar o número de uma solicitação. Faz commit. Devolve quantos removeu."""
    if user.is_obra:
        raise LocacaoError("Só a sede remove patrimônios da lista de pendências.")
    motivo = (motivo or "").strip()[:500] or REMOVIDO_PADRAO
    now, count = datetime.utcnow(), 0
    for item in items:
        if item.slot_id or item.vinculo == EmcRemessaItem.VINCULO_FORA:
            continue
        item.vinculo, item.fora_motivo, item.suggested_request_id = EmcRemessaItem.VINCULO_FORA, motivo, None
        item.vinculado_por, item.vinculado_em = user.username, now
        count += 1
    db.session.commit()
    return count


def mark_fora(item: EmcRemessaItem, motivo: str | None, user) -> None:
    if item.slot_id:
        raise LocacaoError("Desvincule o patrimônio antes de removê-lo da lista de pendências.")
    remove_items([item], motivo, user)


def restore_item(item: EmcRemessaItem, user) -> None:
    """Volta um patrimônio removido para a lista de pendências."""
    if user.is_obra:
        raise LocacaoError("Só a sede mexe na lista de pendências.")
    if item.vinculo != EmcRemessaItem.VINCULO_FORA:
        raise LocacaoError("O patrimônio não está entre os removidos.")
    item.fora_motivo = None
    item.vinculado_por, item.vinculado_em = user.username, datetime.utcnow()
    _to_pending(item, item.chamado_nota)
    db.session.commit()


def _waiting_cutoff() -> datetime:
    return datetime.utcnow() - timedelta(days=AGUARDANDO_DIAS)


def pending_items():
    """Itens esperando a sede: comprovante sem chamado válido (a confirmar / sem solicitação) e
    remessas sem comprovante há mais de AGUARDANDO_DIAS."""
    waiting_long = db.and_(EmcRemessaItem.vinculo == EmcRemessaItem.VINCULO_AGUARDANDO,
                           EmcRemessaItem.created_at < _waiting_cutoff())
    return (EmcRemessaItem.query.filter(db.or_(EmcRemessaItem.vinculo.in_(EmcRemessaItem.PENDING), waiting_long))
            .order_by(EmcRemessaItem.created_at.desc()).all())


def waiting_items():
    """Remessas recentes ainda sem comprovante de entrega (não são pendência ainda)."""
    return (EmcRemessaItem.query.filter(EmcRemessaItem.vinculo == EmcRemessaItem.VINCULO_AGUARDANDO,
                                        EmcRemessaItem.created_at >= _waiting_cutoff())
            .order_by(EmcRemessaItem.created_at.desc()).all())


def removed_items(limit: int = 300):
    return (EmcRemessaItem.query.filter(EmcRemessaItem.vinculo == EmcRemessaItem.VINCULO_FORA)
            .order_by(EmcRemessaItem.vinculado_em.desc(), EmcRemessaItem.id.desc()).limit(limit).all())


def removed_count() -> int:
    return EmcRemessaItem.query.filter(EmcRemessaItem.vinculo == EmcRemessaItem.VINCULO_FORA).count()


# --- vaga x colaborador: reordenar / trocar -----------------------------------------------------------


def reassign(req: RentalRequest, mapping: dict[int, str], user) -> int:
    """Redistribui os patrimônios entre as vagas do mesmo tipo da mesma solicitação.
    `mapping` = {id da vaga: patrimônio}. Por tipo, o conjunto de patrimônios não muda (só troca
    de vaga); vaga concluída não muda. O andamento acompanha a máquina. Devolve quantas vagas
    mudaram. Sede reordena antes do despacho; a obra troca na confirmação do recebimento."""
    slots = {s.id: s for s in req.slots}
    if any(sid not in slots for sid in mapping):
        raise LocacaoError("Vaga de outra solicitação.")
    changed = {sid: (pat or "").strip() for sid, pat in mapping.items()
               if (slots[sid].patrimonio or "") != (pat or "").strip()}
    if not changed:
        return 0
    for tipo in {slots[sid].tipo for sid in changed}:
        ids = [sid for sid in mapping if slots[sid].tipo == tipo]
        before = sorted(slots[sid].patrimonio for sid in ids if slots[sid].patrimonio)
        after = sorted(p for p in (mapping[sid].strip() for sid in ids) if p)
        if before != after or len(set(after)) != len(after):
            raise LocacaoError(f"{TIPO_LABELS.get(tipo, tipo)}: cada patrimônio recebido deve ficar em uma única vaga "
                               "(só é possível trocar os patrimônios entre as vagas).")
    if any(slots[sid].status == S.STATUS_CONCLUIDO for sid in changed):
        raise LocacaoError("Vaga já concluída não pode mudar de patrimônio.")
    if any(slots[sid].is_cancelled and mapping[sid].strip() for sid in changed):
        raise LocacaoError("Vaga com saldo encerrado não recebe patrimônio.")
    fields = ("patrimonio", "remessa_item_id", "status", "status_changed_at", "received_sede_at", "received_sede_by",
              "sent_obra_at", "sent_obra_source")
    by_pat = {s.patrimonio: {f: getattr(s, f) for f in fields} for s in slots.values() if s.patrimonio}
    now = datetime.utcnow()
    notes = []
    for sid, pat in changed.items():
        slot = slots[sid]
        if pat:
            for f, value in by_pat[pat].items():
                setattr(slot, f, value)
            item = db.session.get(EmcRemessaItem, slot.remessa_item_id) if slot.remessa_item_id else None
            if item:
                item.slot_id = slot.id
            notes.append(f"{slot_label(slot)} ← {pat}")
        else:
            slot.patrimonio = slot.remessa_item_id = None
            slot.received_sede_at = slot.received_sede_by = slot.sent_obra_at = slot.sent_obra_source = None
            slot.status, slot.status_changed_at = S.STATUS_ENVIADO_EMC, now
            notes.append(f"{slot_label(slot)} ← (sem patrimônio)")
        _event(req, slot.status, f"Patrimônio da vaga trocado para {pat or '—'} por {user.full_name or user.username}.",
               user.username, slot=slot, at=now)
    who = "obra" if user.is_obra else "sede"
    _event(req, "troca", f"Patrimônios trocados entre vagas por {user.full_name or user.username} ({who}): "
           + "; ".join(notes), user.username, at=now)
    recompute_status(req, now)
    return len(changed)


def confirm_received_sede(slot: RentalSlot, user) -> None:
    if user.is_obra:
        raise LocacaoError("Só a sede confirma o recebimento na sede.")
    if not slot.patrimonio or slot.status != S.STATUS_REMESSA:
        raise LocacaoError("Só vagas com remessa emitida (e sem comprovante de entrega) são confirmadas na sede.")
    now = datetime.utcnow()
    slot.received_sede_at, slot.received_sede_by = now, user.username
    _advance(slot, S.STATUS_RECEBIDO_SEDE, user.username, note=f"Patrimônio {slot.patrimonio} recebido na TI da sede.", at=now)


def confirm_sent_obra(slot: RentalSlot, user) -> None:
    if user.is_obra:
        raise LocacaoError("Só a sede confirma o envio à obra.")
    if not slot.patrimonio or _rank(slot.status) >= _rank(S.STATUS_ENVIADO_OBRA):
        raise LocacaoError("A vaga não tem patrimônio aguardando envio à obra.")
    now = datetime.utcnow()
    slot.sent_obra_at, slot.sent_obra_source = now, f"confirmação manual ({user.username})"
    _advance(slot, S.STATUS_ENVIADO_OBRA, user.username, note=f"Envio do patrimônio {slot.patrimonio} confirmado.", at=now)


def can_confirm_receipt(req: RentalRequest, user) -> bool:
    return req.deleted_at is None and can_see_filial(req.filial, user) and any(
        s.patrimonio and s.status != S.STATUS_CONCLUIDO for s in req.slots)


def confirm_receipt(req: RentalRequest, slot_ids: list[int], user) -> int:
    """Recebimento confirmado pela obra (ou pela sede): vagas -> Concluído."""
    if not can_see_filial(req.filial, user):
        raise LocacaoError("Solicitação de outra obra.")
    now = datetime.utcnow()
    done = 0
    for slot in req.slots:
        if slot.id in slot_ids and slot.patrimonio and slot.status != S.STATUS_CONCLUIDO:
            slot.concluded_at, slot.concluded_by = now, user.username
            note = f"Patrimônio {slot.patrimonio} recebido na obra por {user.full_name or user.username}."
            if slot.motivo == S.MOTIVO_TROCA and slot.patrimonio_substituir:
                note += f" Devolução pendente do patrimônio {slot.patrimonio_substituir}."
            _advance(slot, S.STATUS_CONCLUIDO, user.username, note=note, at=now)
            done += 1
    if not done:
        raise LocacaoError("Marque ao menos uma vaga com patrimônio recebido.")
    recompute_status(req, now)
    return done


# --- conferência automática -----------------------------------------------------------------------


@dataclass
class ProgressResult:
    checked: int = 0  # vagas recebidas na sede conferidas
    advanced: int = 0  # vagas que passaram para "Enviado à obra"
    error: str | None = None

    @property
    def summary(self) -> str:
        if self.error:
            return f"Locações: envio à obra não conferido ({self.error})."
        return f"Locações: {self.checked} vaga(s) conferida(s), {self.advanced} enviada(s) à obra."


def _received_day(slot: RentalSlot) -> date | None:
    return to_brasilia(slot.received_sede_at).date() if slot.received_sede_at else None


def check_progress(movements=None) -> ProgressResult:
    """Vagas "Recebido na sede": nota de movimentação na view do Protheus (Configurações >
    Conexões > Protheus, "Movimentação de dispositivos") com o patrimônio no C6_DESCRI, ORIGEM
    0001 (sede), DESTINO uma obra (não 0001; nota para a EMC é devolução) e C6_DATFAT no dia do
    comprovante de entrega ou depois -> "Enviado à obra". C6_DATFAT só tem o dia, então "depois do
    comprovante" é "no mesmo dia ou depois", como na Solicitar Devolução. `movements` (testes): as
    linhas já lidas. Faz commit."""
    from atlas.devolucoes import EMC_FORNECEDOR, SEDE_CODIGO, DevolucaoError, descri_has_patrimonio, read_movements
    from atlas.obras import filial_code

    result = ProgressResult()
    slots = (RentalSlot.query.join(RentalRequest, RentalRequest.id == RentalSlot.request_id)
             .filter(RentalRequest.deleted_at.is_(None), RentalSlot.patrimonio.isnot(None),
                     RentalSlot.status == S.STATUS_RECEBIDO_SEDE).all())
    slots = [sl for sl in slots if _received_day(sl)]
    if not slots:
        return result
    if movements is None:
        try:
            movements = read_movements(min(_received_day(sl) for sl in slots))
        except DevolucaoError as exc:
            result.error = str(exc)
            return result
    outgoing = [m for m in movements if m.origem == SEDE_CODIGO and m.destino != SEDE_CODIGO
                and m.fornecedor != EMC_FORNECEDOR]
    for slot in slots:
        result.checked += 1
        since = _received_day(slot)
        found = next((m for m in sorted(outgoing, key=lambda m: m.data)
                      if m.data >= since and descri_has_patrimonio(m.descri, slot.patrimonio)), None)
        if found is None:
            continue
        expected = filial_code(slot.request.filial)
        other = f" — atenção: destino {found.destino}, a solicitação é de {slot.request.filial}" if (
            expected and found.destino != expected) else ""
        slot.sent_obra_at = datetime.combine(found.data, datetime.min.time()) + timedelta(hours=15)
        slot.sent_obra_source = f"Nota {found.nota or 's/n'} de {found.data:%d/%m/%Y} ({found.origem} → {found.destino})"[:200]
        if _advance(slot, S.STATUS_ENVIADO_OBRA, SYSTEM_USER,
                    note=f"Patrimônio {slot.patrimonio}: nota de movimentação {found.nota or 's/n'} de "
                         f"{found.data:%d/%m/%Y} da sede para a obra ({found.origem} → {found.destino}){other}."):
            result.advanced += 1
    db.session.commit()
    return result


def apply_receipt(os_numero: str | None, patrimonios: list[str], data_entrega: date | None,
                  ticket: str | None = None, contrato: str | None = None, by: str = SYSTEM_USER) -> int:
    """Comprovante de entrega lido (atlas/comprovantes_emc.py): grava O.S. e data na remessa
    correspondente (pela O.S. ou pelos patrimônios) e, para cada patrimônio, o chamado (TICKET),
    que liga a remessa à solicitação (`_apply_ref`). Não faz commit. Devolve quantos vinculou."""
    remessas = set()
    if os_numero:
        remessas.update(EmcRemessa.query.filter_by(os_numero=str(os_numero)).all())
    # Na ordem do comprovante (é a ordem em que as vagas são preenchidas), sem repetir.
    keys = list(dict.fromkeys(normalize_patrimonio(p) for p in patrimonios if p and normalize_patrimonio(p)))
    latest: dict[str, EmcRemessaItem] = {}  # remessa mais recente de cada patrimônio
    if keys:
        for item in EmcRemessaItem.query.order_by(EmcRemessaItem.created_at.asc(), EmcRemessaItem.id.asc()).all():
            key = normalize_patrimonio(item.patrimonio)
            if key in keys:
                latest[key] = item
                if not os_numero or not remessas:
                    remessas.add(item.remessa)
    for rem in remessas:
        rem.os_numero = rem.os_numero or (str(os_numero) if os_numero else None)
        rem.comprovante_em = data_entrega or rem.comprovante_em or today_brasilia()

    ticket = (ticket or "").strip()[:60] or None
    request_id = ticket_request_id(ticket)
    linked = 0
    for key in keys:
        ref = EmcComprovanteRef.query.filter_by(patrimonio_key=key[:50], os_numero=os_numero, ticket=ticket).first()
        if ref is None:  # o mesmo comprovante pode ser lido de novo (nova tentativa): não duplica
            ref = EmcComprovanteRef(patrimonio_key=key[:50], ticket=ticket, request_id=request_id,
                                    os_numero=(str(os_numero) if os_numero else None),
                                    numero_contrato=contrato, data_entrega=data_entrega)
            db.session.add(ref)
            db.session.flush()
        item = latest.get(key)
        if item is not None and item.slot_id:  # já vinculado (à mão ou antes): só marca a chegada à sede
            item.comprovante_at = item.comprovante_at or ref.created_at or datetime.utcnow()
            item.chamado = item.chamado or ref.ticket
            receive_by_comprovante(db.session.get(RentalSlot, item.slot_id), ref)
            continue
        if item is None or item.vinculo == EmcRemessaItem.VINCULO_MANUAL:
            continue
        _apply_ref(item, ref, by)
        linked += 1 if item.slot_id else 0
    return linked


# --- Troca -> devolução ------------------------------------------------------------------------------


def _open_returns_by_patrimonio() -> dict[str, ReturnRequest]:
    rows = (ReturnRequestItem.query.join(ReturnRequest, ReturnRequest.id == ReturnRequestItem.request_id)
            .filter(ReturnRequest.deleted_at.is_(None)).all())
    result = {}
    for item in rows:
        result.setdefault(normalize_patrimonio(item.patrimonio), item.request)
    return result


def linked_return(slot: RentalSlot, cache: dict | None = None) -> ReturnRequest | None:
    if not slot.patrimonio_substituir:
        return None
    cache = cache if cache is not None else _open_returns_by_patrimonio()
    return cache.get(normalize_patrimonio(slot.patrimonio_substituir))


def pending_returns(filiais: list[str] | None = None) -> list[RentalSlot]:
    """Vagas de Troca concluídas cujo patrimônio substituído ainda não tem devolução."""
    query = (RentalSlot.query.join(RentalRequest, RentalRequest.id == RentalSlot.request_id)
             .filter(RentalRequest.deleted_at.is_(None), RentalSlot.motivo == S.MOTIVO_TROCA,
                     RentalSlot.status == S.STATUS_CONCLUIDO, RentalSlot.patrimonio_substituir.isnot(None)))
    if filiais is not None:
        query = query.filter(RentalRequest.filial.in_(list(filiais) or [""]))
    slots = query.all()
    if not slots:
        return []
    cache = _open_returns_by_patrimonio()
    return [s for s in slots if linked_return(s, cache) is None]


def rentals_for_return(ret: ReturnRequest) -> list[RentalSlot]:
    """Vagas de Troca cujo patrimônio a substituir está nesta devolução (link no pop-up dela)."""
    keys = {normalize_patrimonio(i.patrimonio) for i in ret.items}
    if not keys:
        return []
    slots = (RentalSlot.query.join(RentalRequest, RentalRequest.id == RentalSlot.request_id)
             .filter(RentalRequest.deleted_at.is_(None), RentalSlot.patrimonio_substituir.isnot(None)).all())
    return [s for s in slots if normalize_patrimonio(s.patrimonio_substituir) in keys]


# --- apoio às telas -----------------------------------------------------------------------------------


def absolute_by_slot(slots) -> dict[int, Device]:
    """Máquina ativa no Absolute com a série do patrimônio da vaga (usuário logado, só exibição)."""
    pats = [s.patrimonio for s in slots if s.patrimonio]
    if not pats:
        return {}
    cache = _cache_by_patrimonio(pats)
    items = {i.id: i for i in EmcRemessaItem.query.filter(
        EmcRemessaItem.id.in_([s.remessa_item_id for s in slots if s.remessa_item_id] or [0])).all()}
    serial_by_slot = {}
    for s in slots:
        if not s.patrimonio:
            continue
        item = items.get(s.remessa_item_id)
        serie = (item.serie if item else None) or (cache.get(normalize_patrimonio(s.patrimonio)).serie
                                                   if cache.get(normalize_patrimonio(s.patrimonio)) else None)
        if serie:
            serial_by_slot[s.id] = normalize_serial_key(serie)
    if not serial_by_slot:
        return {}
    devices = {}
    for d in Device.active_query().all():
        k = normalize_serial_key(d.serial_number)
        if k in serial_by_slot.values():
            devices[k] = d
    return {sid: devices[k] for sid, k in serial_by_slot.items() if k in devices}


def slot_timeline(slot: RentalSlot) -> list[dict]:
    req = slot.request
    reached = {S.STATUS_SOLICITADO: req.requested_at}
    for e in req.events:
        if e.slot_id is not None and e.slot_id == slot.id and e.status in S.STATUS_LABELS:
            reached.setdefault(e.status, e.at)
    current = _rank(slot.status)
    days = slot.stage_days()
    steps = []
    for s in S.STATUS_ORDER:
        if s == S.STATUS_RECEBIDO_SEDE and not slot.needs_sede_stage:
            continue
        if s == S.STATUS_AGUARDANDO and req.requested_by_perfil != "obra":
            continue
        steps.append({"status": s, "label": S.STATUS_LABELS[s], "at": reached.get(s), "done": _rank(s) <= current,
                      "current": _rank(s) == current, "days": days.get(s)})
    return steps


def visible_requests(allowed_filiais):
    query = RentalRequest.query.filter(RentalRequest.deleted_at.is_(None)).order_by(
        RentalRequest.requested_at.desc(), RentalRequest.id.desc())
    if allowed_filiais is not None:
        query = query.filter(RentalRequest.filial.in_(list(allowed_filiais) or [""]))
    return query.all()


def awaiting_approval_requests():
    return (RentalRequest.query.filter(RentalRequest.deleted_at.is_(None),
                                       RentalRequest.status.in_(R.AWAITING_APPROVAL))
            .order_by(RentalRequest.requested_at.asc()).all())


# --- sininho: avisos por e-mail e no sininho do topo ----------------------------------------------

_QUEUE_KEY = "locacao_avisos"


def _queue(kind: str, req: RentalRequest, by: str, slot: RentalSlot | None = None, old: str | None = None,
           note: str | None = None) -> None:
    """Guarda a mudança na sessão do banco; `notify_watchers` avisa depois do commit."""
    if req is None or req.id is None:
        return
    db.session.info.setdefault(_QUEUE_KEY, []).append(
        {"kind": kind, "request_id": req.id, "slot_id": slot.id if slot is not None else None,
         "old": old, "by": by, "note": note})


def pending_notifications() -> int:
    return len(db.session.info.get(_QUEUE_KEY) or [])


@sa_event.listens_for(SaSession, "after_rollback")
def _drop_queue_on_rollback(session):
    session.info.pop(_QUEUE_KEY, None)


def watched_slot_ids(user) -> set[int]:
    return {w.slot_id for w in RentalSlotWatch.query.filter_by(user_id=user.id).all()}


def toggle_watch(slot: RentalSlot, user) -> bool:
    """Liga/desliga o sininho da vaga para o usuário. Devolve se ficou ligado. Faz commit."""
    watch = RentalSlotWatch.query.filter_by(slot_id=slot.id, user_id=user.id).first()
    if watch:
        db.session.delete(watch)
    else:
        db.session.add(RentalSlotWatch(slot_id=slot.id, user_id=user.id))
    db.session.commit()
    return watch is None


def notify_watchers() -> list[str]:
    """Esvazia a fila: um e-mail por usuário e solicitação com as vagas que ele acompanha e que
    mudaram (ou a rejeição/exclusão). Conta de Configurações > Notificações > Avisos (a mesma do
    sininho das devoluções). Modo de teste: só o aviso no sininho do topo. Nunca levanta erro."""
    from flask import current_app, render_template

    from atlas import avisos
    from atlas.config import is_test_mode
    from atlas.devolucoes import get_notification_config
    from atlas.models import EmailLog, User
    from atlas.notifications import _send_logged, _wrap

    queue = db.session.info.pop(_QUEUE_KEY, None) or []
    lines = []
    if not queue:
        return lines
    try:
        by_request: dict[int, dict] = {}
        for entry in queue:
            group = by_request.setdefault(entry["request_id"], {"slots": {}, "events": []})
            if entry["kind"] == "vaga":
                first = group["slots"].setdefault(entry["slot_id"], {"old": entry["old"], "by": set()})
                first["by"].add(entry["by"])
            else:
                group["events"].append(entry)
        test_mode = is_test_mode()
        account = None if test_mode else get_notification_config().account
        base_url = current_app.config["BASE_URL"].rstrip("/")
        for request_id, group in by_request.items():
            req = db.session.get(RentalRequest, request_id)
            if req is None:
                continue
            slot_ids = [s.id for s in req.slots]
            watches = RentalSlotWatch.query.filter(RentalSlotWatch.slot_id.in_(slot_ids)).all() if slot_ids else []
            per_user: dict[int, set[int]] = {}
            for w in watches:
                per_user.setdefault(w.user_id, set()).add(w.slot_id)
            event = next((e for e in reversed(group["events"]) if e["kind"] == "excluida"), None) \
                or next((e for e in reversed(group["events"]) if e["kind"] == "rejeitada"), None)
            for user_id, watched in per_user.items():
                user = db.session.get(User, user_id)
                if user is None or not user.active:
                    continue
                rows = []
                for slot in req.slots:
                    change = group["slots"].get(slot.id)
                    # Quem fez a mudança já sabe dela; vaga que voltou ao mesmo status não avisa.
                    if slot.id in watched and change and change["by"] != {user.username} and change["old"] != slot.status:
                        rows.append((slot, change["old"]))
                show_event = event is not None and event["by"] != user.username
                if not rows and not show_event:
                    continue
                if show_event and event["kind"] == "excluida":
                    subject = f"ATLAS | Locação {req.numero} excluída"
                elif show_event:
                    subject = f"ATLAS | Locação {req.numero} rejeitada"
                elif len(rows) == 1:
                    slot = rows[0][0]
                    subject = f"ATLAS | Locação {req.numero}: {slot_label(slot)} - {slot.status_label}"
                else:
                    subject = f"ATLAS | Locação {req.numero}: {len(rows)} vagas com status atualizado"
                html = _wrap(render_template(
                    "email/locacao_status.html", req=req, rows=rows, user=user, event=event if show_event else None,
                    labels=S.STATUS_LABELS, tipo_labels=TIPO_LABELS, base_url=base_url))
                link = None if req.deleted_at else f"/locacao/?abrir={req.id}"
                if test_mode or not user.email:
                    avisos.record_users(EmailLog.KIND_LOCACAO_AVISO, [user], subject, html, link=link,
                                        email_status="teste" if test_mode else "erro")
                    db.session.commit()
                    lines.append(f"Sininho locação {user.username}: só no sininho do ATLAS"
                                 + (" (modo de teste)" if test_mode else " (usuário sem e-mail)"))
                    continue
                result = _send_logged(EmailLog.KIND_LOCACAO_AVISO, account, [user.email], subject, html,
                                      "ATLAS (locações)", filial=req.filial, link=link)
                lines.append(f"Sininho locação {user.username}: {result.status} - {result.message}")
    except Exception:
        db.session.rollback()
        log.exception("Erro ao enviar os avisos do sininho das locações")
    return lines
