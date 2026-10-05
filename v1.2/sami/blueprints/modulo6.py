"""Módulo 6 — Softwares.

Softwares instalados em cada máquina (Absolute, GET /v3/reporting/applications, cache
`installed_software`) conferidos contra a blacklist/whitelist cadastrada em
Configurações > Absolute > Softwares (`sami/software_rules.py`):

- blacklist: software que não deveria estar instalado — a máquina vira inconformidade;
- whitelist: software que não precisa ser exibido aqui.

Duas visões, alternadas por uma chave na tela (`?visao=`):
- "inconformidades" (padrão): uma linha por máquina com software em blacklist, com a
  mesma seleção + bloqueio/desbloqueio confirmado e audit_log dos outros módulos;
- "todos": todas as máquinas, expansíveis para ver os softwares instalados (a lista de
  cada máquina é carregada sob demanda, em `/dispositivo/<uid>`, para a página não
  carregar o inventário inteiro de uma vez).

Mesmas regras de listagem do resto do SAMI: só máquinas com agente ativo no Absolute;
Filial/Patrimônio pela EMC.
"""
import csv
import io
from dataclasses import dataclass, field
from datetime import datetime

from flask import Blueprint, Response, abort, current_app, flash, redirect, render_template, request, url_for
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
from sami.models import AbsoluteCredential, Device, InstalledSoftware, SoftwareRule, SyncState
from sami.software_rules import STATUS_BLACKLIST, STATUS_WHITELIST, SoftwareClassifier
from sami.sync_ui import flash_sync_wait, run_sync_all, run_sync_softwares, sync_blocked_until
from sami.table_filters import apply_filters, choice_options, read_filters_from_args
from sami.timezone import format_brasilia

bp = Blueprint("modulo6", __name__, url_prefix="/modulo6")

MODULE_ID = "modulo6"

VISAO_INCONFORMIDADES = "inconformidades"
VISAO_TODOS = "todos"

# Colunas filtráveis (as do Módulo 1 + software; "situacao" só na visão "todos").
FILTER_COLUMNS = [
    "device_name",
    "serial_number",
    "current_username",
    "filial",
    "imobilizado",
    "software",
    "situacao",
    "last_action",
]
CHOICE_COLUMNS = ("filial", "situacao", "last_action")

SITUACAO_INCONFORME = "Com inconformidade"
SITUACAO_OK = "Sem inconformidade"
SITUACAO_SEM_INVENTARIO = "Sem inventário de software"
SITUACAO_LABELS = (SITUACAO_INCONFORME, SITUACAO_OK, SITUACAO_SEM_INVENTARIO)


@dataclass
class DeviceSoftware:
    """Resumo dos softwares de uma máquina, já com as regras aplicadas."""

    visible: int = 0  # instalações exibidas (fora da whitelist)
    hidden: int = 0  # instalações escondidas pela whitelist
    # (nome, versão, regra) dos softwares em blacklist, sem repetição.
    blacklisted: list[tuple[str, str | None, str]] = field(default_factory=list)
    visible_names: list[str] = field(default_factory=list)
    last_scan_at: datetime | None = None

    @property
    def total(self) -> int:
        return self.visible + self.hidden

    @property
    def situacao(self) -> str:
        if self.blacklisted:
            return SITUACAO_INCONFORME
        return SITUACAO_OK if self.total else SITUACAO_SEM_INVENTARIO


def _visao() -> str:
    return VISAO_TODOS if request.args.get("visao") == VISAO_TODOS else VISAO_INCONFORMIDADES


def _summaries(devices, classifier: SoftwareClassifier) -> dict[str, DeviceSoftware]:
    uids = {d.device_uid for d in devices}
    summaries = {uid: DeviceSoftware() for uid in uids}
    seen_blacklisted: set[tuple[str, str, str | None]] = set()
    rows = db.session.query(
        InstalledSoftware.device_uid,
        InstalledSoftware.app_name,
        InstalledSoftware.app_version,
        InstalledSoftware.last_scan_at,
    ).order_by(InstalledSoftware.app_name.asc())
    for device_uid, app_name, app_version, last_scan_at in rows:
        summary = summaries.get(device_uid)
        if summary is None:
            continue  # máquina sem agente ativo (fora das listagens)
        if last_scan_at and (summary.last_scan_at is None or last_scan_at > summary.last_scan_at):
            summary.last_scan_at = last_scan_at

        result = classifier.classify(app_name)
        if result.status == STATUS_WHITELIST:
            summary.hidden += 1
            continue
        summary.visible += 1
        summary.visible_names.append(app_name)
        if result.status == STATUS_BLACKLIST and (device_uid, app_name, app_version) not in seen_blacklisted:
            seen_blacklisted.add((device_uid, app_name, app_version))
            summary.blacklisted.append((app_name, app_version, result.rule))
    return summaries


