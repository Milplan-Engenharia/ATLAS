import csv
import io
from datetime import datetime, timedelta

from flask import Blueprint, Response, current_app, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required

from sami.block_actions import freeze_devices, remove_freeze
from sami.data_sync import sync_all
from sami.emc_lookup import build_emc_info_by_serial, get_emc_info_for_serial
from sami.extensions import db
from sami.models import AbsoluteCredential, AuditLog, Device, SyncState
from sami.table_filters import apply_filters, read_filters_from_args

bp = Blueprint("modulo4", __name__, url_prefix="/modulo4")

# Colunas filtráveis por texto na listagem (mesmo padrão do Módulo 1).
FILTER_COLUMNS = [
    "device_name",
    "serial_number",
    "current_username",
    "os_name",
    "filial",
    "imobilizado",
    "last_action",
]


def _build_emc_columns_by_device(devices) -> tuple[dict, dict]:
    """A partir da lista de devices, retorna (filial_by_device, imobilizado_by_device),
    cruzando pelo número de série (últimos 8 dígitos) com o cache da EMC."""
    emc_info_by_serial = build_emc_info_by_serial()
    filial_by_device = {}
    imobilizado_by_device = {}
    for d in devices:
        info = get_emc_info_for_serial(d.serial_number, emc_info_by_serial)
        filial_by_device[d.device_uid] = info.get("filial")
        imobilizado_by_device[d.device_uid] = info.get("imobilizado")
    return filial_by_device, imobilizado_by_device


def _is_windows10(device: Device) -> bool:
    """Windows 10 e 11 usam a mesma numeração de kernel (10.0.x); o campo
    operatingSystem.name do Absolute é quem diferencia de forma confiável
    (confirmado com dados reais: "Microsoft Windows 10 Pro" x "...11 Pro")."""
    return bool(device.os_name) and "windows 10" in device.os_name.lower()


def _windows10_devices():
    # Só considera máquinas com o agente ativo no Absolute (Device.active_query).
    devices = Device.active_query().order_by(Device.device_name.asc()).all()
    return [d for d in devices if _is_windows10(d)]


def _latest_audit_by_device():
    rows = AuditLog.query.filter_by(module="modulo4").order_by(AuditLog.created_at.desc()).all()
    latest = {}
    for row in rows:
        latest.setdefault(row.device_uid, row)
    return latest


def _last_action_label(audit) -> str:
    if not audit:
        return ""
    if audit.status != "success":
        return "Falha — repetir"
    return "Bloqueio solicitado" if audit.action == "freeze" else "Desbloqueio solicitado"


@bp.route("/")
@login_required
def index():
    absolute_cred = db.session.get(AbsoluteCredential, 1)
    sync_state = SyncState.query.filter_by(source="absolute").first()
    emc_sync_state = SyncState.query.filter_by(source="emc").first()

    devices = _windows10_devices()
    latest_audit = _latest_audit_by_device()
    total_count = len(devices)

    filial_by_device, imobilizado_by_device = _build_emc_columns_by_device(devices)
    last_action_by_device = {uid: _last_action_label(audit) for uid, audit in latest_audit.items()}

    filters = read_filters_from_args(FILTER_COLUMNS)
    getters = {
        "device_name": lambda d: d.device_name,
        "serial_number": lambda d: d.serial_number,
        "current_username": lambda d: d.current_username,
        "os_name": lambda d: d.os_name,
        "filial": lambda d: filial_by_device.get(d.device_uid),
        "imobilizado": lambda d: imobilizado_by_device.get(d.device_uid),
        "last_action": lambda d: last_action_by_device.get(d.device_uid),
    }
    devices = apply_filters(devices, filters, getters)

    can_sync = True
    next_sync_at = None
    if sync_state and sync_state.last_synced_at:
        min_interval = timedelta(minutes=current_app.config["MIN_SYNC_INTERVAL_MINUTES"])
        elapsed = datetime.utcnow() - sync_state.last_synced_at
        if elapsed < min_interval:
            can_sync = False
            next_sync_at = sync_state.last_synced_at + min_interval

    return render_template(
        "modulo4.html",
        devices=devices,
        total_count=total_count,
        filters=filters,
        latest_audit=latest_audit,
        last_action_by_device=last_action_by_device,
        filial_by_device=filial_by_device,
        imobilizado_by_device=imobilizado_by_device,
        absolute_configured=bool(absolute_cred and absolute_cred.is_configured()),
        sync_state=sync_state,
        emc_sync_state=emc_sync_state,
        can_sync=can_sync,
        next_sync_at=next_sync_at,
        min_sync_minutes=current_app.config["MIN_SYNC_INTERVAL_MINUTES"],
    )


