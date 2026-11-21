"""Configurações > E-mail (contas de envio) e Configurações > Notificações (relatório de
inconformidades por filial e e-mails de aprovações pendentes) — ver atlas/notifications.py.

As abas ficam na própria tela de Configurações (`settings_context` alimenta o template);
aqui ficam as ações, a tela de cadastro de conta e a de edição do modelo do e-mail.
"""
from datetime import datetime

from flask import Blueprint, abort, flash, jsonify, redirect, render_template, request, url_for
from flask_login import current_user, login_required

from atlas import mfa
from atlas.agendamento import TIME_RE, next_occurrence, read_schedule_form, schedule_summary
from atlas.auth import require_admin
from atlas.colaboradores import MAX_AGE_DAYS, RETROACTIVE_MAX_DAYS, ColaboradoresError, pending_summary, send_retroactive
from atlas.colaboradores import get_config as get_newhire_config
from atlas.devolucoes import get_notification_config as get_return_config
from atlas.emc_lookup import branch_names
from atlas.faturamento import filial_fmt
from atlas.extensions import db
from atlas.inconformidades import DESCRIPTIONS, REPORT_MODULES, branch_report, collect, module_label
from atlas.mailer import EMAIL_RE, invalid_addresses, split_addresses
from atlas.models import (
    ApprovalNotificationRecipient,
    BranchContact,
    EmailAccount,
    EmailLog,
    InconformityReportBranch,
    LicenseNotificationConfig,
    LicenseNotificationRecipient,
    RentalSlotWatch,
    ReturnItemWatch,
    SoftwareProduct,
    TelecomReportException,
    User,
)
from atlas.notifications import (
    DEFAULT_BODY,
    DEFAULT_SUBJECT,
    PLACEHOLDERS,
    branch_recipients,
    build_inconformity_email,
    get_approval_config,
    get_inconformity_config,
    get_license_config,
    licenses_expiring_notified,
    licenses_to_alert,
    pending_approvals,
    send_approval_report,
    send_inconformity_report,
    send_license_alerts,
    send_test,
    sync_branches,
    sync_contacts,
)
from atlas.security import encrypt_secret
from atlas.unlock_requests import get_config as get_sharepoint_config

bp = Blueprint("notificacoes", __name__, url_prefix="/configuracoes")
bp.before_request(require_admin)

EMAIL_TAB = "#email"
NOTIF_TAB = "#notificacoes"


def _settings(anchor: str):
    return redirect(url_for("settings.index") + anchor)


def inconformity_counts() -> dict[int, int]:
    """Inconformidades atuais por filial (coluna "Atuais"), carregadas à parte pela tela de
    Configurações. Sem a telefonia: ela lê o Protheus na hora, e a contagem não depende dele."""
    branches = [b for b in sync_branches() if b.module_list]
    if not branches:
        return {}
    collected = collect([m for m in REPORT_MODULES if m != "telefonia"])
    return {b.id: branch_report(b.filial, b.module_list, collected).total for b in branches}


def settings_context() -> dict:
    """Dados das abas E-mail e Notificações da tela de Configurações."""
    inconf = get_inconformity_config()
    approvals = get_approval_config()
    branches = sync_branches()
    accounts = EmailAccount.query.order_by(EmailAccount.name).all()
    contacts = sync_contacts()
    return {
        "email_accounts": accounts,
        "active_email_accounts": [a for a in accounts if a.active],
        "inconf_cfg": inconf,
        "inconf_branches": branches,
        "inconf_schedule": schedule_summary(inconf),
        "inconf_next": next_occurrence(inconf) if inconf.enabled else None,
        "report_modules": [(m, module_label(m), DESCRIPTIONS[m]) for m in REPORT_MODULES],
        "telecom_exceptions": TelecomReportException.query.order_by(TelecomReportException.line).all(),
        "approval_cfg": approvals,
        "approval_recipients": ApprovalNotificationRecipient.query.order_by(ApprovalNotificationRecipient.email).all(),
        "approval_schedule": schedule_summary(approvals),
        "approval_next": next_occurrence(approvals) if approvals.report_enabled else None,
        "approval_pending_count": len(pending_approvals()),
        "user_emails": [e for (e,) in db.session.query(User.email).filter(User.email.isnot(None), User.active.is_(True))],
        "email_logs": EmailLog.query.order_by(EmailLog.id.desc()).limit(25).all(),
        "branch_contacts": contacts,
        "contact_by_filial": {c.filial: c.recipients for c in contacts},
        "contact_fixed": set(branch_names()),
        "newhire_cfg": get_newhire_config(),
        "return_cfg": get_return_config(),
        "return_watch_count": ReturnItemWatch.query.count(),
        "rental_watch_count": RentalSlotWatch.query.count(),
        "newhire": pending_summary(),
        "newhire_retro_max": RETROACTIVE_MAX_DAYS,
        "newhire_max_age": MAX_AGE_DAYS,
        **_license_context(),
        **_mfa_context(),
    }


