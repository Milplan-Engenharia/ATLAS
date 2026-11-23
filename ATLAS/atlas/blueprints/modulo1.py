import csv
import io
import re

from flask import Blueprint, Response, current_app, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required

from atlas.block_actions import (
    LAST_ACTION_LABELS,
    freeze_devices,
    last_action_label,
    latest_audit_by_device,
    remove_freeze,
)
from atlas.emc_lookup import (
    branch_names,
    build_emc_columns_by_device,
    build_emc_info_by_serial,
    get_emc_info_for_serial,
)
from atlas.extensions import db
from atlas.obras import devices_for_user, filial_choices
from atlas.models import AbsoluteCredential, Device, SyncState
from atlas.sync_ui import flash_sync_wait, run_sync_all, sync_blocked_until
from atlas.table_filters import apply_filters, choice_options, read_filters_from_args
from atlas.visao import VISAO_INCONFORMIDADES, VISAO_TODOS, switch_url, visao_args, visao_from

bp = Blueprint("modulo1", __name__, url_prefix="/modulo1")

# Documentação: seção 4.1 — padrão esperado é EMC + número de patrimônio, com ou sem
# hífen entre os dois (ex.: "EMC81577" e "EMC-81577" são ambos considerados conformes).
# O nome comparado é Device.device_name: o do Easy Inventory, que acompanha as renomeações
# mais rápido, e o do Absolute só quando o Easy Inventory não tem a máquina
# (data_sync.apply_device_names).
NAME_PATTERN = re.compile(r"^EMC-?\d+$")

# Colunas filtráveis na listagem (mesmo padrão a repetir nos módulos 2 e 3).
FILTER_COLUMNS = [
    "device_name",
    "serial_number",
    "current_username",
    "filial",
    "imobilizado",
    "situacao",
    "last_action",
]
# Colunas com valores conhecidos: filtro por caixas de marcar em vez de texto.
CHOICE_COLUMNS = ("filial", "situacao", "last_action")

# Coluna/filtro "Situação" da visão "todos" (chave "Exibir apenas inconformidades").
SITUACAO_INCONFORME = "Fora do padrão"
SITUACAO_OK = "Conforme"
SITUACAO_LABELS = (SITUACAO_INCONFORME, SITUACAO_OK)


def _is_nonconforming(device_name: str | None) -> bool:
    if not device_name:
        return True
    return NAME_PATTERN.match(device_name.strip()) is None


def _situacao(device: Device) -> str:
    return SITUACAO_INCONFORME if _is_nonconforming(device.device_name) else SITUACAO_OK


def _index_url(visao: str) -> str:
    return url_for("modulo1.index", **visao_args(visao))


def _listed_devices(visao: str = VISAO_INCONFORMIDADES):
    # Só considera máquinas com o agente ativo no Absolute (Device.active_query).
    devices = devices_for_user(Device.active_query().order_by(Device.device_name.asc()).all())
    if visao == VISAO_TODOS:
        return devices
    return [d for d in devices if _is_nonconforming(d.device_name)]


@bp.route("/")
@login_required
def index():
    visao = visao_from(request.args)
    absolute_cred = db.session.get(AbsoluteCredential, 1)
    sync_state = SyncState.query.filter_by(source="absolute").first()
    emc_sync_state = SyncState.query.filter_by(source="emc").first()

    devices = _listed_devices(visao)
    latest_audit = latest_audit_by_device("modulo1")
    total_count = len(devices)
    situacao_by_device = {d.device_uid: _situacao(d) for d in devices}
    nonconforming_count = sum(1 for v in situacao_by_device.values() if v == SITUACAO_INCONFORME)

    filial_by_device, imobilizado_by_device = build_emc_columns_by_device(devices)
    last_action_by_device = {uid: last_action_label(audit) for uid, audit in latest_audit.items()}

    filters = read_filters_from_args(FILTER_COLUMNS, CHOICE_COLUMNS)
    if visao == VISAO_INCONFORMIDADES:
        filters["situacao"] = []  # todas as linhas são inconformidade
    filter_options = {
        "filial": choice_options(
            [*filial_choices(branch_names()), *filial_by_device.values()], none_label="Sem filial mapeada"
        ),
        "situacao": [(v, v) for v in SITUACAO_LABELS],
        "last_action": choice_options(LAST_ACTION_LABELS, none_label="Nenhuma ação"),
    }
    getters = {
        "device_name": lambda d: d.device_name,
        "serial_number": lambda d: d.serial_number,
        "current_username": lambda d: d.current_username,
        "filial": lambda d: filial_by_device.get(d.device_uid),
        "imobilizado": lambda d: imobilizado_by_device.get(d.device_uid),
        "situacao": lambda d: situacao_by_device.get(d.device_uid),
        "last_action": lambda d: last_action_by_device.get(d.device_uid),
    }
    devices = apply_filters(devices, filters, getters)

    next_sync_at = sync_blocked_until()
    can_sync = next_sync_at is None

    return render_template(
        "modulo1.html",
        visao=visao,
        visao_hidden=visao_args(visao),
        switch_url_todos=switch_url("modulo1.index", VISAO_TODOS),
        switch_url_inconformidades=switch_url("modulo1.index", VISAO_INCONFORMIDADES),
        devices=devices,
        total_count=total_count,
        nonconforming_count=nonconforming_count,
        situacao_by_device=situacao_by_device,
        filters=filters,
        filter_options=filter_options,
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
        # Perfil Obra: o indicador "agentes ativos" conta só as máquinas das obras do usuário.
        obra_active_count=len(_listed_devices(VISAO_TODOS)) if current_user.is_obra else None,
    )


