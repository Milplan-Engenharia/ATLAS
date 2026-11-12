"""Configurações > Login Microsoft — aplicativo do Entra ID usado no login e a chave "só conta Microsoft".

Rotas no blueprint de Configurações (só administradores). Regras do login em atlas/entra_login.py.
"""
from datetime import datetime

from flask import current_app, flash, redirect, request, url_for
from flask_login import current_user, login_required

from atlas import entra_login
from atlas.blueprints.settings import bp
from atlas.extensions import db
from atlas.models import EmailAccount, SharePointConfig, User
from atlas.security import encrypt_secret

TAB = "#login-microsoft"


def settings_context() -> dict:
    sp = db.session.get(SharePointConfig, 1)
    base = current_app.config["BASE_URL"].rstrip("/")
    return {
        "login_cfg": entra_login.get_config(),
        "login_configured": entra_login.is_configured(),
        "login_sp_configured": bool(sp and sp.is_configured()),
        "login_https": base.startswith("https://"),
        "login_redirect_uri": base + entra_login.CALLBACK_PATH,
        "login_dev_redirect_uri": "http://localhost:5000" + entra_login.CALLBACK_PATH,
        "login_self_linked": bool(current_user.entra_oid),
        "login_pending_count": User.query.filter_by(access_status=User.ACCESS_PENDING).count(),
    }


@bp.route("/login-microsoft", methods=["POST"])
@login_required
def save_login_microsoft():
    cfg = entra_login.get_config()
    use_sp = request.form.get("use_sharepoint_app") == "1"
    tenant_id = request.form.get("tenant_id", "").strip()
    client_id = request.form.get("client_id", "").strip()
    secret = request.form.get("client_secret", "")
    enabled = bool(request.form.get("enabled"))
    notify = request.form.get("notify_account_id", "")
    notify_account = db.session.get(EmailAccount, int(notify)) if notify.isdigit() else None

    if not use_sp and not (tenant_id and client_id and (secret or cfg.client_secret_encrypted)):
        flash("Informe o tenant, o client ID e o client secret do aplicativo do login.", "danger")
        return redirect(url_for("settings.index") + TAB)
    if enabled and not current_user.entra_oid:
        # Garante que a configuração funciona antes de desligar o login por senha: quem liga
        # precisa já ter entrado ao menos uma vez com a conta Microsoft.
        flash("Antes de exigir a conta Microsoft, saia e entre uma vez com o botão \"Entrar com conta Microsoft\" "
              "para confirmar que o login funciona.", "warning")
        enabled = False

    cfg.use_sharepoint_app = use_sp
    if not use_sp:
        cfg.tenant_id = tenant_id
        cfg.client_id = client_id
        if secret:
            cfg.client_secret_encrypted = encrypt_secret(secret)
    cfg.enabled = enabled
    cfg.notify_account_id = notify_account.id if notify_account else None
    cfg.updated_at = datetime.utcnow()
    cfg.updated_by = current_user.username
    db.session.commit()
    flash("Configuração do login Microsoft salva."
          + (" O login por usuário e senha está desligado." if enabled else ""), "success")
    return redirect(url_for("settings.index") + TAB)
