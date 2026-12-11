"""Dispositivos (tela aberta pelo menu "Dispositivos"; blueprint "geral").

Todos os dispositivos com agente ativo no Absolute, sem regra de conformidade: serve
para o bloqueio/desbloqueio avulso de qualquer máquina, com a mesma seleção, tela de
confirmação e audit_log dos outros módulos. Cada linha expande para mostrar os detalhes
que o Absolute informa (último IP, última localização, processador e memória), gravados
no cache `devices` pelo mesmo "Atualizar dados" (`data_sync.sync_absolute`).

Também é a tela oficial das solicitações de desbloqueio enviadas pelo formulário das
filiais (`atlas/unlock_requests.py`): seção "Pendentes de aprovação" no topo e uma chave
que troca a lista de dispositivos pela lista de todas as solicitações (`?visao=solicitacoes`).
Nessa lista, a coluna Protheus mostra o registro do equipamento na ZZ4 depois do termo aprovado
(atlas/protheus_patrimonios.py), com "Reenviar" para o que ficou pendente ou deu erro.
As solicitações de bloqueio das obras (`atlas/block_requests.py`) também ficam nessa seção:
o analista aprova (tela de confirmação -> bloqueio no Absolute) ou recusa.

Coluna "Última ação": última ação de bloqueio/desbloqueio da máquina feita por qualquer
tela do ATLAS (módulos, Registro > Desfazer, formulários) — não só por esta tela.

Histórico de movimentação entre obras (atlas/emc_movimentos.py, montado com os snapshots da
EMC): nos detalhes de cada máquina e no quadro "Movimentações entre obras" (perfil Obra: só as
que envolvem as obras do usuário).
"""
import csv
import io

from flask import Blueprint, Response, current_app, flash, jsonify, redirect, render_template, request, url_for
from flask_login import current_user, login_required

from atlas.block_requests import approve_block, pending_block_requests, reject_block
from atlas.block_actions import (
    LAST_ACTION_LABELS,
    freeze_devices,
    last_action_label,
    latest_audit_by_device,
    remove_freeze,
)
from atlas.emc_lookup import branch_names, build_emc_columns_by_device, normalize_serial_key
from atlas.emc_movimentos import (
    history_by_serial_key,
    history_start,
    locations_by_serial_key,
    recent_movements,
    safe_process_pending,
)
from atlas.extensions import db
from atlas.obras import devices_for_user, filial_choices
from atlas.models import AbsoluteCredential, BlockRequest, Device, ProtheusAssetSend, SyncState, UnlockRequest
from atlas.protheus_patrimonios import resend, send_for, sends_by_request
from atlas.sync_ui import flash_sync_wait, run_sync_all, sync_blocked_until
from atlas.table_filters import apply_filters, choice_options, read_filters_from_args
from atlas.timezone import format_brasilia
from atlas.unlock_requests import approve, get_config, pending_requests, process_requests, reblock, reveal_code

bp = Blueprint("geral", __name__, url_prefix="/geral")

MODULE_ID = "geral"

FILTER_COLUMNS = [
    "serial_number",
    "current_username",
    "os_name",
    "filial",
    "imobilizado",
    "ip",
    "last_action",
]
CHOICE_COLUMNS = ("os_name", "filial", "last_action")

VISAO_DISPOSITIVOS = "dispositivos"
VISAO_SOLICITACOES = "solicitacoes"

# Filtros da visão "solicitações via formulário".
REQUEST_FILTER_COLUMNS = ["patrimonio", "serie", "colaborador", "submitted_by", "origem", "status"]
REQUEST_CHOICE_COLUMNS = ("origem", "status")


def _visao() -> str:
    if current_user.is_obra:
        return VISAO_DISPOSITIVOS  # solicitações de desbloqueio são da TI da sede
    return VISAO_SOLICITACOES if request.args.get("visao") == VISAO_SOLICITACOES else VISAO_DISPOSITIVOS


def _devices():
    # Só considera máquinas com o agente ativo no Absolute (Device.active_query).
    # Perfil Obra: só as máquinas das obras do usuário (atlas/obras.py).
    return devices_for_user(Device.active_query().order_by(Device.device_name.asc()).all())


