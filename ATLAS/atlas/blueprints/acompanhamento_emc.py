"""Acompanhamentos > EMC: painel interativo dos equipamentos locados (regras em
atlas/acompanhamento_emc.py). Visível para todos; o usuário de obra vê só as obras dele."""
from flask import Blueprint, flash, redirect, render_template, url_for
from flask_login import current_user, login_required

from atlas.acompanhamento_emc import build_panel, refresh_all

bp = Blueprint("acompanhamento_emc", __name__, url_prefix="/acompanhamento/emc")


@bp.route("/")
@login_required
def index():
    return render_template("acompanhamento_emc.html", panel=build_panel(current_user))


@bp.route("/atualizar", methods=["POST"])
@login_required
def atualizar():
    """"Atualizar dados" do painel — só sede (o perfil Obra é barrado em atlas/obras.py)."""
    if current_user.is_obra:
        flash("Só a sede atualiza os dados.", "danger")
        return redirect(url_for("acompanhamento_emc.index"))
    for category, message in refresh_all(current_user.username):
        flash(message, category)
    return redirect(url_for("acompanhamento_emc.index"))
