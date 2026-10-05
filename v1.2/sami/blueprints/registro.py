import csv
import io
from datetime import datetime, timedelta

from flask import Blueprint, Response, render_template, request
from flask_login import login_required

from sami.catalog import MODULE_LABELS
from sami.emc_lookup import branch_names, build_emc_info_by_serial, get_emc_info_for_serial
from sami.models import AuditLog, Device, SoftwareRule, SoftwareRuleLog, User
from sami.table_filters import apply_filters, choice_options, read_filters_from_args
from sami.timezone import brasilia_day_start_utc, format_brasilia

bp = Blueprint("registro", __name__, url_prefix="/registro")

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
# Colunas com valores conhecidos: filtro por caixas de marcar em vez de texto.
CHOICE_COLUMNS = ("filial", "module", "action", "status", "performed_by")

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
    """Datas do filtro são dias no horário de Brasília; `created_at` é UTC no banco."""
    if date_from:
        try:
            start = brasilia_day_start_utc(datetime.strptime(date_from, "%Y-%m-%d").date())
            logs = [log for log in logs if log.created_at >= start]
        except ValueError:
            pass
    if date_to:
        try:
            end_day = datetime.strptime(date_to, "%Y-%m-%d").date() + timedelta(days=1)
            end = brasilia_day_start_utc(end_day)
            logs = [log for log in logs if log.created_at < end]
        except ValueError:
            pass
    return logs


