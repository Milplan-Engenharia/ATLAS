"""Dispositivos > Geral.

Todos os dispositivos com agente ativo no Absolute, sem regra de conformidade: serve
para o bloqueio/desbloqueio avulso de qualquer máquina, com a mesma seleção, tela de
confirmação e audit_log dos outros módulos. Cada linha expande para mostrar os detalhes
que o Absolute informa (último IP, última localização, processador e memória), gravados
no cache `devices` pelo mesmo "Atualizar dados" (`data_sync.sync_absolute`).
"""
import csv
import io

from flask import Blueprint, Response, current_app, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required

from sami.block_actions import (
    LAST_ACTION_LABELS,
    freeze_devices,
    last_action_label,
    latest_audit_by_device,
    remove_freeze,
)
from sami.emc_lookup import branch_names, build_emc_columns_by_device
from sami.extensions import db
from sami.models import AbsoluteCredential, Device, SyncState
from sami.sync_ui import flash_sync_wait, run_sync_all, sync_blocked_until
from sami.table_filters import apply_filters, choice_options, read_filters_from_args
from sami.timezone import format_brasilia

bp = Blueprint("geral", __name__, url_prefix="/geral")

MODULE_ID = "geral"

FILTER_COLUMNS = [
    "device_name",
    "serial_number",
    "current_username",
    "os_name",
    "filial",
    "imobilizado",
    "ip",
    "last_action",
]
CHOICE_COLUMNS = ("os_name", "filial", "last_action")


def _devices():
    # Só considera máquinas com o agente ativo no Absolute (Device.active_query).
    return Device.active_query().order_by(Device.device_name.asc()).all()


@bp.route("/")
@login_required
def index():
    absolute_cred = db.session.get(AbsoluteCredential, 1)
    sync_state = SyncState.query.filter_by(source="absolute").first()
    emc_sync_state = SyncState.query.filter_by(source="emc").first()

    devices = _devices()
    latest_audit = latest_audit_by_device(MODULE_ID)
    total_count = len(devices)

    filial_by_device, imobilizado_by_device = build_emc_columns_by_device(devices)
    last_action_by_device = {uid: last_action_label(audit) for uid, audit in latest_audit.items()}

    filters = read_filters_from_args(FILTER_COLUMNS, CHOICE_COLUMNS)
    filter_options = {
        "os_name": choice_options([d.os_name for d in devices]),
        "filial": choice_options([*branch_names(), *filial_by_device.values()], none_label="Sem filial mapeada"),
        "last_action": choice_options(LAST_ACTION_LABELS, none_label="Nenhuma ação"),
    }
    getters = {
        "device_name": lambda d: d.device_name,
        "serial_number": lambda d: d.serial_number,
        "current_username": lambda d: d.current_username,
        "os_name": lambda d: d.os_name,
        "filial": lambda d: filial_by_device.get(d.device_uid),
        "imobilizado": lambda d: imobilizado_by_device.get(d.device_uid),
        "ip": lambda d: "\n".join(ip for ip in (d.local_ip, d.public_ip) if ip),
        "last_action": lambda d: last_action_by_device.get(d.device_uid),
    }
    devices = apply_filters(devices, filters, getters)

    next_sync_at = sync_blocked_until()

    return render_template(
        "geral.html",
        devices=devices,
        total_count=total_count,
        filters=filters,
        filter_options=filter_options,
        latest_audit=latest_audit,
        last_action_by_device=last_action_by_device,
        filial_by_device=filial_by_device,
        imobilizado_by_device=imobilizado_by_device,
        absolute_configured=bool(absolute_cred and absolute_cred.is_configured()),
        sync_state=sync_state,
        emc_sync_state=emc_sync_state,
        can_sync=next_sync_at is None,
        next_sync_at=next_sync_at,
        min_sync_minutes=current_app.config["MIN_SYNC_INTERVAL_MINUTES"],
    )