# ---------------------------------------------------------------------------
# Contatos das filiais (cadastro único dos alertas enviados às obras)
# ---------------------------------------------------------------------------

CONTACTS_TAB = "#contatos"


@bp.route("/notificacoes/contatos", methods=["POST"])
@login_required
def save_contacts():
    warnings = []
    for contact in sync_contacts():
        field = f"c{contact.id}_recipients"
        if field not in request.form:
            continue  # filial que entrou no cadastro depois de a tela ser aberta
        addresses = split_addresses(request.form.get(field))
        invalid = invalid_addresses(addresses)
        if invalid:
            warnings.append(f"{contact.filial}: endereço(s) inválido(s) ignorado(s): {', '.join(invalid)}")
        recipients = "; ".join(a for a in addresses if a not in invalid) or None
        if recipients != contact.recipients:
            contact.recipients = recipients
            contact.updated_at = datetime.utcnow()
            contact.updated_by = current_user.username
    db.session.commit()
    flash("Contatos das filiais salvos.", "success")
    for warning in warnings:
        flash(warning, "warning")
    return _settings(CONTACTS_TAB)


@bp.route("/notificacoes/contatos/adicionar", methods=["POST"])
@login_required
def add_contact():
    """Filial que não está no de-para da EMC (ex.: obra sem máquina, mas com admissões)."""
    typed = request.form.get("filial", "").strip().upper()
    digits = typed[2:] if typed.startswith("M.") else typed
    if not digits.isdigit():
        flash("Informe a filial como no ATLAS (M.902) ou no Protheus (0902).", "danger")
        return _settings(CONTACTS_TAB)
    filial = filial_fmt(digits)
    if BranchContact.query.filter_by(filial=filial).first():
        flash(f"A filial {filial} já está no cadastro.", "info")
        return _settings(CONTACTS_TAB)
    db.session.add(BranchContact(filial=filial, updated_at=datetime.utcnow(), updated_by=current_user.username))
    db.session.commit()
    flash(f"Filial {filial} incluída. Informe os e-mails e salve.", "success")
    return _settings(CONTACTS_TAB)


@bp.route("/notificacoes/contatos/obra", methods=["POST"])
@login_required
def add_contact_site():
    """Obra dentro de uma filial do Protheus, separada pelo prefixo do centro de custo."""
    typed = request.form.get("parent", "").strip().upper()
    digits = typed[2:] if typed.startswith("M.") else typed
    prefix = request.form.get("cc_prefix", "").strip().upper()
    if not digits.isdigit():
        flash("Informe a filial como no ATLAS (M.454) ou no Protheus (0454).", "danger")
        return _settings(CONTACTS_TAB)
    if not prefix.isalnum() or len(prefix) > 20:
        flash("Informe o início do centro de custo só com letras e números (ex.: 454A).", "danger")
        return _settings(CONTACTS_TAB)
    parent = filial_fmt(digits)
    name = request.form.get("nome", "").strip().upper()[:120] or f"M.{prefix}"
    if name == parent:
        flash("A obra precisa ter nome diferente da filial.", "danger")
        return _settings(CONTACTS_TAB)
    same_rule = BranchContact.query.filter_by(parent_filial=parent, cc_prefix=prefix).first()
    if same_rule:
        flash(f"O centro de custo {prefix} da filial {parent} já aponta para {same_rule.filial}.", "warning")
        return _settings(CONTACTS_TAB)
    contact = BranchContact.query.filter_by(filial=name).first()
    if contact and contact.cc_prefix:
        flash(f"{name} já é a obra do centro de custo {contact.cc_prefix} da filial {contact.parent_filial}.", "warning")
        return _settings(CONTACTS_TAB)
    if contact is None:
        contact = BranchContact(filial=name)
        db.session.add(contact)
    contact.parent_filial, contact.cc_prefix = parent, prefix
    contact.updated_at, contact.updated_by = datetime.utcnow(), current_user.username
    db.session.commit()
    flash(f"Obra {name} criada: centro de custo {prefix}… da filial {parent}. Informe os e-mails e salve.", "success")
    return _settings(CONTACTS_TAB)


