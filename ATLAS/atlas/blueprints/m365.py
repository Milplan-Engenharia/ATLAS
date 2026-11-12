"""Microsoft > Movimentações de Licenças — licenças do Microsoft 365 e solicitações do widget.

Tela: indicadores do mês, solicitações pendentes (os responsáveis pelo provisionamento podem
dar o atendimento por aqui também), situação atual de cada licença, linha do tempo das
quantidades (contratadas / em uso / disponíveis) com filtros, variação mês a mês e o
histórico das solicitações. Regras e cálculos em atlas/m365.py.

Botão "Baixar widget": o pacote do ATLAS traz o Widget de Licenças compilado do mesmo commit
(pasta widget/, montada por installer/build_package.ps1); o zip é montado na hora, com o
config.json apontando para o endereço deste ATLAS — quem baixa sempre leva a última versão.
"""
import csv
import io
import json
import zipfile
from datetime import datetime, timedelta
from pathlib import Path

from flask import Blueprint, Response, abort, current_app, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required

from atlas import m365
from atlas.extensions import db
from atlas.models import M365LicenseRequest, M365RequestEvent, M365Sku
from atlas.preferencias import get_pref, set_pref
from atlas.timezone import format_brasilia, now_brasilia

bp = Blueprint("m365", __name__, url_prefix="/microsoft/licencas")

MODULE_ID = "m365"
PERIODS = {"3m": ("3 meses", 3), "6m": ("6 meses", 6), "12m": ("12 meses", 12), "tudo": ("Tudo", None)}
METRICS = {"total": "Contratadas", "consumed": "Em uso", "available": "Disponíveis"}
MAX_SERIES = 8  # cores fixas do gráfico; acima disso o analista escolhe menos licenças
HISTORY_LIMIT = 500
PREF_KEY = "m365.filtros"
WIDGET_FILES = ("WidgetLicencas.exe", "instalar.cmd", "LEIAME.md")


def widget_package() -> dict | None:
    """{"files", "version"} do widget disponível para download, ou None. Instalado: pasta
    widget/ do pacote. Desenvolvimento: ../WidgetLicencas (exe em pacote/, gerado pelo build.ps1)."""
    base = Path(current_app.root_path).parent
    packaged = base / "widget"
    if (packaged / "WidgetLicencas.exe").exists():
        version_file = packaged / "VERSION.txt"
        version = version_file.read_text(encoding="ascii").strip() if version_file.exists() else ""
        return {"files": {n: packaged / n for n in WIDGET_FILES}, "version": version or "atual"}
    dev = base.parent / "WidgetLicencas"
    exe = dev / "pacote" / "WidgetLicencas.exe"
    if exe.exists():
        files = {"WidgetLicencas.exe": exe, "instalar.cmd": dev / "instalar.cmd", "LEIAME.md": dev / "LEIAME.md"}
        return {"files": files, "version": f"dev-{datetime.fromtimestamp(exe.stat().st_mtime):%Y%m%d%H%M}"}
    return None


def _monitored_skus() -> list[M365Sku]:
    """Licenças com quantidade lida, na ordem de exibição (mais contratadas primeiro)."""
    rows = M365Sku.query.filter(M365Sku.total.isnot(None)).all()
    return sorted(rows, key=lambda s: (-(s.total or 0), s.name.lower()))


def _default_skus(skus: list[M365Sku]) -> list[str]:
    return [s.sku for s in skus if s.show == M365Sku.SHOW_ALWAYS][:MAX_SERIES]


def _read_filters(skus: list[M365Sku]) -> dict:
    """Filtros da linha do tempo/variação: querystring > último uso do analista > padrão."""
    known = {s.sku for s in skus}
    saved = get_pref(current_user.id, PREF_KEY, {}) or {}
    if "aplicar" in request.args:
        chosen = [v for v in request.args.getlist("sku") if v in known]
        filters = {
            "skus": chosen,
            "period": request.args.get("periodo") if request.args.get("periodo") in PERIODS else "12m",
            "metric": request.args.get("metrica") if request.args.get("metrica") in METRICS else "total",
        }
        set_pref(current_user.id, PREF_KEY, filters)
    elif "limpar" in request.args:
        filters = {"skus": [], "period": "12m", "metric": "total"}
        set_pref(current_user.id, PREF_KEY, None)
    else:
        filters = {
            "skus": [v for v in saved.get("skus", []) if v in known],
            "period": saved.get("period") if saved.get("period") in PERIODS else "12m",
            "metric": saved.get("metric") if saved.get("metric") in METRICS else "total",
        }
    if not filters["skus"]:
        filters["skus"] = _default_skus(skus)
    return filters


def _can_fulfill() -> bool:
    return m365.roles(current_user)[1]


