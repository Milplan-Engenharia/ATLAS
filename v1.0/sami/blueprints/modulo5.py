"""Módulo 5 — Envio à Obra.

Máquinas recém-despachadas pela sede às filiais (mapas de movimentação da logística,
tabela `dispatch_items`) ficam bloqueadas até a TI da sede liberar. A tela abre num
calendário com a quantidade de patrimônios despachados por dia (data de modificação do
mapa); escolhido o dia, lista as máquinas correspondentes no Absolute para seleção,
com a mesma confirmação explícita, audit_log e colunas/regras do Módulo 1 (só agente
ativo; Filial/Patrimônio pela EMC).

Cruzamento despacho -> Absolute: `dispatch_items.numero_serie` (últimos 8 dígitos do
`serie` da EMC, achado pelo patrimônio) contra o número de série do Absolute com a mesma
normalização (`emc_lookup.normalize_serial_key`).
"""
import calendar
import csv
import io
from datetime import date, datetime, timedelta

from flask import Blueprint, Response, current_app, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required
from sqlalchemy import func

from sami.block_actions import (
    LAST_ACTION_LABELS,
    freeze_devices,
    last_action_label,
    latest_audit_by_device,
    remove_freeze,
)
from sami.emc_lookup import branch_names, build_emc_columns_by_device, normalize_serial_key
from sami.extensions import db
from sami.models import AbsoluteCredential, Device, DispatchItem, SyncState
from sami.sync_ui import flash_sync_wait, run_sync_all, run_sync_despachos, sync_blocked_until
from sami.table_filters import apply_filters, choice_options, read_filters_from_args
from sami.timezone import today_brasilia

bp = Blueprint("modulo5", __name__, url_prefix="/modulo5")

MODULE_ID = "modulo5"

# Mesmas colunas/filtros do Módulo 1.
FILTER_COLUMNS = [
    "device_name",
    "serial_number",
    "current_username",
    "filial",
    "imobilizado",
    "last_action",
]
CHOICE_COLUMNS = ("filial", "last_action")

MONTH_NAMES = [
    "Janeiro", "Fevereiro", "Março", "Abril", "Maio", "Junho",
    "Julho", "Agosto", "Setembro", "Outubro", "Novembro", "Dezembro",
]
WEEKDAY_NAMES = ["Dom", "Seg", "Ter", "Qua", "Qui", "Sex", "Sáb"]

REASON_NOT_IN_EMC = "Patrimônio não existe na EMC"
REASON_NOT_IN_ABSOLUTE = "Sem máquina com agente ativo no Absolute"


def _parse_date(value: str | None) -> date | None:
    try:
        return datetime.strptime(value or "", "%Y-%m-%d").date()
    except ValueError:
        return None


def _parse_month(value: str | None) -> date | None:
    try:
        return datetime.strptime(value or "", "%Y-%m").date()
    except ValueError:
        return None


def _index_url(selected: date | None = None) -> str:
    return url_for("modulo5.index", data=selected.isoformat()) if selected else url_for("modulo5.index")


def _selected_date_from_form() -> date | None:
    return _parse_date(request.form.get("data"))


def _day_expr():
    # SQLite: date(data_modificacao) -> "AAAA-MM-DD" (hora local do arquivo do mapa).
    return func.date(DispatchItem.data_modificacao)


def _counts_by_day(first: date, last: date) -> dict[str, int]:
    day = _day_expr()
    rows = (
        db.session.query(day, func.count(func.distinct(DispatchItem.patrimonio)))
        .filter(day >= first.isoformat(), day <= last.isoformat())
        .group_by(day)
        .all()
    )
    return {d: n for d, n in rows}


def _build_calendar(month: date) -> dict:
    weeks = calendar.Calendar(firstweekday=6).monthdatescalendar(month.year, month.month)
    counts = _counts_by_day(weeks[0][0], weeks[-1][-1])
    prev_month = (month.replace(day=1) - timedelta(days=1)).replace(day=1)
    next_month = (month.replace(day=28) + timedelta(days=4)).replace(day=1)
    return {
        "title": f"{MONTH_NAMES[month.month - 1]} de {month.year}",
        "weeks": weeks,
        "counts": counts,
        "month": month.month,
        "prev": prev_month.strftime("%Y-%m"),
        "next": next_month.strftime("%Y-%m"),
        "month_total": sum(n for d, n in counts.items() if d[:7] == month.strftime("%Y-%m")),
    }


