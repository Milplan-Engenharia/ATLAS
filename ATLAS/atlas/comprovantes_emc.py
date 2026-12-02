"""Comprovantes de entrega da EMC -> Envio à Obra (desktops).

Os notebooks passam pela TI (mapas de movimentação); os desktops ("COMPUTADOR ...") vão
direto da EMC para a obra, então o único registro do envio é o e-mail "Comprovante de
Entrega" que a EMC (naoresponda@emc.com.br) manda para automation@milplan.com.br, com o
PDF dos itens entregues. Este módulo:

1. lista as mensagens do remetente na Caixa de Entrada (Microsoft Graph, Mail.Read — só
   leitura: nada é movido nem marcado como lido; o controle é a tabela `emc_receipts`);
2. para cada mensagem nova com o assunto configurado, lê os PDFs anexados
   (`atlas/comprovante_pdf.py`);
3. grava em `dispatch_items` (origem "comprovante") cada item cuja descrição tenha uma das
   palavras-chave (padrão "COMPUTADOR"), com a data/hora de recebimento do e-mail como
   data do envio — o desktop aparece no calendário do Envio à Obra como enviado.

Todos os itens de cada comprovante (notebooks inclusive) ficam também em `emc_receipt_items`: é a
lista de notebooks pendentes de envio do "Novo registro" do Envio à Obra (atlas/envio_obra.py).
Comprovantes lidos antes disso são relidos aos poucos (`backfill_items`, a cada leitura).

Número de série e contrato vêm do cache da EMC pelo patrimônio, como nos mapas; itens que
ainda não estavam no cache são conferidos de novo a cada execução.
Roda pela tarefa "ATLAS - Comprovantes" (scripts/sync_fontes.py comprovantes --agendado) e
pelo botão "Ler comprovantes agora" do Envio à Obra.
"""
import base64
import logging
from dataclasses import dataclass, field
from datetime import datetime
from urllib.parse import quote

from atlas.comprovante_pdf import ComprovanteError, normalize_text, parse_receipt
from atlas.extensions import db
from atlas.mapas_movimentacao import normalize_patrimonio
from atlas.models import DispatchItem, EmcContractItem, EmcReceipt, EmcReceiptConfig, EmcReceiptItem, SharePointConfig
from atlas.security import decrypt_secret
from atlas.sharepoint_client import SharePointClient, SharePointError
from atlas.timezone import now_brasilia, to_brasilia

log = logging.getLogger(__name__)

MAX_ATTEMPTS = 5  # tentativas de ler um comprovante com erro antes de desistir
BACKFILL_PER_RUN = 25  # comprovantes antigos relidos por execução para guardar os itens (dez/2026)


class MailboxClient(SharePointClient):
    """Mesmo login de aplicativo do Graph do SharePoint, para ler uma caixa de e-mail."""

    PERMISSION_HINT = (
        "o aplicativo precisa da permissão de aplicativo Mail.Read, com consentimento do administrador "
        "(e, se houver política de acesso do Exchange, liberação para esta caixa)"
    )

    def messages_from(self, mailbox: str, sender: str, max_pages: int = 40) -> list[dict]:
        """Mensagens do remetente na Caixa de Entrada. Só o filtro de remetente: combinar
        mais cláusulas ou ordenar faz o Graph responder "InefficientFilter" (400) — assunto,
        anexos e data são conferidos depois, aqui no ATLAS."""
        url = f"/users/{quote(mailbox)}/mailFolders/inbox/messages"
        params = {
            "$filter": f"from/emailAddress/address eq '{sender.replace(chr(39), '')}'",
            "$select": "id,subject,receivedDateTime,hasAttachments",
            "$top": "50",
        }
        messages: list[dict] = []
        for _ in range(max_pages):
            body = self._get(url, params)
            messages.extend(body.get("value", []))
            url = body.get("@odata.nextLink")
            params = None
            if not url:
                break
        return messages

    def pdf_attachments(self, mailbox: str, message_id: str) -> list[tuple[str, bytes]]:
        body = self._get(f"/users/{quote(mailbox)}/messages/{quote(message_id, safe='')}/attachments")
        result = []
        for att in body.get("value", []):
            name = att.get("name") or ""
            if att.get("@odata.type") == "#microsoft.graph.fileAttachment" and name.lower().endswith(".pdf"):
                result.append((name, base64.b64decode(att.get("contentBytes") or "")))
        return result