@bp.route("/")
@login_required
def index():
    config = m365.get_config()
    m365.ensure_default_skus()
    skus = _monitored_skus()
    filters = _read_filters(skus)
    selected = [s for s in skus if s.sku in filters["skus"]]
    too_many = len(selected) > MAX_SERIES
    chart_skus = selected[:MAX_SERIES]

    now_local = now_brasilia().replace(second=0, microsecond=0)
    months = PERIODS[filters["period"]][1]
    start_collection = m365.collection_start()
    if months:
        start_local = datetime.combine(m365.add_months(m365.month_start(now_local.date()), -(months - 1)), datetime.min.time())
    else:
        start_local = (m365.to_brasilia(start_collection) if start_collection else now_local - timedelta(days=30)).replace(second=0, microsecond=0)
    chart = m365.timeline(chart_skus, start_local, now_local, filters["metric"])

    variation = m365.monthly_variation(selected, months or 12)
    moves = m365.movements([s.sku for s in selected], m365.brasilia_to_utc(start_local), datetime.utcnow(), limit=50)

    # Indicadores (licenças "sempre exibidas" = as que o time acompanha; gratuitas ficam de fora).
    tracked = [s for s in skus if s.show == M365Sku.SHOW_ALWAYS]
    history = m365.history_by_sku([s.sku for s in skus])
    month_start_utc = m365.brasilia_to_utc(datetime.combine(m365.month_start(now_local.date()), datetime.min.time()))
    prev_start_utc = m365.brasilia_to_utc(datetime.combine(m365.add_months(m365.month_start(now_local.date()), -1), datetime.min.time()))
    added = removed = prev_added = prev_removed = 0
    month_delta = {}
    for s in tracked:
        a, r = m365.month_changes(history.get(s.sku, []), month_start_utc, datetime.utcnow())
        pa, pr = m365.month_changes(history.get(s.sku, []), prev_start_utc, month_start_utc)
        added, removed, prev_added, prev_removed = added + a, removed + r, prev_added + pa, prev_removed + pr
    for s in skus:
        before = m365.value_at(history.get(s.sku, []), month_start_utc)
        month_delta[s.sku] = (s.total - before) if (before is not None and s.total is not None) else None
    contracted = sum(s.total or 0 for s in tracked)
    tight = [s for s in tracked if s.available is not None and s.available <= (s.alert if s.alert is not None else config.alert_default)]
    negative = [s for s in tracked if s.available is not None and s.available < 0]

    R = M365LicenseRequest
    pending = R.query.filter_by(status=R.STATUS_PENDING).order_by(R.requested_at.asc()).all()
    avg_hours, done_count = m365.average_fulfillment_hours(90)

    # Histórico das solicitações (filtros próprios, na querystring).
    h_status = request.args.get("h_status", "")
    h_sku = request.args.get("h_sku", "")
    query = R.query
    if h_status in R.STATUS_LABELS and (h_status != R.STATUS_DELETED or current_user.is_admin):
        query = query.filter(R.status == h_status)
    else:
        h_status = ""
        query = query.filter(R.status != R.STATUS_DELETED)
    if h_sku:
        query = query.filter(R.sku == h_sku)
    requests_history = query.order_by(R.requested_at.desc()).limit(HISTORY_LIMIT).all()

    return render_template(
        "m365.html",
        module_id=MODULE_ID,
        config=config,
        ready=m365.is_ready(config),
        skus=skus,
        tracked=tracked,
        month_delta=month_delta,
        filters=filters,
        periods=PERIODS,
        metrics=METRICS,
        too_many=too_many,
        max_series=MAX_SERIES,
        chart=chart,
        variation=variation,
        moves=moves,
        kpi={
            "added": added, "removed": removed, "prev_added": prev_added, "prev_removed": prev_removed,
            "contracted": contracted, "tight": tight, "negative": negative,
            "avg": m365.format_duration(avg_hours), "done_count": done_count,
            "oldest": (datetime.utcnow() - pending[0].requested_at) if pending else None,
        },
        pending=pending,
        requests_history=requests_history,
        history_limit=HISTORY_LIMIT,
        h_status=h_status,
        h_sku=h_sku,
        status_labels={k: v for k, v in R.STATUS_LABELS.items() if k != R.STATUS_DELETED or current_user.is_admin},
        names=m365.user_names(),
        can_fulfill=_can_fulfill(),
        provisioners=m365.provisioner_names(),
        collection_start=start_collection,
        now_month=now_local.date().replace(day=1),
        now_utc=datetime.utcnow,
        widget=widget_package(),
    )


@bp.route("/atualizar", methods=["POST"])
@login_required
def atualizar():
    result = m365.refresh()
    if result.error:
        flash(f"Não foi possível ler as licenças do Microsoft 365: {result.error}", "danger")
    else:
        flash(result.summary, "success")
    return redirect(url_for("m365.index"))


