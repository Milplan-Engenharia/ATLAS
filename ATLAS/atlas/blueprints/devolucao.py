"""Dispositivos > Solicitar Devolução (regras em atlas/devolucoes.py).

A obra escolhe os itens locados da EMC da filial dela, confirma e registra a solicitação
(status "Entregue na logística - Obra"). O status é por dispositivo (devoluções parciais são
comuns): a lista mostra um dispositivo por linha, com a solicitação de origem (nº, data,
filial, solicitante); cada linha abre o pop-up da solicitação com o andamento daquele
dispositivo, os demais itens e o mapa de movimentação em Excel/PDF.

Ao abrir a tela, o filtro de Status vem com todos os status menos "Devolução Concluída"
(`DEFAULT_STATUS`); o formulário de filtros manda `filtrado=1`, então desmarcar tudo mostra
todos.

Usuário de obra só vê e cria devoluções das obras dele (atlas/obras.py); sede e
administradores veem todas. "Conferir status agora" é da sede (a tarefa agendada da EMC
faz a mesma conferência). A obra pode excluir a solicitação enquanto todos os itens estão na
primeira etapa (`devolucoes.can_delete`).

Sininho em cada linha: liga/desliga o aviso por e-mail das mudanças de status daquele
dispositivo para o usuário logado (rota `sininho`, chamada por fetch).
"""
from flask import Blueprint, Response, abort, flash, jsonify, redirect, render_template, request, url_for
from flask_login import current_user, login_required

from atlas.devolucoes import (
    DevolucaoError,
    available_items,
    can_delete,
    check_status,
    create_request,
    delete_request,
    toggle_watch,
    watched_item_ids,
    map_filename,
    map_pdf,
    item_timeline,
    map_xlsx,
)
from atlas.emc_lookup import branch_names
from atlas.extensions import db
from atlas.models import ReturnRequest, ReturnRequestItem, SyncState
from atlas.obras import can_see_filial, filial_choices, filial_code, user_filiais
from atlas.table_filters import apply_filters, choice_options, read_filters_from_args

bp = Blueprint("devolucao", __name__, url_prefix="/devolucao")

FILTER_COLUMNS = ["dispositivo", "serie", "patrimonio", "filial", "solicitante", "status"]
CHOICE_COLUMNS = ("filial", "status")
# Filtro de Status ao abrir a tela: tudo o que ainda não foi concluído.
DEFAULT_STATUS = [s for s in ReturnRequest.STATUS_ORDER if s != ReturnRequest.STATUS_CONCLUIDA]


def _filiais() -> list[str]:
    """Filiais em que o usuário pode abrir devolução."""
    allowed = user_filiais()
    return sorted(allowed) if allowed is not None else filial_choices(branch_names())


def _visible_requests():
    query = ReturnRequest.query.filter(ReturnRequest.deleted_at.is_(None)).order_by(
        ReturnRequest.requested_at.desc(), ReturnRequest.id.desc()
    )
    allowed = user_filiais()
    if allowed is not None:
        query = query.filter(ReturnRequest.filial.in_(allowed or [""]))
    return query.all()


def _request_or_404(request_id: int) -> ReturnRequest:
    req = db.session.get(ReturnRequest, request_id)
    if req is None or req.deleted_at is not None or not can_see_filial(req.filial):
        abort(404)
    return req


@bp.route("/")
@login_required
def index():
    requests_all = _visible_requests()
    items_all = [i for r in requests_all for i in r.items]
    filters = read_filters_from_args(FILTER_COLUMNS, CHOICE_COLUMNS)
    if not request.args.get("filtrado"):
        filters["status"] = list(DEFAULT_STATUS)
    getters = {
        "dispositivo": lambda i: i.device_name,
        "serie": lambda i: i.numero_serie,
        "patrimonio": lambda i: i.patrimonio,
        "filial": lambda i: i.request.filial,
        "solicitante": lambda i: f"{i.request.requested_by_name or ''}\n{i.request.requested_by}",
        "status": lambda i: i.status,
    }
    filter_options = {
        "filial": choice_options([*_filiais(), *(r.filial for r in requests_all)]),
        "status": list(ReturnRequest.STATUS_LABELS.items()),
    }
    shown = apply_filters(items_all, filters, getters)
    counts = {s: sum(1 for i in items_all if i.status == s) for s in ReturnRequest.STATUS_ORDER}
    return render_template(
        "devolucao.html",
        requests_all=requests_all,
        items_all=items_all,
        items_shown=shown,
        filters=filters,
        filter_options=filter_options,
        counts=counts,
        status_labels=ReturnRequest.STATUS_LABELS,
        status_colors=ReturnRequest.STATUS_COLORS,
        filiais=_filiais(),
        abrir=request.args.get("abrir", type=int),
        watched=watched_item_ids(current_user),
        last_check=max((r.checked_at for r in requests_all if r.checked_at), default=None),
    )


@bp.route("/nova")
@login_required
def nova():
    filiais = _filiais()
    filial = request.args.get("filial") or (filiais[0] if len(filiais) == 1 else "")
    if filial and filial not in filiais:
        abort(404)
    items = available_items(filial) if filial else []
    emc_state = SyncState.query.filter_by(source="emc").first()
    return render_template(
        "devolucao_nova.html",
        filiais=filiais,
        filial=filial,
        filial_codigo=filial_code(filial),
        items=items,
        emc_state=emc_state,
        selected=set(request.args.getlist("patrimonio")),
    )


