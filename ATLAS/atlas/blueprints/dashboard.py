from datetime import datetime, timedelta

from flask_login import current_user, login_required
from flask import Blueprint, current_app, flash, redirect, render_template, request, url_for

from atlas.models import AbsoluteCredential, AuditLog, EasyInventoryCredential, EmcCredential, ProtheusCredential, SyncState
from atlas.extensions import db
from atlas import locacoes
from atlas.block_requests import pending_block_requests
from atlas.licencas import EXPIRING_DAYS, expiring
from atlas.timezone import today_brasilia
from atlas.sync_ui import flash_sync_wait, run_sync_all, sync_blocked_until
from atlas.unlock_requests import pending_count, pending_requests

bp = Blueprint("dashboard", __name__)


@bp.route("/")
@login_required
def index():
    if current_user.is_obra:
        return _inicio_obra()
    absolute_cred = db.session.get(AbsoluteCredential, 1)
    protheus_cred = db.session.get(ProtheusCredential, 1)
    emc_cred = db.session.get(EmcCredential, 1)
    ei_cred = db.session.get(EasyInventoryCredential, 1)
    sync_states = {s.source: s for s in SyncState.query.all()}
    from atlas import sophos

    return render_template(
        "dashboard.html",
        absolute_configured=bool(absolute_cred and absolute_cred.is_configured()),
        protheus_configured=bool(protheus_cred and protheus_cred.is_configured()),
        emc_configured=bool(emc_cred and emc_cred.is_configured()),
        ei_configured=bool(ei_cred and ei_cred.is_configured()),
        absolute_sync=sync_states.get("absolute"),
        emc_sync=sync_states.get("emc"),
        despachos_sync=sync_states.get("despachos"),
        softwares_sync=sync_states.get("softwares"),
        # Endpoint de Segurança: máquinas sem Sophos ou com o Sophos com problema (None = nunca sincronizado).
        sophos_inconformes=sophos.nonconforming_count(),
        sophos_sync=sync_states.get("sophos"),
        sophos_configured=sophos.get_config().is_configured(),
        next_sync_at=sync_blocked_until(),
        min_sync_minutes=current_app.config["MIN_SYNC_INTERVAL_MINUTES"],
        # Card "Operações nos últimos 30 dias": linhas do log de auditoria (uma por máquina
        # por ação). created_at é gravado em UTC, então o corte também é em UTC.
        operacoes_30_dias=AuditLog.query.filter(AuditLog.created_at >= datetime.utcnow() - timedelta(days=30)).count(),
        # Solicitações de desbloqueio pelo formulário aguardando a validação do termo.
        pending=pending_requests(),
        pending_analises=pending_count(),
        # Solicitações de bloqueio das obras aguardando aprovação (atlas/block_requests.py).
        pending_blocks=pending_block_requests(),
        # Licenças de software (Softwares > Contratados) que vencem nos próximos 30 dias.
        licencas_vencendo=expiring(EXPIRING_DAYS),
        licencas_dias=EXPIRING_DAYS,
        today_brt=today_brasilia(),
        # Solicitar Locação: aprovações da sede, recebidos sem solicitação e devoluções pendentes.
        locacao_aprovacao=locacoes.awaiting_approval_requests(),
        locacao_recebidos=len(locacoes.pending_items()),
        locacao_devolucoes=locacoes.pending_returns(),
    )


def _inicio_obra():
    """Início do perfil Obra: acesso rápido configurável + indicadores por obra (atlas/inicio_obra.py)."""
    from atlas import inicio_obra

    return render_template(
        "inicio_obra.html",
        links=inicio_obra.selected_links(current_user),
        all_links=inicio_obra.QUICK_LINKS,
        stats=inicio_obra.obra_stats(current_user.obra_filiais),
        termos_days=inicio_obra.TERMOS_DAYS,
        absolute_sync=SyncState.query.filter_by(source="absolute").first(),
        emc_sync=SyncState.query.filter_by(source="emc").first(),
        locacao_devolucoes=locacoes.pending_returns(current_user.obra_filiais),
        locacao_rejeitadas=[r for r in locacoes.visible_requests(current_user.obra_filiais)
                            if r.status == r.STATUS_REJEITADA and r.requested_by == current_user.username],
    )


@bp.route("/acesso-rapido", methods=["POST"])
@login_required
def acesso_rapido():
    """Botões do acesso rápido escolhidos pelo usuário (tela Início do perfil Obra)."""
    from atlas import inicio_obra

    inicio_obra.save_links(current_user, request.form.getlist("atalho"))
    flash("Acesso rápido atualizado.", "success")
    return redirect(url_for("dashboard.index"))


@bp.route("/sincronizar", methods=["POST"])
@login_required
def sincronizar():
    """Mesmo "Atualizar dados" dos módulos, de uma vez para as integrações rápidas:
    Absolute + EMC (intervalo mínimo compartilhado). O inventário
    de softwares é mais pesado e roda à parte, de madrugada (scripts/sync_softwares.py)."""
    blocked_until = sync_blocked_until()
    if blocked_until:
        flash_sync_wait(blocked_until)
        return redirect(url_for("dashboard.index"))

    run_sync_all()
    return redirect(url_for("dashboard.index"))
