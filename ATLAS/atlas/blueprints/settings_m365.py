"""Configurações > Microsoft — conexão com o Microsoft 365 e o Widget de Licenças.

Rotas no blueprint de Configurações (só administradores): login do aplicativo do Entra ID que
lê as licenças, padrões do widget, como cada licença aparece (nome, exibir, alerta), quem é
solicitante/responsável pelo provisionamento e as sessões de widget abertas.
"""
import re
from datetime import datetime

from flask import flash, redirect, request, url_for
from flask_login import current_user, login_required

from atlas import m365
from atlas.blueprints.settings import bp
from atlas.extensions import db
from atlas.models import (LattineBilling, LicenseLog, M365ApiToken, M365FixedAccount, M365FixedSite, M365Participant,
                          M365ProductMap, M365Sku, M365Snapshot, M365SnapshotSite, SharePointConfig, SoftwareProduct, User)
from atlas.security import encrypt_secret
from atlas.sharepoint_client import SharePointError

TAB_CONNECTION = "#m365"
TAB_WIDGET = "#m365-widget"


def _cost_center(text: str | None) -> str | None:
    """M.447, m447 ou 447 -> M.447."""
    digits = re.sub(r"\D", "", text or "")
    return f"M.{int(digits):03d}" if digits and int(digits) <= 999 else None


def _snapshot_site_names() -> list[str]:
    """Nomes dos sites do snapshot mais recente (sugestões do campo dos sites fixos)."""
    from atlas.faturamento import site_name

    last = M365Snapshot.query.order_by(M365Snapshot.taken_at.desc()).first()
    if last is None:
        return []
    return sorted({site_name(s) for s in M365SnapshotSite.query.filter_by(snapshot_id=last.id, is_deleted=False) if s.url},
                  key=str.lower)


def settings_context() -> dict:
    m365.ensure_default_skus()
    participants = {p.user_id: p for p in M365Participant.query.all()}
    users = User.query.filter(User.active.is_(True)).order_by(db.func.lower(User.first_name), db.func.lower(User.username)).all()
    skus = sorted(M365Sku.query.all(), key=lambda s: ({"sempre": 0, "negativo": 1}.get(s.show, 2), -(s.total or 0), s.name.lower()))
    sessions = (
        M365ApiToken.query.filter(M365ApiToken.revoked_at.is_(None))
        .order_by(M365ApiToken.last_used_at.desc())
        .all()
    )
    sp = db.session.get(SharePointConfig, 1)
    return {
        "m365_config": m365.get_config(),
        "m365_ready": m365.is_ready(),
        "m365_sp_configured": bool(sp and sp.is_configured()),
        "m365_skus": skus,
        "m365_show_labels": M365Sku.SHOW_LABELS,
        "m365_users": users,
        "m365_participants": participants,
        "m365_sessions": sessions,
        "m365_participant_count": sum(1 for p in participants.values() if p.is_requester or p.is_provisioner),
        "m365_fixed_accounts": M365FixedAccount.query.order_by(M365FixedAccount.cost_center, M365FixedAccount.email).all(),
        "m365_fixed_sites": M365FixedSite.query.order_by(M365FixedSite.cost_center, M365FixedSite.site).all(),
        "m365_site_names": _snapshot_site_names(),
        "m365_product_maps": M365ProductMap.query.order_by(M365ProductMap.sku).all(),
        "m365_software_products": SoftwareProduct.query.order_by(SoftwareProduct.nome).all(),
        "m365_snapshots": M365Snapshot.query.order_by(M365Snapshot.taken_at.desc()).all(),
        "m365_snapshots_used": {b.snapshot_id: b.competencia for b in LattineBilling.query.filter(LattineBilling.snapshot_id.isnot(None))},
        "m365_snapshot_sources": M365Snapshot.SOURCE_LABELS,
        "snapshot_counts": {
            "diarios": M365Snapshot.query.filter_by(source=M365Snapshot.SOURCE_SCHEDULED).count(),
            "mais_antigo": db.session.query(db.func.min(M365Snapshot.taken_at))
            .filter(M365Snapshot.source == M365Snapshot.SOURCE_SCHEDULED).scalar(),
        },
    }


@bp.route("/m365/emails-fixos", methods=["POST"])
@login_required
def add_m365_fixed_account():
    """E-mail com centro de custo fixo no Faturamento Microsoft (vale antes das outras regras)."""
    target = redirect(url_for("settings.index") + TAB_CONNECTION + "-fixos")
    email = (request.form.get("email") or "").strip().lower()
    cost_center = _cost_center(request.form.get("cost_center"))
    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
        flash("Informe um e-mail válido.", "danger")
        return target
    if not cost_center:
        flash("Informe o centro de custo (ex.: M.002).", "danger")
        return target
    note = (request.form.get("note") or "").strip()[:255] or None
    row = M365FixedAccount.query.filter_by(email=email).first()
    if row:
        row.cost_center, row.note = cost_center, note or row.note
        flash(f"{email} passou a ser cobrado de {cost_center}.", "success")
    else:
        db.session.add(M365FixedAccount(email=email, cost_center=cost_center, note=note, created_by=current_user.username))
        flash(f"{email} será sempre cobrado de {cost_center} no Faturamento Microsoft.", "success")
    db.session.commit()
    return target


