"""Solicitações de desbloqueio enviadas pelas filiais.

Duas entradas, mesmas conferências e mesma aprovação:
- formulário do próprio ATLAS (Dispositivos > Bloqueio/Desbloqueio — `create_form_request`),
  com o termo guardado no servidor;
- formulário antigo do SharePoint (`process_requests`), mantido em paralelo até ser desligado
  em Configurações > SharePoint.

Fluxo:
1. Para cada solicitação nova, o ATLAS confere os dados:
   - o patrimônio existe nos contratos da EMC;
   - o número de série informado é o da EMC para esse patrimônio (últimos 8 dígitos,
     mesma regra do resto do ATLAS);
   - existe máquina com agente ativo no Absolute com esse número de série;
   - o termo de responsabilidade foi anexado (se exigido em Configurações).
   Qualquer divergência: a solicitação é "Recusada" e nada é desbloqueado (SharePoint). No
   formulário do ATLAS a divergência nem chega a ser registrada: a tela avisa na hora
   (`check_machine`, também usado pelo pedido de bloqueio).
2. Dados ok: o ATLAS desbloqueia a máquina (remove-freeze, com audit_log como qualquer
   desbloqueio) e a solicitação fica "Aguardando aprovação".
3. Um analista abre o termo (link para o item no SharePoint — o ATLAS não guarda o
   arquivo) e aprova (`approve`) ou, se o termo não bater com o formulário, bloqueia de
   novo (`reblock`, sempre pela tela de confirmação). Aprovada uma solicitação do formulário
   do ATLAS, o equipamento é registrado na ZZ4 do Protheus (atlas/protheus_patrimonios.py).

4. Código de desbloqueio: se a máquina não sair do bloqueio (ex.: sem internet, o comando de
   desbloqueio não chega), o código que o Absolute gerou para ela no bloqueio é digitado na
   própria tela de bloqueio. Ele vem da requisição de bloqueio (`freeze_request_uid`): o
   solicitante pode vê-lo CODE_WAIT_MINUTES depois do desbloqueio, se o Absolute ainda não
   registrou a máquina como liberada; analistas da sede, a qualquer momento pela tela Geral.
   Toda visualização fica no log (evento "codigo_visto").

Toda movimentação vai para `unlock_request_log` (Registro > Solicitações de desbloqueio).
O processamento do SharePoint roda pela tarefa agendada "ATLAS - Solicitações"
(scripts/processar_solicitacoes.py), que também repete os desbloqueios do formulário do ATLAS
que falharam no Absolute, e pelo botão "Buscar solicitações agora" da tela Geral.
"""
import json
import os
import re
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from atlas.block_actions import _get_absolute_client, freeze_devices, remove_freeze
from atlas.config import INSTANCE_DIR, is_test_mode
from atlas.emc_lookup import normalize_serial_key
from atlas.extensions import db
from atlas.mapas_movimentacao import normalize_patrimonio
from atlas.models import (
    AuditLog,
    Device,
    EmcContractBranch,
    EmcContractItem,
    SharePointConfig,
    UnlockRequest,
    UnlockRequestLog,
)
from atlas.security import decrypt_secret
from atlas.sharepoint_client import SharePointClient, SharePointError

MODULE_ID = "geral"  # bloqueios/desbloqueios desta função aparecem como tela Geral no Registro
MAX_ATTEMPTS = 5  # tentativas de desbloqueio no Absolute antes de desistir da solicitação
CODE_WAIT_MINUTES = 5  # espera do solicitante antes de poder ver o código de desbloqueio
STATE_CACHE_SECONDS = 30  # consulta ao Absolute reaproveitada (a tela do solicitante consulta sozinha)

TERMOS_DIR = os.path.join(INSTANCE_DIR, "termos_desbloqueio")
TERMO_MAX_BYTES = 15 * 1024 * 1024
# Tipos aceitos para o termo: extensão -> (content type, assinatura do início do arquivo).
TERMO_TYPES = {
    ".pdf": ("application/pdf", (b"%PDF",)),
    ".jpg": ("image/jpeg", (b"\xff\xd8\xff",)),
    ".jpeg": ("image/jpeg", (b"\xff\xd8\xff",)),
    ".png": ("image/png", (b"\x89PNG",)),
    ".webp": ("image/webp", (b"RIFF",)),
}

URL_RE = re.compile(r"https?://[^\s\"'<>]+")


class UnlockFormError(Exception):
    """Dado do formulário do ATLAS que impede registrar a solicitação (nada é gravado)."""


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

        request.filial = filial_for_patrimonio(request.patrimonio)
        device, reason = _check(request.patrimonio, request.serie, has_attachment, config)
        if device is None:
            request.reason = reason
            request.processed_at = datetime.utcnow()
            _log(request, UnlockRequestLog.EVENT_REJECTED, "ATLAS (formulário)", reason)
            result.rejected += 1
            db.session.commit()
            continue

        _attach_device(request, device)
        _unlock(request, result)
        db.session.commit()

    config.last_checked_at = datetime.utcnow()
    config.last_error = None
    db.session.commit()

    if result.unlocked:
        _notify_pending(result)
    return result