def _latest_dispatch_date() -> date | None:
    latest = db.session.query(func.max(DispatchItem.data_modificacao)).scalar()
    return latest.date() if latest else None


def _dispatch_items_on(day: date) -> list[DispatchItem]:
    return (
        DispatchItem.query.filter(_day_expr() == day.isoformat())
        .order_by(DispatchItem.arquivo, DispatchItem.linha)
        .all()
    )


def _devices_for_day(day: date):
    """(devices, mapa_by_device, unmatched) do dia.

    devices: máquinas ativas no Absolute cujo número de série bate com um patrimônio
    despachado no dia. unmatched: patrimônios do dia sem máquina listável, com o motivo.
    """
    items = _dispatch_items_on(day)
    items_by_key = {}
    for item in items:
        if item.numero_serie:
            items_by_key.setdefault(item.numero_serie, item)

    devices = []
    mapa_by_device = {}
    matched_keys = set()
    for d in Device.active_query().order_by(Device.device_name.asc()).all():
        key = normalize_serial_key(d.serial_number)
        if key and key in items_by_key:
            devices.append(d)
            mapa_by_device[d.device_uid] = items_by_key[key].arquivo
            matched_keys.add(key)

    unmatched, seen = [], set()
    for item in items:
        if item.numero_serie in matched_keys or item.patrimonio in seen:
            continue
        seen.add(item.patrimonio)
        reason = REASON_NOT_IN_EMC if item.status == DispatchItem.STATUS_ERRO else REASON_NOT_IN_ABSOLUTE
        unmatched.append((item, reason))
    return devices, mapa_by_device, unmatched


@bp.route("/")
@login_required
def index():
    absolute_cred = db.session.get(AbsoluteCredential, 1)
    sync_state = SyncState.query.filter_by(source="absolute").first()
    despachos_state = SyncState.query.filter_by(source="despachos").first()

    selected = _parse_date(request.args.get("data"))
    month = _parse_month(request.args.get("mes")) or (
        selected or _latest_dispatch_date() or today_brasilia()
    ).replace(day=1)
    cal = _build_calendar(month)

    context = {
        "cal": cal,
        "selected": selected,
        "today": today_brasilia(),
        "weekday_names": WEEKDAY_NAMES,
        "absolute_configured": bool(absolute_cred and absolute_cred.is_configured()),
        "sync_state": sync_state,
        "despachos_state": despachos_state,
        "next_sync_at": sync_blocked_until(),
        "min_sync_minutes": current_app.config["MIN_SYNC_INTERVAL_MINUTES"],
    }
    if selected is None:
        return render_template("modulo5.html", **context)

    devices, mapa_by_device, unmatched = _devices_for_day(selected)
    total_count = len(devices)
    latest_audit = latest_audit_by_device(MODULE_ID)
    filial_by_device, imobilizado_by_device = build_emc_columns_by_device(devices)
    last_action_by_device = {uid: last_action_label(audit) for uid, audit in latest_audit.items()}

    filters = read_filters_from_args(FILTER_COLUMNS, CHOICE_COLUMNS)
    filter_options = {
        "filial": choice_options([*branch_names(), *filial_by_device.values()], none_label="Sem filial mapeada"),
        "last_action": choice_options(LAST_ACTION_LABELS, none_label="Nenhuma ação"),
    }
    getters = {
        "device_name": lambda d: d.device_name,
        "serial_number": lambda d: d.serial_number,
        "current_username": lambda d: d.current_username,
        "filial": lambda d: filial_by_device.get(d.device_uid),
        "imobilizado": lambda d: imobilizado_by_device.get(d.device_uid),
        "last_action": lambda d: last_action_by_device.get(d.device_uid),
    }
    devices = apply_filters(devices, filters, getters)

    return render_template(
        "modulo5.html",
        **context,
        devices=devices,
        total_count=total_count,
        unmatched=unmatched,
        mapa_by_device=mapa_by_device,
        filters=filters,
        filter_options=filter_options,
        latest_audit=latest_audit,
        last_action_by_device=last_action_by_device,
        filial_by_device=filial_by_device,
        imobilizado_by_device=imobilizado_by_device,
    )


@bp.route("/sincronizar", methods=["POST"])
@login_required
def sincronizar():
    """Absolute + EMC (mesmo sync e intervalo mínimo dos outros módulos) + mapas."""
    selected = _selected_date_from_form()
    blocked_until = sync_blocked_until()
    if blocked_until:
        flash_sync_wait(
            blocked_until, " Os mapas podem ser reimportados a qualquer momento pelo botão \"Reimportar mapas\"."
        )
        return redirect(_index_url(selected))

    run_sync_all()
    run_sync_despachos()
    return redirect(_index_url(selected))