def _requests_listing():
    """Todas as solicitações do formulário (mais recentes primeiro), com os filtros."""
    requests_ = UnlockRequest.query.order_by(UnlockRequest.submitted_at.desc(), UnlockRequest.id.desc()).all()
    filters = read_filters_from_args(REQUEST_FILTER_COLUMNS, REQUEST_CHOICE_COLUMNS)
    getters = {
        "patrimonio": lambda r: r.patrimonio,
        "serie": lambda r: r.serie,
        "colaborador": lambda r: f"{r.matricula or ''}\n{r.colaborador_nome or ''}",
        "submitted_by": lambda r: r.submitted_by,
        "origem": lambda r: r.origem_label,
        "status": lambda r: r.status_label,
    }
    options = {
        "status": [(label, label) for label in UnlockRequest.STATUS_LABELS.values()],
        "origem": [(label, label) for label in UnlockRequest.ORIGEM_LABELS.values()],
    }
    return requests_, apply_filters(requests_, filters, getters), filters, options


def _switch_url(visao: str) -> str:
    return url_for("geral.index", visao=VISAO_SOLICITACOES) if visao == VISAO_SOLICITACOES else url_for("geral.index")


@bp.route("/")
@login_required
def index():
    visao = _visao()
    absolute_cred = db.session.get(AbsoluteCredential, 1)
    sync_state = SyncState.query.filter_by(source="absolute").first()
    emc_sync_state = SyncState.query.filter_by(source="emc").first()
    common = {
        "visao": visao,
        "pending": [] if current_user.is_obra else pending_requests(),
        "pending_blocks": [] if current_user.is_obra else pending_block_requests(),
        "sp_config": get_config(),
        "switch_url_on": _switch_url(VISAO_SOLICITACOES),
        "switch_url_off": _switch_url(VISAO_DISPOSITIVOS),
        "absolute_configured": bool(absolute_cred and absolute_cred.is_configured()),
        "sync_state": sync_state,
        "emc_sync_state": emc_sync_state,
    }

    if visao == VISAO_SOLICITACOES:
        all_requests, shown, filters, filter_options = _requests_listing()
        next_sync_at = sync_blocked_until()
        return render_template(
            "geral.html",
            **common,
            requests_all=all_requests,
            requests_shown=shown,
            protheus_sends=sends_by_request(r.id for r in shown),
            filters=filters,
            filter_options=filter_options,
            devices=[],
            total_count=0,
            can_sync=next_sync_at is None,
            next_sync_at=next_sync_at,
            min_sync_minutes=current_app.config["MIN_SYNC_INTERVAL_MINUTES"],
        )

    devices = _devices()
    latest_audit = latest_audit_by_device()  # qualquer módulo do ATLAS, não só esta tela
    total_count = len(devices)

    filial_by_device, imobilizado_by_device = build_emc_columns_by_device(devices)
    last_action_by_device = {uid: last_action_label(audit) for uid, audit in latest_audit.items()}

    filters = read_filters_from_args(FILTER_COLUMNS, CHOICE_COLUMNS)
    filter_options = {
        "os_name": choice_options([d.os_name for d in devices]),
        "filial": choice_options([*filial_choices(branch_names()), *filial_by_device.values()], none_label="Sem filial mapeada"),
        "last_action": choice_options(LAST_ACTION_LABELS, none_label="Nenhuma ação"),
    }
    getters = {
        "serial_number": lambda d: d.serial_number,
        "current_username": lambda d: d.current_username,
        "os_name": lambda d: d.os_name,
        "filial": lambda d: filial_by_device.get(d.device_uid),
        "imobilizado": lambda d: imobilizado_by_device.get(d.device_uid),
        "ip": lambda d: "\n".join(ip for ip in (d.local_ip, d.public_ip) if ip),
        "last_action": lambda d: last_action_by_device.get(d.device_uid),
    }
    devices = apply_filters(devices, filters, getters)

    # Histórico de movimentação entre obras (snapshots da EMC).
    safe_process_pending()
    key_by_device = {d.device_uid: normalize_serial_key(d.serial_number) for d in devices}
    moves = history_by_serial_key(key_by_device.values())
    locations = locations_by_serial_key(key_by_device.values())
    emc_moves_by_device = {uid: moves.get(k, []) for uid, k in key_by_device.items()}
    emc_loc_by_device = {uid: locations.get(k) for uid, k in key_by_device.items()}

    next_sync_at = sync_blocked_until()

    return render_template(
        "geral.html",
        **common,
        devices=devices,
        total_count=total_count,
        filters=filters,
        filter_options=filter_options,
        latest_audit=latest_audit,
        last_action_by_device=last_action_by_device,
        filial_by_device=filial_by_device,
        imobilizado_by_device=imobilizado_by_device,
        emc_moves_by_device=emc_moves_by_device,
        emc_loc_by_device=emc_loc_by_device,
        recent_moves=recent_movements(100, current_user.obra_filiais if current_user.is_obra else None),
        moves_since=history_start(),
        can_sync=next_sync_at is None,
        next_sync_at=next_sync_at,
        min_sync_minutes=current_app.config["MIN_SYNC_INTERVAL_MINUTES"],
    )


