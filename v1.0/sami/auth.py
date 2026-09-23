from flask import Blueprint, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required, login_user, logout_user

from sami.extensions import db, login_manager
from sami.models import User

bp = Blueprint("auth", __name__)


@login_manager.user_loader
def load_user(user_id):
    return db.session.get(User, int(user_id))


@bp.route("/login", methods=["GET", "POST"])
def login():
    if current_user.is_authenticated:
        return redirect(url_for("dashboard.index"))

    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        user = User.query.filter_by(username=username).first()

        if user and user.check_password(password):
            login_user(user)
            next_url = request.args.get("next")
            return redirect(next_url or url_for("dashboard.index"))

        flash("Usuário ou senha inválidos.", "danger")

    return render_template("login.html")


@bp.route("/logout")
@login_required
def logout():
    logout_user()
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