@bp.route("/m365/contratados", methods=["POST"])
@login_required
def add_m365_product_map():
    """SKU do Microsoft 365 -> software de Softwares > Contratados (sincronização após cada snapshot)."""
    from atlas import licencas as L

    target = redirect(url_for("settings.index") + TAB_CONNECTION + "-contratados")
    sku = (request.form.get("sku") or "").strip()
    product_id = request.form.get("product_id", "")
    product = db.session.get(SoftwareProduct, int(product_id)) if product_id.isdigit() else None
    if not sku or product is None:
        flash("Escolha a licença (SKU) e o software do catálogo.", "danger")
        return target
    if M365ProductMap.query.filter_by(sku=sku).first():
        flash(f"O SKU {sku} já está mapeado.", "warning")
        return target
    if M365ProductMap.query.filter_by(product_id=product.id).first():
        flash(f"O software {product.nome} já está mapeado para outro SKU.", "warning")
        return target
    db.session.add(M365ProductMap(sku=sku, product_id=product.id, created_by=current_user.username))
    L.log(LicenseLog.ACTION_CATALOG, current_user.username, detail=f"Microsoft 365: SKU {sku} → {product.nome} ({product.sigla})",
          origin="m365")
    db.session.commit()
    flash(f"{sku} mapeado para {product.nome}: as licenças passam a espelhar o Microsoft 365 a partir da próxima sincronização.",
          "success")
    return target


@bp.route("/m365/contratados/<int:item_id>/excluir", methods=["POST"])
@login_required
def delete_m365_product_map(item_id):
    from atlas import licencas as L

    row = db.session.get(M365ProductMap, item_id)
    if row:
        L.log(LicenseLog.ACTION_CATALOG, current_user.username,
              detail=f"Microsoft 365: SKU {row.sku} desmapeado de {row.product.nome if row.product else '?'} "
                     "(as licenças ficam como estão, sem sincronização)", origin="m365")
        db.session.delete(row)
        db.session.commit()
        flash(f"{row.sku} removido do mapeamento: as licenças ficam como estão e deixam de ser sincronizadas.", "success")
    return redirect(url_for("settings.index") + TAB_CONNECTION + "-contratados")


@bp.route("/m365/emails-fixos/<int:item_id>/excluir", methods=["POST"])
@login_required
def delete_m365_fixed_account(item_id):
    row = db.session.get(M365FixedAccount, item_id)
    if row:
        db.session.delete(row)
        db.session.commit()
        flash(f"{row.email} removido dos e-mails fixos: volta a seguir as regras do faturamento.", "success")
    return redirect(url_for("settings.index") + TAB_CONNECTION + "-fixos")


@bp.route("/m365/sites-fixos", methods=["POST"])
@login_required
def add_m365_fixed_site():
    """Site com centro de custo fixo no Faturamento Microsoft (vale antes do código da obra no nome)."""
    from atlas.faturamento import site_key

    target = redirect(url_for("settings.index") + TAB_CONNECTION + "-sites-fixos")
    site = " ".join((request.form.get("site") or "").split())[:500]
    key = site_key(site)
    cost_center = _cost_center(request.form.get("cost_center"))
    if not key:
        flash("Informe o nome do site.", "danger")
        return target
    if not cost_center:
        flash("Informe o centro de custo (ex.: M.447).", "danger")
        return target
    note = (request.form.get("note") or "").strip()[:255] or None
    row = M365FixedSite.query.filter_by(site_key=key).first()
    if row:
        row.site, row.cost_center, row.note = site, cost_center, note or row.note
        flash(f"O site {site} passou a ser cobrado de {cost_center}.", "success")
    else:
        db.session.add(M365FixedSite(site=site, site_key=key, cost_center=cost_center, note=note,
                                     created_by=current_user.username))
        flash(f"O armazenamento do site {site} será sempre cobrado de {cost_center} no Faturamento Microsoft.", "success")
    db.session.commit()
    return target


@bp.route("/m365/sites-fixos/<int:item_id>/excluir", methods=["POST"])
@login_required
def delete_m365_fixed_site(item_id):
    row = db.session.get(M365FixedSite, item_id)
    if row:
        site = row.site
        db.session.delete(row)
        db.session.commit()
        flash(f"{site} removido dos sites fixos: volta a seguir as regras do faturamento.", "success")
    return redirect(url_for("settings.index") + TAB_CONNECTION + "-sites-fixos")