@bp.route("/sincronizar", methods=["POST"])
@login_required
def sincronizar():
    blocked_until = sync_blocked_until()
    if blocked_until:
        flash_sync_wait(blocked_until)
        return redirect(url_for("geral.index"))

    # Absolute (com IP/localização/processador/memória) + EMC, como nos outros módulos.
    run_sync_all()
    return redirect(url_for("geral.index"))


def _devices_from_form():
    device_uids = request.form.getlist("device_uids")
    if not device_uids:
        flash("Selecione ao menos uma máquina.", "warning")
        return None, None

    devices = Device.query.filter(Device.device_uid.in_(device_uids)).all()
    return devices, build_emc_columns_by_device(devices)


def _confirm(acao: str, target_endpoint: str, mostrar_mensagem: bool):
    devices, emc_columns = _devices_from_form()
    if devices is None:
        return redirect(url_for("geral.index"))
    filial_by_device, imobilizado_by_device = emc_columns

    return render_template(
        "confirmar_acao.html",
        acao=acao,
        devices=devices,
        filial_by_device=filial_by_device,
        imobilizado_by_device=imobilizado_by_device,
        mostrar_mensagem=mostrar_mensagem,
        form_action=url_for(target_endpoint),
        voltar_url=url_for("geral.index"),
    )


@bp.route("/confirmar-bloqueio", methods=["POST"])
@login_required
def confirmar_bloqueio():
    return _confirm("bloqueio", "geral.bloquear", mostrar_mensagem=True)


@bp.route("/bloquear", methods=["POST"])
@login_required
def bloquear():
    device_uids = request.form.getlist("device_uids")
    message = request.form.get("message", "").strip()

    if not device_uids:
        flash("Nenhuma máquina selecionada.", "warning")
        return redirect(url_for("geral.index"))

    success, notice = freeze_devices(MODULE_ID, device_uids, message, current_user.username)
    flash(notice, "success" if success else "danger")
    return redirect(url_for("geral.index"))


@bp.route("/confirmar-desbloqueio", methods=["POST"])
@login_required
def confirmar_desbloqueio():
    return _confirm("desbloqueio", "geral.desbloquear", mostrar_mensagem=False)


@bp.route("/desbloquear", methods=["POST"])
@login_required
def desbloquear():
    device_uids = request.form.getlist("device_uids")

    if not device_uids:
        flash("Nenhuma máquina selecionada.", "warning")
        return redirect(url_for("geral.index"))

    success, notice = remove_freeze(MODULE_ID, device_uids, current_user.username)
    flash(notice, "success" if success else "danger")
    return redirect(url_for("geral.index"))


# ---------------------------------------------------------------------------
# Solicitações de desbloqueio pelo formulário (atlas/unlock_requests.py)
# ---------------------------------------------------------------------------


BLOCKS_ANCHOR = "#bloqueios-pendentes"


def _back_to(visao: str | None, anchor: str = "#pendentes"):
    """Volta para a visão de onde a ação partiu, já na seção de pendências."""
    base = url_for("geral.index", visao=VISAO_SOLICITACOES) if visao == VISAO_SOLICITACOES else url_for("geral.index")
    return redirect(base + anchor)


@bp.route("/solicitacoes/buscar", methods=["POST"])
@login_required
def buscar_solicitacoes():
    """Lê a lista do SharePoint agora (a tarefa agendada faz o mesmo a cada poucos minutos)."""
    result = process_requests()
    if result.error:
        flash(f"Solicitações: {result.error}", "danger" if get_config().enabled else "warning")
    else:
        flash(
            f"Solicitações: {result.read} resposta(s) lida(s) — {result.unlocked} desbloqueada(s), "
            f"{result.rejected} recusada(s), {result.errors} com erro no desbloqueio.",
            "success" if not result.errors else "warning",
        )
        for message in result.messages:
            flash(message, "warning")
    return _back_to(request.form.get("visao"))


