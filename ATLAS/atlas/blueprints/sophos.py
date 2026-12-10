"""Dispositivos > Endpoint de Segurança (Sophos): máquinas sem o Sophos ou com o Sophos com
problema. Mesmo padrão do módulo Windows 10 (blueprints/modulo4.py): visão "inconformidades" x
"todos", filtros, CSV e bloqueio/desbloqueio manual pelo Absolute, sempre com confirmação.
Regras em atlas/sophos.py."""
import csv
import io

from flask import Blueprint, Response, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required

from atlas import sophos
from atlas.block_actions import LAST_ACTION_LABELS, freeze_devices, last_action_label, latest_audit_by_device, remove_freeze
from atlas.emc_lookup import branch_names, build_emc_columns_by_device, build_emc_info_by_serial, normalize_serial_key
from atlas.extensions import db
from atlas.models import AbsoluteCredential, Device, EmcContractItem, SophosEndpoint
from atlas.obras import devices_for_user, filial_choices
from atlas.table_filters import apply_filters, choice_options, read_filters_from_args
from atlas.visao import VISAO_INCONFORMIDADES, VISAO_TODOS, switch_url, visao_args, visao_from

MODULE = "sophos"
bp = Blueprint(MODULE, __name__, url_prefix="/sophos")

# Ordem padrão dos filtros do ATLAS: Patrimônio, Número de série, Usuário, Filial/Obra; depois os do módulo.
FILTER_COLUMNS = ["imobilizado", "serial_number", "current_username", "filial", "situacao", "motivo", "last_action"]
CHOICE_COLUMNS = ("filial", "situacao", "motivo", "last_action")

# Situação extra (além da do Sophos): a série da máquina não aparece em nenhum item de contrato da EMC.
SEM_CONTRATO_EMC = "Sem contrato EMC"


def _without_emc_contract(devices) -> set[str]:
    """device_uid das máquinas cuja série (últimos 8 dígitos) não está no cache da API da EMC.
    Vazio enquanto a EMC nunca foi atualizada, para não marcar todas as máquinas."""
    if not EmcContractItem.query.first():
        return set()
    emc = build_emc_info_by_serial()
    return {d.device_uid for d in devices if normalize_serial_key(d.serial_number) not in emc}


def _index_url(visao: str) -> str:
    return url_for("sophos.index", **visao_args(visao))


def _rows(visao: str):
    """(máquinas visíveis ao usuário, situação de cada uma, sem contrato EMC), na visão pedida."""
    devices = devices_for_user(Device.active_query().order_by(Device.device_name.asc()).all())
    current = sophos.situations(devices)
    no_emc = _without_emc_contract(devices)
    if visao == VISAO_INCONFORMIDADES:
        devices = [d for d in devices if _inconforme(d, current, no_emc)]
    return devices, current, no_emc


def _inconforme(d, current, no_emc) -> bool:
    """Entra na visão "inconformidades": sem Sophos, Sophos com problema ou sem contrato EMC."""
    s = current.get(d.device_uid)
    return bool((s and s.situacao in sophos.INCONFORMES) or d.device_uid in no_emc)


def _situacoes_of(d, current, no_emc) -> list[str]:
    s = current.get(d.device_uid)
    return [*([s.situacao] if s else []), *([SEM_CONTRATO_EMC] if d.device_uid in no_emc else [])]