@bp.route("/reimportar-mapas", methods=["POST"])
@login_required
def reimportar_mapas():
    """Só relê os mapas (arquivos locais, sem API) — sem o intervalo mínimo do Absolute."""
    run_sync_despachos()
    return redirect(_index_url(_selected_date_from_form()))


def _devices_from_form():
    device_uids = request.form.getlist("device_uids")
    if not device_uids:
        flash("Selecione ao menos uma máquina.", "warning")
        return None, None

    devices = Device.query.filter(Device.device_uid.in_(device_uids)).all()
    return devices, build_emc_columns_by_device(devices)


def _confirm(acao: str, target_endpoint: str, mostrar_mensagem: bool):
    selected = _selected_date_from_form()
    devices, emc_columns = _devices_from_form()
    if devices is None:
        return redirect(_index_url(selected))
    filial_by_device, imobilizado_by_device = emc_columns

    return render_template(
        "confirmar_acao.html",
        acao=acao,
        devices=devices,
        filial_by_device=filial_by_device,
        imobilizado_by_device=imobilizado_by_device,
        mostrar_mensagem=mostrar_mensagem,
        form_action=url_for(target_endpoint),
        voltar_url=_index_url(selected),
        hidden_fields={"data": selected.isoformat()} if selected else {},
    )


@bp.route("/confirmar-bloqueio", methods=["POST"])
@login_required
def confirmar_bloqueio():
    return _confirm("bloqueio", "modulo5.bloquear", mostrar_mensagem=True)


@bp.route("/bloquear", methods=["POST"])
@login_required
def bloquear():
    selected = _selected_date_from_form()
    device_uids = request.form.getlist("device_uids")
    message = request.form.get("message", "").strip()

    if not device_uids:
        flash("Nenhuma máquina selecionada.", "warning")
        return redirect(_index_url(selected))

    success, notice = freeze_devices(MODULE_ID, device_uids, message, current_user.username)
    flash(notice, "success" if success else "danger")
    return redirect(_index_url(selected))


@bp.route("/confirmar-desbloqueio", methods=["POST"])
@login_required
def confirmar_desbloqueio():
    return _confirm("desbloqueio", "modulo5.desbloquear", mostrar_mensagem=False)


@bp.route("/desbloquear", methods=["POST"])
@login_required
def desbloquear():
    selected = _selected_date_from_form()
    device_uids = request.form.getlist("device_uids")

    if not device_uids:
        flash("Nenhuma máquina selecionada.", "warning")
        return redirect(_index_url(selected))

    success, notice = remove_freeze(MODULE_ID, device_uids, current_user.username)
    flash(notice, "success" if success else "danger")
    return redirect(_index_url(selected))


@bp.route("/exportar.csv")
@login_required
def exportar_csv():
    """Todos os patrimônios despachados no dia escolhido, com a máquina do Absolute
    correspondente (quando há) ou o motivo de não haver."""
    selected = _parse_date(request.args.get("data"))
    if selected is None:
        flash("Escolha um dia no calendário antes de exportar.", "warning")
        return redirect(_index_url())

    devices, mapa_by_device, unmatched = _devices_for_day(selected)
    filial_by_device, imobilizado_by_device = build_emc_columns_by_device(devices)

    buffer = io.StringIO()
    writer = csv.writer(buffer, delimiter=";")
    writer.writerow(
        ["data_despacho", "device_uid", "device_name", "serial_number", "current_username",
         "filial", "imobilizado", "mapa", "situacao"]
    )
    for d in devices:
        writer.writerow(
            [
                selected.isoformat(),
                d.device_uid,
                d.device_name,
                d.serial_number,
                d.current_username,
                filial_by_device.get(d.device_uid),
                imobilizado_by_device.get(d.device_uid),
                mapa_by_device.get(d.device_uid),
                "Máquina encontrada no Absolute",
            ]
        )
    for item, reason in unmatched:
        writer.writerow(
            [selected.isoformat(), "", "", item.numero_serie, "", "", item.patrimonio, item.arquivo, reason]
        )

    return Response(
        buffer.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": f"attachment; filename=sami_modulo5_envio_obra_{selected.isoformat()}.csv"},
    )