@dataclass
class ReceiptsResult:
    messages: int = 0  # mensagens do remetente com o assunto configurado
    new: int = 0  # comprovantes lidos nesta execução
    registered: int = 0  # desktops registrados no Envio à Obra
    errors: int = 0
    backfilled: int = 0  # comprovantes antigos relidos para guardar os itens (pendentes do Envio à Obra)
    error: str | None = None  # erro que impediu a execução inteira
    details: list[str] = field(default_factory=list)

    @property
    def summary(self) -> str:
        return (
            f"{self.new} comprovante(s) novo(s) lido(s), {self.registered} desktop(s) registrado(s) no Envio à Obra"
            + (f", {self.errors} com erro" if self.errors else "")
            + "."
            + (f" {self.backfilled} comprovante(s) antigo(s) relido(s) para a lista de pendentes de envio." if self.backfilled else "")
        )


def get_config() -> EmcReceiptConfig:
    config = db.session.get(EmcReceiptConfig, 1)
    if config is None:
        config = EmcReceiptConfig(id=1)
        db.session.add(config)
        db.session.commit()
    return config


def credentials(config: EmcReceiptConfig) -> tuple[str, str, str] | None:
    """(tenant, client, segredo) do aplicativo que lê a caixa, ou None se faltar algo."""
    if config.use_sharepoint_app:
        sp = db.session.get(SharePointConfig, 1)
        if not sp or not sp.is_configured():
            return None
        return sp.tenant_id, sp.client_id, decrypt_secret(sp.client_secret_encrypted)
    if not (config.tenant_id and config.client_id and config.client_secret_encrypted):
        return None
    return config.tenant_id, config.client_id, decrypt_secret(config.client_secret_encrypted)


def client_for(config: EmcReceiptConfig) -> MailboxClient | None:
    creds = credentials(config)
    return MailboxClient(*creds, timeout=60) if creds else None


def is_ready(config: EmcReceiptConfig) -> bool:
    return bool(credentials(config) and config.mailbox and config.sender)


def _parse_graph_datetime(value: str | None):
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).replace(tzinfo=None)
    except ValueError:
        return None


def _emc_by_patrimonio() -> dict:
    return {
        normalize_patrimonio(item.imobilizado): item
        for item in EmcContractItem.query.filter(EmcContractItem.imobilizado != "").all()
    }


def refresh_unmatched() -> int:
    """Desktops de comprovante ainda sem série (patrimônio não estava no cache da EMC):
    confere de novo — a EMC costuma cadastrar o item depois da entrega."""
    emc = _emc_by_patrimonio()
    fixed = 0
    pending = DispatchItem.query.filter(
        DispatchItem.origem == DispatchItem.ORIGEM_COMPROVANTE, DispatchItem.status == DispatchItem.STATUS_ERRO
    ).all()
    for item in pending:
        emc_item = emc.get(normalize_patrimonio(item.patrimonio))
        if emc_item:
            item.numero_serie = emc_item.serial_key
            item.numero_contrato = emc_item.numero_contrato or item.numero_contrato
            item.status = DispatchItem.STATUS_OK
            fixed += 1
    return fixed


