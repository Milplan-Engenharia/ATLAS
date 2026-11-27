"""Novidades (patch notes) — regras em atlas/patch_notes.py.

- `novidades` (/novidades): leitura das edições publicadas para o perfil do usuário. Está em
  OBRA_ENDPOINTS (atlas/obras.py), então o perfil Obra acessa.
- `novidades_editor` (/novidades/editor): gerar, revisar, editar, publicar e ver quem leu — só
  Editor (permissão "patch_notes") ou Administrador. Blueprint separado de propósito: o
  curinga "novidades.*" de OBRA_ENDPOINTS não alcança estas rotas.
"""
import os
import secrets
from datetime import datetime

from flask import Blueprint, abort, flash, jsonify, redirect, render_template, request, send_file, url_for
from flask_login import current_user, login_required

from atlas import patch_notes as pn
from atlas.auth import require_permission
from atlas.extensions import db
from atlas.models import PatchNoteEdition, PatchNoteImage, PatchNoteItem, User

bp = Blueprint("novidades", __name__, url_prefix="/novidades")
editor_bp = Blueprint("novidades_editor", __name__, url_prefix="/novidades/editor")


def _only_when_enabled():
    # Novidades descontinuadas (config.NOVIDADES_ATIVAS): todas as rotas respondem 404.
    if not pn.enabled():
        abort(404)


bp.before_request(_only_when_enabled)
editor_bp.before_request(_only_when_enabled)
editor_bp.before_request(require_permission("patch_notes"))

IMAGE_TYPES = {"image/png": ".png", "image/jpeg": ".jpg", "image/gif": ".gif", "image/webp": ".webp"}
MAX_IMAGE_BYTES = 5 * 1024 * 1024


# --- leitura ---------------------------------------------------------------------------------


@bp.route("/")
@login_required
def index():
    editions = pn.published_for(current_user)
    pn.mark_opened(current_user, editions[:10])
    return render_template("novidades.html", editions=editions, render_markdown=pn.render_markdown,
                           is_editor=current_user.has_permission("patch_notes"), single=False)


@bp.route("/<int:edition_id>")
@login_required
def edicao(edition_id):
    """Link do aviso no Teams: uma edição só."""
    edition = db.get_or_404(PatchNoteEdition, edition_id)
    if edition not in pn.published_for(current_user):
        flash("Esta edição das Novidades não está disponível para o seu perfil.", "warning")
        return redirect(url_for("novidades.index"))
    pn.mark_opened(current_user, [edition])
    return render_template("novidades.html", editions=[edition], render_markdown=pn.render_markdown,
                           is_editor=current_user.has_permission("patch_notes"), single=True)


@bp.route("/<int:edition_id>/lida", methods=["POST"])
@login_required
def lida(edition_id):
    """Chamado pelo navegador quando a edição fica alguns segundos visível na tela."""
    edition = db.get_or_404(PatchNoteEdition, edition_id)
    if edition in pn.published_for(current_user):
        pn.mark_read(current_user, edition)
    return jsonify(ok=True)


@bp.route("/imagem/<int:image_id>")
@login_required
def imagem(image_id):
    image = db.get_or_404(PatchNoteImage, image_id)
    item = db.session.get(PatchNoteItem, image.item_id)
    edition = item.edition if item else None
    allowed = edition is not None and (current_user.has_permission("patch_notes") or edition in pn.published_for(current_user))
    path = os.path.join(pn.IMAGES_DIR, os.path.basename(image.filename))
    if not allowed or not os.path.exists(path):
        abort(404)
    return send_file(path, mimetype=image.content_type, max_age=0)


# --- editor (Editor ou Administrador) ----------------------------------------------------


def _draft_or_redirect(edition_id):
    edition = db.get_or_404(PatchNoteEdition, edition_id)
    if not edition.is_draft:
        flash("Edição publicada não pode ser alterada.", "warning")
        return None, redirect(url_for("novidades_editor.index"))
    return edition, None


def _publish_info(edition) -> dict:
    to, without_email = pn.recipients(edition.audience)
    return {"recipient_count": len(to), "without_email": without_email,
            "audience_label": pn.audience_tag(edition.audience),
            "webhook_configured": bool(pn.webhook_url(pn.get_config()))}


@editor_bp.route("/")
def index():
    cfg = pn.get_config()
    editions = PatchNoteEdition.query.order_by(PatchNoteEdition.id.desc()).limit(100).all()
    reports = {e.id: pn.readers_report(e) for e in editions if e.status != PatchNoteEdition.STATUS_DRAFT}
    start, end = pn.period_for(cfg)
    return render_template("novidades_editor.html", editions=editions, reports=reports, cfg=cfg,
                           period=(start, end), audience_tag=pn.audience_tag)