def _selections_from_form() -> list[tuple[str, str]]:
    return [(p, request.form.get(f"obs_{p}", "")) for p in request.form.getlist("patrimonio") if p]


@bp.route("/nova/confirmar", methods=["POST"])
@login_required
def confirmar():
    """Tela de confirmação: nada é gravado antes do "Confirmar devolução"."""
    filial = request.form.get("filial", "")
    if filial not in _filiais():
        abort(404)
    selections = _selections_from_form()
    if not selections:
        flash("Selecione ao menos um item para devolver.", "warning")
        return redirect(url_for("devolucao.nova", filial=filial))
    by_pat = {i.patrimonio: i for i in available_items(filial)}
    rows = [(by_pat[p], obs) for p, obs in selections if p in by_pat]
    blocked = [item for item, _ in rows if item.open_request is not None]
    return render_template(
        "devolucao_confirmar.html",
        filial=filial,
        rows=rows,
        blocked=blocked,
        observacao=request.form.get("observacao", ""),
    )


@bp.route("/nova/registrar", methods=["POST"])
@login_required
def registrar():
    filial = request.form.get("filial", "")
    if filial not in _filiais():
        abort(404)
    try:
        req = create_request(filial, _selections_from_form(), request.form.get("observacao", ""), current_user)
        db.session.commit()
    except DevolucaoError as exc:
        db.session.rollback()
        flash(str(exc), "danger")
        return redirect(url_for("devolucao.nova", filial=filial))
    flash(f"Devolução {req.numero} registrada com {len(req.items)} item(ns): Entregue na logística - Obra.", "success")
    return redirect(url_for("devolucao.index", abrir=req.id))


@bp.route("/<int:request_id>/detalhe")
@login_required
def detalhe(request_id):
    """Conteúdo do pop-up da solicitação (carregado pela lista). `?item=` = dispositivo cujo
    andamento aparece em destaque (a linha clicada na lista)."""
    req = _request_or_404(request_id)
    item_id = request.args.get("item", type=int)
    item = next((i for i in req.items if i.id == item_id), None)
    if item is None and len(req.items) == 1:
        item = req.items[0]
    from atlas.locacoes import rentals_for_return

    return render_template("_devolucao_detalhe.html", req=req, item=item,
                           timeline=item_timeline(item) if item else None, can_delete=can_delete(req, current_user),
                           locacoes=rentals_for_return(req))


@bp.route("/<int:request_id>/mapa.xlsx")
@login_required
def mapa_xlsx(request_id):
    req = _request_or_404(request_id)
    return Response(
        map_xlsx(req),
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment; filename={map_filename(req, 'xlsx')}"},
    )


@bp.route("/<int:request_id>/mapa.pdf")
@login_required
def mapa_pdf(request_id):
    req = _request_or_404(request_id)
    return Response(
        map_pdf(req),
        mimetype="application/pdf",
        headers={"Content-Disposition": f"inline; filename={map_filename(req, 'pdf')}"},
    )


@bp.route("/<int:request_id>/excluir", methods=["POST"])
@login_required
def excluir(request_id):
    """Exclui a solicitação (administradores, ou a obra enquanto todos os itens estão na primeira
    etapa; a confirmação é pedida no pop-up)."""
    req = _request_or_404(request_id)
    if not can_delete(req, current_user):
        flash("A solicitação só pode ser excluída pela obra enquanto todos os itens estão em "
              "\"Entregue na logística - Obra\". Depois disso, só administradores do ATLAS.", "danger")
        return redirect(url_for("devolucao.index"))
    delete_request(req, current_user)
    flash(f"Solicitação {req.numero} ({req.filial}, {len(req.items)} item(ns)) excluída. "
          "Os itens ficam livres para uma nova devolução.", "success")
    return redirect(url_for("devolucao.index"))


@bp.route("/item/<int:item_id>/sininho", methods=["POST"])
@login_required
def sininho(item_id):
    """Liga/desliga o aviso por e-mail das mudanças de status do dispositivo (JSON)."""
    item = db.session.get(ReturnRequestItem, item_id)
    if item is None or item.request.deleted_at is not None or not can_see_filial(item.request.filial):
        return jsonify({"ok": False, "message": "Dispositivo não encontrado."}), 404
    on = toggle_watch(item, current_user)
    message = (f"Aviso ligado: você recebe e-mail quando o status do patrimônio {item.patrimonio} mudar."
               if on else f"Aviso do patrimônio {item.patrimonio} desligado.")
    if on and not current_user.email:
        message += " Atenção: seu usuário não tem e-mail cadastrado — peça a um administrador para incluir."
    return jsonify({"ok": True, "on": on, "message": message})


@bp.route("/conferir", methods=["POST"])
@login_required
def atualizar_status():
    """Confere agora o andamento (view do Protheus + API da EMC). Só sede (atlas/obras.py)."""
    result = check_status()
    flash(f"Devoluções: {result.summary}", "warning" if result.errors else "success")
    return redirect(url_for("devolucao.index"))