def _register(receipt_row: EmcReceipt, received_local: datetime, pdf_name: str, parsed, keywords: list[str], emc: dict) -> int:
    """Grava os itens do comprovante que casam com as palavras-chave. Devolve quantos."""
    registered = 0
    for item in parsed.items:
        description = normalize_text(item.descricao)
        if not any(normalize_text(k) in description for k in keywords):
            continue
        patrimonio = item.patrimonio.strip()
        emc_item = emc.get(normalize_patrimonio(patrimonio))
        db.session.add(
            DispatchItem(
                origem=DispatchItem.ORIGEM_COMPROVANTE,
                receipt_id=receipt_row.id,
                patrimonio=patrimonio[:50],
                numero_serie=emc_item.serial_key if emc_item else None,
                numero_contrato=(emc_item.numero_contrato if emc_item else None) or parsed.contrato,
                data_modificacao=received_local,
                status=DispatchItem.STATUS_OK if emc_item else DispatchItem.STATUS_ERRO,
                multiplos_patrimonios=False,
                celula_original=patrimonio[:255],
                descricao=item.descricao[:255],
                arquivo=f"Comprovante EMC O.S. {parsed.os_numero or '?'} ({pdf_name})"[:500],
                linha=item.numero,
            )
        )
        registered += 1
    return registered


def _save_items(receipt_row: EmcReceipt, received_local: datetime, parsed) -> None:
    """Todos os itens do comprovante (notebooks inclusive) em emc_receipt_items — a lista de
    pendentes de envio do Envio à Obra (atlas/envio_obra.py) sai daqui."""
    for item in parsed.items:
        patrimonio = (item.patrimonio or "").strip()
        key = normalize_patrimonio(patrimonio)
        if not key:
            continue
        db.session.add(EmcReceiptItem(
            receipt_id=receipt_row.id, numero=item.numero, patrimonio=patrimonio[:50], patrimonio_key=key[:50],
            descricao=(item.descricao or "")[:255] or None, contrato=parsed.contrato, os_numero=parsed.os_numero,
            ticket=(parsed.ticket or "")[:60] or None, recebido_em=received_local))


def backfill_items(client: "MailboxClient", config: EmcReceiptConfig, limit: int = BACKFILL_PER_RUN) -> int:
    """Comprovantes lidos antes de os itens serem guardados (dez/2026): baixa o PDF de novo e guarda
    os itens. Alguns por execução, para não pesar a leitura. Devolve quantos foram relidos."""
    rows = (EmcReceipt.query.filter(EmcReceipt.items_saved.is_(False), EmcReceipt.status == EmcReceipt.STATUS_OK,
                                    EmcReceipt.items_total > 0)
            .order_by(EmcReceipt.received_at).limit(limit).all())
    done = 0
    for row in rows:
        try:
            pdfs = client.pdf_attachments(config.mailbox, row.message_id)
        except SharePointError as exc:
            log.warning("Comprovante %s: anexos não baixados para guardar os itens (%s)", row.os_numero, exc)
            continue
        received_local = to_brasilia(row.received_at) or now_brasilia()
        EmcReceiptItem.query.filter_by(receipt_id=row.id).delete(synchronize_session=False)
        for _name, content in pdfs:
            try:
                _save_items(row, received_local, parse_receipt(content))
            except ComprovanteError:
                continue
        row.items_saved = True  # e-mail apagado ou PDF ilegível também: não tenta para sempre
        db.session.commit()
        done += 1
    return done


