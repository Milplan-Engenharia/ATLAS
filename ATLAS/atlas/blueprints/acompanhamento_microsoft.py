"""Acompanhamentos > Microsoft: contas de e-mail, licenças e histórico (regras em
atlas/acompanhamento_microsoft.py). Só sede: o perfil Obra é barrado em atlas/obras.py."""
from flask import Blueprint, flash, redirect, render_template, url_for
from flask_login import current_user, login_required

from atlas.acompanhamento_microsoft import build_panel, refresh_all

bp = Blueprint("acompanhamento_microsoft", __name__, url_prefix="/acompanhamento/microsoft")


@bp.route("/")
@login_required
def index():
    return render_template("acompanhamento_microsoft.html", panel=build_panel())


@bp.route("/atualizar", methods=["POST"])
@login_required
def atualizar():
    for category, message in refresh_all(current_user.username):
        flash(message, category)
    return redirect(url_for("acompanhamento_microsoft.index"))
