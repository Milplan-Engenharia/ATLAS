"""Dispositivos > Solicitar Locação (regras em atlas/locacoes.py; NF-e em atlas/nfs_emc.py).

Mesmo desenho da Solicitar Devolução: a lista mostra uma vaga (equipamento pedido) por linha,
com a solicitação de origem; cada linha abre o pop-up da solicitação (andamento da vaga,
demais vagas, "De Acordo", histórico e as ações de cada perfil).

- Obra: abre para as obras dela, corrige e reenvia a rejeitada, exclui enquanto não foi à EMC,
  troca patrimônios entre vagas e confirma o recebimento.
- Sede: abre para qualquer obra (vai direto à EMC), aprova/rejeita, edita a justificativa da Troca
  antes do envio, reenvia o e-mail, reorganiza
  os patrimônios entre vagas, confirma "Recebido na sede"/"Enviado à obra", encerra saldo e trata
  os "Recebidos sem solicitação" (rotas de sede em atlas/obras.py::SEDE_ONLY_ENDPOINTS).
- Sininho em cada linha (qualquer perfil): liga/desliga o aviso das mudanças de status da vaga
  para o usuário logado (rota `sininho`, chamada por fetch). Quem pediu já começa com ele ligado.
"""
from flask import Blueprint, abort, flash, jsonify, redirect, render_template, request, send_file, url_for
from flask_login import current_user, login_required

from atlas import device_type
from atlas import locacoes as L
from atlas.emc_lookup import branch_names
from atlas.extensions import db
from atlas.models import EmcRemessa, EmcRemessaItem, RentalRequest, RentalSlot
from atlas.obras import can_see_filial, filial_choices, user_filiais
from atlas.table_filters import apply_filters, choice_options, read_filters_from_args

bp = Blueprint("locacao", __name__, url_prefix="/locacao")

FILTER_COLUMNS = ["solicitacao", "filial", "tipo", "colaborador", "patrimonio", "solicitante", "status", "situacao"]
CHOICE_COLUMNS = ("filial", "tipo", "status", "situacao")
DONE_STATUSES = (RentalRequest.STATUS_ATENDIDA, RentalRequest.STATUS_ENCERRADA)


def _filiais() -> list[str]:
    allowed = user_filiais()
    return sorted(allowed) if allowed is not None else filial_choices(branch_names())


def _request_or_404(request_id: int) -> RentalRequest:
    req = db.session.get(RentalRequest, request_id)
    if req is None or req.deleted_at is not None or not can_see_filial(req.filial):
        abort(404)
    return req


def _back(req: RentalRequest | None = None):
    target = request.form.get("voltar") or ""
    if target.startswith("/") and not target.startswith("//"):
        return redirect(target)
    return redirect(url_for("locacao.index", abrir=req.id if req else None))


def _flash_error(exc: L.LocacaoError) -> None:
    for message in exc.errors:
        flash(message, "danger")