def _notify_pending(result: ProcessResult) -> None:
    """E-mail "nova aprovação pendente" (Configurações > Notificações). Falha no envio não
    afeta o processamento: fica no email_log e a tarefa "ATLAS - E-mails" tenta de novo."""
    from atlas.notifications import notify_new_pending

    try:
        sent = notify_new_pending(triggered_by="ATLAS (formulário)")
    except Exception as exc:  # noqa: BLE001
        db.session.rollback()
        sent = None
        result.messages.append(f"Aviso por e-mail não enviado: {exc}")
    if sent and not sent.ok:
        result.messages.append(f"Aviso por e-mail não enviado: {sent.message}")


def _attach_device(request: UnlockRequest, device: Device) -> None:
    """Máquina conferida: grava os dados dela e a requisição de bloqueio que a travou."""
    request.device_uid = device.device_uid
    request.device_name = device.device_name
    request.serial_number = device.serial_number
    request.freeze_request_uid = latest_freeze_request_uid(device.device_uid)
    request.filial = request.filial or filial_for_serial(device.serial_number)


def latest_freeze_request_uid(device_uid: str) -> str | None:
    """Requisição do Absolute do último bloqueio bem-sucedido da máquina feito pelo ATLAS
    (qualquer tela). Bloqueio feito direto no console do Absolute não tem requisição no ATLAS."""
    row = (
        AuditLog.query.filter(
            AuditLog.device_uid == device_uid,
            AuditLog.action == "freeze",
            AuditLog.status == "success",
            AuditLog.absolute_request_uid.isnot(None),
        )
        .order_by(AuditLog.created_at.desc(), AuditLog.id.desc())
        .first()
    )
    return row.absolute_request_uid if row else None


# --- obra (filial) da máquina pela EMC --------------------------------------------------


def _branch_by_contract() -> dict[str, str]:
    return {b.numero_contrato: b.filial for b in EmcContractBranch.query.all() if b.filial}


def filial_for_patrimonio(patrimonio: str | None) -> str | None:
    key = normalize_patrimonio(patrimonio or "")
    if not key:
        return None
    branches = _branch_by_contract()
    for item in EmcContractItem.query.filter(EmcContractItem.imobilizado != "").all():
        if normalize_patrimonio(item.imobilizado) == key and branches.get(item.numero_contrato):
            return branches[item.numero_contrato]
    return None


def filial_for_serial(serial: str | None) -> str | None:
    key = _serial_key(serial or "")
    if not key:
        return None
    branches = _branch_by_contract()
    for item in EmcContractItem.query.filter_by(serial_key=key).all():
        if branches.get(item.numero_contrato):
            return branches[item.numero_contrato]
    return None


# --- formulário do ATLAS ------------------------------------------------------------------


def save_termo(file_storage) -> tuple[str, str, str]:
    """Grava o termo anexado em TERMOS_DIR/<ano>/<id>.<ext>. Devolve (caminho relativo,
    nome original, content type). UnlockFormError se o arquivo não servir."""
    original = (getattr(file_storage, "filename", "") or "").strip()
    if not original:
        raise UnlockFormError("Anexe o termo de responsabilidade assinado (PDF ou foto).")
    ext = os.path.splitext(original)[1].lower()
    if ext not in TERMO_TYPES:
        raise UnlockFormError("O termo deve ser um PDF ou uma imagem (JPG, PNG ou WEBP).")
    data = file_storage.read(TERMO_MAX_BYTES + 1)
    if len(data) > TERMO_MAX_BYTES:
        raise UnlockFormError(f"O termo passa de {TERMO_MAX_BYTES // (1024 * 1024)} MB. Envie um arquivo menor.")
    content_type, signatures = TERMO_TYPES[ext]
    if not data or not any(data.startswith(sig) for sig in signatures):
        raise UnlockFormError("O arquivo do termo não é um PDF ou imagem válido.")
    relative = os.path.join(f"{datetime.utcnow():%Y}", f"{uuid.uuid4().hex}{ext}")
    path = os.path.join(TERMOS_DIR, relative)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as fh:
        fh.write(data)
    return relative.replace("\\", "/"), original[:255], content_type


def termo_path(request: UnlockRequest) -> str | None:
    """Caminho do termo guardado (só dentro de TERMOS_DIR)."""
    if not request.termo_file:
        return None
    path = os.path.normpath(os.path.join(TERMOS_DIR, request.termo_file))
    if not path.startswith(os.path.normpath(TERMOS_DIR) + os.sep) or not os.path.isfile(path):
        return None
    return path


