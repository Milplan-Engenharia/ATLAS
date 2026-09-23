import csv
import io
from datetime import datetime, timedelta

from flask import Blueprint, Response, render_template, request
from flask_login import login_required

from sami.emc_lookup import build_emc_info_by_serial, get_emc_info_for_serial
from sami.models import AuditLog, Device
from sami.table_filters import apply_filters, read_filters_from_args

bp = Blueprint("registro", __name__, url_prefix="/registro")

MODULE_LABELS = {
    "modulo1": "Módulo 1 — Computer Name",
    "modulo2": "Módulo 2 — User Login",
    "modulo3": "Módulo 3 — Active Register",
    "modulo4": "Módulo 4 — Windows 10",
}
ACTION_LABELS = {"freeze": "Bloqueio", "remove-freeze": "Desbloqueio"}
STATUS_LABELS = {"success": "Sucesso", "failed": "Falha"}

# Mesmas colunas filtráveis dos módulos (nome, série, usuário, filial, patrimônio),
# mais as colunas próprias do log (módulo de origem, ação, status, analista).
FILTER_COLUMNS = [
    "device_name",
    "serial_number",
    "current_username",
    "filial",
    "imobilizado",
    "module",
    "action",
    "status",
    "performed_by",
]

# Trava de segurança: o log cresce indefinidamente (sem rotina de retenção ainda —
# ver README). Sem isso, uma instância antiga do SAMI carregaria o histórico inteiro
# na memória a cada acesso à tela.
MAX_ROWS = 5000


def _enrich(logs):
    """Cruza cada log com o cache local para exibir usuário logado, filial e
    patrimônio — pelo número de série já gravado no próprio log (reflete o estado
    da máquina no momento da ação, não o estado atual do cache)."""
    device_uids = {log.device_uid for log in logs}
    devices_by_uid = {d.device_uid: d for d in Device.query.filter(Device.device_uid.in_(device_uids)).all()}
    emc_info_by_serial = build_emc_info_by_serial()

    username_by_log = {}
    filial_by_log = {}
    imobilizado_by_log = {}
    for log in logs:
        device = devices_by_uid.get(log.device_uid)
        username_by_log[log.id] = device.current_username if device else None
        info = get_emc_info_for_serial(log.serial_number, emc_info_by_serial)
        filial_by_log[log.id] = info.get("filial")
        imobilizado_by_log[log.id] = info.get("imobilizado")
    return username_by_log, filial_by_log, imobilizado_by_log


def _apply_date_filters(logs, date_from: str, date_to: str):
    if date_from:
        try:
            start = datetime.strptime(date_from, "%Y-%m-%d")
            logs = [log for log in logs if log.created_at >= start]
        except ValueError:
            pass
    if date_to:
        try:
            end = datetime.strptime(date_to, "%Y-%m-%d") + timedelta(days=1)
            logs = [log for log in logs if log.created_at < end]
        except ValueError:
            pass
    return logs


def _filtered_logs():
    """Busca + filtra o log, usado tanto pela tela quanto pela exportação CSV.

    Retorna (logs_filtrados, total_count, username_by_log, filial_by_log,
    imobilizado_by_log, filters, date_from, date_to).
    """
    logs = AuditLog.query.order_by(AuditLog.created_at.desc()).limit(MAX_ROWS).all()
    total_count = len(logs)

    username_by_log, filial_by_log, imobilizado_by_log = _enrich(logs)

    filters = read_filters_from_args(FILTER_COLUMNS)
    date_from = request.args.get("date_from", "").strip()
    date_to = request.args.get("date_to", "").strip()

    getters = {
        "device_name": lambda log: log.device_name,
        "serial_number": lambda log: log.serial_number,
        "current_username": lambda log: username_by_log.get(log.id),
        "filial": lambda log: filial_by_log.get(log.id),
        "imobilizado": lambda log: imobilizado_by_log.get(log.id),
        "module": lambda log: MODULE_LABELS.get(log.module, log.module),
        "action": lambda log: ACTION_LABELS.get(log.action, log.action),
        "status": lambda log: STATUS_LABELS.get(log.status, log.status),
        "performed_by": lambda log: log.performed_by,
    }
    logs = apply_filters(logs, filters, getters)
    logs = _apply_date_filters(logs, date_from, date_to)

    return logs, total_count, username_by_log, filial_by_log, imobilizado_by_log, filters, date_from, date_to


@bp.route("/")
@login_required
def index():
    (
        logs,
        total_count,
        username_by_log,
        filial_by_log,
        imobilizado_by_log,
        filters,
        date_from,
        date_to,
    ) = _filtered_logs()

    return render_template(
        "registro.html",
        logs=logs,
        total_count=total_count,
        username_by_log=username_by_log,
        filial_by_log=filial_by_log,
        imobilizado_by_log=imobilizado_by_log,
        filters=filters,
        date_from=date_from,
        date_to=date_to,
        module_labels=MODULE_LABELS,
        action_labels=ACTION_LABELS,
        status_labels=STATUS_LABELS,
        max_rows=MAX_ROWS,
    )


@bp.route("/exportar.csv")
@login_required
def exportar_csv():
    logs, _total_count, username_by_log, filial_by_log, imobilizado_by_log, _filters, _date_from, _date_to = (
        _filtered_logs()
    )

    buffer = io.StringIO()
    writer = csv.writer(buffer, delimiter=";")
    writer.writerow(
        [
            "data_hora_utc",
            "modulo",
            "acao",
            "status",
            "device_name",
            "serial_number",
            "current_username",
            "filial",
            "imobilizado",
            "performed_by",
            "absolute_request_uid",
            "error_message",
        ]
    )
    for log in logs:
        writer.writerow(
            [
                log.created_at.strftime("%Y-%m-%d %H:%M:%S"),
                MODULE_LABELS.get(log.module, log.module),
                ACTION_LABELS.get(log.action, log.action),
                STATUS_LABELS.get(log.status, log.status),
                log.device_name,
                log.serial_number,
                username_by_log.get(log.id),
                filial_by_log.get(log.id),
                imobilizado_by_log.get(log.id),
                log.performed_by,
                log.absolute_request_uid,
                log.error_message,
            ]
        )

    return Response(
        buffer.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": "attachment; filename=sami_registro.csv"},
    )