@bp.route("/sincronizar", methods=["POST"])
@login_required
def sincronizar():
    blocked_until = sync_blocked_until()
    if blocked_until:
        flash_sync_wait(blocked_until)
        return redirect(url_for("geral.index"))

    # Absolute (com IP/localização/processador/memória) + EMC, como nos outros módulos.
    run_sync_all()
    return redirect(url_for("geral.index"))


def _devices_from_form():
    device_uids = request.form.getlist("device_uids")
    if not device_uids:
        flash("Selecione ao menos uma máquina.", "warning")
        return None, None

    devices = Device.query.filter(Device.device_uid.in_(device_uids)).all()
    return devices, build_emc_columns_by_device(devices)


def _confirm(acao: str, target_endpoint: str, mostrar_mensagem: bool):
    devices, emc_columns = _devices_from_form()
    if devices is None:
        return redirect(url_for("geral.index"))
    filial_by_device, imobilizado_by_device = emc_columns

    return render_template(
        "confirmar_acao.html",
        acao=acao,
        devices=devices,
        filial_by_device=filial_by_device,
        imobilizado_by_device=imobilizado_by_device,
        mostrar_mensagem=mostrar_mensagem,
        form_action=url_for(target_endpoint),
        voltar_url=url_for("geral.index"),
    )


@bp.route("/confirmar-bloqueio", methods=["POST"])
@login_required
def confirmar_bloqueio():
    return _confirm("bloqueio", "geral.bloquear", mostrar_mensagem=True)


@bp.route("/bloquear", methods=["POST"])
@login_required
def bloquear():
    device_uids = request.form.getlist("device_uids")
    message = request.form.get("message", "").strip()

    if not device_uids:
        flash("Nenhuma máquina selecionada.", "warning")
        return redirect(url_for("geral.index"))

    success, notice = freeze_devices(MODULE_ID, device_uids, message, current_user.username)
    flash(notice, "success" if success else "danger")
    return redirect(url_for("geral.index"))


@bp.route("/confirmar-desbloqueio", methods=["POST"])
@login_required
def confirmar_desbloqueio():
    return _confirm("desbloqueio", "geral.desbloquear", mostrar_mensagem=False)


@bp.route("/desbloquear", methods=["POST"])
@login_required
def desbloquear():
    device_uids = request.form.getlist("device_uids")

    if not device_uids:
        flash("Nenhuma máquina selecionada.", "warning")
        return redirect(url_for("geral.index"))

    success, notice = remove_freeze(MODULE_ID, device_uids, current_user.username)
    flash(notice, "success" if success else "danger")
    return redirect(url_for("geral.index"))


@bp.route("/exportar.csv")
@login_required
def exportar_csv():
    devices = _devices()
    filial_by_device, imobilizado_by_device = build_emc_columns_by_device(devices)

    buffer = io.StringIO()
    writer = csv.writer(buffer, delimiter=";")
    writer.writerow(
        [
            "device_uid", "device_name", "serial_number", "esn", "current_username", "os_name", "filial",
            "imobilizado", "ip_local", "ip_publico", "processador", "nucleos", "memoria_ram_gb",
            "localizacao", "latitude", "longitude", "localizacao_em", "ultima_conexao",
        ]
    )
    for d in devices:
        writer.writerow(
            [
                d.device_uid,
                d.device_name,
                d.serial_number,
                d.esn,
                d.current_username,
                d.os_name,
                filial_by_device.get(d.device_uid),
                imobilizado_by_device.get(d.device_uid),
                d.local_ip,
                d.public_ip,
                d.cpu_name,
                d.cpu_cores,
                f"{d.ram_bytes / 1024 ** 3:.1f}".replace(".", ",") if d.ram_bytes else "",
                d.geo_label,
                d.geo_latitude,
                d.geo_longitude,
                format_brasilia(d.geo_updated_at, "%Y-%m-%d %H:%M:%S"),
                format_brasilia(d.last_connected_at, "%Y-%m-%d %H:%M:%S"),
            ]
        )

    return Response(
        buffer.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": "attachment; filename=sami_dispositivos_geral.csv"},
    )
