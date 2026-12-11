"""Dispositivos > Bloqueio/Desbloqueio: formulário de desbloqueio do próprio ATLAS (regras em
atlas/unlock_requests.py), no lugar do formulário do SharePoint, e o pedido de bloqueio
(atlas/block_requests.py). A tela é a mesma: o usuário escolhe a operação (`?operacao=`).

Bloqueio: patrimônio, número de série e observação (justificativa). Não é automático — fica
aguardando a aprovação de um analista da sede (Início, Dispositivos > Geral e aviso no widget).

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

from atlas.block_requests import cancel_block, create_block_request
from atlas.colaboradores import ColaboradoresError, find_by_matricula
from atlas.extensions import db
from atlas.models import BlockRequest, UnlockRequest
from atlas.obras import user_filiais
from atlas.protheus_patrimonios import send_for
from atlas.timezone import format_brasilia
from atlas.unlock_requests import (
    CODE_WAIT_MINUTES,
    TERMO_MAX_BYTES,
    UnlockFormError,
    absolute_state,
    check_machine,
    code_available_at,
    create_form_request,
    reveal_code,
    termo_path,
)

bp = Blueprint("desbloqueio", __name__, url_prefix="/desbloqueio")

HISTORY_DAYS = 90  # solicitações do próprio usuário listadas abaixo do formulário
OPERACAO_DESBLOQUEIO = "desbloqueio"
OPERACAO_BLOQUEIO = "bloqueio"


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
    mine_blocks = (
        BlockRequest.query.filter(
            BlockRequest.submitted_by_user_id == current_user.id, BlockRequest.submitted_at >= since
        )
        .order_by(BlockRequest.submitted_at.desc(), BlockRequest.id.desc())
        .all()
    )
    operacao = OPERACAO_BLOQUEIO if request.args.get("operacao") == OPERACAO_BLOQUEIO else OPERACAO_DESBLOQUEIO
    return render_template(
        "desbloqueio.html",
        operacao=operacao,
        mine=mine,
        mine_blocks=mine_blocks,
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


@bp.route("/bloqueio/enviar", methods=["POST"])
@login_required
def enviar_bloqueio():
    form = request.form
    try:
        req = create_block_request(
            current_user,
            patrimonio=form.get("patrimonio", ""),
            serie=form.get("serie", ""),
            observacao=form.get("observacao", ""),
            allowed_filiais=user_filiais(),
        )
    except UnlockFormError as exc:
        db.session.rollback()
        flash(str(exc), "danger")
        keep = {k: form.get(k, "") for k in ("patrimonio", "serie", "observacao")}
        return redirect(url_for("desbloqueio.index", operacao=OPERACAO_BLOQUEIO, **keep) + "#formulario")
    flash(
        f"Solicitação de bloqueio nº {req.id} enviada ({req.device_name}). Um analista da TI da sede vai analisar; "
        "acompanhe a situação em \"Minhas solicitações\".",
        "success",
    )
    return redirect(url_for("desbloqueio.index", operacao=OPERACAO_BLOQUEIO) + "#minhas")


@bp.route("/bloqueio/<int:request_id>/cancelar", methods=["POST"])
@login_required
def cancelar_bloqueio(request_id):
    req = db.session.get(BlockRequest, request_id)
    if req is None or req.submitted_by_user_id != current_user.id:
        abort(404)
    if req.status != BlockRequest.STATUS_PENDING:
        flash("Só solicitações aguardando aprovação podem ser canceladas.", "warning")
    else:
        cancel_block(req, current_user.username)
        flash(f"Solicitação de bloqueio nº {req.id} cancelada.", "success")
    return redirect(url_for("desbloqueio.index", operacao=OPERACAO_BLOQUEIO) + "#minhas")


@bp.route("/conferir")
@login_required
def conferir():
    """Conferência imediata do patrimônio x número de série com a base do ATLAS (EMC + Absolute),
    chamada pela tela ao preencher os dois campos — o mesmo `check_machine` do envio, que não
    registra nada quando os dados não batem."""
    patrimonio = (request.args.get("patrimonio") or "").strip()
    serie = (request.args.get("serie") or "").strip()
    if not patrimonio or not serie:
        return jsonify({"ok": False, "message": "Informe o patrimônio e o número de série."})
    try:
        device, filial = check_machine(patrimonio, serie, user_filiais())
    except UnlockFormError as exc:
        return jsonify({"ok": False, "message": str(exc)})
    return jsonify({"ok": True, "maquina": device.device_name, "obra": filial,
                    "message": f"Dados conferidos: {device.device_name}{f' ({filial})' if filial else ''}."})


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
        # Registro do equipamento na ZZ4 do Protheus: só a sede acompanha.
        protheus_send=send_for(req.id) if _is_sede() else None,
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