@bp.route("/")
@login_required
def index():
    reqs = L.visible_requests(user_filiais())
    slots_all = [s for r in reqs for s in r.slots]
    filters = read_filters_from_args(FILTER_COLUMNS, CHOICE_COLUMNS)
    if not request.args.get("filtrado"):
        filters["situacao"] = [s for s in RentalRequest.STATUS_ORDER if s not in DONE_STATUSES]
    getters = {
        "solicitacao": lambda s: s.request.numero,
        "filial": lambda s: s.request.filial,
        "tipo": lambda s: s.tipo,
        "colaborador": lambda s: s.colaborador,
        "patrimonio": lambda s: f"{s.patrimonio or ''} {s.patrimonio_substituir or ''}",
        "solicitante": lambda s: f"{s.request.requested_by_name or ''}\n{s.request.requested_by}",
        "status": lambda s: "encerrado" if s.is_cancelled else s.status,
        "situacao": lambda s: s.request.status,
    }
    filter_options = {
        "filial": choice_options([*_filiais(), *(r.filial for r in reqs)]),
        "tipo": list(L.TIPO_LABELS.items()),
        "status": [*RentalSlot.STATUS_LABELS.items(), ("encerrado", "Saldo encerrado")],
        "situacao": list(RentalRequest.STATUS_LABELS.items()),
    }
    shown = apply_filters(slots_all, filters, getters)
    counts = {s: sum(1 for x in slots_all if x.status == s and not x.is_cancelled) for s in RentalSlot.STATUS_ORDER}
    pendentes_sede = None
    if not current_user.is_obra:
        pendentes_sede = {"aprovacao": len(L.awaiting_approval_requests()), "recebidos": len(L.pending_items())}
    return render_template(
        "locacao.html",
        reqs=reqs,
        slots_all=slots_all,
        slots_shown=shown,
        filters=filters,
        filter_options=filter_options,
        counts=counts,
        slot_labels=RentalSlot.STATUS_LABELS,
        slot_colors=RentalSlot.STATUS_COLORS,
        tipo_labels=L.TIPO_LABELS,
        filiais=_filiais(),
        abrir=request.args.get("abrir", type=int),
        pendentes_sede=pendentes_sede,
        devolucoes_pendentes=L.pending_returns(user_filiais()),
        watched=L.watched_slot_ids(current_user),
    )


@bp.route("/vaga/<int:slot_id>/sininho", methods=["POST"])
@login_required
def sininho(slot_id):
    """Liga/desliga o aviso (e-mail + sininho do topo) das mudanças de status da vaga (JSON)."""
    slot = db.session.get(RentalSlot, slot_id)
    if slot is None or slot.request.deleted_at is not None or not can_see_filial(slot.request.filial):
        return jsonify({"ok": False, "message": "Vaga não encontrada."}), 404
    on = L.toggle_watch(slot, current_user)
    label = f"{slot.request.numero} — {L.slot_label(slot)}"
    message = (f"Aviso ligado: você é avisado quando o status da vaga {label} mudar." if on
               else f"Aviso da vaga {label} desligado.")
    if on and not current_user.email:
        message += " Atenção: seu usuário não tem e-mail cadastrado — o aviso aparece só no sininho do ATLAS."
    return jsonify({"ok": True, "on": on, "message": message})


def _form_context(filial: str, req: RentalRequest | None = None, data: L.RequestInput | None = None,
                  values: dict | None = None):
    if data is not None:
        lines = data.lines
        values = values or {}
        observacao = data.observacao
        modalidade = data.modalidade or request.form.get("modalidade") or ""
    elif req is not None:
        fv = L.form_values(req)
        lines, values, observacao, modalidade = fv["lines"], fv["values"], fv["observacao"], fv["modalidade"]
    else:
        lines, values, observacao, modalidade = [], {}, "", RentalSlot.MOTIVO_AQUISICAO
    patrimonios = sorted(L.contract_patrimonios(filial).values(), key=lambda i: i.imobilizado) if filial else []
    return dict(
        filiais=_filiais(), filial=filial, req=req, lines=lines, values=values, observacao=observacao, modalidade=modalidade,
        tipos=L.TIPOS, tipo_labels=L.TIPO_LABELS, motivos=RentalSlot.MOTIVO_LABELS,
        perfis=RentalSlot.PERFIL_LABELS, perfis_justificativa=list(RentalSlot.PERFIS_COM_JUSTIFICATIVA),
        patrimonios=patrimonios, patrimonio_tipos={p.imobilizado: device_type.rental_tipo(p.modelo) for p in patrimonios},
        accept=L.DE_ACORDO_ACCEPT, max_mb=L.DE_ACORDO_MAX_BYTES // (1024 * 1024),
        needs_approval=L.needs_approval(current_user), reposted=data is not None,
    )


def _posted_values() -> dict:
    return {k: v for k, v in request.form.items() if "__" in k}


