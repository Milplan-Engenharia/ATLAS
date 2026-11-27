import csv
import io
from datetime import datetime, timedelta

from flask import Blueprint, Response, abort, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required

from atlas.block_actions import freeze_devices, latest_success_by_device, remove_freeze
from atlas.catalog import MODULE_LABELS
from atlas.emc_lookup import (
    branch_names,
    build_emc_columns_by_device,
    build_emc_info_by_serial,
    get_emc_info_for_serial,
)
from atlas.extensions import db
from atlas.models import (
    AuditLog,
    Device,
    LicenseLog,
    SoftwareLicense,
    SoftwareRule,
    SoftwareRuleLog,
    UnlockRequestLog,
    User,
)
from atlas.software_rules import LIST_LABELS, add_rule, normalize_name, remove_rule, rule_conflict
from atlas.table_filters import apply_filters, choice_options, read_filters_from_args
from atlas.timezone import brasilia_day_start_utc, format_brasilia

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
# ver README). Sem isso, uma instância antiga do ATLAS carregaria o histórico inteiro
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


# ---------------------------------------------------------------------------
# Desfazer (só administradores): executa a ação inversa e grava um registro NOVO
# apontando para o original (`reverts_log_id`) — o registro original nunca é apagado.
# Só a ação mais recente de cada alvo (máquina / software) pode ser desfeita: desfazer
# uma ação antiga passaria por cima do que foi feito depois.
# ---------------------------------------------------------------------------


def _undo_markers(log_model, logs):
    """Marcações da tabela: ({id do registro desfeito: data em que foi desfeito},
    {id do registro que desfaz: data do registro original})."""
    ids = [log.id for log in logs]
    undone_at = {}
    for row in log_model.query.filter(log_model.reverts_log_id.in_(ids)).all():
        # AuditLog tem status (o desfazer pode ter falhado no Absolute); SoftwareRuleLog não.
        if getattr(row, "status", "success") == "success":
            undone_at.setdefault(row.reverts_log_id, row.created_at)
    original_ids = {log.reverts_log_id for log in logs if log.reverts_log_id}
    originals = log_model.query.filter(log_model.id.in_(original_ids)).all() if original_ids else []
    original_at = {o.id: o.created_at for o in originals}
    reverts_at = {log.id: original_at.get(log.reverts_log_id) for log in logs if log.reverts_log_id}
    return undone_at, reverts_at


def _back_url(default_endpoint: str) -> str:
    """Volta para a tela do Registro com os mesmos filtros (só caminhos do próprio Registro)."""
    back = request.form.get("voltar", "")
    if back.startswith("/registro") and "//" not in back:
        return back
    return url_for(default_endpoint)


def _admin_denied(back_url: str):
    if current_user.is_admin:
        return None
    flash("Só administradores do ATLAS podem desfazer ações.", "danger")
    return redirect(back_url)


def _audit_undo_problem(log) -> str | None:
    if log is None:
        return "registro não encontrado"
    if log.status != "success":
        return "a ação deste registro falhou, não há o que desfazer"
    latest = latest_success_by_device([log.device_uid]).get(log.device_uid)
    if latest is None or latest.id != log.id:
        return "há uma ação mais recente para esta máquina; só a última pode ser desfeita"
    return None


def _latest_software_log_by_name() -> dict:
    """Última alteração de cada software (pelo nome normalizado, em qualquer lista)."""
    logs = SoftwareRuleLog.query.order_by(SoftwareRuleLog.created_at.desc(), SoftwareRuleLog.id.desc()).all()
    latest = {}
    for log in logs:
        latest.setdefault(normalize_name(log.name), log)
    return latest


