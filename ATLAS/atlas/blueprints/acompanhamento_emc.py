"""Acompanhamentos > EMC: painel interativo dos equipamentos locados (regras em
atlas/acompanhamento_emc.py). Visível para todos; o usuário de obra vê só as obras dele."""
from flask import Blueprint, render_template
from flask_login import current_user, login_required

from atlas.acompanhamento_emc import build_panel

bp = Blueprint("acompanhamento_emc", __name__, url_prefix="/acompanhamento/emc")


@bp.route("/")
@login_required
def index():
    return render_template("acompanhamento_emc.html", panel=build_panel(current_user))