def process_receipts() -> ReceiptsResult:
    """Lê a caixa e processa os comprovantes novos (e os que deram erro, até MAX_ATTEMPTS)."""
    result = ReceiptsResult()
    config = get_config()
    client = client_for(config)
    if client is None:
        result.error = "configure o login do aplicativo em Configurações > Conexões > Comprovantes EMC."
        return result

    try:
        messages = client.messages_from(config.mailbox, config.sender)
    except SharePointError as exc:
        config.last_error = str(exc)
        config.last_checked_at = datetime.utcnow()
        db.session.commit()
        result.error = str(exc)
        return result

    subject_key = normalize_text(config.subject_contains or "")
    known = {r.message_id: r for r in EmcReceipt.query.all()}
    emc = _emc_by_patrimonio()
    keywords = config.keyword_list or ["COMPUTADOR"]

    for message in sorted(messages, key=lambda m: m.get("receivedDateTime") or ""):
        if subject_key and subject_key not in normalize_text(message.get("subject") or ""):
            continue
        received = _parse_graph_datetime(message.get("receivedDateTime"))
        if config.process_since and received and received < config.process_since:
            continue
        result.messages += 1
        row = known.get(message["id"])
        if row is not None and (row.status != EmcReceipt.STATUS_ERROR or row.attempts >= MAX_ATTEMPTS):
            continue  # já lido (ou desistimos dele)

        if row is None:
            row = EmcReceipt(message_id=message["id"], status=EmcReceipt.STATUS_ERROR, attempts=0)
            db.session.add(row)
        row.received_at = received
        row.subject = (message.get("subject") or "")[:500]
        row.attempts += 1
        row.processed_at = datetime.utcnow()
        db.session.flush()

        try:
            pdfs = client.pdf_attachments(config.mailbox, message["id"]) if message.get("hasAttachments") else []
        except SharePointError as exc:
            row.error = f"Não foi possível baixar os anexos: {exc}"
            result.errors += 1
            db.session.commit()
            continue
        if not pdfs:
            row.status = EmcReceipt.STATUS_NO_PDF
            row.error = None
            db.session.commit()
            continue

        # Limpa itens de uma tentativa anterior que tenha falhado no meio.
        DispatchItem.query.filter_by(receipt_id=row.id).delete(synchronize_session=False)
        EmcReceiptItem.query.filter_by(receipt_id=row.id).delete(synchronize_session=False)
        received_local = to_brasilia(received) or now_brasilia()
        registered, total, errors = 0, 0, []
        for name, content in pdfs:
            try:
                parsed = parse_receipt(content)
            except ComprovanteError as exc:
                errors.append(f"{name}: {exc}")
                continue
            row.os_numero = parsed.os_numero or row.os_numero
            row.contrato = parsed.contrato or row.contrato
            row.data_documento = parsed.data or row.data_documento
            try:  # Solicitar Locação: O.S., data de entrega e chamado (= número da solicitação)
                from atlas.locacoes import apply_receipt

                with db.session.begin_nested():
                    apply_receipt(parsed.os_numero, [i.patrimonio for i in parsed.items], parsed.data,
                                  ticket=parsed.ticket, contrato=parsed.contrato)
            except Exception:  # noqa: BLE001 — a locação não pode impedir o registro do comprovante
                log.exception("Comprovante O.S. %s: falha ao ligar à Solicitar Locação", parsed.os_numero)
            total += len(parsed.items)
            registered += _register(row, received_local, name, parsed, keywords, emc)
            _save_items(row, received_local, parsed)

        row.attachments = "; ".join(name for name, _ in pdfs)[:1000]
        row.items_total = total
        row.items_registered = registered
        row.items_saved = True
        if errors and not total:
            row.status = EmcReceipt.STATUS_ERROR
            row.error = " | ".join(errors)[:2000]
            result.errors += 1
        else:
            row.status = EmcReceipt.STATUS_OK
            row.error = " | ".join(errors)[:2000] or None
            result.new += 1
            result.registered += registered
            if registered:
                result.details.append(f"O.S. {row.os_numero or '?'}: {registered} desktop(s)")
        db.session.commit()

    refresh_unmatched()
    try:
        result.backfilled = backfill_items(client, config)
    except Exception:  # noqa: BLE001 — a leitura dos comprovantes novos já foi gravada
        db.session.rollback()
        log.exception("Comprovantes: erro ao reler comprovantes antigos para guardar os itens")
    config.last_checked_at = datetime.utcnow()
    config.last_error = None
    db.session.commit()
    return result
