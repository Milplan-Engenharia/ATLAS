"""Solicitações de desbloqueio enviadas pelas filiais (formulário -> lista do SharePoint).

Fluxo:
1. `process_requests` lê a lista (Microsoft Graph) e, para cada resposta ainda não
   processada, confere os dados:
   - o patrimônio existe nos contratos da EMC;
   - o número de série informado é o da EMC para esse patrimônio (últimos 8 dígitos,
     mesma regra do resto do ATLAS);
   - existe máquina com agente ativo no Absolute com esse número de série;
   - o termo de responsabilidade foi anexado (se exigido em Configurações).
   Qualquer divergência: a solicitação é "Recusada" e nada é desbloqueado.
2. Dados ok: o ATLAS desbloqueia a máquina (remove-freeze, com audit_log como qualquer
   desbloqueio) e a solicitação fica "Aguardando aprovação".
3. Um analista abre o termo (link para o item no SharePoint — o ATLAS não guarda o
   arquivo) e aprova (`approve`) ou, se o termo não bater com o formulário, bloqueia de
   novo (`reblock`, sempre pela tela de confirmação).

Toda movimentação vai para `unlock_request_log` (Registro > Solicitações de desbloqueio).
O processamento roda pela tarefa agendada "ATLAS - Solicitações" (scripts/processar_solicitacoes.py)
e pelo botão "Buscar solicitações agora" da tela Geral.
"""
import json
import re
from dataclasses import dataclass, field
from datetime import datetime

from atlas.block_actions import freeze_devices, remove_freeze
from atlas.config import is_test_mode
from atlas.emc_lookup import normalize_serial_key
from atlas.extensions import db
from atlas.mapas_movimentacao import normalize_patrimonio
from atlas.models import Device, EmcContractItem, SharePointConfig, UnlockRequest, UnlockRequestLog
from atlas.security import decrypt_secret
from atlas.sharepoint_client import SharePointClient, SharePointError

MODULE_ID = "geral"  # bloqueios/desbloqueios desta função aparecem como tela Geral no Registro
MAX_ATTEMPTS = 5  # tentativas de desbloqueio no Absolute antes de desistir da solicitação

URL_RE = re.compile(r"https?://[^\s\"'<>]+")


@dataclass
class ProcessResult:
    read: int = 0  # itens lidos da lista
    unlocked: int = 0
    rejected: int = 0
    errors: int = 0
    error: str | None = None  # erro que impediu o processamento inteiro
    messages: list[str] = field(default_factory=list)


def get_config() -> SharePointConfig:
    config = db.session.get(SharePointConfig, 1)
    if config is None:
        config = SharePointConfig(id=1)
        db.session.add(config)
        db.session.commit()
    return config


def client_for(config: SharePointConfig) -> SharePointClient:
    return SharePointClient(config.tenant_id, config.client_id, decrypt_secret(config.client_secret_encrypted))


def pending_requests():
    """Solicitações que precisam de um analista: desbloqueadas aguardando validação do
    termo, e as que falharam no Absolute de vez (sem novas tentativas automáticas)."""
    return (
        UnlockRequest.query.filter(
            db.or_(
                UnlockRequest.status == UnlockRequest.STATUS_PENDING,
                db.and_(UnlockRequest.status == UnlockRequest.STATUS_ERROR, UnlockRequest.attempts >= MAX_ATTEMPTS),
            )
        )
        .order_by(UnlockRequest.unlocked_at.asc(), UnlockRequest.submitted_at.asc())
        .all()
    )


def pending_count() -> int:
    return UnlockRequest.query.filter_by(status=UnlockRequest.STATUS_PENDING).count()


# --- leitura dos campos do formulário --------------------------------------------------


def _text(value) -> str:
    """Valor de coluna como texto (número do formulário vem como float: 164071.0)."""
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    if isinstance(value, (list, dict)):
        return json.dumps(value, ensure_ascii=False)
    return str(value).strip()


def _serial_key(value: str) -> str:
    return normalize_serial_key(re.sub(r"[\s\-_.]", "", value or ""))