@bp.route("/notificacoes/contatos/<int:contact_id>/excluir", methods=["POST"])
@login_required
def delete_contact(contact_id):
    contact = db.session.get(BranchContact, contact_id)
    if contact is None:
        abort(404)
    if contact.filial in branch_names() and contact.cc_prefix:
        contact.parent_filial = contact.cc_prefix = None
        db.session.commit()
        flash(f"Regra de centro de custo de {contact.filial} removida.", "success")
        return _settings(CONTACTS_TAB)
    if contact.filial in branch_names():
        flash(f"A filial {contact.filial} vem do de-para Filiais x contrato: para não receber alertas, deixe os e-mails em branco.", "warning")
        return _settings(CONTACTS_TAB)
    InconformityReportBranch.query.filter_by(filial=contact.filial).update({"recipients": None})
    db.session.delete(contact)
    db.session.commit()
    flash(f"Filial {contact.filial} removida do cadastro de contatos.", "success")
    return _settings(CONTACTS_TAB)


# ---------------------------------------------------------------------------
# Avisos: novos colaboradores admitidos
# ---------------------------------------------------------------------------


@bp.route("/notificacoes/devolucoes", methods=["POST"])
@login_required
def save_devolucoes():
    """Conta que envia os avisos do sininho das devoluções (Dispositivos > Solicitar Devolução)."""
    account_id, error = _account_from_form()
    if error:
        flash(error, "danger")
        return _settings(NOTIF_TAB)
    cfg = get_return_config()
    cfg.account_id = account_id
    cfg.updated_at = datetime.utcnow()
    cfg.updated_by = current_user.username
    db.session.commit()
    flash("Conta do aviso das devoluções salva.", "success")
    return _settings(NOTIF_TAB)


@bp.route("/notificacoes/colaboradores", methods=["POST"])
@login_required
def save_colaboradores():
    account_id, error = _account_from_form()
    if error:
        flash(error, "danger")
        return _settings(NOTIF_TAB)
    cfg = get_newhire_config()
    cfg.account_id = account_id
    cfg.updated_at = datetime.utcnow()
    cfg.updated_by = current_user.username
    db.session.commit()
    flash("Conta do aviso de novos colaboradores salva.", "success")
    return _settings(NOTIF_TAB)


@bp.route("/notificacoes/colaboradores/retroativo", methods=["POST"])
@login_required
def send_colaboradores_retroativo():
    try:
        days = int(request.form.get("days", ""))
    except ValueError:
        days = 0
    if not 1 <= days <= RETROACTIVE_MAX_DAYS:
        flash(f"Informe de 1 a {RETROACTIVE_MAX_DAYS} dias.", "danger")
        return _settings(NOTIF_TAB)
    if get_newhire_config().account is None:
        flash("Escolha e salve a conta que envia o aviso antes do envio retroativo.", "danger")
        return _settings(NOTIF_TAB)
    try:
        summary = send_retroactive(days, current_user.username)
    except ColaboradoresError as exc:
        db.session.rollback()
        flash(f"Envio retroativo não realizado: {exc}.", "danger")
        return _settings(NOTIF_TAB)
    flash(f"Envio retroativo ({days} dia(s)): {summary.message}.", "success" if summary.ok and not summary.no_contact else "warning")
    return _settings(NOTIF_TAB)


def _license_context() -> dict:
    cfg = get_license_config()
    return {
        "license_cfg": cfg,
        "license_day_options": LicenseNotificationConfig.DAY_OPTIONS,
        "license_recipients": LicenseNotificationRecipient.query.order_by(LicenseNotificationRecipient.email).all(),
        "license_next": next_occurrence(cfg) if cfg.enabled else None,
        "license_expiring_count": len(licenses_expiring_notified(max(cfg.day_list or [30]))),
        "license_notify_products": SoftwareProduct.query.filter_by(notify_expiry=True).count(),
        "license_pending_alerts": len(licenses_to_alert(cfg)) if cfg.enabled else 0,
    }


# ---------------------------------------------------------------------------
# Contas de e-mail
# ---------------------------------------------------------------------------


def _account_or_404(account_id: int) -> EmailAccount:
    account = db.session.get(EmailAccount, account_id)
    if account is None:
        abort(404)
    return account


def _accounts_in_use(account: EmailAccount) -> list[str]:
    uses = []
    if get_inconformity_config().account_id == account.id:
        uses.append("relatório de inconformidades")
    if get_approval_config().account_id == account.id:
        uses.append("aprovações pendentes")
    if get_license_config().account_id == account.id:
        uses.append("licenças vencendo")
    if get_newhire_config().account_id == account.id:
        uses.append("novos colaboradores")
    if get_return_config().account_id == account.id:
        uses.append("sininho das devoluções e locações")
    if mfa.get_config().account_id == account.id:
        uses.append("verificação em duas etapas do login")
    return uses