@editor_bp.route("/gerar", methods=["POST"])
def gerar():
    audience = request.form.get("audience", "obra")
    if audience not in pn.get_config().audiences:
        flash(f"O público {pn.audience_tag(audience)} não está ligado em Configurações > Patch notes.", "warning")
        return redirect(url_for("novidades_editor.index"))
    result = pn.generate_draft(audience, current_user.username, replace_edited=request.form.get("confirmar") == "1")
    if result.needs_confirm:
        flash(result.message, "warning")
        return redirect(url_for("novidades_editor.editar", edition_id=result.edition.id, confirmar_regerar=1))
    if not result.ok:
        flash(result.message, "info")
        return redirect(url_for("novidades_editor.index"))
    flash(result.message, "warning" if result.edition.warning else "success")
    return redirect(url_for("novidades_editor.editar", edition_id=result.edition.id))


@editor_bp.route("/<int:edition_id>", methods=["GET"])
def editar(edition_id):
    edition = db.get_or_404(PatchNoteEdition, edition_id)
    return render_template("novidades_editar.html", edition=edition, render_markdown=pn.render_markdown,
                           confirmar_regerar=request.args.get("confirmar_regerar") == "1",
                           can_unpublish=current_user.is_admin, **_publish_info(edition))


@editor_bp.route("/<int:edition_id>/salvar", methods=["POST"])
def salvar(edition_id):
    edition, response = _draft_or_redirect(edition_id)
    if response:
        return response
    form = request.form
    removed = 0
    title = form.get("title", "").strip()[:200]
    intro = form.get("intro", "").strip()
    for value in (title, intro):
        removed += pn.has_emojis(value)
    edition.title, edition.intro = pn.strip_emojis(title), pn.strip_emojis(intro)
    order = [int(v) for v in form.get("order", "").split(",") if v.isdigit()]
    items = {i.id: i for i in edition.items}
    for item in list(edition.items):
        prefix = f"item_{item.id}_"
        if form.get(prefix + "delete") == "1":
            pn.remove_item_images(item)
            edition.items.remove(item)
            continue
        new_title = form.get(prefix + "title", item.title).strip()[:200]
        body = form.get(prefix + "body", item.body).strip()
        removed += pn.has_emojis(new_title) + pn.has_emojis(body)
        item.title, item.body = pn.strip_emojis(new_title), pn.strip_emojis(body)
        item.screen = form.get(prefix + "screen", item.screen or "").strip()[:120] or None
        item.enabled = form.get(prefix + "enabled") == "1"
    for position, item_id in enumerate(order):
        if item_id in items and items[item_id] in edition.items:
            items[item_id].position = position
    if form.get("new_item") == "1":
        edition.items.append(PatchNoteItem(position=len(edition.items) + 1, title="Novo item", body=""))
    edition.edited = True
    edition.updated_at, edition.updated_by = datetime.utcnow(), current_user.username
    pn.log_action("editado", current_user.username, f"{len(edition.items)} item(ns)", edition.id, commit=False)
    if removed:
        pn.log_action("emojis_removidos", current_user.username, f"{removed} campo(s) ao salvar", edition.id, commit=False)
    db.session.commit()
    if removed:
        flash("As Novidades não usam emojis: os emojis digitados foram removidos.", "warning")
    if form.get("then") == "publicar":
        return publicar(edition_id)
    flash("Rascunho salvo.", "success")
    return redirect(url_for("novidades_editor.editar", edition_id=edition.id) + request.form.get("anchor", ""))


@editor_bp.route("/previa", methods=["POST"])
def previa():
    """Pré-visualização do markdown (mesmo renderizador da tela Novidades)."""
    text = request.form.get("text", "")
    return jsonify(html=str(pn.render_markdown(pn.strip_emojis(text))), emojis=pn.has_emojis(text))


@editor_bp.route("/item/<int:item_id>/imagem", methods=["POST"])
def enviar_imagem(item_id):
    item = db.get_or_404(PatchNoteItem, item_id)
    if not item.edition.is_draft:
        return jsonify(ok=False, error="Edição publicada não pode ser alterada."), 400
    upload = request.files.get("image")
    if upload is None or upload.mimetype not in IMAGE_TYPES:
        return jsonify(ok=False, error="Envie uma imagem PNG, JPG, GIF ou WEBP."), 400
    data = upload.read(MAX_IMAGE_BYTES + 1)
    if len(data) > MAX_IMAGE_BYTES:
        return jsonify(ok=False, error="Imagem maior que 5 MB."), 400
    os.makedirs(pn.IMAGES_DIR, exist_ok=True)
    filename = f"{item.edition_id}_{item.id}_{secrets.token_hex(8)}{IMAGE_TYPES[upload.mimetype]}"
    with open(os.path.join(pn.IMAGES_DIR, filename), "wb") as f:
        f.write(data)
    image = PatchNoteImage(item_id=item.id, filename=filename, original_name=(upload.filename or "colada")[:255],
                           content_type=upload.mimetype, uploaded_by=current_user.username)
    db.session.add(image)
    item.edition.edited = True
    pn.log_action("imagem", current_user.username, f"item \"{item.title[:80]}\"", item.edition_id, commit=False)
    db.session.commit()
    return jsonify(ok=True, id=image.id, url=url_for("novidades.imagem", image_id=image.id))


