"""Sininho do topo: notificações do usuário logado (regras em atlas/avisos.py).

Cada usuário só vê as próprias notificações (consultas sempre filtradas por current_user).
O corpo do e-mail abre num iframe isolado (srcdoc + sandbox sem scripts, como a pré-visualização dos modelos).
"""
from flask import Blueprint, abort, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required

from atlas import avisos
from atlas.models import EmailLog

bp = Blueprint("avisos", __name__, url_prefix="/avisos")


def _safe_link(link: str | None) -> str | None:
    """Só caminhos do próprio ATLAS ("/locacao/?abrir=3")."""
    if link and link.startswith("/") and not link.startswith("//") and "\\" not in link:
        return link
    return None


def _get(notification_id: int):
    notification = avisos.get_for(current_user, notification_id)
    if notification is None:
        abort(404)
    return notification


@bp.route("/")
@login_required
def index():
    only_unread = request.args.get("nao_lidas") == "1"
    result = avisos.page(current_user, request.args.get("pagina", 1, type=int), only_unread)
    return render_template("avisos.html", page=result, only_unread=only_unread,
                           unread=avisos.unread_count(current_user), safe_link=_safe_link)


@bp.route("/<int:notification_id>")
@login_required
def detalhe(notification_id):
    notification = _get(notification_id)
    avisos.mark_read(notification)
    return render_template("aviso_detalhe.html", n=notification, link=_safe_link(notification.link),
                           kind_labels=EmailLog.KIND_LABELS)


@bp.route("/<int:notification_id>/abrir")
@login_required
def abrir(notification_id):
    """Clique no sininho: marca como lida e abre a tela da notificação (ou o e-mail)."""
    notification = _get(notification_id)
    avisos.mark_read(notification)
    return redirect(_safe_link(notification.link) or url_for("avisos.detalhe", notification_id=notification.id))


@bp.route("/marcar-lidas", methods=["POST"])
@login_required
def marcar_lidas():
    count = avisos.mark_all_read(current_user)
    if count:
        flash(f"{count} notificação(ões) marcada(s) como lida(s).", "success")
    target = request.form.get("next") or ""
    return redirect(_safe_link(target) or url_for("avisos.index"))