@bp.route("/nova", methods=["GET", "POST"])
@login_required
def nova():
    filiais = _filiais()
    if request.method == "GET":
        filial = request.args.get("filial") or (filiais[0] if len(filiais) == 1 else "")
        if filial and filial not in filiais:
            abort(404)
        return render_template("locacao_form.html", **_form_context(filial))
    filial = request.form.get("filial", "")
    data = L.read_form(request.form)
    try:
        req = L.create_request(filial, data, request.files.get("de_acordo"), current_user, filiais)
        db.session.commit()
    except L.LocacaoError as exc:
        db.session.rollback()
        _flash_error(exc)
        if filial not in filiais:
            filial = ""
        return render_template("locacao_form.html", **_form_context(filial, data=data, values=_posted_values())), 400
    if L.needs_approval(current_user):
        flash(f"Solicitação {req.numero} registrada: aguardando a aprovação da sede.", "success")
    else:
        outcome = L.send_to_emc(req, current_user.username)
        flash(outcome.message, "success" if outcome.ok else "warning")
    return redirect(url_for("locacao.index", abrir=req.id))


@bp.route("/<int:request_id>/corrigir", methods=["GET", "POST"])
@login_required
def corrigir(request_id):
    req = _request_or_404(request_id)
    if not L.can_edit(req, current_user):
        flash("Só o solicitante corrige, e só solicitações rejeitadas.", "danger")
        return redirect(url_for("locacao.index", abrir=req.id))
    if request.method == "GET":
        return render_template("locacao_form.html", **_form_context(req.filial, req=req))
    data = L.read_form(request.form)
    try:
        L.resubmit(req, data, request.files.get("de_acordo"), current_user, [req.filial])
        db.session.commit()
    except L.LocacaoError as exc:
        db.session.rollback()
        _flash_error(exc)
        return render_template("locacao_form.html",
                               **_form_context(req.filial, req=req, data=data, values=_posted_values())), 400
    flash(f"Solicitação {req.numero} corrigida e reenviada para a aprovação da sede.", "success")
    return redirect(url_for("locacao.index", abrir=req.id))


@bp.route("/<int:request_id>/detalhe")
@login_required
def detalhe(request_id):
    req = _request_or_404(request_id)
    slot_id = request.args.get("vaga", type=int)
    slot = next((s for s in req.slots if s.id == slot_id), None)
    if slot is None and len(req.slots) == 1:
        slot = req.slots[0]
    returns_cache = L._open_returns_by_patrimonio()
    items = {i.id: i for i in EmcRemessaItem.query.filter(
        EmcRemessaItem.id.in_([s.remessa_item_id for s in req.slots if s.remessa_item_id] or [0])).all()}
    by_tipo = {}
    for s in req.slots:
        if s.patrimonio:
            by_tipo.setdefault(s.tipo, []).append(s.patrimonio)
    can_edit_pat = L.can_edit_patrimonio_substituir(req, current_user)
    contrato_by_tipo = {}  # sugestões da correção do patrimônio a substituir, por tipo
    if can_edit_pat:
        for i in sorted(L.contract_patrimonios(req.filial).values(), key=lambda i: i.imobilizado):
            contrato_by_tipo.setdefault(device_type.rental_tipo(i.modelo), []).append(i)
    return render_template(
        "_locacao_detalhe.html", req=req, slot=slot, timeline=L.slot_timeline(slot) if slot else None,
        tipo_labels=L.TIPO_LABELS, items=items, absolute=L.absolute_by_slot(req.slots),
        returns={s.id: L.linked_return(s, returns_cache) for s in req.slots if s.patrimonio_substituir},
        children=L.children_by_parent(req), patrimonios_by_tipo=by_tipo,
        can_approve=L.can_approve(req, current_user), can_edit=L.can_edit(req, current_user),
        can_edit_just=L.can_edit_justificativa(req, current_user),
        can_edit_pat=can_edit_pat, contrato_by_tipo=contrato_by_tipo,
        can_delete=L.can_delete(req, current_user), can_confirm=L.can_confirm_receipt(req, current_user),
        is_sede=not current_user.is_obra, slot_label=L.slot_label, slot_name=L.slot_name,
    )