@bp.route("/m365", methods=["POST"])
@login_required
def save_m365():
    config = m365.get_config()
    target = redirect(url_for("settings.index") + TAB_CONNECTION)
    config.use_sharepoint_app = request.form.get("app") == "sharepoint"
    if not config.use_sharepoint_app:
        tenant_id = request.form.get("tenant_id", "").strip()
        client_id = request.form.get("client_id", "").strip()
        if not tenant_id or not client_id:
            flash("Informe o ID do locatário (tenant) e o ID do aplicativo (client).", "danger")
            return target
        config.tenant_id, config.client_id = tenant_id, client_id
        if request.form.get("client_secret"):
            config.client_secret_encrypted = encrypt_secret(request.form["client_secret"])
        expires_at = request.form.get("secret_expires_at", "")
        try:
            config.secret_expires_at = datetime.strptime(expires_at, "%Y-%m-%d").date() if expires_at else None
        except ValueError:
            flash("Data de validade do segredo inválida.", "danger")
            return target
    config.updated_at = datetime.utcnow()
    config.updated_by = current_user.username
    db.session.commit()
    if not m365.is_ready(config):
        flash("Dados salvos, mas falta o segredo do aplicativo (ou o aplicativo de Conexões > SharePoint não está configurado).", "warning")
        return target
    result = m365.refresh()
    if result.error:
        flash(f"Dados salvos, mas a leitura das licenças falhou: {result.error}", "danger")
    else:
        flash(f"Conexão com o Microsoft 365 validada: {result.count} licença(s) lidas.", "success")
    return target


@bp.route("/m365/testar", methods=["POST"])
@login_required
def test_m365():
    config = m365.get_config()
    client = m365.client_for(config)
    if client is None:
        flash("Configure o login do aplicativo antes de testar.", "warning")
    else:
        try:
            items = client.subscribed_skus()
        except SharePointError as exc:
            flash(f"Falha ao ler as licenças do Microsoft 365: {exc}", "danger")
        except Exception as exc:
            flash(f"Erro inesperado ao testar a conexão: {exc}", "danger")
        else:
            flash(f"Conexão validada: {len(items)} licença(s) no tenant.", "success")
    return redirect(url_for("settings.index") + TAB_CONNECTION)


@bp.route("/m365/widget", methods=["POST"])
@login_required
def save_m365_widget():
    """Padrões do widget + como cada licença aparece (nome, exibir, alerta)."""
    config = m365.get_config()
    target = redirect(url_for("settings.index") + TAB_WIDGET)
    title = request.form.get("widget_title", "").strip()
    try:
        interval = int(request.form.get("widget_interval_minutes", "1"))
        alert_default = int(request.form.get("alert_default", "0"))
    except ValueError:
        flash("Intervalo e limite de alerta devem ser números.", "danger")
        return target
    if not 1 <= interval <= 60:
        flash("O intervalo padrão do widget deve ficar entre 1 e 60 minutos.", "danger")
        return target
    config.widget_title = title[:120] or "Quantidade de Licenças em Uso"
    config.widget_interval_minutes = interval
    config.alert_default = max(0, alert_default)
    config.show_unmapped_negative = bool(request.form.get("show_unmapped_negative"))
    config.updated_at = config.updated_at or datetime.utcnow()

    for sku in M365Sku.query.all():
        prefix = f"sku_{sku.id}_"
        if f"{prefix}show" not in request.form:
            continue
        sku.display_name = request.form.get(f"{prefix}name", "").strip()[:120]
        show = request.form.get(f"{prefix}show")
        sku.show = show if show in M365Sku.SHOW_LABELS else M365Sku.SHOW_NEGATIVE
        alert = request.form.get(f"{prefix}alert", "").strip()
        sku.alert = int(alert) if alert.lstrip("-").isdigit() else None
    db.session.commit()
    flash("Configuração do Widget de Licenças salva. Os widgets aplicam na próxima atualização.", "success")
    return target


@bp.route("/m365/usuarios", methods=["POST"])
@login_required
def save_m365_users():
    requesters = {int(v) for v in request.form.getlist("requester") if v.isdigit()}
    provisioners = {int(v) for v in request.form.getlist("provisioner") if v.isdigit()}
    existing = {p.user_id: p for p in M365Participant.query.all()}
    now = datetime.utcnow()
    for user in User.query.all():
        is_req, is_prov = user.id in requesters, user.id in provisioners
        p = existing.get(user.id)
        if p is None and not (is_req or is_prov):
            continue
        if p is None:
            p = M365Participant(user_id=user.id)
            db.session.add(p)
        if (p.is_requester, p.is_provisioner) != (is_req, is_prov):
            p.is_requester, p.is_provisioner = is_req, is_prov
            p.updated_at, p.updated_by = now, current_user.username
    db.session.commit()
    if not provisioners:
        flash("Usuários do widget salvos, mas nenhum responsável pelo provisionamento foi marcado: as solicitações não serão notificadas a ninguém.", "warning")
    else:
        flash("Usuários do Widget de Licenças salvos.", "success")
    return redirect(url_for("settings.index") + TAB_WIDGET)


@bp.route("/m365/sessoes/<int:token_id>/encerrar", methods=["POST"])
@login_required
def revoke_m365_session(token_id):
    token = db.session.get(M365ApiToken, token_id)
    if token is not None and token.revoked_at is None:
        token.revoked_at = datetime.utcnow()
        token.revoked_by = current_user.username
        db.session.commit()
        flash(f"Sessão do widget de {token.user.username} encerrada: ele precisará entrar de novo.", "success")
    return redirect(url_for("settings.index") + TAB_WIDGET)