def check_machine(patrimonio: str, serie: str, allowed_filiais: list[str] | None):
    """(device, filial) quando patrimônio e número de série batem com a base do ATLAS (EMC +
    máquina com agente ativo no Absolute) e, para usuário de obra, a máquina é de uma das obras
    dele. Senão UnlockFormError com o motivo — usado pelo bloqueio e pelo desbloqueio antes de
    registrar qualquer coisa, e pela conferência imediata da tela (desbloqueio.conferir)."""
    patrimonio, serie = (patrimonio or "").strip(), (serie or "").strip()
    device, reason = _check(patrimonio, serie, True, get_config())
    if device is None:
        raise UnlockFormError(f"{reason}. Confira os números nas etiquetas da máquina.")
    filial = filial_for_patrimonio(patrimonio)
    if allowed_filiais is not None and filial not in set(allowed_filiais):
        raise UnlockFormError(
            f"O patrimônio {patrimonio} não é de uma das suas obras ({', '.join(allowed_filiais) or 'nenhuma'}). "
            "Confira o número ou procure a TI da sede."
        )
    return device, filial


def create_form_request(user, patrimonio: str, serie: str, matricula: str, colaborador_nome: str,
                        termo, allowed_filiais: list[str] | None) -> tuple[UnlockRequest, ProcessResult]:
    """Registra a solicitação do formulário do ATLAS e desbloqueia.

    Só registra quando patrimônio e número de série batem com a base do ATLAS (`check_machine`);
    senão — ou máquina de outra obra (`allowed_filiais`: obras do usuário de perfil Obra, None =
    sede) — UnlockFormError e nada é gravado, como um campo obrigatório vazio."""
    patrimonio, serie = (patrimonio or "").strip()[:50], (serie or "").strip()[:100]
    matricula, colaborador_nome = (matricula or "").strip()[:20], (colaborador_nome or "").strip()[:200]
    missing = [label for label, value in (("patrimônio", patrimonio), ("número de série", serie),
                                          ("matrícula do colaborador", matricula),
                                          ("nome do colaborador", colaborador_nome)) if not value]
    if missing:
        raise UnlockFormError("Preencha: " + ", ".join(missing) + ".")
    # Patrimônio/série que não batem com a base do ATLAS: nada é registrado nem gravado (nem o termo).
    device, filial = check_machine(patrimonio, serie, allowed_filiais)
    # Em modo de teste a solicitação é registrada, mas o desbloqueio no Absolute é recusado
    # (block_actions) e ela fica "Erro no desbloqueio" — nada muda nas máquinas.

    termo_file, termo_name, termo_type = save_termo(termo)
    now = datetime.utcnow()
    request = UnlockRequest(
        sp_item_id=f"atlas-{uuid.uuid4().hex}",
        origem=UnlockRequest.ORIGEM_ATLAS,
        has_attachment=True,
        termo_file=termo_file,
        termo_original_name=termo_name,
        termo_content_type=termo_type,
        submitted_at=now,
        submitted_by=(user.email or user.username)[:255],
        submitted_by_user_id=user.id,
        patrimonio=patrimonio,
        serie=serie,
        matricula=matricula,
        colaborador_nome=colaborador_nome,
        filial=filial,
        status=UnlockRequest.STATUS_REJECTED,
    )
    db.session.add(request)
    db.session.flush()  # id para o log

    result = ProcessResult(read=1)
    _attach_device(request, device)
    _unlock(request, result)
    db.session.commit()
    if result.unlocked:
        _notify_pending(result)
    return request, result


def retry_form_errors() -> ProcessResult:
    """Repete os desbloqueios do formulário do ATLAS que falharam no Absolute (até MAX_ATTEMPTS).
    Os do SharePoint são repetidos pelo próprio `process_requests`."""
    result = ProcessResult()
    if is_test_mode():
        return result
    failed = UnlockRequest.query.filter(
        UnlockRequest.origem == UnlockRequest.ORIGEM_ATLAS,
        UnlockRequest.status == UnlockRequest.STATUS_ERROR,
        UnlockRequest.attempts < MAX_ATTEMPTS,
        UnlockRequest.device_uid.isnot(None),
    ).all()
    for request in failed:
        result.read += 1
        _unlock(request, result)
        db.session.commit()
    if result.unlocked:
        _notify_pending(result)
    return result


# --- situação no Absolute e código de desbloqueio ----------------------------------------


@dataclass
class AbsoluteState:
    ok: bool  # a consulta ao Absolute funcionou
    released: bool = False  # Absolute registra a máquina como liberada (bloqueio removido)
    status: str | None = None  # último status da ação de bloqueio da máquina
    at: datetime | None = None  # quando o Absolute registrou esse status (UTC)
    error: str | None = None
    action: dict | None = field(default=None, repr=False)  # ação completa (tem o código)