def _termo_from_item(item: dict, fields: dict, config: SharePointConfig) -> tuple[bool, list[str]]:
    """(tem_anexo, links_do_termo). O anexo do formulário fica no item da lista
    (fields.Attachments); se a coluna do termo for apontada e tiver links, guarda os links."""
    links = []
    if config.col_termo:
        raw = fields.get(config.col_termo)
        links = URL_RE.findall(_text(raw))
        if raw not in (None, "", [], {}):
            return True, links
    return bool(fields.get("Attachments")), links


# --- conferência ---------------------------------------------------------------------


def _check(patrimonio: str, serie: str, has_attachment: bool, config: SharePointConfig):
    """(device, motivo_da_recusa). device só quando tudo confere."""
    if not patrimonio:
        return None, "Patrimônio não informado"
    if not serie:
        return None, "Número de série não informado"

    pat_key = normalize_patrimonio(patrimonio)
    emc_items = [
        item
        for item in EmcContractItem.query.filter(EmcContractItem.imobilizado != "").all()
        if normalize_patrimonio(item.imobilizado) == pat_key
    ]
    if not emc_items:
        return None, f"Patrimônio {patrimonio} não encontrado nos contratos da EMC"

    serie_key = _serial_key(serie)
    if serie_key not in {item.serial_key for item in emc_items}:
        return None, f"Número de série {serie} não confere com o do patrimônio {patrimonio} na EMC"

    devices = [d for d in Device.active_query().all() if _serial_key(d.serial_number) == serie_key]
    if not devices:
        return None, f"Nenhuma máquina com agente ativo no Absolute com o número de série {serie}"

    if config.require_attachment and not has_attachment:
        return None, "Termo de responsabilidade não anexado ao formulário"

    # Mais de um registro ativo com a mesma série (raro): a que conectou por último.
    devices.sort(key=lambda d: d.last_connected_at or datetime.min, reverse=True)
    return devices[0], None


def _log(request: UnlockRequest, event: str, performed_by: str, details: str | None = None) -> None:
    db.session.add(
        UnlockRequestLog(
            request_id=request.id,
            event=event,
            patrimonio=request.patrimonio,
            serie=request.serie,
            device_uid=request.device_uid,
            device_name=request.device_name,
            submitted_by=request.submitted_by,
            performed_by=performed_by[:255],
            details=details,
        )
    )


def _unlock(request: UnlockRequest, result: ProcessResult) -> None:
    performed_by = f"Formulário ({request.submitted_by or 'filial'})"[:80]
    request.attempts += 1
    ok, notice = remove_freeze(MODULE_ID, [request.device_uid], performed_by)
    now = datetime.utcnow()
    request.processed_at = now
    if ok:
        request.status = UnlockRequest.STATUS_PENDING
        request.reason = None
        request.unlocked_at = now
        _log(request, UnlockRequestLog.EVENT_UNLOCKED, "ATLAS (formulário)", notice)
        result.unlocked += 1
    else:
        request.status = UnlockRequest.STATUS_ERROR
        request.reason = notice
        _log(request, UnlockRequestLog.EVENT_ERROR, "ATLAS (formulário)", f"Tentativa {request.attempts}: {notice}")
        result.errors += 1