def _pending_request_or_none(request_id: int):
    req = db.session.get(UnlockRequest, request_id)
    if req is None or req.status != UnlockRequest.STATUS_PENDING or not req.device_uid:
        flash("Solicitação não encontrada ou que não está mais aguardando aprovação.", "warning")
        return None
    return req


@bp.route("/solicitacoes/<int:request_id>/aprovar", methods=["POST"])
@login_required
def aprovar_solicitacao(request_id):
    req = _pending_request_or_none(request_id)
    if req is not None:
        protheus = approve(req, current_user.username)
        flash(f"Termo de {req.device_name or req.patrimonio} aprovado. A máquina continua liberada.", "success")
        if protheus is not None:
            flash(protheus.text, protheus.category)
    return _back_to(request.form.get("visao"))


@bp.route("/solicitacoes/<int:request_id>/protheus", methods=["POST"])
@login_required
def reenviar_protheus(request_id):
    """"Reenviar" do registro do equipamento no Protheus (ZZ4) — pendente ou com erro."""
    row = send_for(request_id)
    if row is None or row.status == ProtheusAssetSend.STATUS_SENT:
        flash("Esta solicitação não tem registro no Protheus a reenviar.", "warning")
    else:
        outcome = resend(row, current_user.username)
        flash(outcome.text, outcome.category)
    # Volta para a mesma lista (com os filtros); só caminhos da própria tela.
    voltar = request.form.get("voltar") or ""
    if not voltar.startswith(url_for("geral.index") + "?") or "//" in voltar:
        voltar = url_for("geral.index", visao=VISAO_SOLICITACOES)
    return redirect(voltar + "#solicitacoes")


@bp.route("/solicitacoes/<int:request_id>/confirmar-rebloqueio", methods=["POST"])
@login_required
def confirmar_rebloqueio(request_id):
    """Termo inválido: bloquear de novo — sempre pela tela de confirmação."""
    req = _pending_request_or_none(request_id)
    if req is None:
        return _back_to(request.form.get("visao"))
    devices = Device.query.filter_by(device_uid=req.device_uid).all()
    filial_by_device, imobilizado_by_device = build_emc_columns_by_device(devices)
    return render_template(
        "confirmar_acao.html",
        acao="bloqueio",
        devices=devices,
        filial_by_device=filial_by_device,
        imobilizado_by_device=imobilizado_by_device,
        mostrar_mensagem=True,
        mostrar_motivo=True,
        aviso=(
            f"Solicitação enviada por {req.submitted_by or 'filial'} para o patrimônio {req.patrimonio} "
            f"(série {req.serie}). A máquina volta a ser bloqueada e a solicitação fica como \"Rebloqueada\" "
            "até chegar um novo formulário com o termo correto."
        ),
        form_action=url_for("geral.rebloquear_solicitacao", request_id=req.id),
        voltar_url=url_for("geral.index") + "#pendentes",
        hidden_fields={"visao": request.form.get("visao", "")},
    )


@bp.route("/solicitacoes/<int:request_id>/rebloquear", methods=["POST"])
@login_required
def rebloquear_solicitacao(request_id):
    req = _pending_request_or_none(request_id)
    if req is not None:
        ok, notice = reblock(
            req,
            request.form.get("message", "").strip(),
            request.form.get("motivo", "").strip(),
            current_user.username,
        )
        flash(notice, "success" if ok else "danger")
    return _back_to(request.form.get("visao"))


# --- Solicitações de bloqueio das obras (atlas/block_requests.py) ---------------------


def _pending_block_or_none(request_id: int):
    req = db.session.get(BlockRequest, request_id)
    if current_user.is_obra or req is None or req.status != BlockRequest.STATUS_PENDING or not req.device_uid:
        flash("Solicitação de bloqueio não encontrada ou que não está mais aguardando aprovação.", "warning")
        return None
    return req