def _software_undo_problem(log) -> str | None:
    if log is None:
        return "registro não encontrado"
    latest = _latest_software_log_by_name().get(normalize_name(log.name))
    if latest is None or latest.id != log.id:
        return "há uma alteração mais recente para este software; só a última pode ser desfeita"
    return None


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

    undone_at, reverts_at = _undo_markers(AuditLog, logs)
    undoable_ids = set()
    if current_user.is_admin and logs:
        latest = latest_success_by_device({log.device_uid for log in logs})
        undoable_ids = {log.id for log in latest.values()}

    return render_template(
        "registro.html",
        undone_at=undone_at,
        reverts_at=reverts_at,
        undoable_ids=undoable_ids,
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
            "registro_id",
            "desfaz_registro_id",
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
                log.id,
                log.reverts_log_id,
            ]
        )

    return Response(
        buffer.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": "attachment; filename=atlas_registro.csv"},
    )


@bp.route("/<int:log_id>/desfazer/confirmar", methods=["POST"])
@login_required
def confirmar_desfazer(log_id):
    """Desfazer um bloqueio/desbloqueio também passa pela tela de confirmação
    obrigatória (regra do ATLAS: nenhuma máquina muda de estado sem confirmação)."""
    back_url = _back_url("registro.index")
    denied = _admin_denied(back_url)
    if denied:
        return denied

    log = db.session.get(AuditLog, log_id)
    problem = _audit_undo_problem(log)
    device = db.session.get(Device, log.device_uid) if log else None
    if not problem and device is None:
        problem = "a máquina não está mais no cache do Absolute"
    if problem:
        flash(f"Não foi possível desfazer: {problem}.", "warning")
        return redirect(back_url)

    filial_by_device, imobilizado_by_device = build_emc_columns_by_device([device])
    undo_freeze = log.action == "freeze"
    return render_template(
        "confirmar_acao.html",
        acao="desbloqueio" if undo_freeze else "bloqueio",
        aviso=(
            f"Desfazendo o {ACTION_LABELS.get(log.action, log.action).lower()} feito por {log.performed_by} "
            f"em {format_brasilia(log.created_at, '%d/%m/%Y %H:%M')} ({MODULE_LABELS.get(log.module, log.module)}). "
            "O registro original é mantido e um novo registro será gravado."
        ),
        devices=[device],
        filial_by_device=filial_by_device,
        imobilizado_by_device=imobilizado_by_device,
        mostrar_mensagem=not undo_freeze,
        form_action=url_for("registro.desfazer", log_id=log.id),
        voltar_url=back_url,
        hidden_fields={"voltar": back_url},
    )


@bp.route("/<int:log_id>/desfazer", methods=["POST"])
@login_required
def desfazer(log_id):
    back_url = _back_url("registro.index")
    denied = _admin_denied(back_url)
    if denied:
        return denied

    log = db.session.get(AuditLog, log_id)
    problem = _audit_undo_problem(log)
    if problem:
        flash(f"Não foi possível desfazer: {problem}.", "warning")
        return redirect(back_url)

    # Mesmo módulo do registro original, para a "Última ação" do módulo refletir o desfazer.
    if log.action == "freeze":
        success, notice = remove_freeze(log.module, [log.device_uid], current_user.username, reverts_log_id=log.id)
    else:
        message = request.form.get("message", "").strip()
        success, notice = freeze_devices(
            log.module, [log.device_uid], message, current_user.username, reverts_log_id=log.id
        )
    flash(f"Desfazer: {notice}", "success" if success else "danger")
    return redirect(back_url)


# ---------------------------------------------------------------------------
# Listas de softwares (Módulo 6): log separado, em /registro/softwares.
# ---------------------------------------------------------------------------