def _filtered_logs():
    """Busca + filtra o log, usado tanto pela tela quanto pela exportação CSV.

    Retorna (logs_filtrados, total_count, username_by_log, filial_by_log,
    imobilizado_by_log, filters, date_from, date_to, filter_options).
    """
    logs = AuditLog.query.order_by(AuditLog.created_at.desc()).limit(MAX_ROWS).all()
    total_count = len(logs)

    username_by_log, filial_by_log, imobilizado_by_log = _enrich(logs)

    filters = read_filters_from_args(FILTER_COLUMNS, CHOICE_COLUMNS)
    date_from = request.args.get("date_from", "").strip()
    date_to = request.args.get("date_to", "").strip()

    # Opções: tudo que é conhecido (catálogo, usuários, filiais cadastradas) + o que já
    # aparece no log, para não esconder valores antigos (ex.: usuário removido).
    filter_options = {
        "filial": choice_options([*branch_names(), *filial_by_log.values()], none_label="Sem filial mapeada"),
        "module": choice_options([*MODULE_LABELS, *(log.module for log in logs)], MODULE_LABELS),
        "action": choice_options(ACTION_LABELS, ACTION_LABELS),
        "status": choice_options(STATUS_LABELS, STATUS_LABELS),
        "performed_by": choice_options(
            [*(u.username for u in User.query.all()), *(log.performed_by for log in logs)]
        ),
    }

    # Colunas de opção comparam o valor bruto gravado no log (ex.: "modulo1",
    # "freeze"), que é o `value` das caixas de marcar; o rótulo é só exibição.
    getters = {
        "device_name": lambda log: log.device_name,
        "serial_number": lambda log: log.serial_number,
        "current_username": lambda log: username_by_log.get(log.id),
        "filial": lambda log: filial_by_log.get(log.id),
        "imobilizado": lambda log: imobilizado_by_log.get(log.id),
        "module": lambda log: log.module,
        "action": lambda log: log.action,
        "status": lambda log: log.status,
        "performed_by": lambda log: log.performed_by,
    }
    logs = apply_filters(logs, filters, getters)
    logs = _apply_date_filters(logs, date_from, date_to)

    return (
        logs,
        total_count,
        username_by_log,
        filial_by_log,
        imobilizado_by_log,
        filters,
        date_from,
        date_to,
        filter_options,
    )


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
        filter_options,
    ) = _filtered_logs()

    return render_template(
        "registro.html",
        logs=logs,
        total_count=total_count,
        username_by_log=username_by_log,
        filial_by_log=filial_by_log,
        imobilizado_by_log=imobilizado_by_log,
        filters=filters,
        filter_options=filter_options,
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
    logs, _total, username_by_log, filial_by_log, imobilizado_by_log, *_ = _filtered_logs()

    buffer = io.StringIO()
    writer = csv.writer(buffer, delimiter=";")
    writer.writerow(
        [
            "data_hora_brasilia",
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
                format_brasilia(log.created_at, "%Y-%m-%d %H:%M:%S"),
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


# ---------------------------------------------------------------------------
# Listas de softwares (Módulo 6): log separado, em /registro/softwares.
# ---------------------------------------------------------------------------

SOFTWARE_ACTION_LABELS = {SoftwareRuleLog.ACTION_ADD: "Adicionado", SoftwareRuleLog.ACTION_REMOVE: "Removido"}
SOFTWARE_LIST_LABELS = {SoftwareRule.BLACKLIST: "Blacklist", SoftwareRule.WHITELIST: "Whitelist"}
SOFTWARE_ORIGIN_LABELS = {
    SoftwareRuleLog.ORIGIN_MODULO6: MODULE_LABELS.get("modulo6", "Módulo 6"),
    SoftwareRuleLog.ORIGIN_SETTINGS: "Configurações",
}
SOFTWARE_FILTER_COLUMNS = ["name", "list_type", "action", "origin", "performed_by"]
SOFTWARE_CHOICE_COLUMNS = ("list_type", "action", "origin", "performed_by")


def _filtered_software_logs():
    logs = SoftwareRuleLog.query.order_by(SoftwareRuleLog.created_at.desc()).limit(MAX_ROWS).all()
    total_count = len(logs)

    filters = read_filters_from_args(SOFTWARE_FILTER_COLUMNS, SOFTWARE_CHOICE_COLUMNS)
    date_from = request.args.get("date_from", "").strip()
    date_to = request.args.get("date_to", "").strip()
    filter_options = {
        "list_type": choice_options(SOFTWARE_LIST_LABELS, SOFTWARE_LIST_LABELS),
        "action": choice_options(SOFTWARE_ACTION_LABELS, SOFTWARE_ACTION_LABELS),
        "origin": choice_options(SOFTWARE_ORIGIN_LABELS, SOFTWARE_ORIGIN_LABELS),
        "performed_by": choice_options(
            [*(u.username for u in User.query.all()), *(log.performed_by for log in logs)]
        ),
    }
    getters = {col: (lambda log, col=col: getattr(log, col)) for col in SOFTWARE_FILTER_COLUMNS}
    logs = apply_filters(logs, filters, getters)
    logs = _apply_date_filters(logs, date_from, date_to)
    return logs, total_count, filters, date_from, date_to, filter_options


@bp.route("/softwares")
@login_required
def softwares():
    logs, total_count, filters, date_from, date_to, filter_options = _filtered_software_logs()
    return render_template(
        "registro_softwares.html",
        logs=logs,
        total_count=total_count,
        filters=filters,
        filter_options=filter_options,
        date_from=date_from,
        date_to=date_to,
        action_labels=SOFTWARE_ACTION_LABELS,
        list_labels=SOFTWARE_LIST_LABELS,
        origin_labels=SOFTWARE_ORIGIN_LABELS,
        max_rows=MAX_ROWS,
    )


@bp.route("/softwares/exportar.csv")
@login_required
def exportar_softwares_csv():
    logs, *_ = _filtered_software_logs()

    buffer = io.StringIO()
    writer = csv.writer(buffer, delimiter=";")
    writer.writerow(["data_hora_brasilia", "acao", "lista", "software", "origem", "performed_by"])
    for log in logs:
        writer.writerow(
            [
                format_brasilia(log.created_at, "%Y-%m-%d %H:%M:%S"),
                SOFTWARE_ACTION_LABELS.get(log.action, log.action),
                SOFTWARE_LIST_LABELS.get(log.list_type, log.list_type),
                log.name,
                SOFTWARE_ORIGIN_LABELS.get(log.origin, log.origin),
                log.performed_by,
            ]
        )

    return Response(
        buffer.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": "attachment; filename=sami_registro_listas_softwares.csv"},
    )