@bp.route("/bloqueios/<int:request_id>/confirmar", methods=["POST"])
@login_required
def confirmar_bloqueio_solicitado(request_id):
    """Aprovar o pedido de bloqueio de uma obra — sempre pela tela de confirmação."""
    req = _pending_block_or_none(request_id)
    if req is None:
        return _back_to(request.form.get("visao"), BLOCKS_ANCHOR)
    devices = Device.query.filter_by(device_uid=req.device_uid).all()
    filial_by_device, imobilizado_by_device = build_emc_columns_by_device(devices)
    return render_template(
        "confirmar_acao.html",
        acao="bloqueio",
        devices=devices,
        filial_by_device=filial_by_device,
        imobilizado_by_device=imobilizado_by_device,
        mostrar_mensagem=True,
        aviso=(
            f"Solicitação de bloqueio nº {req.id} enviada por {req.submitted_by or 'obra'} para o patrimônio "
            f"{req.patrimonio} (série {req.serie}). Observação: {req.observacao}"
        ),
        form_action=url_for("geral.aprovar_bloqueio", request_id=req.id),
        voltar_url=url_for("geral.index") + BLOCKS_ANCHOR,
        hidden_fields={"visao": request.form.get("visao", "")},
    )


@bp.route("/bloqueios/<int:request_id>/aprovar", methods=["POST"])
@login_required
def aprovar_bloqueio(request_id):
    req = _pending_block_or_none(request_id)
    if req is not None:
        ok, notice = approve_block(req, request.form.get("message", "").strip(), current_user.username)
        flash(notice if ok else f"{notice} A solicitação continua aguardando aprovação.", "success" if ok else "danger")
    return _back_to(request.form.get("visao"), BLOCKS_ANCHOR)


@bp.route("/bloqueios/<int:request_id>/recusar", methods=["POST"])
@login_required
def recusar_bloqueio(request_id):
    req = _pending_block_or_none(request_id)
    if req is not None:
        motivo = request.form.get("motivo", "").strip()
        if not motivo:
            flash("Informe o motivo da recusa: ele aparece para quem pediu o bloqueio.", "warning")
        else:
            reject_block(req, motivo, current_user.username)
            flash(f"Solicitação de bloqueio nº {req.id} recusada. A máquina não foi bloqueada.", "success")
    return _back_to(request.form.get("visao"), BLOCKS_ANCHOR)


@bp.route("/solicitacoes/<int:request_id>/codigo", methods=["POST"])
@login_required
def codigo_solicitacao(request_id):
    """Código de desbloqueio da máquina para o analista da sede (fica oculto na tela até o
    clique; cada visualização é registrada). Usuário de obra não chega aqui (atlas/obras.py)."""
    req = db.session.get(UnlockRequest, request_id)
    if req is None or current_user.is_obra:
        return jsonify({"ok": False, "message": "Solicitação não encontrada."}), 404
    code, message = reveal_code(req, current_user.username, as_requester=False)
    return jsonify({"ok": code is not None, "code": code, "message": message})


@bp.route("/exportar.csv")
@login_required
def exportar_csv():
    devices = _devices()
    filial_by_device, imobilizado_by_device = build_emc_columns_by_device(devices)

    buffer = io.StringIO()
    writer = csv.writer(buffer, delimiter=";")
    writer.writerow(
        [
            "device_uid", "device_name", "serial_number", "esn", "current_username", "os_name", "filial",
            "imobilizado", "ip_local", "ip_publico", "processador", "nucleos", "memoria_ram_gb",
            "localizacao", "latitude", "longitude", "localizacao_em", "ultima_conexao",
        ]
    )
    for d in devices:
        writer.writerow(
            [
                d.device_uid,
                d.device_name,
                d.serial_number,
                d.esn,
                d.current_username,
                d.os_name,
                filial_by_device.get(d.device_uid),
                imobilizado_by_device.get(d.device_uid),
                d.local_ip,
                d.public_ip,
                d.cpu_name,
                d.cpu_cores,
                f"{d.ram_bytes / 1024 ** 3:.1f}".replace(".", ",") if d.ram_bytes else "",
                d.geo_label,
                d.geo_latitude,
                d.geo_longitude,
                format_brasilia(d.geo_updated_at, "%Y-%m-%d %H:%M:%S"),
                format_brasilia(d.last_connected_at, "%Y-%m-%d %H:%M:%S"),
            ]
        )

    return Response(
        buffer.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": "attachment; filename=atlas_dispositivos_geral.csv"},
    )