@bp.route("/email/contas/nova")
@bp.route("/email/contas/<int:account_id>")
@login_required
def account_form(account_id=None):
    account = _account_or_404(account_id) if account_id else None
    return render_template(
        "email_conta.html",
        account=account,
        sp_config=get_sharepoint_config(),
        in_use=_accounts_in_use(account) if account else [],
        security_labels=EmailAccount.SECURITY_LABELS,
    )


@bp.route("/email/contas/salvar", methods=["POST"])
@bp.route("/email/contas/<int:account_id>/salvar", methods=["POST"])
@login_required
def save_account(account_id=None):
    account = _account_or_404(account_id) if account_id else EmailAccount()
    form = request.form
    back = redirect(url_for("notificacoes.account_form", account_id=account_id) if account_id else url_for("notificacoes.account_form"))

    name = form.get("name", "").strip()
    provider = form.get("provider", EmailAccount.PROVIDER_SMTP)
    from_address = form.get("from_address", "").strip()
    if not name or not from_address:
        flash("Informe o nome da conta e o endereço do remetente.", "danger")
        return back
    if not EMAIL_RE.match(from_address):
        flash(f"Endereço do remetente inválido: {from_address}", "danger")
        return back
    if provider not in EmailAccount.PROVIDER_LABELS:
        flash("Tipo de conta inválido.", "danger")
        return back
    duplicate = EmailAccount.query.filter(EmailAccount.name == name, EmailAccount.id != (account.id or 0)).first()
    if duplicate:
        flash(f"Já existe uma conta chamada \"{name}\".", "danger")
        return back

    account.name = name
    account.provider = provider
    account.from_address = from_address
    account.from_name = form.get("from_name", "").strip() or None
    account.active = bool(form.get("active"))

    if provider == EmailAccount.PROVIDER_SMTP:
        host = form.get("smtp_host", "").strip()
        security = form.get("smtp_security", "starttls")
        try:
            port = int(form.get("smtp_port") or (465 if security == "ssl" else 587))
        except ValueError:
            flash("Porta SMTP inválida.", "danger")
            return back
        if not host:
            flash("Informe o servidor SMTP.", "danger")
            return back
        account.smtp_host = host
        account.smtp_port = port
        account.smtp_security = security if security in EmailAccount.SECURITY_LABELS else "starttls"
        account.smtp_username = form.get("smtp_username", "").strip() or None
        password = form.get("smtp_password", "")
        if password:
            account.smtp_password_encrypted = encrypt_secret(password)
        elif not account.smtp_username:
            account.smtp_password_encrypted = None
    else:
        account.graph_use_sharepoint_app = form.get("graph_app") != "own"
        if not account.graph_use_sharepoint_app:
            account.graph_tenant_id = form.get("graph_tenant_id", "").strip() or None
            account.graph_client_id = form.get("graph_client_id", "").strip() or None
            secret = form.get("graph_client_secret", "")
            if secret:
                account.graph_client_secret_encrypted = encrypt_secret(secret)
            if not (account.graph_tenant_id and account.graph_client_id and account.graph_client_secret_encrypted):
                flash("Informe o tenant, o client ID e o client secret do aplicativo.", "danger")
                return back

    account.updated_at = datetime.utcnow()
    account.updated_by = current_user.username
    if account.id is None:
        db.session.add(account)
    db.session.commit()
    flash(f"Conta \"{account.name}\" salva. Use \"Enviar e-mail de teste\" para conferir.", "success")
    return redirect(url_for("notificacoes.account_form", account_id=account.id))


@bp.route("/email/contas/<int:account_id>/testar", methods=["POST"])
@login_required
def test_account(account_id):
    account = _account_or_404(account_id)
    to = request.form.get("to", "").strip()
    if not EMAIL_RE.match(to):
        flash("Informe um endereço válido para receber o teste.", "danger")
    else:
        result = send_test(account, to, current_user.username)
        if result.status == "ok":
            flash(f"E-mail de teste enviado para {to}. Confira a caixa de entrada (e o lixo eletrônico).", "success")
        else:
            flash(f"Falha no envio pela conta \"{account.name}\": {result.message}", "danger")
    if request.form.get("back") == "settings":
        return _settings(EMAIL_TAB)
    return redirect(url_for("notificacoes.account_form", account_id=account.id))


