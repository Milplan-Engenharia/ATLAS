"""Dispositivos > Solicitar Desbloqueio: formulário de desbloqueio do próprio ATLAS (regras em
atlas/unlock_requests.py), no lugar do formulário do SharePoint.

Quem tem acesso aprovado ao ATLAS preenche os mesmos campos do formulário antigo (patrimônio,
número de série, matrícula e nome do colaborador — o nome vem da view SRA pela matrícula — e o
termo de responsabilidade assinado). Usuário de obra só pede desbloqueio de máquinas das obras
dele. Os dados conferindo, a máquina é desbloqueada na hora e a solicitação vai para a análise
do termo na tela Dispositivos > Geral, como as do SharePoint.

Na tela da solicitação, o solicitante acompanha a situação no Absolute; se a máquina não sair
do bloqueio em CODE_WAIT_MINUTES, pode pedir o código de desbloqueio (registrado no log).
"""
from datetime import datetime, timedelta

from flask import Blueprint, abort, flash, jsonify, redirect, render_template, request, send_file, url_for
from flask_login import current_user, login_required

from atlas.colaboradores import ColaboradoresError, find_by_matricula
from atlas.extensions import db
from atlas.models import UnlockRequest
from atlas.obras import user_filiais
from atlas.timezone import format_brasilia
from atlas.unlock_requests import (
    CODE_WAIT_MINUTES,
    TERMO_MAX_BYTES,
    UnlockFormError,
    absolute_state,
    code_available_at,
    create_form_request,
    reveal_code,
    termo_path,
)

bp = Blueprint("desbloqueio", __name__, url_prefix="/desbloqueio")

HISTORY_DAYS = 90  # solicitações do próprio usuário listadas abaixo do formulário


def _is_sede() -> bool:
    return not current_user.is_obra


def _request_or_404(request_id: int) -> UnlockRequest:
    """Solicitação que o usuário pode ver: a dele; sede vê todas."""
    req = db.session.get(UnlockRequest, request_id)
    if req is None:
        abort(404)
    if req.submitted_by_user_id != current_user.id and not _is_sede():
        abort(404)
    return req


@bp.route("/")
@login_required
def index():
    since = datetime.utcnow() - timedelta(days=HISTORY_DAYS)
    mine = (
        UnlockRequest.query.filter(
            UnlockRequest.submitted_by_user_id == current_user.id, UnlockRequest.submitted_at >= since
        )
        .order_by(UnlockRequest.submitted_at.desc(), UnlockRequest.id.desc())
        .all()
    )
    return render_template(
        "desbloqueio.html",
        mine=mine,
        history_days=HISTORY_DAYS,
        obras=user_filiais(),
        termo_max_mb=TERMO_MAX_BYTES // (1024 * 1024),
        form=request.args,
    )


@bp.route("/enviar", methods=["POST"])
@login_required
def enviar():
    form = request.form
    try:
        req, result = create_form_request(
            current_user,
            patrimonio=form.get("patrimonio", ""),
            serie=form.get("serie", ""),
            matricula=form.get("matricula", ""),
            colaborador_nome=form.get("colaborador_nome", ""),
            termo=request.files.get("termo"),
            allowed_filiais=user_filiais(),
        )
    except UnlockFormError as exc:
        db.session.rollback()
        flash(str(exc), "danger")
        keep = {k: form.get(k, "") for k in ("patrimonio", "serie", "matricula", "colaborador_nome")}
        return redirect(url_for("desbloqueio.index", **keep) + "#formulario")
    for message in result.messages:
        flash(message, "warning")
    if req.status == UnlockRequest.STATUS_REJECTED:
        flash(f"Solicitação recusada: {req.reason}", "danger")
    elif req.status == UnlockRequest.STATUS_PENDING:
        flash("Dados conferidos: o desbloqueio foi enviado ao Absolute. Mantenha a máquina ligada e conectada à internet.",
              "success")
    else:
        flash("Dados conferidos, mas o Absolute não aceitou o desbloqueio agora. O ATLAS tenta de novo sozinho "
              "nos próximos minutos.", "warning")
    return redirect(url_for("desbloqueio.detalhe", request_id=req.id))


@bp.route("/colaborador")
@login_required
def colaborador():
    """Nome do colaborador pela matrícula (view SRA do Protheus) — JSON para o formulário."""
    matricula = (request.args.get("matricula") or "").strip()
    if not matricula:
        return jsonify({"ok": False, "message": "Informe a matrícula."})
    try:
        found = find_by_matricula(matricula)
    except ColaboradoresError as exc:
        return jsonify({"ok": False, "message": f"Não foi possível consultar o Protheus ({exc}). Digite o nome."})
    if not found:
        return jsonify({"ok": False, "message": "Matrícula não encontrada no cadastro de colaboradores."})
    return jsonify({"ok": True, "colaboradores": found})


@bp.route("/<int:request_id>")
@login_required
def detalhe(request_id):
    req = _request_or_404(request_id)
    return render_template(
        "desbloqueio_detalhe.html",
        r=req,
        is_requester=req.submitted_by_user_id == current_user.id,
        wait_minutes=CODE_WAIT_MINUTES,
    )


@bp.route("/<int:request_id>/situacao")
@login_required
def situacao(request_id):
    """Situação no Absolute e quando o código pode ser pedido — consultada pela tela da
    solicitação a cada poucos segundos (o ATLAS reaproveita a consulta por 30 s)."""
    req = _request_or_404(request_id)
    available = code_available_at(req)
    now = datetime.utcnow()
    payload = {
        "status": req.status,
        "status_label": req.status_label,
        "reason": req.reason,
        "code_possible": available is not None,
        "seconds_to_code": max(0, int((available - now).total_seconds())) if available else None,
    }
    if req.device_uid and req.status != UnlockRequest.STATUS_REJECTED:
        state = absolute_state(req)
        payload.update({
            "absolute_ok": state.ok,
            "released": state.released,
            "absolute_status": state.status,
            "absolute_at": format_brasilia(state.at, "%d/%m/%Y %H:%M") if state.at else None,
            "absolute_error": state.error,
        })
    return jsonify(payload)


@bp.route("/<int:request_id>/codigo", methods=["POST"])
@login_required
def codigo(request_id):
    """Código de desbloqueio para o solicitante (regras e log em reveal_code)."""
    req = _request_or_404(request_id)
    if req.submitted_by_user_id != current_user.id:
        abort(404)  # analistas veem o código pela tela Dispositivos > Geral
    code, message = reveal_code(req, current_user.username, as_requester=True)
    return jsonify({"ok": code is not None, "code": code, "message": message})


@bp.route("/<int:request_id>/termo")
@login_required
def termo(request_id):
    req = _request_or_404(request_id)
    path = termo_path(req)
    if path is None:
        abort(404)
    return send_file(
        path,
        mimetype=req.termo_content_type or "application/octet-stream",
        as_attachment=request.args.get("baixar") == "1",
        download_name=req.termo_original_name or f"termo-{req.id}",
        max_age=0,
    )