@bp.route("/sincronizar", methods=["POST"])
@login_required
def sincronizar():
    target = _index_url(visao_from(request.form))
    blocked_until = sync_blocked_until()
    if blocked_until:
        flash_sync_wait(blocked_until)
        return redirect(target)

    # Atualiza Absolute e EMC juntos — mesmo botão, mesmo intervalo mínimo.
    run_sync_all()
    return redirect(target)


def _devices_from_form():
    device_uids = request.form.getlist("device_uids")
    if not device_uids:
        flash("Selecione ao menos uma máquina.", "warning")
        return None, None

    devices = Device.query.filter(Device.device_uid.in_(device_uids)).all()
    filial_by_device, imobilizado_by_device = build_emc_columns_by_device(devices)
    return devices, (filial_by_device, imobilizado_by_device)


@bp.route("/confirmar-bloqueio", methods=["POST"])
@login_required
def confirmar_bloqueio():
    devices, emc_columns = _devices_from_form()
    if devices is None:
        return redirect(_index_url(visao_from(request.form)))
    filial_by_device, imobilizado_by_device = emc_columns

    return render_template(
        "confirmar_acao.html",
        acao="bloqueio",
        devices=devices,
        filial_by_device=filial_by_device,
        imobilizado_by_device=imobilizado_by_device,
        mostrar_mensagem=True,
        form_action=url_for("modulo1.bloquear"),
        voltar_url=_index_url(visao_from(request.form)),
        hidden_fields=visao_args(visao_from(request.form)),
    )


@bp.route("/bloquear", methods=["POST"])
@login_required
def bloquear():
    device_uids = request.form.getlist("device_uids")
    message = request.form.get("message", "").strip()

    if not device_uids:
        flash("Nenhuma máquina selecionada.", "warning")
        return redirect(_index_url(visao_from(request.form)))

    success, notice = freeze_devices("modulo1", device_uids, message, current_user.username)
    flash(notice, "success" if success else "danger")
    return redirect(_index_url(visao_from(request.form)))


@bp.route("/confirmar-desbloqueio", methods=["POST"])
@login_required
def confirmar_desbloqueio():
    devices, emc_columns = _devices_from_form()
    if devices is None:
        return redirect(_index_url(visao_from(request.form)))
    filial_by_device, imobilizado_by_device = emc_columns

    return render_template(
        "confirmar_acao.html",
        acao="desbloqueio",
        devices=devices,
        filial_by_device=filial_by_device,
        imobilizado_by_device=imobilizado_by_device,
        mostrar_mensagem=False,
        form_action=url_for("modulo1.desbloquear"),
        voltar_url=_index_url(visao_from(request.form)),
        hidden_fields=visao_args(visao_from(request.form)),
    )


@bp.route("/desbloquear", methods=["POST"])
@login_required
def desbloquear():
    device_uids = request.form.getlist("device_uids")

    if not device_uids:
        flash("Nenhuma máquina selecionada.", "warning")
        return redirect(_index_url(visao_from(request.form)))

    success, notice = remove_freeze("modulo1", device_uids, current_user.username)
    flash(notice, "success" if success else "danger")
    return redirect(_index_url(visao_from(request.form)))


@bp.route("/exportar.csv")
@login_required
def exportar_csv():
    visao = visao_from(request.args)
    devices = _listed_devices(visao)
    emc_info_by_serial = build_emc_info_by_serial()

    buffer = io.StringIO()
    writer = csv.writer(buffer, delimiter=";")
    writer.writerow(
        ["device_uid", "device_name", "serial_number", "esn", "current_username", "filial", "imobilizado", "situacao"]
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
                info.get("filial"),
                info.get("imobilizado"),
                _situacao(d),
            ]
        )

    filename = "atlas_modulo1_nomenclatura.csv" if visao == VISAO_INCONFORMIDADES else "atlas_modulo1_todas.csv"
    return Response(
        buffer.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": f"attachment; filename={filename}"},
    )