@bp.route("/email/contas/<int:account_id>/excluir", methods=["POST"])
@login_required
def delete_account(account_id):
    account = _account_or_404(account_id)
    uses = _accounts_in_use(account)
    if uses:
        flash(f"A conta \"{account.name}\" é usada em: {', '.join(uses)}. Escolha outra conta lá antes de excluí-la.", "warning")
        return _settings(EMAIL_TAB)
    db.session.delete(account)
    db.session.commit()
    flash(f"Conta \"{account.name}\" excluída.", "success")
    return _settings(EMAIL_TAB)


# ---------------------------------------------------------------------------
# Verificação em duas etapas do login (código por e-mail — atlas/mfa.py)
# ---------------------------------------------------------------------------


def _mfa_context() -> dict:
    return {
        "mfa_cfg": mfa.get_config(),
        "mfa_max_days": mfa.MAX_VALIDITY_DAYS,
        "mfa_users_without_email": User.query.filter(User.active.is_(True), (User.email.is_(None)) | (User.email == ""))
        .order_by(User.username)
        .all(),
    }


@bp.route("/email/verificacao", methods=["POST"])
@login_required
def save_mfa():
    cfg = mfa.get_config()
    account_id, account_error = _account_from_form()
    enabled = bool(request.form.get("enabled"))
    try:
        validity_days = int(request.form.get("validity_days", ""))
    except ValueError:
        validity_days = 0
    error = account_error
    if not 1 <= validity_days <= mfa.MAX_VALIDITY_DAYS:
        error = f"A validade deve ficar entre 1 e {mfa.MAX_VALIDITY_DAYS} dias."
    elif enabled and account_id is None:
        error = "Escolha a conta que envia os códigos antes de ligar a verificação."
    elif enabled and not db.session.get(EmailAccount, account_id).active:
        error = "A conta escolhida está desativada."
    if error:
        flash(error, "danger")
        return _settings(EMAIL_TAB)

    cfg.enabled = enabled
    cfg.account_id = account_id
    cfg.validity_days = validity_days
    cfg.updated_at = datetime.utcnow()
    cfg.updated_by = current_user.username
    db.session.commit()
    flash(f"Verificação em duas etapas {'ligada' if enabled else 'desligada'}.", "success")
    if enabled:
        sem_email = _mfa_context()["mfa_users_without_email"]
        if sem_email:
            flash("Sem e-mail no cadastro, estes usuários não conseguirão entrar: "
                  + ", ".join(u.username for u in sem_email) + ".", "warning")
    return _settings(EMAIL_TAB)


# ---------------------------------------------------------------------------
# Agendamento (formulários de inconformidades e de aprovações)
# ---------------------------------------------------------------------------


def _account_from_form() -> tuple[int | None, str | None]:
    value = request.form.get("account_id", "")
    if not value:
        return None, None
    account = db.session.get(EmailAccount, int(value)) if value.isdigit() else None
    if account is None:
        return None, "Conta de envio inválida."
    return account.id, None


# ---------------------------------------------------------------------------
# Relatório de inconformidades
# ---------------------------------------------------------------------------


@bp.route("/notificacoes/inconformidades", methods=["POST"])
@login_required
def save_inconformidades():
    cfg = get_inconformity_config()
    error = read_schedule_form(cfg, request.form, "")
    account_id, account_error = _account_from_form()
    if error or account_error:
        db.session.rollback()
        flash(error or account_error, "danger")
        return _settings(NOTIF_TAB)

    was_enabled = cfg.enabled
    cfg.account_id = account_id
    cfg.enabled = bool(request.form.get("enabled"))
    cfg.skip_empty = bool(request.form.get("skip_empty"))
    try:
        grace_days = int(request.form.get("grace_days") or 0)
    except ValueError:
        grace_days = -1
    if not 0 <= grace_days <= 3650:
        db.session.rollback()
        flash("Carência inválida: informe um número de dias entre 0 e 3650.", "danger")
        return _settings(NOTIF_TAB)
    cfg.grace_days = grace_days
    if cfg.enabled and not was_enabled:
        cfg.last_run_at = datetime.utcnow()

    warnings = []
    for branch in sync_branches():
        prefix = f"b{branch.id}_"
        if f"{prefix}present" not in request.form:
            continue  # filial que entrou no de-para depois de a tela ser aberta
        branch.modules = ",".join(m for m in REPORT_MODULES if m in request.form.getlist(f"{prefix}modules"))
        branch.enabled = bool(request.form.get(f"{prefix}enabled"))
        if branch.enabled and not branch_recipients(branch.filial):
            warnings.append(f"{branch.filial}: ligada sem contato em Geral > Contatos das Filiais — nada será enviado.")
        elif branch.enabled and not branch.modules:
            warnings.append(f"{branch.filial}: ligada sem nenhum módulo marcado — nada será enviado.")

    if cfg.enabled and account_id is None:
        warnings.append("Envio ligado sem conta de envio escolhida — nada será enviado.")
    cfg.updated_at = datetime.utcnow()
    cfg.updated_by = current_user.username
    db.session.commit()
    flash("Configuração do relatório de inconformidades salva" + (" (envio automático ligado)." if cfg.enabled else " (envio automático desligado)."), "success")
    for warning in warnings:
        flash(warning, "warning")
    return _settings(NOTIF_TAB)