def _build_listing(visao: str):
    """Máquinas da visão escolhida + tudo que a tela/exportação precisam, com os filtros
    da querystring aplicados."""
    classifier = SoftwareClassifier()
    devices = Device.active_query().order_by(Device.device_name.asc()).all()
    summaries = _summaries(devices, classifier)
    if visao == VISAO_INCONFORMIDADES:
        devices = [d for d in devices if summaries[d.device_uid].blacklisted]
    total_count = len(devices)

    latest_audit = latest_audit_by_device(MODULE_ID)
    filial_by_device, imobilizado_by_device = build_emc_columns_by_device(devices)
    last_action_by_device = {uid: last_action_label(audit) for uid, audit in latest_audit.items()}

    filters = read_filters_from_args(FILTER_COLUMNS, CHOICE_COLUMNS)
    if visao == VISAO_INCONFORMIDADES:
        filters["situacao"] = []  # todas as linhas são inconformidade
    filter_options = {
        "filial": choice_options([*branch_names(), *filial_by_device.values()], none_label="Sem filial mapeada"),
        "situacao": [(s, s) for s in SITUACAO_LABELS],
        "last_action": choice_options(LAST_ACTION_LABELS, none_label="Nenhuma ação"),
    }

    def software_text(d):
        summary = summaries[d.device_uid]
        if visao == VISAO_INCONFORMIDADES:
            return "\n".join(name for name, _version, _rule in summary.blacklisted)
        return "\n".join(summary.visible_names)

    getters = {
        "device_name": lambda d: d.device_name,
        "serial_number": lambda d: d.serial_number,
        "current_username": lambda d: d.current_username,
        "filial": lambda d: filial_by_device.get(d.device_uid),
        "imobilizado": lambda d: imobilizado_by_device.get(d.device_uid),
        "software": software_text,
        "situacao": lambda d: summaries[d.device_uid].situacao,
        "last_action": lambda d: last_action_by_device.get(d.device_uid),
    }
    devices = apply_filters(devices, filters, getters)

    return {
        "devices": devices,
        "total_count": total_count,
        "summaries": summaries,
        "filters": filters,
        "filter_options": filter_options,
        "latest_audit": latest_audit,
        "last_action_by_device": last_action_by_device,
        "filial_by_device": filial_by_device,
        "imobilizado_by_device": imobilizado_by_device,
        "classifier": classifier,
    }


def _switch_url(visao: str) -> str:
    """Mesma tela na outra visão, mantendo os filtros comuns às duas."""
    args = {k: request.args.getlist(k) for k in request.args if k not in ("visao", "f_situacao")}
    if visao == VISAO_TODOS:
        args["visao"] = VISAO_TODOS
    return url_for("modulo6.index", **args)


@bp.route("/")
@login_required
def index():
    visao = _visao()
    absolute_cred = db.session.get(AbsoluteCredential, 1)
    sync_states = {s.source: s for s in SyncState.query.all()}
    listing = _build_listing(visao)
    summaries = listing["summaries"]

    blacklist_count = SoftwareRule.query.filter_by(list_type=SoftwareRule.BLACKLIST).count()
    whitelist_count = SoftwareRule.query.filter_by(list_type=SoftwareRule.WHITELIST).count()
    next_sync_at = sync_blocked_until()

    return render_template(
        "modulo6.html",
        visao=visao,
        **listing,
        inconformes_count=sum(1 for s in summaries.values() if s.blacklisted),
        blacklisted_installs=sum(len(s.blacklisted) for s in summaries.values()),
        blacklist_count=blacklist_count,
        whitelist_count=whitelist_count,
        switch_url_todos=_switch_url(VISAO_TODOS),
        switch_url_inconformidades=_switch_url(VISAO_INCONFORMIDADES),
        absolute_configured=bool(absolute_cred and absolute_cred.is_configured()),
        sync_state=sync_states.get("absolute"),
        emc_sync_state=sync_states.get("emc"),
        software_sync_state=sync_states.get("softwares"),
        can_sync=next_sync_at is None,
        next_sync_at=next_sync_at,
        min_sync_minutes=current_app.config["MIN_SYNC_INTERVAL_MINUTES"],
    )


def _device_softwares(device_uid: str, classifier: SoftwareClassifier):
    """[(InstalledSoftware, Classification)] da máquina, sem os da whitelist, blacklist
    primeiro; e a quantidade escondida pela whitelist."""
    items, hidden = [], 0
    rows = InstalledSoftware.query.filter_by(device_uid=device_uid).order_by(InstalledSoftware.app_name.asc())
    for row in rows:
        result = classifier.classify(row.app_name)
        if result.status == STATUS_WHITELIST:
            hidden += 1
            continue
        items.append((row, result))
    items.sort(key=lambda item: item[1].status != STATUS_BLACKLIST)
    return items, hidden


@bp.route("/dispositivo/<device_uid>")
@login_required
def dispositivo(device_uid):
    """Softwares de uma máquina (fragmento HTML da linha expandida na visão "todos")."""
    device = db.session.get(Device, device_uid)
    if device is None:
        abort(404)
    items, hidden = _device_softwares(device_uid, SoftwareClassifier())
    return render_template("_modulo6_softwares.html", device=device, items=items, hidden=hidden)


