import time
from datetime import datetime
from urllib.parse import urlparse

from flask import Blueprint, current_app, flash, redirect, render_template, request, session, url_for
from flask_login import current_user, login_required, login_user, logout_user

from atlas import login_throttle, mfa
from atlas.extensions import db, login_manager
from atlas.models import User

bp = Blueprint("auth", __name__)


@login_manager.user_loader
def load_user(user_id):
    return db.session.get(User, int(user_id))


@bp.before_app_request
def enforce_fresh_session():
    """Login obrigatório ao reabrir o ATLAS.

    A sessão é "permanente" com validade curta renovada a cada requisição
    (PERMANENT_SESSION_LIFETIME = SESSION_IDLE_MINUTES), ou seja, expira por
    inatividade; e é amarrada ao BOOT_ID do servidor, então um reinício derruba todas as
    sessões. Sem isso, navegadores que restauram a sessão ao serem reabertos (ou que
    continuam rodando em segundo plano) entravam direto com o login antigo.
    """
    if request.endpoint == "static":
        return
    if current_user.is_authenticated and session.get("boot_id") != current_app.config["BOOT_ID"]:
        # login_required da própria rota redireciona para o login (com a mensagem padrão).
        logout_user()
        session.clear()
    elif current_user.is_authenticated and not current_user.is_active:
        # Usuário desativado no cadastro (atlas/blueprints/usuarios.py) perde a sessão aberta.
        logout_user()
        session.clear()


@bp.before_app_request
def enforce_obra_profile():
    """Perfil Obra: só a seção Dispositivos das obras do usuário (atlas/obras.py)."""
    from atlas.obras import enforce_obra_access

    return enforce_obra_access()


def require_admin():
    """`before_request` dos blueprints restritos a administradores (Usuários e
    Configurações) — vale para todas as rotas do blueprint, inclusive as futuras."""
    if not current_user.is_authenticated:
        return current_app.login_manager.unauthorized()
    if not current_user.is_admin:
        flash("Acesso restrito a administradores do ATLAS.", "danger")
        return redirect(url_for("dashboard.index"))


def require_permission(permission: str):
    """`before_request` dos blueprints que exigem uma permissão do cadastro de usuários
    (User.PERMISSIONS, ex.: "faturamento") — vale para todas as rotas do blueprint."""

    def check():
        if not current_user.is_authenticated:
            return current_app.login_manager.unauthorized()
        if not current_user.has_permission(permission):
            label = User.PERMISSIONS[permission][0]
            flash(f"Acesso restrito a usuários com a permissão \"{label}\" (cadastro de usuários).", "danger")
            return redirect(url_for("dashboard.index"))

    return check


def _safe_next(next_url: str | None) -> str:
    # Só aceita caminho relativo do próprio ATLAS (evita redirecionamento para fora).
    if not next_url or urlparse(next_url).netloc or not next_url.startswith("/"):
        return url_for("dashboard.index")
    return next_url


def _complete_login(user: User, next_url: str | None):
    session.clear()
    login_user(user, remember=False)
    session.permanent = True
    session["boot_id"] = current_app.config["BOOT_ID"]
    return redirect(_safe_next(next_url))


# Etapa do código (atlas/mfa.py): quem acertou a senha fica "pendente" na sessão por até
# este tempo, sem estar logado, enquanto digita o código recebido por e-mail.
MFA_PENDING_MINUTES = 15


def _pending_user() -> User | None:
    user_id = session.get("mfa_user_id")
    started = session.get("mfa_started", 0)
    if not user_id or time.time() - started > MFA_PENDING_MINUTES * 60:
        return None
    user = db.session.get(User, user_id)
    return user if user is not None and user.is_active else None


@bp.route("/login", methods=["GET", "POST"])
def login():
    if current_user.is_authenticated:
        return redirect(url_for("dashboard.index"))

    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        user = User.query.filter_by(username=username).first()

        if login_throttle.blocked(username):
            flash(login_throttle.wait_message(), "danger")
        elif not user or not user.check_password(password):
            login_throttle.register_failure(username)
            flash("Usuário ou senha inválidos.", "danger")
        elif not user.is_active:
            flash("Usuário desativado. Procure um administrador do ATLAS.", "danger")
        elif not mfa.is_enabled():
            login_throttle.clear(username)
            return _complete_login(user, request.args.get("next"))
        else:
            login_throttle.clear(username)
            mfa.purge_expired()
            db.session.commit()
            device = mfa.trusted_device(user)
            if device is not None:
                device.last_used_at = datetime.utcnow()
                db.session.commit()
                return _complete_login(user, request.args.get("next"))
            try:
                mfa.send_code(user)
            except mfa.MfaError as exc:
                flash(str(exc), "danger")
                return render_template("login.html")
            session.clear()
            session["mfa_user_id"] = user.id
            session["mfa_started"] = time.time()
            session["mfa_next"] = request.args.get("next")
            return redirect(url_for("auth.verify"))

    return render_template("login.html")


@bp.route("/login/verificacao", methods=["GET", "POST"])
def verify():
    """Segunda etapa do login: código de 6 dígitos enviado por e-mail (atlas/mfa.py)."""
    if current_user.is_authenticated:
        return redirect(url_for("dashboard.index"))
    user = _pending_user()
    if user is None:
        session.clear()
        flash("A verificação expirou. Entre novamente com usuário e senha.", "warning")
        return redirect(url_for("auth.login"))

    if request.method == "POST":
        ok, error = mfa.check_code(user, request.form.get("code", ""))
        if ok:
            response = _complete_login(user, session.get("mfa_next"))
            mfa.remember_device(user, response)
            return response
        flash(error, "danger")

    return render_template(
        "login_verificacao.html",
        email=mfa.masked_email(user.email),
        validity_days=mfa.get_config().validity_days,
        resend_wait=mfa.resend_wait_seconds(user),
    )


@bp.route("/login/verificacao/reenviar", methods=["POST"])
def resend_code():
    user = _pending_user()
    if user is None:
        session.clear()
        flash("A verificação expirou. Entre novamente com usuário e senha.", "warning")
        return redirect(url_for("auth.login"))
    wait = mfa.resend_wait_seconds(user)
    if wait:
        flash(f"Aguarde {wait} segundo(s) para pedir outro código.", "warning")
    else:
        try:
            mfa.send_code(user)
            flash("Enviamos um novo código. O anterior deixou de valer.", "info")
        except mfa.MfaError as exc:
            flash(str(exc), "danger")
    return redirect(url_for("auth.verify"))


@bp.route("/logout")
@login_required
def logout():
    logout_user()
    session.clear()
    flash("Sessão encerrada.", "info")
    return redirect(url_for("auth.login"))


@bp.route("/senha", methods=["GET", "POST"])
@login_required
def change_password():
    if request.method == "POST":
        current_password = request.form.get("current_password", "")
        new_password = request.form.get("new_password", "")
        confirm_password = request.form.get("confirm_password", "")

        if not current_user.check_password(current_password):
            flash("Senha atual incorreta.", "danger")
        elif len(new_password) < 8:
            flash("A nova senha deve ter pelo menos 8 caracteres.", "danger")
        elif new_password != confirm_password:
            flash("A confirmação de senha não corresponde.", "danger")
        else:
            current_user.set_password(new_password)
            # Senha nova encerra os outros navegadores confiáveis da verificação por e-mail.
            mfa.revoke_devices(current_user, keep=mfa.trusted_device(current_user))
            db.session.commit()
            flash("Senha alterada com sucesso.", "success")
            return redirect(url_for("dashboard.index"))

    return render_template("change_password.html")