@bp.route("/")
@login_required
def index():
    visao = visao_from(request.args)
    cfg = sophos.get_config()
    state = sophos.last_sync()
    all_devices, current, no_emc = _rows(VISAO_TODOS)
    devices = all_devices if visao == VISAO_TODOS else [d for d in all_devices if _inconforme(d, current, no_emc)]
    total_count = len(devices)
    counts = {s: 0 for s in (*sophos.SITUACOES, SEM_CONTRATO_EMC)}
    for d in all_devices:
        if d.device_uid in current:
            counts[current[d.device_uid].situacao] += 1
    counts[SEM_CONTRATO_EMC] = len(no_emc)

    filial_by_device, imobilizado_by_device = build_emc_columns_by_device(all_devices)
    latest_audit = latest_audit_by_device()
    last_action_by_device = {uid: last_action_label(a) for uid, a in latest_audit.items()}

    filters = read_filters_from_args(FILTER_COLUMNS, CHOICE_COLUMNS)
    filter_options = {
        "filial": choice_options([*filial_choices(branch_names()), *filial_by_device.values()], none_label="Sem filial mapeada"),
        "situacao": [(s, s) for s in (*sophos.SITUACOES, SEM_CONTRATO_EMC)
                     if visao == VISAO_TODOS or s in (*sophos.INCONFORMES, SEM_CONTRATO_EMC)],
        "motivo": [(m, m) for m in sophos.MOTIVOS],
        "last_action": choice_options(LAST_ACTION_LABELS, none_label="Nenhuma ação"),
    }
    sit = lambda d: current.get(d.device_uid)  # noqa: E731
    getters = {
        "serial_number": lambda d: d.serial_number,
        "current_username": lambda d: " ".join(filter(None, (d.current_username,
                                                             sit(d).endpoint.person_name if sit(d) and sit(d).endpoint else None))),
        "filial": lambda d: filial_by_device.get(d.device_uid),
        "imobilizado": lambda d: imobilizado_by_device.get(d.device_uid),
        "last_action": lambda d: last_action_by_device.get(d.device_uid),
    }
    # Situação e Problema podem ter mais de um valor por máquina: filtrados à parte.
    motivos_wanted = filters.pop("motivo")
    situacoes_wanted = filters.pop("situacao")
    devices = apply_filters(devices, filters, getters)
    if motivos_wanted:
        devices = [d for d in devices if sit(d) and set(sit(d).motivos) & set(motivos_wanted)]
    if situacoes_wanted:
        devices = [d for d in devices if set(_situacoes_of(d, current, no_emc)) & set(situacoes_wanted)]
    filters["situacao"] = situacoes_wanted
    filters["motivo"] = motivos_wanted

    absolute_cred = db.session.get(AbsoluteCredential, 1)
    return render_template(
        "sophos.html",
        visao=visao,
        visao_hidden=visao_args(visao),
        switch_url_todos=switch_url("sophos.index", VISAO_TODOS),
        switch_url_inconformidades=switch_url("sophos.index", VISAO_INCONFORMIDADES),
        devices=devices,
        total_count=total_count,
        counts=counts,
        current=current,
        no_emc=no_emc,
        sem_contrato_emc=SEM_CONTRATO_EMC,
        history=sophos.history_by_device([d.device_uid for d in devices]),
        parsed=sophos.parsed,
        filters=filters,
        filter_options=filter_options,
        latest_audit=latest_audit,
        last_action_by_device=last_action_by_device,
        filial_by_device=filial_by_device,
        imobilizado_by_device=imobilizado_by_device,
        cfg=cfg,
        sophos_state=state,
        logs=sophos.recent_logs(),
        endpoints_total=SophosEndpoint.query.count(),
        endpoints_unlinked=SophosEndpoint.query.filter(SophosEndpoint.device_uid.is_(None)).count(),
        absolute_configured=bool(absolute_cred and absolute_cred.is_configured()),
        sophos_mod=sophos,
        link_labels=SophosEndpoint.LINK_LABELS,
    )


@bp.route("/sincronizar", methods=["POST"])
@login_required
def sincronizar():
    target = _index_url(visao_from(request.form))
    if current_user.is_obra:
        return redirect(target)
    cfg = sophos.get_config()
    if not cfg.is_configured() and not sophos.is_test_mode():
        flash("Configure as credenciais do Sophos em Configurações > Conexões > Sophos antes de sincronizar.", "warning")
        return redirect(target)
    log = sophos.sync(current_user.username)
    if log.status == "ok":
        flash(f"Sophos sincronizado: {log.endpoints} máquina(s) no Sophos, {log.linked} ligada(s) ao Absolute"
              f"{' — ' + log.message if log.message else ''}.", "success")
    else:
        flash(f"Falha ao sincronizar com o Sophos: {log.message}", "danger")
    return redirect(target)


