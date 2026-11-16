"""Bloqueio/desbloqueio de máquinas via Absolute, compartilhado por todos os
módulos de auditoria.

Centraliza a chamada à API + o registro em `audit_log` num único lugar, para
que a regra de negócio da Documentação (seção 5: bloqueio e desbloqueio são
sempre ações manuais, com confirmação explícita do analista, sempre logadas)
não precise ser reimplementada em cada módulo.
"""
from atlas.absolute_client import AbsoluteApiError, AbsoluteClient
from atlas.config import TEST_MODE_MESSAGE, is_test_mode
from atlas.extensions import db
from atlas.models import AbsoluteCredential, AuditLog, Device
from atlas.security import decrypt_secret
from atlas.timezone import now_brasilia


LAST_ACTION_FREEZE = "Bloqueio solicitado"
LAST_ACTION_REMOVE = "Desbloqueio solicitado"
LAST_ACTION_FAILED = "Falha — repetir"
# Opções do filtro "Última ação" nas listagens (a ausência de ação = NONE_CHOICE).
LAST_ACTION_LABELS = (LAST_ACTION_FREEZE, LAST_ACTION_REMOVE, LAST_ACTION_FAILED)


def latest_audit_by_device(module: str | None = None) -> dict:
    """Última linha do audit_log de cada dispositivo: só do módulo informado ou, sem módulo,
    de qualquer tela do ATLAS (Dispositivos > Geral mostra a última ação feita em qualquer lugar)."""
    query = AuditLog.query if module is None else AuditLog.query.filter_by(module=module)
    rows = query.order_by(AuditLog.created_at.desc(), AuditLog.id.desc()).all()
    latest = {}
    for row in rows:
        latest.setdefault(row.device_uid, row)
    return latest


def last_action_label(audit) -> str:
    if not audit:
        return ""
    if audit.status != "success":
        return LAST_ACTION_FAILED
    return LAST_ACTION_FREEZE if audit.action == "freeze" else LAST_ACTION_REMOVE


def _get_absolute_client() -> AbsoluteClient | None:
    cred = db.session.get(AbsoluteCredential, 1)
    if not cred or not cred.is_configured():
        return None
    secret_key = decrypt_secret(cred.secret_key_encrypted)
    return AbsoluteClient(cred.token_id, secret_key, cred.region)


def latest_success_by_device(device_uids) -> dict:
    """Última ação *bem-sucedida* de cada dispositivo, em qualquer módulo — é ela que
    define o estado atual da máquina no Absolute (usado pelo "Desfazer" do Registro)."""
    rows = (
        AuditLog.query.filter(AuditLog.device_uid.in_(device_uids), AuditLog.status == "success")
        .order_by(AuditLog.created_at.desc(), AuditLog.id.desc())
        .all()
    )
    latest = {}
    for row in rows:
        latest.setdefault(row.device_uid, row)
    return latest


def _log_action(
    module,
    action,
    device_uids,
    devices_by_uid,
    performed_by,
    status,
    request_uid=None,
    error_message=None,
    reverts_log_id=None,
):
    for device_uid in device_uids:
        device = devices_by_uid.get(device_uid)
        db.session.add(
            AuditLog(
                module=module,
                action=action,
                device_uid=device_uid,
                device_name=device.device_name if device else None,
                serial_number=device.serial_number if device else None,
                performed_by=performed_by,
                status=status,
                absolute_request_uid=request_uid,
                error_message=error_message,
                reverts_log_id=reverts_log_id,
            )
        )


def freeze_devices(
    module: str, device_uids: list[str], message: str, performed_by: str, reverts_log_id: int | None = None
) -> tuple[bool, str]:
    """Executa o bloqueio (freeze) e grava o audit_log. Retorna (sucesso, mensagem).

    `reverts_log_id`: id do registro que este bloqueio desfaz (tela Registro)."""
    if is_test_mode():
        return False, TEST_MODE_MESSAGE
    client = _get_absolute_client()
    if client is None:
        return False, "Configure as credenciais do Absolute antes de bloquear máquinas."

    devices_by_uid = {d.device_uid: d for d in Device.query.filter(Device.device_uid.in_(device_uids)).all()}
    # Título que aparece no console do Absolute — horário de Brasília, como o resto do ATLAS.
    request_title = f"ATLAS - {module} - {now_brasilia():%Y-%m-%d %H:%M:%S} (Brasília)"

    try:
        result = client.freeze_devices(
            device_uids,
            request_title=request_title,
            message=message,
            message_name=f"ATLAS - Bloqueio {module}",
        )
    except AbsoluteApiError as exc:
        _log_action(
            module, "freeze", device_uids, devices_by_uid, performed_by, status="failed",
            error_message=str(exc), reverts_log_id=reverts_log_id,
        )
        db.session.commit()
        return False, f"Falha ao solicitar bloqueio: {exc}. As máquinas continuam na lista para nova tentativa."

    # A resposta de sucesso do freeze inclui data.requestUid; pode vir ausente/null
    # em alguns casos, o que não indica falha — a falha já teria levantado exceção acima.
    request_uid = (result.get("data") or {}).get("requestUid")
    _log_action(
        module, "freeze", device_uids, devices_by_uid, performed_by, status="success",
        request_uid=request_uid, reverts_log_id=reverts_log_id,
    )
    db.session.commit()
    suffix = f" Requisição Absolute: {request_uid}" if request_uid else ""
    return True, f"Bloqueio solicitado para {len(device_uids)} máquina(s).{suffix}"


def remove_freeze(
    module: str, device_uids: list[str], performed_by: str, reverts_log_id: int | None = None
) -> tuple[bool, str]:
    """Executa o desbloqueio (remove-freeze) e grava o audit_log. Retorna (sucesso, mensagem).

    `reverts_log_id`: id do registro que este desbloqueio desfaz (tela Registro)."""
    if is_test_mode():
        return False, TEST_MODE_MESSAGE
    client = _get_absolute_client()
    if client is None:
        return False, "Configure as credenciais do Absolute antes de desbloquear máquinas."

    devices_by_uid = {d.device_uid: d for d in Device.query.filter(Device.device_uid.in_(device_uids)).all()}

    try:
        result = client.remove_freeze(device_uids)
    except AbsoluteApiError as exc:
        _log_action(
            module, "remove-freeze", device_uids, devices_by_uid, performed_by, status="failed",
            error_message=str(exc), reverts_log_id=reverts_log_id,
        )
        db.session.commit()
        return False, f"Falha ao solicitar desbloqueio: {exc}. As máquinas continuam na lista para nova tentativa."

    # remove-freeze responde 202 e, diferente do freeze, normalmente não traz um
    # requestUid no corpo — ausência de requestUid aqui não indica falha.
    request_uid = (result.get("data") or {}).get("requestUid")
    _log_action(
        module, "remove-freeze", device_uids, devices_by_uid, performed_by, status="success",
        request_uid=request_uid, reverts_log_id=reverts_log_id,
    )
    db.session.commit()
    suffix = f" Requisição Absolute: {request_uid}" if request_uid else ""
    return True, f"Desbloqueio solicitado para {len(device_uids)} máquina(s).{suffix}"