_state_cache: dict[int, tuple[float, AbsoluteState]] = {}


def _parse_absolute_dt(value: str | None):
    from atlas.absolute_client import parse_absolute_datetime

    return parse_absolute_datetime(value)


def absolute_state(request: UnlockRequest, use_cache: bool = True) -> AbsoluteState:
    """Situação do bloqueio da máquina no Absolute, pela requisição de bloqueio."""
    from atlas.absolute_client import AbsoluteApiError

    if not request.freeze_request_uid or not request.device_uid:
        return AbsoluteState(ok=False, error="O bloqueio desta máquina não foi feito pelo ATLAS: o código só está no console do Absolute.")
    cached = _state_cache.get(request.id)
    if use_cache and cached and time.monotonic() - cached[0] < STATE_CACHE_SECONDS:
        return cached[1]
    client = _get_absolute_client()
    if client is None:
        return AbsoluteState(ok=False, error="Credenciais do Absolute não configuradas.")
    try:
        actions = client.freeze_request_actions(request.freeze_request_uid)
    except AbsoluteApiError as exc:
        return AbsoluteState(ok=False, error=f"Absolute indisponível: {exc}")
    action = next((a for a in actions if a.get("deviceUid") == request.device_uid), None)
    if action is None:
        state = AbsoluteState(ok=False, error="A máquina não aparece na requisição de bloqueio do Absolute.")
    else:
        statuses = sorted(action.get("statuses") or [], key=lambda s: s.get("updatedDateTimeUtc") or "", reverse=True)
        latest = statuses[0] if statuses else {}
        status = latest.get("status") or ""
        released = "removed" in status.lower() and "requested" not in status.lower()
        state = AbsoluteState(ok=True, released=released, status=status or None,
                              at=_parse_absolute_dt(latest.get("updatedDateTimeUtc")), action=action)
    _state_cache[request.id] = (time.monotonic(), state)
    return state


def code_available_at(request: UnlockRequest) -> datetime | None:
    """A partir de quando o solicitante pode pedir o código (UTC); None = nunca."""
    if request.status not in (UnlockRequest.STATUS_PENDING, UnlockRequest.STATUS_APPROVED, UnlockRequest.STATUS_ERROR):
        return None
    if not request.device_uid or not request.freeze_request_uid:
        return None
    start = request.unlocked_at or request.processed_at or request.submitted_at
    return start + timedelta(minutes=CODE_WAIT_MINUTES) if start else None


def reveal_code(request: UnlockRequest, performed_by: str, as_requester: bool) -> tuple[str | None, str]:
    """Código de desbloqueio da máquina (texto) e mensagem. Toda visualização vai para o log.

    Solicitante: só depois de CODE_WAIT_MINUTES e se o Absolute ainda não liberou a máquina.
    Analista da sede: a qualquer momento (a rota garante que é sede)."""
    if as_requester:
        available = code_available_at(request)
        if available is None:
            return None, "Esta solicitação não permite pedir o código de desbloqueio."
        if datetime.utcnow() < available:
            return None, "Aguarde: o código só pode ser pedido 5 minutos depois do desbloqueio."
    state = absolute_state(request, use_cache=False)
    if not state.ok:
        return None, state.error or "Não foi possível consultar o Absolute."
    if as_requester and state.released:
        return None, "O Absolute já registrou a máquina como desbloqueada. Reinicie a máquina e conecte-a à internet."
    code = ((state.action or {}).get("configuration") or {}).get("passcodeClear")
    if not code:
        return None, "O Absolute não informou código para esta máquina. Procure a TI da sede."
    who = "solicitante" if as_requester else "analista"
    _log(request, UnlockRequestLog.EVENT_CODE_VIEWED, performed_by,
         f"Código visualizado pelo {who}; situação no Absolute: {state.status or 'desconhecida'}")
    db.session.commit()
    return str(code), "ok"


def approve(request: UnlockRequest, performed_by: str):
    """Termo validado. Depois de gravar a aprovação, registra o equipamento na ZZ4 do Protheus
    (atlas/protheus_patrimonios.py — só formulário do ATLAS). Devolve o resultado desse registro
    (`Outcome`, para a mensagem da tela) ou None quando a solicitação não entra nele."""
    from atlas.protheus_patrimonios import on_approved

    request.status = UnlockRequest.STATUS_APPROVED
    request.decided_at = datetime.utcnow()
    request.decided_by = performed_by
    _log(request, UnlockRequestLog.EVENT_APPROVED, performed_by, "Termo de responsabilidade validado")
    db.session.commit()
    return on_approved(request, performed_by)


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