@bp.route("/sincronizar", methods=["POST"])
@login_required
def sincronizar():
    sync_state = SyncState.query.filter_by(source="absolute").first()
    if sync_state and sync_state.last_synced_at:
        min_interval = timedelta(minutes=current_app.config["MIN_SYNC_INTERVAL_MINUTES"])
        elapsed = datetime.utcnow() - sync_state.last_synced_at
        if elapsed < min_interval:
            wait_left = min_interval - elapsed
            minutes_left = int(wait_left.total_seconds() // 60) + 1
            flash(
                f"Aguarde mais {minutes_left} min antes de atualizar novamente "
                f"(intervalo mínimo de {current_app.config['MIN_SYNC_INTERVAL_MINUTES']} min).",
                "warning",
            )
            return redirect(url_for("modulo4.index"))

    # Mesmo cache/estado do Módulo 1 — Absolute e EMC são compartilhados entre módulos.
    result = sync_all(current_user.username)

    if result.absolute_error:
        flash(f"Absolute: {result.absolute_error}", "danger")
    else:
        suffix = f" ({result.absolute_removed} removido(s) do cache)" if result.absolute_removed else ""
        flash(f"Absolute: {result.absolute_count} dispositivo(s) atualizados.{suffix}", "success")

    if result.emc_error:
        category = "warning" if "não configuradas" in result.emc_error else "danger"
        flash(f"EMC: {result.emc_error}", category)
    else:
        suffix = f" ({result.emc_removed} removido(s) do cache)" if result.emc_removed else ""
        flash(f"EMC: {result.emc_count} item(ns) de contrato atualizados.{suffix}", "success")

    return redirect(url_for("modulo4.index"))


def _devices_from_form():
    device_uids = request.form.getlist("device_uids")
    if not device_uids:
        flash("Selecione ao menos uma máquina.", "warning")
        return None, None

    devices = Device.query.filter(Device.device_uid.in_(device_uids)).all()
    filial_by_device, imobilizado_by_device = _build_emc_columns_by_device(devices)
    return devices, (filial_by_device, imobilizado_by_device)


@bp.route("/confirmar-bloqueio", methods=["POST"])
@login_required
def confirmar_bloqueio():
    devices, emc_columns = _devices_from_form()
    if devices is None:
        return redirect(url_for("modulo4.index"))
    filial_by_device, imobilizado_by_device = emc_columns

    return render_template(
        "confirmar_acao.html",
        acao="bloqueio",
        devices=devices,
        filial_by_device=filial_by_device,
        imobilizado_by_device=imobilizado_by_device,
        mostrar_mensagem=True,
        form_action=url_for("modulo4.bloquear"),
        voltar_url=url_for("modulo4.index"),
    )


@bp.route("/bloquear", methods=["POST"])
@login_required
def bloquear():
    device_uids = request.form.getlist("device_uids")
    message = request.form.get("message", "").strip()

    if not device_uids:
        flash("Nenhuma máquina selecionada.", "warning")
        return redirect(url_for("modulo4.index"))

    success, notice = freeze_devices("modulo4", device_uids, message, current_user.username)
    flash(notice, "success" if success else "danger")
    return redirect(url_for("modulo4.index"))


@bp.route("/confirmar-desbloqueio", methods=["POST"])
@login_required
def confirmar_desbloqueio():
    devices, emc_columns = _devices_from_form()
    if devices is None:
        return redirect(url_for("modulo4.index"))
    filial_by_device, imobilizado_by_device = emc_columns

    return render_template(
        "confirmar_acao.html",
        acao="desbloqueio",
        devices=devices,
        filial_by_device=filial_by_device,
        imobilizado_by_device=imobilizado_by_device,
        mostrar_mensagem=False,
        form_action=url_for("modulo4.desbloquear"),
        voltar_url=url_for("modulo4.index"),
    )


@bp.route("/desbloquear", methods=["POST"])
@login_required
def desbloquear():
    device_uids = request.form.getlist("device_uids")

    if not device_uids:
        flash("Nenhuma máquina selecionada.", "warning")
        return redirect(url_for("modulo4.index"))

    success, notice = remove_freeze("modulo4", device_uids, current_user.username)
    flash(notice, "success" if success else "danger")
    return redirect(url_for("modulo4.index"))


@bp.route("/exportar.csv")
@login_required
def exportar_csv():
    devices = _windows10_devices()
    emc_info_by_serial = build_emc_info_by_serial()

    buffer = io.StringIO()
    writer = csv.writer(buffer, delimiter=";")
    writer.writerow(
        ["device_uid", "device_name", "serial_number", "esn", "current_username", "os_name", "filial", "imobilizado"]
    )
    for d in devices:
        info = get_emc_info_for_serial(d.serial_number, emc_info_by_serial)
        writer.writerow(
            [
                d.device_uid,
                d.device_name,
                d.serial_number,
                d.esn,
                d.current_username,
                d.os_name,
                info.get("filial"),
                info.get("imobilizado"),
            ]
        )

    return Response(
        buffer.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": "attachment; filename=sami_modulo4_windows10.csv"},
    )
