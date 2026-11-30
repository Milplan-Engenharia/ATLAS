import time
from datetime import datetime
from urllib.parse import urlparse

from flask import Blueprint, current_app, flash, jsonify, redirect, render_template, request, session, url_for
from flask_login import current_user, login_required, login_user, logout_user

from atlas import entra_login, login_throttle, mfa
from atlas.extensions import db, login_manager
from atlas.models import User

bp = Blueprint("auth", __name__)

# Perfil Widget (User.is_widget_only): entra só nos widgets da área de trabalho, nunca nas telas.
WIDGET_ONLY_MESSAGE = ("Seu usuário tem acesso apenas aos widgets do ATLAS (ex.: Consulta de Colaboradores), "
                       "não às telas pelo navegador. Use o widget instalado na sua máquina.")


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
    elif current_user.is_authenticated and current_user.is_widget_only:
        # Perfil Widget (mudado no cadastro com a sessão aberta): só os widgets, nenhuma tela.
        logout_user()
        session.clear()
        flash(WIDGET_ONLY_MESSAGE, "warning")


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


def _establish_session(user: User) -> None:
    session.clear()
    login_user(user, remember=False)
    session.permanent = True
    session["boot_id"] = current_app.config["BOOT_ID"]


def _complete_login(user: User, next_url: str | None):
    _establish_session(user)
    return redirect(_safe_next(next_url))


def _login_page():
    return render_template(
        "login.html",
        ms_configured=entra_login.is_configured(),
        password_allowed=entra_login.password_login_allowed(),
    )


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

        if not entra_login.password_login_allowed():
            flash("O ATLAS só aceita login com a conta Microsoft da organização.", "warning")
        elif login_throttle.blocked(username):
            flash(login_throttle.wait_message(), "danger")
        elif not user or not user.check_password(password):
            login_throttle.register_failure(username)
            flash("Usuário ou senha inválidos.", "danger")
        elif not user.is_active:
            flash("Usuário desativado. Procure um administrador do ATLAS.", "danger")
        elif user.is_widget_only:
            login_throttle.clear(username)
            flash(WIDGET_ONLY_MESSAGE, "warning")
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
                return _login_page()
            session.clear()
            session["mfa_user_id"] = user.id
            session["mfa_started"] = time.time()
            session["mfa_next"] = request.args.get("next")
            return redirect(url_for("auth.verify"))

    return _login_page()


# --- Login com conta Microsoft (atlas/entra_login.py) -------------------------------------


@bp.route("/login/microsoft")
def login_microsoft():
    if current_user.is_authenticated:
        return redirect(url_for("dashboard.index"))
    next_url = request.args.get("next")
    session.pop("ms_widget", None)  # login da própria tela: não é mais o do widget
    try:
        if entra_login.login_method() == entra_login.METHOD_REDIRECT:
            url = entra_login.start_redirect(session)
            session["ms_next"] = next_url
            return redirect(url)
        device = entra_login.start_device(session)
    except entra_login.EntraLoginError as exc:
        flash(f"Não foi possível iniciar o login com a conta Microsoft: {exc}.", "danger")
        return redirect(url_for("auth.login"))
    session["ms_next"] = next_url
    return render_template("login_dispositivo.html", device=device)


@bp.route(entra_login.CALLBACK_PATH)
def login_microsoft_callback():
    widget_pid = session.pop("ms_widget", None)
    if widget_pid:
        # Login iniciado pelo Widget de Licenças (atlas/widget_login.py): o resultado vai para o
        # widget; este navegador não fica logado no ATLAS.
        from atlas.blueprints import m365_api

        try:
            profile = entra_login.finish_redirect(session, request.args)
        except entra_login.EntraLoginError as exc:
            return m365_api.microsoft_callback(widget_pid, error=f"Não foi possível entrar com a conta Microsoft: {exc}.")
        return m365_api.microsoft_callback(widget_pid, outcome=entra_login.resolve_user(profile))
    try:
        profile = entra_login.finish_redirect(session, request.args)
    except entra_login.EntraLoginError as exc:
        flash(f"Não foi possível entrar com a conta Microsoft: {exc}.", "danger")
        return redirect(url_for("auth.login"))
    outcome = entra_login.resolve_user(profile)
    if outcome.user is None or outcome.user.is_widget_only:
        session.clear()
        flash(WIDGET_ONLY_MESSAGE if outcome.user else outcome.message, "warning" if outcome.user else outcome.category)
        return redirect(url_for("auth.login"))
    return _complete_login(outcome.user, session.get("ms_next"))


@bp.route("/login/microsoft/dispositivo/status")
def login_microsoft_device_status():
    """Consultado pela tela do código: {"pending": true} até a Microsoft confirmar."""
    try:
        profile = entra_login.poll_device(session)
    except entra_login.EntraLoginError as exc:
        flash(f"Não foi possível entrar com a conta Microsoft: {exc}.", "danger")
        return jsonify({"redirect": url_for("auth.login")})
    if profile is None:
        return jsonify({"pending": True})
    outcome = entra_login.resolve_user(profile)
    if outcome.user is None or outcome.user.is_widget_only:
        session.clear()
        flash(WIDGET_ONLY_MESSAGE if outcome.user else outcome.message, "warning" if outcome.user else outcome.category)
        return jsonify({"redirect": url_for("auth.login")})
    next_url = session.get("ms_next")
    _establish_session(outcome.user)
    return jsonify({"redirect": _safe_next(next_url)})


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
    if not entra_login.password_login_allowed():
        flash("O login é feito com a conta Microsoft; a senha é alterada na própria Microsoft.", "info")
        return redirect(url_for("dashboard.index"))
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
