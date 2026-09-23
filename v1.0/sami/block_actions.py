"""Bloqueio/desbloqueio de máquinas via Absolute, compartilhado por todos os
módulos de auditoria.

Centraliza a chamada à API + o registro em `audit_log` num único lugar, para
que a regra de negócio da Documentação (seção 5: bloqueio e desbloqueio são
sempre ações manuais, com confirmação explícita do analista, sempre logadas)
não precise ser reimplementada em cada módulo.
"""
from datetime import datetime

from sami.absolute_client import AbsoluteApiError, AbsoluteClient
from sami.extensions import db
from sami.models import AbsoluteCredential, AuditLog, Device
from sami.security import decrypt_secret


def _get_absolute_client() -> AbsoluteClient | None:
    cred = db.session.get(AbsoluteCredential, 1)
    if not cred or not cred.is_configured():
        return None
    secret_key = decrypt_secret(cred.secret_key_encrypted)
    return AbsoluteClient(cred.token_id, secret_key, cred.region)


def _log_action(module, action, device_uids, devices_by_uid, performed_by, status, request_uid=None, error_message=None):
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
            )
        )


def freeze_devices(module: str, device_uids: list[str], message: str, performed_by: str) -> tuple[bool, str]:
    """Executa o bloqueio (freeze) e grava o audit_log. Retorna (sucesso, mensagem)."""
    client = _get_absolute_client()
    if client is None:
        return False, "Configure as credenciais do Absolute antes de bloquear máquinas."

    devices_by_uid = {d.device_uid: d for d in Device.query.filter(Device.device_uid.in_(device_uids)).all()}
    request_title = f"SAMI - {module} - {datetime.utcnow():%Y-%m-%d %H:%M:%S} UTC"

    try:
        result = client.freeze_devices(
            device_uids,
            request_title=request_title,
            message=message,
            message_name=f"SAMI - Bloqueio {module}",
        )
    except AbsoluteApiError as exc:
        _log_action(module, "freeze", device_uids, devices_by_uid, performed_by, status="failed", error_message=str(exc))
        db.session.commit()
        return False, f"Falha ao solicitar bloqueio: {exc}. As máquinas continuam na lista para nova tentativa."

    # A resposta de sucesso do freeze inclui data.requestUid; pode vir ausente/null
    # em alguns casos, o que não indica falha — a falha já teria levantado exceção acima.
    request_uid = (result.get("data") or {}).get("requestUid")
    _log_action(module, "freeze", device_uids, devices_by_uid, performed_by, status="success", request_uid=request_uid)
    db.session.commit()
    suffix = f" Requisição Absolute: {request_uid}" if request_uid else ""
    return True, f"Bloqueio solicitado para {len(device_uids)} máquina(s).{suffix}"


def remove_freeze(module: str, device_uids: list[str], performed_by: str) -> tuple[bool, str]:
    """Executa o desbloqueio (remove-freeze) e grava o audit_log. Retorna (sucesso, mensagem)."""
    client = _get_absolute_client()
    if client is None:
        return False, "Configure as credenciais do Absolute antes de desbloquear máquinas."

    devices_by_uid = {d.device_uid: d for d in Device.query.filter(Device.device_uid.in_(device_uids)).all()}

    try:
        result = client.remove_freeze(device_uids)
    except AbsoluteApiError as exc:
        _log_action(
            module, "remove-freeze", device_uids, devices_by_uid, performed_by, status="failed", error_message=str(exc)
        )
        db.session.commit()
        return False, f"Falha ao solicitar desbloqueio: {exc}. As máquinas continuam na lista para nova tentativa."

    # remove-freeze responde 202 e, diferente do freeze, normalmente não traz um
    # requestUid no corpo — ausência de requestUid aqui não indica falha.
    request_uid = (result.get("data") or {}).get("requestUid")
    _log_action(
        module, "remove-freeze", device_uids, devices_by_uid, performed_by, status="success", request_uid=request_uid
    )
    db.session.commit()
    suffix = f" Requisição Absolute: {request_uid}" if request_uid else ""
    return True, f"Desbloqueio solicitado para {len(device_uids)} máquina(s).{suffix}"