SOFTWARE_ACTION_LABELS = {SoftwareRuleLog.ACTION_ADD: "Adicionado", SoftwareRuleLog.ACTION_REMOVE: "Removido"}
SOFTWARE_LIST_LABELS = {SoftwareRule.BLACKLIST: "Blacklist", SoftwareRule.WHITELIST: "Whitelist"}
SOFTWARE_ORIGIN_LABELS = {
    SoftwareRuleLog.ORIGIN_MODULO6: MODULE_LABELS.get("modulo6", "Módulo 6"),
    SoftwareRuleLog.ORIGIN_SETTINGS: "Configurações",
    SoftwareRuleLog.ORIGIN_REGISTRO: "Registro (desfazer)",
    SoftwareRuleLog.ORIGIN_IMPORT: "Importação (arquivo)",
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
    undone_at, reverts_at = _undo_markers(SoftwareRuleLog, logs)
    undoable_ids = set()
    if current_user.is_admin and logs:
        undoable_ids = {log.id for log in _latest_software_log_by_name().values()}
    return render_template(
        "registro_softwares.html",
        undone_at=undone_at,
        reverts_at=reverts_at,
        undoable_ids=undoable_ids,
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


@bp.route("/softwares/<int:log_id>/desfazer", methods=["POST"])
@login_required
def desfazer_software(log_id):
    back_url = _back_url("registro.softwares")
    denied = _admin_denied(back_url)
    if denied:
        return denied

    log = db.session.get(SoftwareRuleLog, log_id)
    problem = _software_undo_problem(log)
    if problem:
        flash(f"Não foi possível desfazer: {problem}.", "warning")
        return redirect(back_url)

    label = LIST_LABELS.get(log.list_type, log.list_type)
    origin = SoftwareRuleLog.ORIGIN_REGISTRO
    if log.action == SoftwareRuleLog.ACTION_ADD:
        rule = next(
            (
                r
                for r in SoftwareRule.query.filter_by(list_type=log.list_type).all()
                if normalize_name(r.name) == normalize_name(log.name)
            ),
            None,
        )
        if rule is None:
            flash(f"Não foi possível desfazer: \"{log.name}\" já não está na {label}.", "warning")
            return redirect(back_url)
        remove_rule(rule, current_user.username, origin, reverts_log_id=log.id)
        notice = f"\"{log.name}\" removido da {label}."
    else:
        conflict = rule_conflict(log.list_type, log.name, SoftwareRule.query.all())
        if conflict:
            flash(f"Não foi possível desfazer: \"{log.name}\" {conflict}.", "warning")
            return redirect(back_url)
        add_rule(log.list_type, log.name, current_user.username, origin, reverts_log_id=log.id)
        notice = f"\"{log.name}\" adicionado de volta à {label}."

    db.session.commit()
    flash(f"Desfazer: {notice}", "success")
    return redirect(back_url)


@bp.route("/softwares/exportar.csv")
@login_required
def exportar_softwares_csv():
    logs, *_ = _filtered_software_logs()

    buffer = io.StringIO()
    writer = csv.writer(buffer, delimiter=";")
    writer.writerow(
        ["data_hora_brasilia", "acao", "lista", "software", "origem", "performed_by", "registro_id", "desfaz_registro_id"]
    )
    for log in logs:
        writer.writerow(
            [
                format_brasilia(log.created_at, "%Y-%m-%d %H:%M:%S"),
                SOFTWARE_ACTION_LABELS.get(log.action, log.action),
                SOFTWARE_LIST_LABELS.get(log.list_type, log.list_type),
                log.name,
                SOFTWARE_ORIGIN_LABELS.get(log.origin, log.origin),
                log.performed_by,
                log.id,
                log.reverts_log_id,
            ]
        )

    return Response(
        buffer.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": "attachment; filename=atlas_registro_listas_softwares.csv"},
    )


# ---------------------------------------------------------------------------
# Solicitações de desbloqueio (formulário das filiais): log separado, em /registro/solicitacoes.
# ---------------------------------------------------------------------------

REQUEST_FILTER_COLUMNS = ["event", "patrimonio", "serie", "device_name", "submitted_by", "performed_by"]
REQUEST_CHOICE_COLUMNS = ("event",)


def _filtered_request_logs():
    logs = UnlockRequestLog.query.order_by(UnlockRequestLog.created_at.desc(), UnlockRequestLog.id.desc()).limit(MAX_ROWS).all()
    total_count = len(logs)
    filters = read_filters_from_args(REQUEST_FILTER_COLUMNS, REQUEST_CHOICE_COLUMNS)
    date_from = request.args.get("date_from", "").strip()
    date_to = request.args.get("date_to", "").strip()
    filter_options = {"event": choice_options(UnlockRequestLog.EVENT_LABELS, UnlockRequestLog.EVENT_LABELS)}
    getters = {col: (lambda log, col=col: getattr(log, col)) for col in REQUEST_FILTER_COLUMNS}
    logs = apply_filters(logs, filters, getters)
    logs = _apply_date_filters(logs, date_from, date_to)
    return logs, total_count, filters, date_from, date_to, filter_options


@bp.route("/solicitacoes")
@login_required
def solicitacoes():
    logs, total_count, filters, date_from, date_to, filter_options = _filtered_request_logs()
    return render_template(
        "registro_solicitacoes.html",
        logs=logs,
        total_count=total_count,
        filters=filters,
        filter_options=filter_options,
        date_from=date_from,
        date_to=date_to,
        event_labels=UnlockRequestLog.EVENT_LABELS,
        max_rows=MAX_ROWS,
    )


@bp.route("/solicitacoes/exportar.csv")
@login_required
def exportar_solicitacoes_csv():
    logs, *_ = _filtered_request_logs()

    buffer = io.StringIO()
    writer = csv.writer(buffer, delimiter=";")
    writer.writerow(
        ["data_hora_brasilia", "evento", "solicitacao", "patrimonio", "numero_serie", "maquina", "enviada_por",
         "responsavel", "detalhes"]
    )
    for log in logs:
        writer.writerow(
            [
                format_brasilia(log.created_at, "%Y-%m-%d %H:%M:%S"),
                UnlockRequestLog.EVENT_LABELS.get(log.event, log.event),
                log.request_id,
                log.patrimonio,
                log.serie,
                log.device_name,
                log.submitted_by,
                log.performed_by,
                log.details,
            ]
        )

    return Response(
        buffer.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": "attachment; filename=atlas_registro_solicitacoes.csv"},
    )


# ---------------------------------------------------------------------------
# Licenças de software (Softwares > Contratados): chaves exibidas e alterações no ATLAS,
# em /registro/licencas.
# ---------------------------------------------------------------------------

LICENSE_FILTER_COLUMNS = ["action", "codigo", "descricao", "performed_by"]
LICENSE_CHOICE_COLUMNS = ("action", "performed_by")


def _filtered_license_logs():
    logs = LicenseLog.query.order_by(LicenseLog.created_at.desc(), LicenseLog.id.desc()).limit(MAX_ROWS).all()
    total_count = len(logs)
    filters = read_filters_from_args(LICENSE_FILTER_COLUMNS, LICENSE_CHOICE_COLUMNS)
    date_from = request.args.get("date_from", "").strip()
    date_to = request.args.get("date_to", "").strip()
    filter_options = {
        "action": choice_options(LicenseLog.ACTION_LABELS, LicenseLog.ACTION_LABELS),
        "performed_by": choice_options([*(u.username for u in User.query.all()), *(log.performed_by for log in logs)]),
    }
    getters = {col: (lambda log, col=col: getattr(log, col)) for col in LICENSE_FILTER_COLUMNS}
    logs = apply_filters(logs, filters, getters)
    logs = _apply_date_filters(logs, date_from, date_to)
    return logs, total_count, filters, date_from, date_to, filter_options


@bp.route("/licencas")
@login_required
def licencas():
    logs, total_count, filters, date_from, date_to, filter_options = _filtered_license_logs()
    return render_template(
        "registro_licencas.html",
        logs=logs,
        total_count=total_count,
        filters=filters,
        filter_options=filter_options,
        date_from=date_from,
        date_to=date_to,
        action_labels=LicenseLog.ACTION_LABELS,
        origin_labels=SoftwareLicense.ORIGIN_LABELS,
        max_rows=MAX_ROWS,
    )


@bp.route("/licencas/exportar.csv")
@login_required
def exportar_licencas_csv():
    logs, *_ = _filtered_license_logs()

    buffer = io.StringIO()
    writer = csv.writer(buffer, delimiter=";")
    writer.writerow(["data_hora_brasilia", "acao", "codigo", "software", "origem", "detalhes", "performed_by"])
    for log in logs:
        writer.writerow(
            [
                format_brasilia(log.created_at, "%Y-%m-%d %H:%M:%S"),
                LicenseLog.ACTION_LABELS.get(log.action, log.action),
                log.codigo,
                log.descricao,
                SoftwareLicense.ORIGIN_LABELS.get(log.origin, log.origin or ""),
                log.detail,
                log.performed_by,
            ]
        )

    return Response(
        buffer.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": "attachment; filename=atlas_registro_licencas.csv"},
    )



# ---------------------------------------------------------------------------
# Novidades (patch notes): gerado, editado, publicado, aviso enviado/falhou — /registro/novidades.
# ---------------------------------------------------------------------------

NOVIDADES_FILTER_COLUMNS = ["action", "status", "detail", "performed_by"]
NOVIDADES_CHOICE_COLUMNS = ("action", "status", "performed_by")


def _filtered_novidades_logs():
    from atlas.models import PatchNoteLog

    logs = PatchNoteLog.query.order_by(PatchNoteLog.created_at.desc(), PatchNoteLog.id.desc()).limit(MAX_ROWS).all()
    total_count = len(logs)
    filters = read_filters_from_args(NOVIDADES_FILTER_COLUMNS, NOVIDADES_CHOICE_COLUMNS)
    date_from = request.args.get("date_from", "").strip()
    date_to = request.args.get("date_to", "").strip()
    filter_options = {
        "action": choice_options(PatchNoteLog.ACTION_LABELS, PatchNoteLog.ACTION_LABELS),
        "status": choice_options({"ok": "OK", "erro": "Erro"}, {"ok": "OK", "erro": "Erro"}),
        "performed_by": choice_options([log.performed_by for log in logs]),
    }
    getters = {col: (lambda log, col=col: getattr(log, col)) for col in NOVIDADES_FILTER_COLUMNS}
    logs = apply_filters(logs, filters, getters)
    logs = _apply_date_filters(logs, date_from, date_to)
    return logs, total_count, filters, date_from, date_to, filter_options


@bp.route("/novidades")
@login_required
def novidades():
    from atlas.patch_notes import enabled as novidades_ativas

    if not novidades_ativas():
        abort(404)
    from atlas.models import PatchNoteEdition, PatchNoteLog

    logs, total_count, filters, date_from, date_to, filter_options = _filtered_novidades_logs()
    ids = {log.edition_id for log in logs if log.edition_id}
    titles = {e.id: e.title for e in PatchNoteEdition.query.filter(PatchNoteEdition.id.in_(ids)).all()} if ids else {}
    return render_template(
        "registro_novidades.html",
        logs=logs,
        titles=titles,
        total_count=total_count,
        filters=filters,
        filter_options=filter_options,
        date_from=date_from,
        date_to=date_to,
        action_labels=PatchNoteLog.ACTION_LABELS,
        max_rows=MAX_ROWS,
    )


@bp.route("/novidades/exportar.csv")
@login_required
def exportar_novidades_csv():
    from atlas.patch_notes import enabled as novidades_ativas

    if not novidades_ativas():
        abort(404)
    from atlas.models import PatchNoteLog

    logs, *_ = _filtered_novidades_logs()
    buffer = io.StringIO()
    writer = csv.writer(buffer, delimiter=";")
    writer.writerow(["data_hora_brasilia", "acao", "edicao", "status", "detalhes", "performed_by"])
    for log in logs:
        writer.writerow([
            format_brasilia(log.created_at, "%Y-%m-%d %H:%M:%S"),
            PatchNoteLog.ACTION_LABELS.get(log.action, log.action),
            log.edition_id or "",
            log.status,
            log.detail or "",
            log.performed_by,
        ])
    return Response(buffer.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": "attachment; filename=atlas_registro_novidades.csv"})