def process_requests() -> ProcessResult:
    """Lê a lista e processa as respostas novas (e as que falharam no Absolute)."""
    result = ProcessResult()
    if is_test_mode():
        result.error = "ATLAS em modo de teste: solicitações de desbloqueio não são processadas."
        return result
    config = get_config()
    if not config.enabled:
        result.error = "processamento desativado em Configurações > SharePoint."
        return result
    if not config.is_ready():
        result.error = "configure o login, a lista e as colunas em Configurações > SharePoint."
        return result

    try:
        items = client_for(config).items(config.site_id, config.list_id)
    except SharePointError as exc:
        config.last_error = str(exc)
        config.last_checked_at = datetime.utcnow()
        db.session.commit()
        result.error = str(exc)
        return result

    existing = {r.sp_item_id: r for r in UnlockRequest.query.all()}
    for item in sorted(items, key=lambda i: i.get("createdDateTime") or ""):
        result.read += 1
        item_id = str(item.get("id"))
        request = existing.get(item_id)
        if request is not None:
            # Já processada; só repete o desbloqueio que falhou no Absolute.
            if request.status == UnlockRequest.STATUS_ERROR and request.attempts < MAX_ATTEMPTS and request.device_uid:
                _unlock(request, result)
            continue

        submitted_at = _parse_graph_datetime(item.get("createdDateTime"))
        if config.process_since and submitted_at and submitted_at < config.process_since:
            continue  # resposta anterior à ativação da função

        fields = item.get("fields") or {}
        created_by = (item.get("createdBy") or {}).get("user") or {}
        has_attachment, links = _termo_from_item(item, fields, config)
        request = UnlockRequest(
            sp_item_id=item_id,
            sp_item_url=_item_form_url(config, item_id, item.get("webUrl")),
            termo_urls="\n".join(links) or None,
            has_attachment=has_attachment,
            submitted_at=submitted_at,
            submitted_by=(created_by.get("email") or created_by.get("displayName") or "")[:255] or None,
            patrimonio=_text(fields.get(config.col_patrimonio))[:50],
            serie=_text(fields.get(config.col_serie))[:100],
            status=UnlockRequest.STATUS_REJECTED,
        )
        db.session.add(request)
        db.session.flush()  # id para o log

        device, reason = _check(request.patrimonio, request.serie, has_attachment, config)
        if device is None:
            request.reason = reason
            request.processed_at = datetime.utcnow()
            _log(request, UnlockRequestLog.EVENT_REJECTED, "ATLAS (formulário)", reason)
            result.rejected += 1
            db.session.commit()
            continue

        request.device_uid = device.device_uid
        request.device_name = device.device_name
        request.serial_number = device.serial_number
        _unlock(request, result)
        db.session.commit()

    config.last_checked_at = datetime.utcnow()
    config.last_error = None
    db.session.commit()

    if result.unlocked:
        # E-mail "nova aprovação pendente" (Configurações > Notificações). Falha no envio não
        # afeta o processamento: fica no email_log e a tarefa "ATLAS - E-mails" tenta de novo.
        from atlas.notifications import notify_new_pending

        try:
            sent = notify_new_pending(triggered_by="ATLAS (formulário)")
        except Exception as exc:  # noqa: BLE001
            db.session.rollback()
            sent = None
            result.messages.append(f"Aviso por e-mail não enviado: {exc}")
        if sent and not sent.ok:
            result.messages.append(f"Aviso por e-mail não enviado: {sent.message}")
    return result


def approve(request: UnlockRequest, performed_by: str) -> None:
    request.status = UnlockRequest.STATUS_APPROVED
    request.decided_at = datetime.utcnow()
    request.decided_by = performed_by
    _log(request, UnlockRequestLog.EVENT_APPROVED, performed_by, "Termo de responsabilidade validado")
    db.session.commit()


def reblock(request: UnlockRequest, message: str, reason: str, performed_by: str) -> tuple[bool, str]:
    """Bloqueia de novo (termo inválido). Chamado só depois da tela de confirmação."""
    ok, notice = freeze_devices(MODULE_ID, [request.device_uid], message, performed_by)
    if ok:
        request.status = UnlockRequest.STATUS_REBLOCKED
        request.reason = reason or "Termo de responsabilidade inválido ou divergente do formulário"
        request.decided_at = datetime.utcnow()
        request.decided_by = performed_by
        _log(request, UnlockRequestLog.EVENT_REBLOCKED, performed_by, request.reason)
        db.session.commit()
    return ok, notice


def _item_form_url(config: SharePointConfig, item_id: str, web_url: str | None) -> str | None:
    """Formulário de exibição do item (mostra os campos e o termo anexado, para abrir ou
    baixar). O `webUrl` do Graph (".../<id>_.000") não serve: baixa um arquivo vazio."""
    if config.list_web_url:
        return f"{config.list_web_url.rstrip('/')}/DispForm.aspx?ID={item_id}"
    return web_url


def _parse_graph_datetime(value: str | None):
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).replace(tzinfo=None)
    except ValueError:
        return None