@bp.route("/<int:request_id>/de-acordo")
@login_required
def de_acordo(request_id):
    req = _request_or_404(request_id)
    path = L.de_acordo_path(req)
    if path is None:
        abort(404)
    inline = (req.de_acordo_type or "").startswith(("image/", "application/pdf"))
    return send_file(path, mimetype=req.de_acordo_type or "application/octet-stream",
                     as_attachment=not inline or request.args.get("baixar") == "1",
                     download_name=req.de_acordo_name or f"de-acordo-{req.numero}", max_age=0)


def _justificativas_from_form() -> dict[int, str]:
    return {int(k[5:]): v for k, v in request.form.items() if k.startswith("just_") and k[5:].isdigit()}


@bp.route("/<int:request_id>/justificativas", methods=["POST"])
@login_required
def justificativas(request_id):
    """Sede: corrige a justificativa das vagas de Troca antes do envio à EMC."""
    req = _request_or_404(request_id)
    try:
        n = L.edit_justificativas(req, _justificativas_from_form(), current_user)
        db.session.commit()
    except L.LocacaoError as exc:
        db.session.rollback()
        _flash_error(exc)
        return _back(req)
    flash(f"Justificativa de {n} vaga(s) atualizada." if n else "Nenhuma mudança nas justificativas.", "success")
    return _back(req)


@bp.route("/<int:request_id>/patrimonios-substituir", methods=["POST"])
@login_required
def patrimonios_substituir(request_id):
    """Sede: corrige o patrimônio a substituir das vagas de Troca (em qualquer etapa)."""
    req = _request_or_404(request_id)
    values = {int(k[4:]): v for k, v in request.form.items() if k.startswith("pat_") and k[4:].isdigit()}
    try:
        n = L.edit_patrimonios_substituir(req, values, current_user)
        db.session.commit()
    except L.LocacaoError as exc:
        db.session.rollback()
        _flash_error(exc)
        return _back(req)
    flash(f"Patrimônio a substituir corrigido em {n} vaga(s)." if n else "Nenhuma mudança no patrimônio a substituir.",
          "success")
    return _back(req)


@bp.route("/<int:request_id>/aprovar", methods=["POST"])
@login_required
def aprovar(request_id):
    """Aprova e envia à EMC; grava antes as justificativas editadas no pop-up."""
    req = _request_or_404(request_id)
    try:
        L.edit_justificativas(req, _justificativas_from_form(), current_user)
        L.approve(req, current_user)
        db.session.commit()
    except L.LocacaoError as exc:
        db.session.rollback()
        _flash_error(exc)
        return _back(req)
    outcome = L.send_to_emc(req, current_user.username)
    flash(outcome.message, "success" if outcome.ok else "warning")
    return _back(req)


@bp.route("/<int:request_id>/rejeitar", methods=["POST"])
@login_required
def rejeitar(request_id):
    req = _request_or_404(request_id)
    try:
        L.reject(req, current_user, request.form.get("justificativa", ""))
        db.session.commit()
    except L.LocacaoError as exc:
        db.session.rollback()
        _flash_error(exc)
        return _back(req)
    flash(f"Solicitação {req.numero} rejeitada. O solicitante pode corrigir e reenviar.", "success")
    return _back(req)


@bp.route("/<int:request_id>/enviar-emc", methods=["POST"])
@login_required
def enviar_emc(request_id):
    req = _request_or_404(request_id)
    try:
        L.edit_justificativas(req, _justificativas_from_form(), current_user)
        db.session.commit()
    except L.LocacaoError as exc:
        db.session.rollback()
        _flash_error(exc)
        return _back(req)
    outcome = L.send_to_emc(req, current_user.username)
    flash(outcome.message, "success" if outcome.ok else "danger")
    return _back(req)


@bp.route("/<int:request_id>/email")
@login_required
def email_preview(request_id):
    """Como fica o e-mail para a EMC (assunto e corpo), sem enviar."""
    req = _request_or_404(request_id)
    return render_template("locacao_email_preview.html", req=req, subject=L.email_subject(req), html=L.email_html(req))


