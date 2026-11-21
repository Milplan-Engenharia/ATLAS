"""NF-e de remessa de locação da EMC (e-mail com XML anexo) -> remessas da Solicitar Locação.

Mesmo mecanismo dos comprovantes de entrega (atlas/comprovantes_emc.py): `MailboxClient` com a
permissão Mail.Read (somente leitura; nada é movido nem marcado como lido), mesma caixa e mesmo
login de Configurações > Conexões > Comprovantes EMC; remetente e assunto próprios ("NF-e de
remessa"). A tabela `emc_nf_messages` controla as mensagens já processadas.

Só o anexo **XML** é lido (não o PDF/DANFE). Entram as NF-e do emitente configurado (CNPJ da EMC;
sem CNPJ, nome do emitente com "EMC") cuja natureza da operação é "Remessa de Locação". Cada NF
vira (ou completa) uma remessa e os patrimônios entram no saldo das solicitações
(`locacoes.register_nfe`). Roda pela tarefa "ATLAS - NFs EMC" (scripts/sync_fontes.py nfs
--agendado) e pelo botão "Ler NFs agora" da tela Recebidos sem solicitação.
"""
import base64
import logging
from dataclasses import dataclass, field
from datetime import datetime
from urllib.parse import quote

from atlas.comprovante_pdf import normalize_text
from atlas.comprovantes_emc import _parse_graph_datetime, client_for, get_config
from atlas.extensions import db
from atlas.locacoes import NfeError, check_progress, is_remessa_locacao, parse_nfe_xml, register_nfe
from atlas.models import EmcNfMessage
from atlas.sharepoint_client import SharePointError

log = logging.getLogger(__name__)

MAX_ATTEMPTS = 5
DEFAULT_SUBJECT = "NF-e"


@dataclass
class NfsResult:
    messages: int = 0
    new: int = 0  # e-mails lidos nesta execução
    nfs: int = 0  # NF-e de remessa registradas
    linked: int = 0
    suggested: int = 0
    unmatched: int = 0
    waiting: int = 0  # aguardando o comprovante de entrega (o chamado liga à solicitação)
    errors: int = 0
    error: str | None = None
    details: list[str] = field(default_factory=list)

    @property
    def summary(self) -> str:
        text = (f"{self.new} e-mail(s) novo(s) lido(s), {self.nfs} NF(s) de remessa: {self.linked} patrimônio(s) "
                f"vinculado(s), {self.waiting} aguardando o comprovante de entrega, {self.suggested} a confirmar, "
                f"{self.unmatched} sem solicitação")
        return text + (f", {self.errors} com erro." if self.errors else ".")


def xml_attachments(client, mailbox: str, message_id: str) -> list[tuple[str, bytes]]:
    body = client._get(f"/users/{quote(mailbox)}/messages/{quote(message_id, safe='')}/attachments")
    result = []
    for att in body.get("value", []):
        name = att.get("name") or ""
        ctype = (att.get("contentType") or "").lower()
        if att.get("@odata.type") == "#microsoft.graph.fileAttachment" and (
                name.lower().endswith(".xml") or "xml" in ctype):
            result.append((name, base64.b64decode(att.get("contentBytes") or "")))
    return result


def process_content(name: str, content: bytes, emitente_cnpj: str | None, result: NfsResult) -> str | None:
    """Uma NF-e (bytes do XML). Devolve o número da NF registrada, ou None se não for remessa."""
    nfe = parse_nfe_xml(content)
    if not is_remessa_locacao(nfe, emitente_cnpj):
        return None
    reg = register_nfe(nfe)
    result.nfs += 1
    result.linked += reg.linked
    result.suggested += reg.suggested
    result.unmatched += reg.unmatched
    result.waiting += reg.waiting
    result.details.append(f"NF {nfe.nf_numero}: {reg.new_items} patrimônio(s) novo(s)")
    return nfe.nf_numero


def process_nfs() -> NfsResult:
    result = NfsResult()
    config = get_config()
    sender = (config.nf_sender or "").strip()
    if not sender:
        result.error = "informe o remetente das NF-e em Configurações > Conexões > Comprovantes EMC."
        return result
    client = client_for(config)
    if client is None:
        result.error = "configure o login do aplicativo em Configurações > Conexões > Comprovantes EMC."
        return result
    try:
        messages = client.messages_from(config.mailbox, sender)
    except SharePointError as exc:
        config.nf_last_error, config.nf_last_checked_at = str(exc), datetime.utcnow()
        db.session.commit()
        result.error = str(exc)
        return result

    subject_key = normalize_text(config.nf_subject_contains or "")
    known = {r.message_id: r for r in EmcNfMessage.query.all()}
    for message in sorted(messages, key=lambda m: m.get("receivedDateTime") or ""):
        if subject_key and subject_key not in normalize_text(message.get("subject") or ""):
            continue
        received = _parse_graph_datetime(message.get("receivedDateTime"))
        if config.nf_process_since and received and received < config.nf_process_since:
            continue
        result.messages += 1
        row = known.get(message["id"])
        if row is not None and (row.status != EmcNfMessage.STATUS_ERROR or row.attempts >= MAX_ATTEMPTS):
            continue
        if row is None:
            row = EmcNfMessage(message_id=message["id"], status=EmcNfMessage.STATUS_ERROR, attempts=0)
            db.session.add(row)
        row.received_at, row.subject = received, (message.get("subject") or "")[:500]
        row.attempts += 1
        row.processed_at = datetime.utcnow()
        db.session.commit()
        try:
            xmls = xml_attachments(client, config.mailbox, message["id"]) if message.get("hasAttachments") else []
        except SharePointError as exc:
            row.error = f"Não foi possível baixar os anexos: {exc}"
            result.errors += 1
            db.session.commit()
            continue
        numeros, errors = [], []
        for name, content in xmls:
            try:
                numero = process_content(name, content, config.nf_emitente_cnpj, result)
            except NfeError as exc:
                db.session.rollback()
                errors.append(f"{name}: {exc}")
                continue
            except Exception as exc:  # erro inesperado num anexo não para os demais
                db.session.rollback()
                log.exception("NF-e da EMC: erro ao registrar %s", name)
                errors.append(f"{name}: erro inesperado ({exc})")
                continue
            if numero:
                numeros.append(numero)
        row = db.session.get(EmcNfMessage, row.id)
        row.attachments = "; ".join(n for n, _ in xmls)[:1000] or None
        row.nf_numeros = ", ".join(numeros)[:200] or None
        if errors and not numeros:
            row.status, row.error = EmcNfMessage.STATUS_ERROR, " | ".join(errors)[:2000]
            result.errors += 1
        else:
            row.status = EmcNfMessage.STATUS_OK if numeros else EmcNfMessage.STATUS_IGNORED
            row.error = " | ".join(errors)[:2000] or None
            result.new += 1
        db.session.commit()

    try:
        check_progress()
    except Exception:
        db.session.rollback()
        log.exception("Solicitar Locação: erro na conferência do envio à obra")
    config = get_config()
    config.nf_last_checked_at, config.nf_last_error = datetime.utcnow(), None
    db.session.commit()
    return result
