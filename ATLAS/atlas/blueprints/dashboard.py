from datetime import datetime, timedelta

from flask_login import login_required
from flask import Blueprint, current_app, redirect, render_template, url_for

from atlas.models import AbsoluteCredential, AuditLog, EmcCredential, ProtheusCredential, SyncState
from atlas.extensions import db
from atlas.licencas import EXPIRING_DAYS, expiring
from atlas.timezone import today_brasilia
from atlas.sync_ui import flash_sync_wait, run_sync_all, run_sync_despachos, sync_blocked_until
from atlas.unlock_requests import pending_count, pending_requests

bp = Blueprint("dashboard", __name__)


@bp.route("/")
@login_required
def index():
    absolute_cred = db.session.get(AbsoluteCredential, 1)
    protheus_cred = db.session.get(ProtheusCredential, 1)
    emc_cred = db.session.get(EmcCredential, 1)
    sync_states = {s.source: s for s in SyncState.query.all()}

    return render_template(
        "dashboard.html",
        absolute_configured=bool(absolute_cred and absolute_cred.is_configured()),
        protheus_configured=bool(protheus_cred and protheus_cred.is_configured()),
        emc_configured=bool(emc_cred and emc_cred.is_configured()),
        absolute_sync=sync_states.get("absolute"),
        emc_sync=sync_states.get("emc"),
        despachos_sync=sync_states.get("despachos"),
        softwares_sync=sync_states.get("softwares"),
        next_sync_at=sync_blocked_until(),
        min_sync_minutes=current_app.config["MIN_SYNC_INTERVAL_MINUTES"],
        # Card "Operações nos últimos 30 dias": linhas do log de auditoria (uma por máquina
        # por ação). created_at é gravado em UTC, então o corte também é em UTC.
        operacoes_30_dias=AuditLog.query.filter(AuditLog.created_at >= datetime.utcnow() - timedelta(days=30)).count(),
        # Solicitações de desbloqueio pelo formulário aguardando a validação do termo.
        pending=pending_requests(),
        pending_analises=pending_count(),
        # Licenças de software (Softwares > Contratados) que vencem nos próximos 30 dias.
        licencas_vencendo=expiring(EXPIRING_DAYS),
        licencas_dias=EXPIRING_DAYS,
        today_brt=today_brasilia(),
    )


@bp.route("/sincronizar", methods=["POST"])
@login_required
def sincronizar():
    """Mesmo "Atualizar dados" dos módulos, de uma vez para as integrações rápidas:
    Absolute + EMC (intervalo mínimo compartilhado) + mapas de movimentação. O inventário
    de softwares é mais pesado e roda à parte, de madrugada (scripts/sync_softwares.py)."""
    blocked_until = sync_blocked_until()
    if blocked_until:
        flash_sync_wait(blocked_until)
        return redirect(url_for("dashboard.index"))

    run_sync_all()
    run_sync_despachos()
    return redirect(url_for("dashboard.index"))