@bp.route("/<int:request_id>/excluir", methods=["POST"])
@login_required
def excluir(request_id):
    req = _request_or_404(request_id)
    if not L.can_delete(req, current_user):
        flash("A solicitação só pode ser excluída pelo solicitante antes de ir para a EMC (depois, só administradores).",
              "danger")
        return redirect(url_for("locacao.index", abrir=req.id))
    L.delete_request(req, current_user)
    flash(f"Solicitação {req.numero} excluída.", "success")
    return redirect(url_for("locacao.index"))


@bp.route("/<int:request_id>/encerrar-saldo", methods=["POST"])
@login_required
def encerrar_saldo(request_id):
    req = _request_or_404(request_id)
    try:
        n = L.close_saldo(req, current_user, request.form.get("motivo", ""))
        db.session.commit()
    except L.LocacaoError as exc:
        db.session.rollback()
        _flash_error(exc)
        return _back(req)
    flash(f"Saldo de {req.numero} encerrado: {n} vaga(s).", "success")
    return _back(req)


def _mapping_from_form(req: RentalRequest) -> dict[int, str]:
    ids = {s.id for s in req.slots}
    mapping = {}
    for key, value in request.form.items():
        if key.startswith("vaga_") and key[5:].isdigit() and int(key[5:]) in ids:
            mapping[int(key[5:])] = value
    return mapping


@bp.route("/<int:request_id>/reorganizar", methods=["POST"])
@login_required
def reorganizar(request_id):
    """Sede: redistribui os patrimônios entre as vagas do mesmo tipo (antes do despacho)."""
    req = _request_or_404(request_id)
    if current_user.is_obra:
        abort(403)
    try:
        n = L.reassign(req, _mapping_from_form(req), current_user)
        db.session.commit()
    except L.LocacaoError as exc:
        db.session.rollback()
        _flash_error(exc)
        return _back(req)
    flash(f"{n} vaga(s) com patrimônio trocado." if n else "Nenhuma mudança nas vagas.", "success")
    return _back(req)


@bp.route("/<int:request_id>/receber", methods=["POST"])
@login_required
def receber(request_id):
    """Confirmação do recebimento (obra ou sede): aplica as trocas de patrimônio entre vagas e
    conclui as vagas marcadas."""
    req = _request_or_404(request_id)
    try:
        swapped = L.reassign(req, _mapping_from_form(req), current_user)
        done = L.confirm_receipt(req, [int(v) for v in request.form.getlist("concluir") if v.isdigit()], current_user)
        db.session.commit()
    except L.LocacaoError as exc:
        db.session.rollback()
        _flash_error(exc)
        return _back(req)
    msg = f"Recebimento confirmado: {done} vaga(s) concluída(s)" + (f", {swapped} com patrimônio trocado" if swapped else "")
    flash(msg + ".", "success")
    return _back(req)


def _slot_or_404(slot_id: int) -> RentalSlot:
    slot = db.session.get(RentalSlot, slot_id)
    if slot is None:
        abort(404)
    _request_or_404(slot.request_id)
    return slot


@bp.route("/vaga/<int:slot_id>/sede", methods=["POST"])
@login_required
def vaga_sede(slot_id):
    slot = _slot_or_404(slot_id)
    try:
        L.confirm_received_sede(slot, current_user)
        db.session.commit()
        flash(f"Patrimônio {slot.patrimonio}: recebido na sede.", "success")
    except L.LocacaoError as exc:
        db.session.rollback()
        _flash_error(exc)
    return _back(slot.request)


@bp.route("/vaga/<int:slot_id>/envio-obra", methods=["POST"])
@login_required
def vaga_envio_obra(slot_id):
    slot = _slot_or_404(slot_id)
    try:
        L.confirm_sent_obra(slot, current_user)
        db.session.commit()
        flash(f"Patrimônio {slot.patrimonio}: enviado à obra.", "success")
    except L.LocacaoError as exc:
        db.session.rollback()
        _flash_error(exc)
    return _back(slot.request)