@editor_bp.route("/imagem/<int:image_id>/excluir", methods=["POST"])
def excluir_imagem(image_id):
    image = db.get_or_404(PatchNoteImage, image_id)
    item = db.session.get(PatchNoteItem, image.item_id)
    if not item.edition.is_draft:
        return jsonify(ok=False, error="Edição publicada não pode ser alterada."), 400
    path = os.path.join(pn.IMAGES_DIR, os.path.basename(image.filename))
    if os.path.exists(path):
        os.remove(path)
    db.session.delete(image)
    pn.log_action("imagem_removida", current_user.username, f"item \"{item.title[:80]}\"", item.edition_id, commit=False)
    db.session.commit()
    return jsonify(ok=True)


@editor_bp.route("/<int:edition_id>/publicar", methods=["POST"])
def publicar(edition_id):
    edition, response = _draft_or_redirect(edition_id)
    if response:
        return response
    if not edition.enabled_items:
        flash("Ligue ao menos um item antes de publicar.", "danger")
        return redirect(url_for("novidades_editor.editar", edition_id=edition.id))
    removed, ok, message = pn.publish(edition, current_user.username)
    if removed:
        flash(f"Emojis removidos antes de publicar ({removed} campo(s)).", "warning")
    flash("Edição publicada na tela Novidades.", "success")
    flash(f"Aviso no Teams: {message}" + ("" if ok else " Use \"Reenviar aviso\" depois de corrigir."),
          "success" if ok else "warning")
    return redirect(url_for("novidades_editor.index"))


@editor_bp.route("/<int:edition_id>/reenviar", methods=["POST"])
def reenviar(edition_id):
    edition = db.get_or_404(PatchNoteEdition, edition_id)
    if not edition.is_published:
        flash("Só edições publicadas enviam aviso.", "warning")
    else:
        ok, message = pn.send_notice(edition, current_user.username)
        flash(f"Aviso no Teams: {message}", "success" if ok else "warning")
    return redirect(url_for("novidades_editor.index"))


@editor_bp.route("/<int:edition_id>/despublicar", methods=["POST"])
def despublicar(edition_id):
    edition = db.get_or_404(PatchNoteEdition, edition_id)
    if not current_user.is_admin:
        flash("Só administradores despublicam uma edição.", "danger")
    elif edition.is_published:
        reason = request.form.get("motivo", "").strip()[:500]
        edition.status = PatchNoteEdition.STATUS_UNPUBLISHED
        edition.unpublished_at, edition.unpublished_by = datetime.utcnow(), current_user.username
        pn.log_action("despublicado", current_user.username, reason or "sem motivo informado", edition.id)
        flash("Edição despublicada: saiu da tela Novidades.", "success")
    return redirect(url_for("novidades_editor.index"))


@editor_bp.route("/<int:edition_id>/excluir", methods=["POST"])
def excluir(edition_id):
    edition, response = _draft_or_redirect(edition_id)
    if response:
        return response
    for item in edition.items:
        pn.remove_item_images(item)
    pn.log_action("excluido", current_user.username, edition.title[:200], edition.id, commit=False)
    db.session.delete(edition)
    db.session.commit()
    flash("Rascunho excluído.", "success")
    return redirect(url_for("novidades_editor.index"))


@editor_bp.route("/<int:edition_id>/leituras")
def leituras(edition_id):
    """Quem abriu e quem leu a edição — só Editores e Administradores."""
    edition = db.get_or_404(PatchNoteEdition, edition_id)
    return render_template("novidades_leituras.html", edition=edition, report=pn.readers_report(edition),
                           audience_tag=pn.audience_tag, perfil_labels=User.PERFIL_LABELS)


@editor_bp.route("/<int:edition_id>/enviado")
def enviado(edition_id):
    """Conteúdo exato enviado à IA para gerar o rascunho."""
    edition = db.get_or_404(PatchNoteEdition, edition_id)
    return render_template("novidades_enviado.html", edition=edition)