@bp.route("/sincronizar", methods=["POST"])
@login_required
def sincronizar():
    visao = request.form.get("visao")
    target = url_for("modulo6.index", visao=VISAO_TODOS) if visao == VISAO_TODOS else url_for("modulo6.index")
    blocked_until = sync_blocked_until()
    if blocked_until:
        flash_sync_wait(blocked_until)
        return redirect(target)

    # Dispositivos (Absolute) + EMC primeiro: a lista de máquinas ativas e as colunas
    # Filial/Patrimônio vêm deles; depois o inventário de softwares.
    run_sync_all()
    run_sync_softwares()
    return redirect(target)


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
        return redirect(url_for("modulo6.index"))
    filial_by_device, imobilizado_by_device = emc_columns

    return render_template(
        "confirmar_acao.html",
        acao=acao,
        devices=devices,
        filial_by_device=filial_by_device,
        imobilizado_by_device=imobilizado_by_device,
        mostrar_mensagem=mostrar_mensagem,
        form_action=url_for(target_endpoint),
        voltar_url=url_for("modulo6.index"),
    )


@bp.route("/confirmar-bloqueio", methods=["POST"])
@login_required
def confirmar_bloqueio():
    return _confirm("bloqueio", "modulo6.bloquear", mostrar_mensagem=True)


@bp.route("/bloquear", methods=["POST"])
@login_required
def bloquear():
    device_uids = request.form.getlist("device_uids")
    message = request.form.get("message", "").strip()

    if not device_uids:
        flash("Nenhuma máquina selecionada.", "warning")
        return redirect(url_for("modulo6.index"))

    success, notice = freeze_devices(MODULE_ID, device_uids, message, current_user.username)
    flash(notice, "success" if success else "danger")
    return redirect(url_for("modulo6.index"))


@bp.route("/confirmar-desbloqueio", methods=["POST"])
@login_required
def confirmar_desbloqueio():
    return _confirm("desbloqueio", "modulo6.desbloquear", mostrar_mensagem=False)


@bp.route("/desbloquear", methods=["POST"])
@login_required
def desbloquear():
    device_uids = request.form.getlist("device_uids")

    if not device_uids:
        flash("Nenhuma máquina selecionada.", "warning")
        return redirect(url_for("modulo6.index"))

    success, notice = remove_freeze(MODULE_ID, device_uids, current_user.username)
    flash(notice, "success" if success else "danger")
    return redirect(url_for("modulo6.index"))


@bp.route("/exportar.csv")
@login_required
def exportar_csv():
    """Uma linha por máquina x software, da visão e dos filtros atuais: só os softwares
    em blacklist (inconformidades) ou todos fora da whitelist (todos)."""
    visao = _visao()
    listing = _build_listing(visao)
    classifier = listing["classifier"]
    devices_by_uid = {d.device_uid: d for d in listing["devices"]}
    filial_by_device = listing["filial_by_device"]
    imobilizado_by_device = listing["imobilizado_by_device"]

    buffer = io.StringIO()
    writer = csv.writer(buffer, delimiter=";")
    writer.writerow(
        [
            "device_uid",
            "device_name",
            "serial_number",
            "current_username",
            "filial",
            "imobilizado",
            "software",
            "editor",
            "versao",
            "situacao",
            "regra_blacklist",
            "data_instalacao",
            "ultima_verificacao",
        ]
    )

    rows = InstalledSoftware.query.order_by(InstalledSoftware.app_name.asc()).all() if devices_by_uid else []
    rows.sort(key=lambda r: ((devices_by_uid.get(r.device_uid) and devices_by_uid[r.device_uid].device_name) or ""))
    for row in rows:
        d = devices_by_uid.get(row.device_uid)
        if d is None:
            continue
        result = classifier.classify(row.app_name)
        if result.status == STATUS_WHITELIST:
            continue
        if visao == VISAO_INCONFORMIDADES and result.status != STATUS_BLACKLIST:
            continue
        writer.writerow(
            [
                d.device_uid,
                d.device_name,
                d.serial_number,
                d.current_username,
                filial_by_device.get(d.device_uid),
                imobilizado_by_device.get(d.device_uid),
                row.app_name,
                row.app_publisher,
                row.app_version,
                "Blacklist" if result.status == STATUS_BLACKLIST else "",
                result.rule if result.status == STATUS_BLACKLIST else "",
                format_brasilia(row.installed_at, "%Y-%m-%d %H:%M:%S"),
                format_brasilia(row.last_scan_at, "%Y-%m-%d %H:%M:%S"),
            ]
        )

    filename = "sami_modulo6_inconformidades.csv" if visao == VISAO_INCONFORMIDADES else "sami_modulo6_softwares.csv"
    return Response(
        buffer.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": f"attachment; filename={filename}"},
    )