# --- recebidos (sede) ---------------------------------------------------------------------------


@bp.route("/recebidos")
@login_required
def recebidos():
    aba = request.args.get("aba") if request.args.get("aba") in ("aguardando", "removidos") else "pendencias"
    pending = L.pending_items()
    waiting = L.waiting_items()
    items = {"pendencias": pending, "aguardando": waiting, "removidos": []}[aba]
    removed = L.removed_items() if aba == "removidos" else []
    candidates = {i.id: L.candidate_requests(i.remessa.filial, i.tipo) for i in items}
    suggested_ids = {i.suggested_request_id for i in items if i.suggested_request_id}
    requests_by_id = {r.id: r for rs in candidates.values() for r in rs}
    requests_by_id.update({r.id: r for r in RentalRequest.query.filter(RentalRequest.id.in_(suggested_ids)).all()}
                          if suggested_ids else {})
    remessas = EmcRemessa.query.order_by(EmcRemessa.created_at.desc()).limit(30).all()
    from atlas.comprovantes_emc import get_config

    return render_template(
        "locacao_recebidos.html", aba=aba, items=items, removed=removed, candidates=candidates,
        requests_by_id=requests_by_id, counts={"pendencias": len(pending), "aguardando": len(waiting),
                                               "removidos": L.removed_count()},
        remessas=remessas, tipo_labels=L.TIPO_LABELS, fora_motivos=EmcRemessaItem.FORA_MOTIVOS,
        aguardando_dias=L.AGUARDANDO_DIAS, nf_config=get_config(),
        all_open=[r for r in L.visible_requests(None) if r.status in RentalRequest.OPEN_AT_EMC],
    )


def _item_or_404(item_id: int) -> EmcRemessaItem:
    item = db.session.get(EmcRemessaItem, item_id)
    if item is None:
        abort(404)
    return item


@bp.route("/item/<int:item_id>/vincular", methods=["POST"])
@login_required
def item_vincular(item_id):
    item = _item_or_404(item_id)
    req = db.session.get(RentalRequest, request.form.get("request_id", type=int) or 0)
    if req is None:
        flash("Escolha a solicitação.", "danger")
        return redirect(url_for("locacao.recebidos"))
    try:
        slot = L.confirm_link(item, req, current_user)
    except L.LocacaoError as exc:
        db.session.rollback()
        _flash_error(exc)
        return redirect(url_for("locacao.recebidos"))
    flash(f"Patrimônio {item.patrimonio} vinculado a {req.numero} ({L.slot_label(slot)}).", "success")
    return _back(req) if request.form.get("voltar") else redirect(url_for("locacao.recebidos"))


@bp.route("/item/<int:item_id>/desvincular", methods=["POST"])
@login_required
def item_desvincular(item_id):
    item = _item_or_404(item_id)
    slot = db.session.get(RentalSlot, item.slot_id) if item.slot_id else None
    try:
        L.unlink(item, current_user)
    except L.LocacaoError as exc:
        db.session.rollback()
        _flash_error(exc)
    else:
        flash(f"Patrimônio {item.patrimonio} desvinculado: está em Recebidos sem solicitação.", "success")
    return _back(slot.request if slot else None)


def _motivo_from_form() -> str:
    motivo = request.form.get("motivo", "").strip()
    detalhe = request.form.get("detalhe", "").strip()
    return " — ".join(p for p in (motivo, detalhe) if p and p != "Outro") or ("Outro" if motivo == "Outro" else "")