def _get_or_404(request_id: int) -> M365LicenseRequest:
    req = db.session.get(M365LicenseRequest, request_id)
    if req is None:
        abort(404)
    return req


@bp.route("/solicitacoes/<int:request_id>/atender", methods=["POST"])
@login_required
def atender(request_id):
    req = _get_or_404(request_id)
    if not _can_fulfill():
        flash("Só os responsáveis pelo provisionamento (Configurações > Microsoft) podem dar o atendimento.", "danger")
        return redirect(url_for("m365.index") + "#pendentes")
    try:
        m365.fulfill(req, current_user.username, request.form.get("observacao"))
    except m365.M365Error as exc:
        flash(str(exc), "warning")
    else:
        flash(f"Solicitação nº {req.id} ({req.quantity} × {req.sku_name}) marcada como atendida. O solicitante é avisado no widget.", "success")
    return redirect(url_for("m365.index") + "#pendentes")


@bp.route("/solicitacoes/<int:request_id>/cancelar", methods=["POST"])
@login_required
def cancelar(request_id):
    req = _get_or_404(request_id)
    if req.requested_by != current_user.username and not current_user.is_admin and not _can_fulfill():
        flash("Só o solicitante, um responsável pelo provisionamento ou um administrador pode cancelar.", "danger")
        return redirect(url_for("m365.index") + "#pendentes")
    try:
        m365.cancel(req, current_user.username, request.form.get("observacao"))
    except m365.M365Error as exc:
        flash(str(exc), "warning")
    else:
        flash(f"Solicitação nº {req.id} cancelada.", "success")
    return redirect(url_for("m365.index") + "#pendentes")


@bp.route("/solicitacoes/<int:request_id>/excluir", methods=["POST"])
@login_required
def excluir(request_id):
    # No portal só administradores excluem (o solicitante exclui as dele pelo widget).
    req = _get_or_404(request_id)
    if not current_user.is_admin:
        flash("Só administradores podem excluir solicitações no ATLAS.", "danger")
        return redirect(url_for("m365.index") + "#historico")
    try:
        m365.delete(req, current_user.username, request.form.get("observacao"))
    except m365.M365Error as exc:
        flash(str(exc), "warning")
    else:
        flash(f"Solicitação nº {req.id} ({req.quantity} × {req.sku_name}) excluída.", "success")
    return redirect(url_for("m365.index") + "#historico")


@bp.route("/widget.zip")
@login_required
def baixar_widget():
    package = widget_package()
    if package is None:
        flash("O Widget de Licenças não veio no pacote desta instalação do ATLAS.", "warning")
        return redirect(url_for("m365.index"))
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as z:
        for name, path in package["files"].items():
            if path.exists():
                z.write(path, name)
        config = {"atlasUrl": current_app.config["BASE_URL"].rstrip("/")}
        z.writestr("config.json", json.dumps(config, indent=2) + "\n")
    return Response(
        buffer.getvalue(),
        mimetype="application/zip",
        headers={"Content-Disposition": f"attachment; filename=WidgetLicencas-{package['version']}.zip"},
    )


@bp.route("/solicitacoes.csv")
@login_required
def exportar_solicitacoes():
    R = M365LicenseRequest
    names = m365.user_names()
    buffer = io.StringIO()
    writer = csv.writer(buffer, delimiter=";")
    writer.writerow(["Nº", "Licença", "SKU", "Quantidade", "Observação", "Solicitante", "Solicitada em", "Avisos",
                     "Situação", "Atendida por", "Atendida em", "Obs. do atendimento", "Contratadas no pedido",
                     "Contratadas no atendimento", "Cancelada por", "Cancelada em", "Excluída por", "Excluída em"])
    query = R.query if current_user.is_admin else R.query.filter(R.status != R.STATUS_DELETED)
    for r in query.order_by(R.requested_at.desc()).all():
        writer.writerow([
            r.id, r.sku_name, r.sku, r.quantity, r.reason or "", names.get(r.requested_by, r.requested_by),
            format_brasilia(r.requested_at), r.notify_count, r.status_label,
            names.get(r.done_by, r.done_by or ""), format_brasilia(r.done_at), r.done_note or "",
            "" if r.total_at_request is None else r.total_at_request, "" if r.total_at_done is None else r.total_at_done,
            names.get(r.cancelled_by, r.cancelled_by or ""), format_brasilia(r.cancelled_at),
            names.get(r.deleted_by, r.deleted_by or ""), format_brasilia(r.deleted_at),
        ])
    return Response(
        "﻿" + buffer.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": f"attachment; filename=solicitacoes_licencas_{now_brasilia():%Y%m%d}.csv"},
    )


@bp.app_template_filter("m365_events")
def request_events(req):
    """Eventos de uma solicitação (para o detalhe no histórico)."""
    return M365RequestEvent.query.filter_by(request_id=req.id).order_by(M365RequestEvent.id.asc()).all()