@bp.route("/notificacoes/inconformidades/<int:branch_id>/enviar", methods=["POST"])
@login_required
def send_inconformidades_now(branch_id):
    branch = db.session.get(InconformityReportBranch, branch_id)
    if branch is None:
        abort(404)
    result = send_inconformity_report(branch, current_user.username, manual=True)
    if result.status == "ok":
        flash(f"Relatório de inconformidades da filial {branch.filial} {result.message}.", "success")
    else:
        flash(f"Relatório da filial {branch.filial} não enviado: {result.message}.", "danger")
    return _settings(NOTIF_TAB)


def _preview_branch(filial: str | None) -> tuple[str, list[str]]:
    branches = sync_branches()
    branch = next((b for b in branches if b.filial == filial), None)
    if branch is None:
        return (filial or (branches[0].filial if branches else "Filial de exemplo")), list(REPORT_MODULES)
    return branch.filial, branch.module_list or list(REPORT_MODULES)


@bp.route("/notificacoes/inconformidades/modelo", methods=["GET", "POST"])
@login_required
def edit_template():
    cfg = get_inconformity_config()
    if request.method == "POST":
        if request.form.get("action") == "restore":
            cfg.subject_template = None
            cfg.body_template = None
            message = "Modelo padrão restaurado."
        else:
            subject = " ".join(request.form.get("subject", "").split())
            body = request.form.get("body", "").strip()
            if not subject or not body:
                flash("O assunto e o corpo do e-mail não podem ficar em branco.", "danger")
                return redirect(url_for("notificacoes.edit_template"))
            # Igual ao padrão: guarda vazio, para acompanhar melhorias futuras do modelo padrão.
            cfg.subject_template = None if subject == DEFAULT_SUBJECT else subject[:500]
            cfg.body_template = None if body == DEFAULT_BODY.strip() else body
            message = "Modelo do e-mail salvo."
        cfg.template_updated_at = datetime.utcnow()
        cfg.template_updated_by = current_user.username
        db.session.commit()
        flash(message, "success")
        return redirect(url_for("notificacoes.edit_template"))

    branches = sync_branches()
    collected = collect()
    with_data = [b.filial for b in branches if collected.get(b.filial)]
    return render_template(
        "email_modelo.html",
        page_title="Modelo do e-mail de inconformidades",
        page_subtitle="E-mail enviado aos responsáveis de cada filial/obra (Configurações > Notificações).",
        back_url=url_for("settings.index") + "#notificacoes",
        preview_url=url_for("notificacoes.preview_template"),
        preview_options=[(b.filial, b.filial) for b in branches] or [("", "Filial de exemplo")],
        preview_selected=(with_data[0] if with_data else (branches[0].filial if branches else "")),
        updated_at=cfg.template_updated_at,
        updated_by=cfg.template_updated_by,
        subject=cfg.subject_template or DEFAULT_SUBJECT,
        body=cfg.body_template or DEFAULT_BODY,
        is_default=not cfg.subject_template and not cfg.body_template,
        placeholders=PLACEHOLDERS,
    )


@bp.route("/notificacoes/inconformidades/modelo/previa", methods=["POST"])
@login_required
def preview_template():
    """Pré-visualização com os dados atuais da filial escolhida (sem salvar)."""
    filial, modules = _preview_branch(request.form.get("filial"))
    report = branch_report(filial, modules)
    subject, html = build_inconformity_email(
        get_inconformity_config(), report, request.form.get("subject") or " ", request.form.get("body") or " "
    )
    return jsonify(subject=subject, html=html, total=report.total,
                   note=f"Dados atuais da filial escolhida: {report.total} inconformidade(s) nos módulos marcados para ela.")


# ---------------------------------------------------------------------------
# Telefonia: linhas fora da lista de linhas de demitidos
# ---------------------------------------------------------------------------

TELEFONIA_TAB = "#notif-telefonia"


