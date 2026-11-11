from urllib.parse import urlparse

from flask import Blueprint, current_app, flash, redirect, render_template, request, session, url_for
from flask_login import current_user, login_required, login_user, logout_user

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


@bp.route("/login", methods=["GET", "POST"])
def login():
    if current_user.is_authenticated:
        return redirect(url_for("dashboard.index"))

    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        user = User.query.filter_by(username=username).first()

        if not user or not user.check_password(password):
            flash("Usuário ou senha inválidos.", "danger")
        elif not user.is_active:
            flash("Usuário desativado. Procure um administrador do ATLAS.", "danger")
        else:
            session.clear()
            login_user(user, remember=False)
            session.permanent = True
            session["boot_id"] = current_app.config["BOOT_ID"]
            next_url = request.args.get("next")
            # Só aceita caminho relativo do próprio ATLAS (evita redirecionamento para fora).
            if not next_url or urlparse(next_url).netloc or not next_url.startswith("/"):
                next_url = url_for("dashboard.index")
            return redirect(next_url)

    return render_template("login.html")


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
            db.session.commit()
            flash("Senha alterada com sucesso.", "success")
            return redirect(url_for("dashboard.index"))

    return render_template("change_password.html")
