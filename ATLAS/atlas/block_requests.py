"""Solicitações de bloqueio de máquinas pelas obras (Dispositivos > Bloqueio/Desbloqueio).

Fluxo (diferente do desbloqueio, nada é automático):
1. O usuário informa patrimônio, número de série e a observação (justificativa). O ATLAS
   confere os dados como no desbloqueio (`unlock_requests.check_machine`: patrimônio na EMC,
   série do patrimônio, máquina com agente ativo no Absolute) e, para usuário de obra, se a
   máquina é de uma das obras dele. Dados que não conferem não geram registro: a tela
   avisa na hora (conferência ao digitar) e o envio mostra o erro (UnlockFormError).
2. A solicitação fica "Aguardando aprovação". Os analistas da sede veem em Início e em
   Dispositivos > Geral e recebem o aviso no widget (api/m365/estado, `bloqueios`).
3. O analista aprova — o bloqueio vai ao Absolute pela tela de confirmação (freeze_devices,
   com audit_log, como qualquer bloqueio) — ou recusa com um motivo. Falha no Absolute
   mantém a solicitação pendente, para tentar de novo.

Tudo vai para `unlock_request_log` (eventos "bloqueio_*", Registro > Solicitações).
"""
from datetime import datetime

from atlas.block_actions import freeze_devices
from atlas.extensions import db
from atlas.models import BlockRequest, UnlockRequestLog
from atlas.unlock_requests import MODULE_ID, UnlockFormError, check_machine

OBSERVACAO_MAX = 1000


def pending_block_requests():
    return (
        BlockRequest.query.filter_by(status=BlockRequest.STATUS_PENDING)
        .order_by(BlockRequest.submitted_at.asc(), BlockRequest.id.asc())
        .all()
    )


def pending_block_count() -> int:
    return BlockRequest.query.filter_by(status=BlockRequest.STATUS_PENDING).count()


def last_block_request_id() -> int:
    return db.session.query(db.func.max(BlockRequest.id)).scalar() or 0


def _log(req: BlockRequest, event: str, performed_by: str, details: str | None = None) -> None:
    db.session.add(
        UnlockRequestLog(
            request_id=req.id,
            event=event,
            patrimonio=req.patrimonio,
            serie=req.serie,
            device_uid=req.device_uid,
            device_name=req.device_name,
            submitted_by=req.submitted_by,
            performed_by=performed_by[:255],
            details=details,
        )
    )


def create_block_request(user, patrimonio: str, serie: str, observacao: str,
                         allowed_filiais: list[str] | None) -> BlockRequest:
    """Registra a solicitação (pendente de aprovação). UnlockFormError se algo não conferir.

    `allowed_filiais`: obras do usuário de perfil Obra (None = sede, qualquer máquina)."""
    patrimonio, serie = (patrimonio or "").strip()[:50], (serie or "").strip().upper()[:100]
    observacao = (observacao or "").strip()
    missing = [label for label, value in (("patrimônio", patrimonio), ("número de série", serie),
                                          ("observação (motivo do bloqueio)", observacao)) if not value]
    if missing:
        raise UnlockFormError("Preencha: " + ", ".join(missing) + ".")
    if len(observacao) > OBSERVACAO_MAX:
        raise UnlockFormError(f"A observação passa de {OBSERVACAO_MAX} caracteres. Resuma o motivo.")
    device, filial = check_machine(patrimonio, serie, allowed_filiais)
    pending = BlockRequest.query.filter_by(device_uid=device.device_uid, status=BlockRequest.STATUS_PENDING).first()
    if pending is not None:
        raise UnlockFormError(
            f"Já existe uma solicitação de bloqueio aguardando aprovação para esta máquina "
            f"(nº {pending.id}, enviada por {pending.submitted_by or 'outro usuário'})."
        )

    req = BlockRequest(
        submitted_at=datetime.utcnow(),
        submitted_by=(user.email or user.username)[:255],
        submitted_by_user_id=user.id,
        patrimonio=patrimonio,
        serie=serie,
        observacao=observacao,
        filial=filial,
        device_uid=device.device_uid,
        device_name=device.device_name,
        serial_number=device.serial_number,
        status=BlockRequest.STATUS_PENDING,
    )
    db.session.add(req)
    db.session.flush()  # id para o log
    _log(req, UnlockRequestLog.EVENT_BLOCK_REQUESTED, user.username, observacao)
    db.session.commit()
    return req


def approve_block(req: BlockRequest, message: str, performed_by: str) -> tuple[bool, str]:
    """Bloqueia a máquina no Absolute (chamado só depois da tela de confirmação)."""
    ok, notice = freeze_devices(MODULE_ID, [req.device_uid], message, performed_by)
    if ok:
        req.status = BlockRequest.STATUS_BLOCKED
        req.reason = None
        req.decided_at = datetime.utcnow()
        req.decided_by = performed_by
        _log(req, UnlockRequestLog.EVENT_BLOCK_APPROVED, performed_by, notice)
    else:
        req.reason = notice  # continua pendente: o analista pode tentar de novo
        _log(req, UnlockRequestLog.EVENT_BLOCK_ERROR, performed_by, notice)
    db.session.commit()
    return ok, notice


def reject_block(req: BlockRequest, reason: str, performed_by: str) -> None:
    req.status = BlockRequest.STATUS_REJECTED
    req.reason = (reason or "").strip() or "Recusada pela TI da sede"
    req.decided_at = datetime.utcnow()
    req.decided_by = performed_by
    _log(req, UnlockRequestLog.EVENT_BLOCK_REJECTED, performed_by, req.reason)
    db.session.commit()


def cancel_block(req: BlockRequest, performed_by: str) -> None:
    """O próprio solicitante desiste enquanto a solicitação está pendente."""
    req.status = BlockRequest.STATUS_CANCELLED
    req.decided_at = datetime.utcnow()
    req.decided_by = performed_by
    _log(req, UnlockRequestLog.EVENT_BLOCK_CANCELLED, performed_by)
    db.session.commit()