@bp.route("/notificacoes/telefonia/excecoes", methods=["POST"])
@login_required
def add_telecom_exception():
    from atlas.telefonia import _phone, normalize_line

    line = normalize_line(request.form.get("linha"))
    if len(line) not in (10, 11):
        flash("Informe a linha com DDD (ex.: 31 99999-9999).", "danger")
        return _settings(TELEFONIA_TAB)
    if TelecomReportException.query.filter_by(line=line).first():
        flash(f"A linha {_phone(line)} já está na lista.", "info")
        return _settings(TELEFONIA_TAB)
    note = (request.form.get("observacao") or "").strip()[:255] or None
    db.session.add(TelecomReportException(line=line, note=note, created_by=current_user.username))
    db.session.commit()
    flash(f"Linha {_phone(line)} fora do relatório de linhas de demitidos.", "success")
    return _settings(TELEFONIA_TAB)


@bp.route("/notificacoes/telefonia/excecoes/<int:item_id>/excluir", methods=["POST"])
@login_required
def delete_telecom_exception(item_id):
    from atlas.telefonia import _phone

    item = db.session.get(TelecomReportException, item_id) or abort(404)
    db.session.delete(item)
    db.session.commit()
    flash(f"Linha {_phone(item.line)} volta a ser conferida no relatório.", "success")
    return _settings(TELEFONIA_TAB)


@bp.route("/notificacoes/telefonia/previa")
@login_required
def preview_dismissed_lines():
    """Linhas de demitidos agora, por filial (lê a view do Protheus), para conferir a lista."""
    from atlas.inconformidades import dismissed_lines_by_branch

    try:
        by_branch = dismissed_lines_by_branch()
    except Exception as exc:
        db.session.rollback()
        return jsonify(ok=False, error=str(exc))
    return jsonify(ok=True, branches=[{"filial": f, "rows": [list(r) for r in rows]} for f, rows in sorted(by_branch.items())])


# ---------------------------------------------------------------------------
# Aprovações pendentes
# ---------------------------------------------------------------------------


@bp.route("/notificacoes/aprovacoes", methods=["POST"])
@login_required
def save_aprovacoes():
    cfg = get_approval_config()
    error = read_schedule_form(cfg, request.form, "ap_")
    account_id, account_error = _account_from_form()
    if error or account_error:
        db.session.rollback()
        flash(error or account_error, "danger")
        return _settings(NOTIF_TAB)

    notify_on_new = bool(request.form.get("notify_on_new"))
    if notify_on_new and not cfg.notify_on_new:
        cfg.notify_since = datetime.utcnow()  # não avisa das solicitações antigas
    report_enabled = bool(request.form.get("report_enabled"))
    if report_enabled and not cfg.report_enabled:
        cfg.last_run_at = datetime.utcnow()
    cfg.account_id = account_id
    cfg.notify_on_new = notify_on_new
    cfg.report_enabled = report_enabled
    cfg.report_skip_empty = bool(request.form.get("report_skip_empty"))
    cfg.updated_at = datetime.utcnow()
    cfg.updated_by = current_user.username
    db.session.commit()
    flash("Configuração dos e-mails de aprovações pendentes salva.", "success")
    if (notify_on_new or report_enabled) and account_id is None:
        flash("Escolha a conta que envia os e-mails — sem ela nada será enviado.", "warning")
    if (notify_on_new or report_enabled) and not ApprovalNotificationRecipient.query.count():
        flash("Adicione ao menos um destinatário — sem ele nada será enviado.", "warning")
    return _settings(NOTIF_TAB)


@bp.route("/notificacoes/aprovacoes/destinatarios", methods=["POST"])
@login_required
def add_approval_recipient():
    addresses = split_addresses(request.form.get("email"))
    invalid = invalid_addresses(addresses)
    if not addresses or invalid:
        flash(f"Endereço inválido: {', '.join(invalid)}" if invalid else "Informe o e-mail do destinatário.", "danger")
        return _settings(NOTIF_TAB)
    existing = {r.email.lower() for r in ApprovalNotificationRecipient.query.all()}
    added = [a for a in addresses if a.lower() not in existing]
    for address in added:
        db.session.add(ApprovalNotificationRecipient(email=address, created_by=current_user.username))
    db.session.commit()
    flash(f"Destinatário(s) adicionado(s): {', '.join(added)}." if added else "Endereço(s) já cadastrado(s).", "success" if added else "info")
    return _settings(NOTIF_TAB)