@bp.route("/recebidos/remover", methods=["POST"])
@login_required
def remover_pendencias():
    """Tira da lista de pendências os patrimônios marcados (um ou vários)."""
    ids = [int(v) for v in request.form.getlist("item_id") if v.isdigit()]
    items = EmcRemessaItem.query.filter(EmcRemessaItem.id.in_(ids)).all() if ids else []
    aba = request.form.get("aba") or None
    if not items:
        flash("Marque ao menos um patrimônio.", "warning")
        return redirect(url_for("locacao.recebidos", aba=aba))
    try:
        count = L.remove_items(items, _motivo_from_form(), current_user)
    except L.LocacaoError as exc:
        db.session.rollback()
        _flash_error(exc)
    else:
        flash(f"{count} patrimônio(s) removido(s) da lista de pendências. Eles ficam na aba Removidos e voltam "
              "sozinhos se um comprovante citar o número de uma solicitação.", "success")
    return redirect(url_for("locacao.recebidos", aba=aba))


@bp.route("/item/<int:item_id>/fora", methods=["POST"])
@login_required
def item_fora(item_id):
    item = _item_or_404(item_id)
    try:
        L.mark_fora(item, _motivo_from_form(), current_user)
        flash(f"Patrimônio {item.patrimonio} removido da lista de pendências.", "success")
    except L.LocacaoError as exc:
        db.session.rollback()
        _flash_error(exc)
    return redirect(url_for("locacao.recebidos"))


@bp.route("/item/<int:item_id>/restaurar", methods=["POST"])
@login_required
def item_restaurar(item_id):
    item = _item_or_404(item_id)
    try:
        L.restore_item(item, current_user)
        flash(f"Patrimônio {item.patrimonio} de volta à lista de pendências.", "success")
    except L.LocacaoError as exc:
        db.session.rollback()
        _flash_error(exc)
    return redirect(url_for("locacao.recebidos", aba="removidos"))


@bp.route("/item/<int:item_id>/tipo", methods=["POST"])
@login_required
def item_tipo(item_id):
    item = _item_or_404(item_id)
    try:
        L.set_item_tipo(item, request.form.get("tipo", ""), current_user)
        flash(f"Patrimônio {item.patrimonio}: tipo {L.TIPO_LABELS.get(item.tipo)} — {item.vinculo_label}.", "success")
    except L.LocacaoError as exc:
        db.session.rollback()
        _flash_error(exc)
    return redirect(url_for("locacao.recebidos"))


@bp.route("/ler-nfs", methods=["POST"])
@login_required
def ler_nfs():
    from atlas.nfs_emc import process_nfs

    result = process_nfs()
    if result.error:
        db.session.rollback()
        flash(f"NF-e da EMC: {result.error}", "danger")
    else:
        flash(f"NF-e da EMC: {result.summary}", "success")
    return redirect(url_for("locacao.recebidos"))


@bp.route("/importar-xml", methods=["POST"])
@login_required
def importar_xml():
    """Sede: importa à mão o XML de uma NF-e de remessa (mesma regra da leitura do e-mail)."""
    if current_user.is_obra:
        abort(403)
    from atlas.comprovantes_emc import get_config
    from atlas.nfs_emc import NfsResult, process_content

    files = [f for f in request.files.getlist("xml") if f and f.filename]
    if not files:
        flash("Escolha o arquivo XML da NF-e.", "warning")
        return redirect(url_for("locacao.recebidos"))
    result = NfsResult()
    for f in files:
        try:
            numero = process_content(f.filename, f.read(5 * 1024 * 1024), get_config().nf_emitente_cnpj, result)
        except L.NfeError as exc:
            db.session.rollback()
            flash(f"{f.filename}: {exc}", "danger")
            continue
        if not numero:
            flash(f"{f.filename}: não é uma NF-e de remessa de locação da EMC (natureza da operação ou emitente).",
                  "warning")
    if result.nfs:
        flash(f"{result.nfs} NF(s) importada(s): {result.linked} patrimônio(s) vinculado(s), {result.waiting} "
              f"aguardando o comprovante de entrega, {result.suggested} a confirmar, {result.unmatched} sem "
              "solicitação.", "success")
    return redirect(url_for("locacao.recebidos"))


@bp.route("/conferir", methods=["POST"])
@login_required
def conferir():
    result = L.check_progress()
    flash(result.summary.replace("Locações: ", "Conferência do envio à obra: "),
          "warning" if result.error else "success")
    return _back()