def _devices_from_form():
    device_uids = request.form.getlist("device_uids")
    if not device_uids:
        flash("Selecione ao menos uma máquina.", "warning")
        return None, None
    devices = Device.query.filter(Device.device_uid.in_(device_uids)).all()
    return devices, build_emc_columns_by_device(devices)


def _confirm(acao: str, endpoint: str, mostrar_mensagem: bool):
    devices, emc_columns = _devices_from_form()
    if devices is None:
        return redirect(_index_url(visao_from(request.form)))
    filial_by_device, imobilizado_by_device = emc_columns
    return render_template(
        "confirmar_acao.html",
        acao=acao,
        devices=devices,
        filial_by_device=filial_by_device,
        imobilizado_by_device=imobilizado_by_device,
        mostrar_mensagem=mostrar_mensagem,
        form_action=url_for(endpoint),
        voltar_url=_index_url(visao_from(request.form)),
        hidden_fields=visao_args(visao_from(request.form)),
    )


@bp.route("/confirmar-bloqueio", methods=["POST"])
@login_required
def confirmar_bloqueio():
    return _confirm("bloqueio", "sophos.bloquear", True)


@bp.route("/bloquear", methods=["POST"])
@login_required
def bloquear():
    device_uids = request.form.getlist("device_uids")
    if not device_uids:
        flash("Nenhuma máquina selecionada.", "warning")
        return redirect(_index_url(visao_from(request.form)))
    success, notice = freeze_devices(MODULE, device_uids, request.form.get("message", "").strip(), current_user.username)
    flash(notice, "success" if success else "danger")
    return redirect(_index_url(visao_from(request.form)))


@bp.route("/confirmar-desbloqueio", methods=["POST"])
@login_required
def confirmar_desbloqueio():
    return _confirm("desbloqueio", "sophos.desbloquear", False)


@bp.route("/desbloquear", methods=["POST"])
@login_required
def desbloquear():
    device_uids = request.form.getlist("device_uids")
    if not device_uids:
        flash("Nenhuma máquina selecionada.", "warning")
        return redirect(_index_url(visao_from(request.form)))
    success, notice = remove_freeze(MODULE, device_uids, current_user.username)
    flash(notice, "success" if success else "danger")
    return redirect(_index_url(visao_from(request.form)))


@bp.route("/exportar.csv")
@login_required
def exportar_csv():
    visao = visao_from(request.args)
    devices, current, no_emc = _rows(visao)
    since = sophos.since_by_device(current)
    filial_by_device, imobilizado_by_device = build_emc_columns_by_device(devices)

    buffer = io.StringIO()
    writer = csv.writer(buffer, delimiter=";")
    writer.writerow(["device_uid", "device_name", "serial_number", "current_username", "filial", "imobilizado", "situacao",
                     "sem_contrato_emc", "motivos", "desde", "sophos_hostname", "sophos_usuario", "sophos_ultimo_contato", "sophos_saude",
                     "protecao_adulteracao", "sophos_grupo", "ligacao"])
    for d in devices:
        s = current.get(d.device_uid)
        e = s.endpoint if s else None
        writer.writerow([
            d.device_uid, d.device_name, d.serial_number, d.current_username, filial_by_device.get(d.device_uid),
            imobilizado_by_device.get(d.device_uid), s.situacao if s else "",
            "sim" if d.device_uid in no_emc else "não", s.motivos_text if s else "",
            since[d.device_uid].strftime("%Y-%m-%d") if d.device_uid in since else "",
            e.hostname if e else "", e.person_name if e else "",
            e.last_seen_at.strftime("%Y-%m-%d %H:%M") if e and e.last_seen_at else "",
            e.health_overall if e else "",
            "" if not e or e.tamper_protection is None else ("sim" if e.tamper_protection else "não"),
            e.group_name if e else "", SophosEndpoint.LINK_LABELS.get(e.link_method, "") if e else "",
        ])
    filename = "atlas_sophos_inconformidades.csv" if visao == VISAO_INCONFORMIDADES else "atlas_sophos_todas.csv"
    return Response(buffer.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": f"attachment; filename={filename}"})