@bp.route("/notificacoes/aprovacoes/destinatarios/<int:recipient_id>/excluir", methods=["POST"])
@login_required
def delete_approval_recipient(recipient_id):
    recipient = db.session.get(ApprovalNotificationRecipient, recipient_id)
    if recipient:
        db.session.delete(recipient)
        db.session.commit()
        flash(f"{recipient.email} não receberá mais os e-mails de aprovações pendentes.", "success")
    return _settings(NOTIF_TAB)


@bp.route("/notificacoes/aprovacoes/enviar", methods=["POST"])
@login_required
def send_aprovacoes_now():
    result = send_approval_report(current_user.username, manual=True)
    if result.status == "ok":
        flash(f"Relatório de aprovações pendentes {result.message}.", "success")
    else:
        flash(f"Relatório de aprovações pendentes não enviado: {result.message}.", "danger")
    return _settings(NOTIF_TAB)


# ---------------------------------------------------------------------------
# Licenças de software vencendo (Softwares > Contratados)
# ---------------------------------------------------------------------------


@bp.route("/notificacoes/licencas", methods=["POST"])
@login_required
def save_licencas():
    cfg = get_license_config()
    account_id, account_error = _account_from_form()
    send_time = request.form.get("lic_send_time", "").strip() or cfg.send_time
    days = sorted(
        {int(v) for v in request.form.getlist("lic_days") if v.isdigit() and int(v) in LicenseNotificationConfig.DAY_OPTIONS},
        reverse=True,
    )
    error = account_error
    if not error and not TIME_RE.match(send_time):
        error = "Informe o horário no formato HH:MM."
    enabled = bool(request.form.get("lic_enabled"))
    if not error and enabled and not days:
        error = "Marque ao menos uma antecedência (30, 15, 10 ou 5 dias)."
    if error:
        flash(error, "danger")
        return _settings(NOTIF_TAB)

    if send_time != cfg.send_time or (enabled and not cfg.enabled):
        # Horário novo ou aviso recém-ligado: a próxima conferência é a do próximo horário
        # (não dispara na hora por um horário que já passou hoje).
        cfg.last_run_at = datetime.utcnow()
    cfg.enabled = enabled
    cfg.account_id = account_id
    cfg.send_time = send_time
    cfg.days = ",".join(str(d) for d in days)
    cfg.updated_at = datetime.utcnow()
    cfg.updated_by = current_user.username
    db.session.commit()
    flash("Configuração dos avisos de licenças vencendo salva.", "success")
    if enabled and account_id is None:
        flash("Escolha a conta que envia os avisos — sem ela nada será enviado.", "warning")
    if enabled and not LicenseNotificationRecipient.query.count():
        flash("Adicione ao menos um destinatário — sem ele nada será enviado.", "warning")
    return _settings(NOTIF_TAB)


@bp.route("/notificacoes/licencas/destinatarios", methods=["POST"])
@login_required
def add_license_recipient():
    addresses = split_addresses(request.form.get("email"))
    invalid = invalid_addresses(addresses)
    if not addresses or invalid:
        flash(f"Endereço inválido: {', '.join(invalid)}" if invalid else "Informe o e-mail do destinatário.", "danger")
        return _settings(NOTIF_TAB)
    existing = {r.email.lower() for r in LicenseNotificationRecipient.query.all()}
    added = [a for a in addresses if a.lower() not in existing]
    for address in added:
        db.session.add(LicenseNotificationRecipient(email=address, created_by=current_user.username))
    db.session.commit()
    flash(f"Destinatário(s) adicionado(s): {', '.join(added)}." if added else "Endereço(s) já cadastrado(s).", "success" if added else "info")
    return _settings(NOTIF_TAB)


@bp.route("/notificacoes/licencas/destinatarios/<int:recipient_id>/excluir", methods=["POST"])
@login_required
def delete_license_recipient(recipient_id):
    recipient = db.session.get(LicenseNotificationRecipient, recipient_id)
    if recipient:
        db.session.delete(recipient)
        db.session.commit()
        flash(f"{recipient.email} não receberá mais os avisos de licenças vencendo.", "success")
    return _settings(NOTIF_TAB)


@bp.route("/notificacoes/licencas/enviar", methods=["POST"])
@login_required
def send_licencas_now():
    result = send_license_alerts(current_user.username, manual=True)
    if result.status == "ok":
        flash(f"Aviso de licenças vencendo {result.message}.", "success")
    elif result.status == "vazio":
        flash(f"Aviso de licenças vencendo: {result.message}.", "info")
    else:
        flash(f"Aviso de licenças vencendo não enviado: {result.message}.", "danger")
    return _settings(NOTIF_TAB)
