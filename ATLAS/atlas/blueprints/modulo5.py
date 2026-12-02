"""Módulo 5 — Envio à Obra.

Máquinas recém-despachadas pela sede às filiais (tabela `dispatch_items`: notebooks registrados
no "Novo registro" — atlas/envio_obra.py, que gera o mapa de movimentação — e o histórico dos mapas
.xls; desktops pelos comprovantes da EMC) ficam bloqueadas até a TI da sede liberar. A tela abre num
calendário com a quantidade de patrimônios despachados por dia (data do envio); escolhido o dia,
lista as máquinas correspondentes no Absolute para seleção,
com a mesma confirmação explícita, audit_log e colunas/regras do Módulo 1 (só agente
ativo; Filial/Patrimônio pela EMC).

Busca de despacho (antes de escolher o dia, parâmetros `b_*` da querystring):
- Patrimônio / Número de série: o calendário passa a contar só os itens encontrados e
  já abre no dia exato do envio (o mais recente, se o item foi enviado mais de uma vez);
- Filial: lista os dias com envios para a filial e a quantidade de itens; cada dia
  expande para mostrar os patrimônios. A filial do item é a do contrato da EMC
  (`numero_contrato` -> de-para de Configurações).
Os filtros se combinam e também restringem a lista de máquinas do dia escolhido.

Cruzamento despacho -> Absolute: `dispatch_items.numero_serie` (últimos 8 dígitos do
`serie` da EMC, achado pelo patrimônio) contra o número de série do Absolute com a mesma
normalização (`emc_lookup.normalize_serial_key`).
"""
import calendar
import csv
import io
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from flask import Blueprint, Response, abort, current_app, flash, jsonify, redirect, render_template, request, url_for
from flask_login import current_user, login_required
from sqlalchemy import func

from atlas.block_actions import (
    LAST_ACTION_LABELS,
    freeze_devices,
    last_action_label,
    latest_audit_by_device,
    remove_freeze,
)
from atlas.comprovantes_emc import get_config as get_receipt_config
from atlas.comprovantes_emc import is_ready as receipts_ready
from atlas.comprovantes_emc import process_receipts
from atlas.emc_lookup import branch_names, build_emc_columns_by_device, normalize_serial_key
from atlas.extensions import db
from atlas import device_type
from atlas import envio_obra as E
from atlas.mapa_movimentacao_doc import pdf_bytes, xlsx_bytes
from atlas.mapas_movimentacao import normalize_patrimonio
from atlas.models import (AbsoluteCredential, Device, DispatchItem, EmcContractBranch, EmcContractItem, EnvioObra,
                          SyncState)
from atlas.sync_ui import flash_sync_wait, run_sync_all, sync_blocked_until
from atlas.table_filters import apply_filters, choice_options, read_filters_from_args
from atlas.timezone import today_brasilia

bp = Blueprint("modulo5", __name__, url_prefix="/modulo5")

MODULE_ID = "modulo5"

# Mesmas colunas/filtros do Módulo 1.
FILTER_COLUMNS = [
    "tipo",
    "device_name",
    "serial_number",
    "current_username",
    "filial",
    "imobilizado",
    "last_action",
]
CHOICE_COLUMNS = ("tipo", "filial", "last_action")

MONTH_NAMES = [
    "Janeiro", "Fevereiro", "Março", "Abril", "Maio", "Junho",
    "Julho", "Agosto", "Setembro", "Outubro", "Novembro", "Dezembro",
]
WEEKDAY_NAMES = ["Dom", "Seg", "Ter", "Qua", "Qui", "Sex", "Sáb"]

REASON_NOT_IN_EMC = "Patrimônio não existe na EMC"
REASON_NOT_IN_ABSOLUTE = "Sem máquina com agente ativo no Absolute"


@dataclass(frozen=True)
class Busca:
    """Busca de despacho (card "Localizar envio"), lida de `request.args` ou do form."""

    patrimonio: str = ""
    serie: str = ""
    filial: str = ""

    @classmethod
    def from_values(cls, values) -> "Busca":
        return cls(
            patrimonio=(values.get("b_patrimonio") or "").strip(),
            serie=(values.get("b_serie") or "").strip(),
            filial=(values.get("b_filial") or "").strip(),
        )

    @property
    def active(self) -> bool:
        return bool(self.patrimonio or self.serie or self.filial)

    @property
    def by_item(self) -> bool:
        """Busca por um item específico: o calendário abre no dia exato do envio."""
        return bool(self.patrimonio or self.serie)

    def args(self) -> dict:
        """Parâmetros de URL/campos ocultos (só os preenchidos)."""
        values = {"b_patrimonio": self.patrimonio, "b_serie": self.serie, "b_filial": self.filial}
        return {k: v for k, v in values.items() if v}

    def matches(self, item: DispatchItem, branch_by_contract: dict) -> bool:
        if self.patrimonio and self.patrimonio.upper() not in (item.patrimonio or "").upper():
            return False
        if self.serie:
            # `numero_serie` guarda só os últimos 8 dígitos: aceita o número de série
            # completo (Absolute/EMC) ou um trecho dele.
            key = item.numero_serie or ""
            query = self.serie.upper()
            if not key or (query not in key and normalize_serial_key(query) != key):
                return False
        if self.filial and branch_by_contract.get(item.numero_contrato) != self.filial:
            return False
        return True


def _parse_date(value: str | None) -> date | None:
    try:
        return datetime.strptime(value or "", "%Y-%m-%d").date()
    except ValueError:
        return None


def _parse_month(value: str | None) -> date | None:
    try:
        return datetime.strptime(value or "", "%Y-%m").date()
    except ValueError:
        return None


def _index_url(selected: date | None = None, busca: Busca | None = None) -> str:
    args = busca.args() if busca else {}
    if selected:
        args["data"] = selected.isoformat()
    return url_for("modulo5.index", **args)


def _selected_date_from_form() -> date | None:
    return _parse_date(request.form.get("data"))


def _form_hidden(selected: date | None, busca: Busca) -> dict:
    """Campos ocultos que levam o dia e a busca pelos formulários (bloqueio, sync...)."""
    hidden = busca.args()
    if selected:
        hidden["data"] = selected.isoformat()
    return hidden


def _day_expr():
    # SQLite: date(data_modificacao) -> "AAAA-MM-DD" (hora local do arquivo do mapa).
    return func.date(DispatchItem.data_modificacao)


def _branch_by_contract() -> dict:
    return {m.numero_contrato: m.filial for m in EmcContractBranch.query.all()}


def _matching_items(busca: Busca, branch_by_contract: dict) -> list[DispatchItem]:
    """Todos os itens despachados que batem com a busca (mais recentes primeiro)."""
    items = DispatchItem.query.order_by(
        DispatchItem.data_modificacao.desc(), DispatchItem.arquivo, DispatchItem.linha
    ).all()
    return [item for item in items if busca.matches(item, branch_by_contract)]


def _counts_by_day(first: date, last: date) -> dict[str, int]:
    day = _day_expr()
    rows = (
        db.session.query(day, func.count(func.distinct(DispatchItem.patrimonio)))
        .filter(day >= first.isoformat(), day <= last.isoformat())
        .group_by(day)
        .all()
    )
    return {d: n for d, n in rows}


def _counts_from_items(items: list[DispatchItem], first: date, last: date) -> dict[str, int]:
    """Mesma contagem de `_counts_by_day` (patrimônios distintos por dia), só dos itens da busca."""
    patrimonios_by_day: dict[str, set] = {}
    for item in items:
        day = item.data_modificacao.date()
        if first <= day <= last:
            patrimonios_by_day.setdefault(day.isoformat(), set()).add(item.patrimonio)
    return {d: len(p) for d, p in patrimonios_by_day.items()}


def _build_calendar(month: date, items: list[DispatchItem] | None = None) -> dict:
    weeks = calendar.Calendar(firstweekday=6).monthdatescalendar(month.year, month.month)
    if items is None:
        counts = _counts_by_day(weeks[0][0], weeks[-1][-1])
    else:
        counts = _counts_from_items(items, weeks[0][0], weeks[-1][-1])
    prev_month = (month.replace(day=1) - timedelta(days=1)).replace(day=1)
    next_month = (month.replace(day=28) + timedelta(days=4)).replace(day=1)
    return {
        "title": f"{MONTH_NAMES[month.month - 1]} de {month.year}",
        "weeks": weeks,
        "counts": counts,
        "month": month.month,
        "prev": prev_month.strftime("%Y-%m"),
        "next": next_month.strftime("%Y-%m"),
        "month_total": sum(n for d, n in counts.items() if d[:7] == month.strftime("%Y-%m")),
    }


def _days_summary(items: list[DispatchItem], device_by_serial_key: dict) -> list[dict]:
    """Lista da busca por filial: um registro por dia de envio (mais recente primeiro),
    com os patrimônios do dia (sem repetição) e a máquina do Absolute de cada um."""
    days: dict[date, dict] = {}
    for item in items:
        day = item.data_modificacao.date()
        entry = days.setdefault(day, {"day": day, "items": [], "seen": set()})
        if item.patrimonio in entry["seen"]:
            continue
        entry["seen"].add(item.patrimonio)
        entry["items"].append((item, device_by_serial_key.get(item.numero_serie)))
    return [
        {"day": e["day"], "items": sorted(e["items"], key=lambda pair: pair[0].patrimonio)}
        for e in sorted(days.values(), key=lambda e: e["day"], reverse=True)
    ]


def _latest_dispatch_date() -> date | None:
    latest = db.session.query(func.max(DispatchItem.data_modificacao)).scalar()
    return latest.date() if latest else None


def _dispatch_items_on(day: date) -> list[DispatchItem]:
    return (
        DispatchItem.query.filter(_day_expr() == day.isoformat())
        .order_by(DispatchItem.arquivo, DispatchItem.linha)
        .all()
    )


def _devices_for_day(day: date, busca: Busca | None = None):
    """(devices, mapa_by_device, unmatched) do dia — só dos itens da busca, se houver.

    devices: máquinas ativas no Absolute cujo número de série bate com um patrimônio
    despachado no dia. unmatched: patrimônios do dia sem máquina listável, com o motivo.
    """
    items = _dispatch_items_on(day)
    if busca and busca.active:
        branch_by_contract = _branch_by_contract()
        items = [item for item in items if busca.matches(item, branch_by_contract)]
    items_by_key = {}
    for item in items:
        if item.numero_serie:
            items_by_key.setdefault(item.numero_serie, item)

    devices = []
    mapa_by_device = {}
    matched_keys = set()
    for d in Device.active_query().order_by(Device.device_name.asc()).all():
        key = normalize_serial_key(d.serial_number)
        if key and key in items_by_key:
            devices.append(d)
            mapa_by_device[d.device_uid] = items_by_key[key].arquivo
            matched_keys.add(key)

    unmatched, seen = [], set()
    for item in items:
        if item.numero_serie in matched_keys or item.patrimonio in seen:
            continue
        seen.add(item.patrimonio)
        reason = REASON_NOT_IN_EMC if item.status == DispatchItem.STATUS_ERRO else REASON_NOT_IN_ABSOLUTE
        unmatched.append((item, reason))
    return devices, mapa_by_device, unmatched


def _types_for(devices, unmatched):
    """Coluna "Tipo" (Notebook/Computador): descrição da EMC conferida com o chassisType do
    Absolute (atlas/device_type.py). ({device_uid: DeviceType}, {dispatch_item.id: DeviceType})."""
    emc_items = EmcContractItem.query.filter(EmcContractItem.modelo.isnot(None)).all()
    modelo_by_serial = {i.serial_key: i.modelo for i in emc_items if i.serial_key}
    modelo_by_patrimonio = {normalize_patrimonio(i.imobilizado): i.modelo for i in emc_items if i.imobilizado}
    by_device = {
        d.device_uid: device_type.resolve(modelo_by_serial.get(normalize_serial_key(d.serial_number)), d.chassis_type)
        for d in devices
    }
    # Sem máquina no Absolute: só a EMC (pelo patrimônio) ou a descrição do mapa/comprovante.
    by_item = {
        item.id: device_type.resolve(modelo_by_patrimonio.get(normalize_patrimonio(item.patrimonio)) or item.descricao)
        for item, _reason in unmatched
    }
    return by_device, by_item


@bp.route("/")
@login_required
def index():
    absolute_cred = db.session.get(AbsoluteCredential, 1)
    sync_state = SyncState.query.filter_by(source="absolute").first()

    busca = Busca.from_values(request.args)
    matched = None
    filial_days = None
    if busca.active:
        matched = _matching_items(busca, _branch_by_contract())
        if busca.filial:
            device_by_serial_key = {
                normalize_serial_key(d.serial_number): d
                for d in Device.active_query().all()
                if d.serial_number
            }
            filial_days = _days_summary(matched, device_by_serial_key)
    latest_match = matched[0].data_modificacao.date() if matched else None

    selected = _parse_date(request.args.get("data"))
    if selected is None and busca.by_item and latest_match:
        selected = latest_match  # busca por patrimônio/série: abre no dia exato do envio
    month = _parse_month(request.args.get("mes")) or (
        selected or latest_match or _latest_dispatch_date() or today_brasilia()
    ).replace(day=1)
    cal = _build_calendar(month, matched)

    context = {
        "cal": cal,
        "selected": selected,
        "today": today_brasilia(),
        "weekday_names": WEEKDAY_NAMES,
        "busca": busca,
        "busca_args": busca.args(),
        "form_hidden": _form_hidden(selected, busca),
        "filial_options": branch_names(),
        "matched_count": len({item.patrimonio for item in matched}) if matched is not None else None,
        "matched_days": len({item.data_modificacao.date() for item in matched}) if matched is not None else None,
        "filial_days": filial_days,
        "absolute_configured": bool(absolute_cred and absolute_cred.is_configured()),
        "sync_state": sync_state,
        "has_dispatches": db.session.query(DispatchItem.id).first() is not None,
        "receipt_config": get_receipt_config(),
        "receipt_ready": receipts_ready(get_receipt_config()),
        "receipt_desktops": DispatchItem.query.filter_by(origem=DispatchItem.ORIGEM_COMPROVANTE).count(),
        "next_sync_at": sync_blocked_until(),
        "min_sync_minutes": current_app.config["MIN_SYNC_INTERVAL_MINUTES"],
        **_envio_context(),
    }
    if selected is None:
        return render_template("modulo5.html", **context)

    devices, mapa_by_device, unmatched = _devices_for_day(selected, busca)
    total_count = len(devices)
    latest_audit = latest_audit_by_device(MODULE_ID)
    filial_by_device, imobilizado_by_device = build_emc_columns_by_device(devices)
    last_action_by_device = {uid: last_action_label(audit) for uid, audit in latest_audit.items()}
    tipo_by_device, tipo_by_item = _types_for(devices, unmatched)

    filters = read_filters_from_args(FILTER_COLUMNS, CHOICE_COLUMNS)
    filter_options = {
        "tipo": [(t, t) for t in (*device_type.TIPOS, "Não identificado")],
        "filial": choice_options([*branch_names(), *filial_by_device.values()], none_label="Sem filial mapeada"),
        "last_action": choice_options(LAST_ACTION_LABELS, none_label="Nenhuma ação"),
    }
    getters = {
        "tipo": lambda d: tipo_by_device[d.device_uid].label,
        "device_name": lambda d: d.device_name,
        "serial_number": lambda d: d.serial_number,
        "current_username": lambda d: d.current_username,
        "filial": lambda d: filial_by_device.get(d.device_uid),
        "imobilizado": lambda d: imobilizado_by_device.get(d.device_uid),
        "last_action": lambda d: last_action_by_device.get(d.device_uid),
    }
    devices = apply_filters(devices, filters, getters)

    return render_template(
        "modulo5.html",
        **context,
        devices=devices,
        total_count=total_count,
        unmatched=unmatched,
        mapa_by_device=mapa_by_device,
        tipo_by_device=tipo_by_device,
        tipo_by_item=tipo_by_item,
        filters=filters,
        filter_options=filter_options,
        latest_audit=latest_audit,
        last_action_by_device=last_action_by_device,
        filial_by_device=filial_by_device,
        imobilizado_by_device=imobilizado_by_device,
    )


@bp.route("/sincronizar", methods=["POST"])
@login_required
def sincronizar():
    """Absolute + EMC (mesmo sync e intervalo mínimo dos outros módulos)."""
    target = _index_url(_selected_date_from_form(), Busca.from_values(request.form))
    blocked_until = sync_blocked_until()
    if blocked_until:
        flash_sync_wait(blocked_until)
        return redirect(target)

    run_sync_all()
    return redirect(target)


@bp.route("/ler-comprovantes", methods=["POST"])
@login_required
def ler_comprovantes():
    """Lê agora os comprovantes de entrega da EMC (desktops) — a tarefa agendada faz o mesmo."""
    result = process_receipts()
    if result.error:
        flash(f"Comprovantes da EMC: {result.error}", "danger")
    else:
        flash(
            f"Comprovantes da EMC: {result.summary}" + (f" ({'; '.join(result.details[:5])})" if result.details else ""),
            "warning" if result.errors else "success",
        )
    return redirect(_index_url(_selected_date_from_form(), Busca.from_values(request.form)))


def _devices_from_form():
    device_uids = request.form.getlist("device_uids")
    if not device_uids:
        flash("Selecione ao menos uma máquina.", "warning")
        return None, None

    devices = Device.query.filter(Device.device_uid.in_(device_uids)).all()
    return devices, build_emc_columns_by_device(devices)


def _confirm(acao: str, target_endpoint: str, mostrar_mensagem: bool):
    selected = _selected_date_from_form()
    busca = Busca.from_values(request.form)
    devices, emc_columns = _devices_from_form()
    if devices is None:
        return redirect(_index_url(selected, busca))
    filial_by_device, imobilizado_by_device = emc_columns

    return render_template(
        "confirmar_acao.html",
        acao=acao,
        devices=devices,
        filial_by_device=filial_by_device,
        imobilizado_by_device=imobilizado_by_device,
        mostrar_mensagem=mostrar_mensagem,
        form_action=url_for(target_endpoint),
        voltar_url=_index_url(selected, busca),
        hidden_fields=_form_hidden(selected, busca),
    )


@bp.route("/confirmar-bloqueio", methods=["POST"])
@login_required
def confirmar_bloqueio():
    return _confirm("bloqueio", "modulo5.bloquear", mostrar_mensagem=True)


@bp.route("/bloquear", methods=["POST"])
@login_required
def bloquear():
    target = _index_url(_selected_date_from_form(), Busca.from_values(request.form))
    device_uids = request.form.getlist("device_uids")
    message = request.form.get("message", "").strip()

    if not device_uids:
        flash("Nenhuma máquina selecionada.", "warning")
        return redirect(target)

    success, notice = freeze_devices(MODULE_ID, device_uids, message, current_user.username)
    flash(notice, "success" if success else "danger")
    return redirect(target)


@bp.route("/confirmar-desbloqueio", methods=["POST"])
@login_required
def confirmar_desbloqueio():
    return _confirm("desbloqueio", "modulo5.desbloquear", mostrar_mensagem=False)


@bp.route("/desbloquear", methods=["POST"])
@login_required
def desbloquear():
    target = _index_url(_selected_date_from_form(), Busca.from_values(request.form))
    device_uids = request.form.getlist("device_uids")

    if not device_uids:
        flash("Nenhuma máquina selecionada.", "warning")
        return redirect(target)

    success, notice = remove_freeze(MODULE_ID, device_uids, current_user.username)
    flash(notice, "success" if success else "danger")
    return redirect(target)


@bp.route("/exportar.csv")
@login_required
def exportar_csv():
    """Todos os patrimônios despachados no dia escolhido (só os da busca, se houver), com
    a máquina do Absolute correspondente (quando há) ou o motivo de não haver."""
    selected = _parse_date(request.args.get("data"))
    busca = Busca.from_values(request.args)
    if selected is None:
        flash("Escolha um dia no calendário antes de exportar.", "warning")
        return redirect(_index_url(busca=busca))

    devices, mapa_by_device, unmatched = _devices_for_day(selected, busca)
    filial_by_device, imobilizado_by_device = build_emc_columns_by_device(devices)
    tipo_by_device, tipo_by_item = _types_for(devices, unmatched)

    buffer = io.StringIO()
    writer = csv.writer(buffer, delimiter=";")
    writer.writerow(
        ["data_despacho", "tipo", "device_uid", "device_name", "serial_number", "current_username",
         "filial", "imobilizado", "origem", "situacao"]
    )
    for d in devices:
        writer.writerow(
            [
                selected.isoformat(),
                tipo_by_device[d.device_uid].label,
                d.device_uid,
                d.device_name,
                d.serial_number,
                d.current_username,
                filial_by_device.get(d.device_uid),
                imobilizado_by_device.get(d.device_uid),
                mapa_by_device.get(d.device_uid),
                "Máquina encontrada no Absolute",
            ]
        )
    for item, reason in unmatched:
        writer.writerow(
            [selected.isoformat(), tipo_by_item[item.id].label, "", "", item.numero_serie, "", "",
             item.patrimonio, item.arquivo, reason]
        )

    return Response(
        buffer.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": f"attachment; filename=atlas_modulo5_envio_obra_{selected.isoformat()}.csv"},
    )


# --------------------------------------------------------------------------- Novo registro (notebooks)


def _envio_context() -> dict:
    """Botão "Novo registro", lista de registros e resumo dos pendentes (só para a sede)."""
    if not current_user.is_sede:
        return {"envio_enabled": False}
    lista = E.pendentes()
    envio_id = request.args.get("envio", type=int)
    return {
        "envio_enabled": True,
        "envio_obras": E.obras_destino(),
        "envio_resumo": E.resumo_por_obra(lista),
        "envio_pendentes_total": len(lista),
        "envio_alerta_total": sum(1 for p in lista if p.alerta),
        "envio_sem_filial": [p for p in lista if not p.filial],
        "envio_alerta_dias": E.ALERTA_DIAS,
        **_registros_context(),
        "envio_novo": db.session.get(EnvioObra, envio_id) if envio_id else None,
        "envio_abrir": request.args.get("novo") == "1",
        "mapas_dir": current_app.config["MAPAS_DIR"],
    }


def _registros_filtros(args) -> tuple[str, date | None, date | None]:
    """Filtros da lista "Registros de envio": patrimônio e data de envio (início/fim)."""
    pat = (args.get("rf_pat") or "").strip()[:50]
    de, ate = _parse_date(args.get("rf_de")), _parse_date(args.get("rf_ate"))
    if de and ate and de > ate:
        de, ate = ate, de
    return pat, de, ate


def _registros_context() -> dict:
    pat, de, ate = _registros_filtros(request.args)
    ativo = bool(pat or de or ate)
    envios = E.filtrar_envios(pat, de, ate, limit=None if ativo else E.LISTA_LIMITE)
    return {
        "envios": envios,
        "envio_ultimo": next(iter(E.envios_recentes(1)), None),
        "envio_total": EnvioObra.query.count(),
        "rf": {"pat": pat, "de": de.isoformat() if de else "", "ate": ate.isoformat() if ate else "", "ativo": ativo},
        # parâmetros da tela que o formulário dos filtros preserva (dia, mês, busca...)
        "rf_hidden": {k: v for k, v in request.args.items() if not k.startswith("rf_") and k not in ("envio", "novo")},
    }


def _require_sede():
    if not current_user.is_sede:
        abort(403)


def _envio_or_404(envio_id: int) -> EnvioObra:
    envio = db.session.get(EnvioObra, envio_id)
    if envio is None:
        abort(404)
    return envio


@bp.route("/envio/pendentes")
@login_required
def envio_pendentes():
    """Notebooks na sede pendentes de envio para a obra escolhida (JSON do Novo registro)."""
    _require_sede()
    filial = (request.args.get("filial") or "").strip()
    lista = E.pendentes()
    return jsonify({
        "itens": [p.as_dict() for p in lista if p.filial == filial],
        "alerta_dias": E.ALERTA_DIAS,
    })


@bp.route("/envio/consultar")
@login_required
def envio_consultar():
    """"Outro dispositivo": o patrimônio na EMC (filial, série, descrição, data de início)."""
    _require_sede()
    try:
        consulta = E.consultar(request.args.get("patrimonio", ""))
    except E.EnvioError as exc:
        return jsonify({"ok": False, "erro": str(exc)})
    data = consulta.as_dict()
    sugestao = E._loc_by_key().get(normalize_patrimonio(consulta.patrimonio), "")
    return jsonify({"ok": True, **data, "rm": sugestao})


@bp.route("/envio/registrar", methods=["POST"])
@login_required
def envio_registrar():
    _require_sede()
    form = request.form
    patrimonios = form.getlist("item_patrimonio")
    rms = form.getlist("item_rm")
    receipts = form.getlist("item_receipt")
    justificativas = form.getlist("item_justificativa")
    if not (len(patrimonios) == len(rms) == len(receipts) == len(justificativas)):
        flash("Envio à Obra: itens do registro incompletos. Tente de novo.", "danger")
        return redirect(url_for("modulo5.index", novo=1))
    entradas = [
        E.Entrada(patrimonio=p, rm=rm, receipt_item_id=int(r) if r.strip().isdigit() else None, justificativa=j)
        for p, rm, r, j in zip(patrimonios, rms, receipts, justificativas)
    ]
    try:
        envio = E.registrar(form.get("filial", ""), form.get("destinatario", ""), entradas, current_user,
                            current_app.config["MAPAS_DIR"])
    except E.EnvioError as exc:
        db.session.rollback()
        flash(f"Envio à Obra: {exc}", "danger")
        return redirect(url_for("modulo5.index", novo=1))
    if envio.arquivo:
        flash(f"Envio {envio.codigo} registrado para {envio.filial} ({len(envio.items)} notebook(s)). "
              f"Mapa salvo na pasta: {envio.arquivo}.", "success")
    else:
        flash(f"Envio {envio.codigo} registrado para {envio.filial}, mas o PDF do mapa não foi salvo na pasta "
              f"({envio.arquivo_erro}). Use \"Salvar na pasta\" na lista de registros.", "warning")
    return redirect(url_for("modulo5.index", envio=envio.id, data=envio.data_envio.isoformat()))


@bp.route("/envio/<int:envio_id>/mapa.<formato>")
@login_required
def envio_mapa(envio_id: int, formato: str):
    """Exporta o mapa de movimentação do envio (PDF ou planilha .xlsx)."""
    _require_sede()
    envio = _envio_or_404(envio_id)
    mapa = E.mapa_de(envio)
    if formato == "pdf":
        content, mimetype = pdf_bytes(mapa), "application/pdf"
    elif formato == "xlsx":
        content, mimetype = xlsx_bytes(mapa), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    else:
        abort(404)
    filename = f"{envio.nome_arquivo}.{formato}"
    disposition = "inline" if formato == "pdf" else "attachment"
    return Response(content, mimetype=mimetype, headers={
        "Content-Disposition": f"{disposition}; filename=\"{filename}\""})


@bp.route("/envio/<int:envio_id>/cancelar", methods=["POST"])
@login_required
def envio_cancelar(envio_id: int):
    _require_sede()
    envio = _envio_or_404(envio_id)
    try:
        E.cancelar(envio, request.form.get("motivo", ""), current_user, current_app.config["MAPAS_DIR"])
    except E.EnvioError as exc:
        db.session.rollback()
        flash(f"Envio à Obra: {exc}", "danger")
        return redirect(url_for("modulo5.index"))
    flash(f"Envio {envio.codigo} cancelado: os notebooks saíram do calendário e voltaram para os pendentes de envio."
          + ("" if envio.arquivo_erro is None else f" O PDF da pasta não foi atualizado ({envio.arquivo_erro})."),
          "success" if envio.arquivo_erro is None else "warning")
    return redirect(url_for("modulo5.index"))


@bp.route("/envio/<int:envio_id>/excluir", methods=["POST"])
@login_required
def envio_excluir(envio_id: int):
    """Exclui o registro de envio (só administrador; a sede cancela)."""
    if not current_user.is_admin:
        abort(403)
    envio = _envio_or_404(envio_id)
    codigo = f"{envio.codigo}/{envio.ano}"
    try:
        aviso = E.excluir(envio, request.form.get("motivo", ""), current_user, current_app.config["MAPAS_DIR"])
    except E.EnvioError as exc:
        db.session.rollback()
        flash(f"Envio à Obra: {exc}", "danger")
        return redirect(url_for("modulo5.index") + "#envio-registros")
    if aviso:
        flash(f"Envio {codigo} excluído, mas {aviso}.", "warning")
    else:
        flash(f"Envio {codigo} excluído: os notebooks saíram do calendário e voltaram para os pendentes de envio.",
              "success")
    return redirect(url_for("modulo5.index") + "#envio-registros")


@bp.route("/envio/registros.csv")
@login_required
def envio_registros_csv():
    """Lista de registros de envio em CSV (uma linha por notebook), com os mesmos filtros da tela."""
    _require_sede()
    pat, de, ate = _registros_filtros(request.args)
    buffer = io.StringIO()
    buffer.write("\ufeff")
    writer = csv.writer(buffer, delimiter=";")
    writer.writerow(E.CSV_COLUNAS)
    writer.writerows(E.csv_linhas(E.filtrar_envios(pat, de, ate, limit=None)))
    sufixo = "_".join(p for p in (de.isoformat() if de else "", ate.isoformat() if ate else "") if p)
    nome = f"atlas_registros_envio_notebooks{'_' + sufixo if sufixo else ''}.csv"
    return Response(buffer.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": f"attachment; filename={nome}"})


@bp.route("/envio/<int:envio_id>/salvar", methods=["POST"])
@login_required
def envio_salvar(envio_id: int):
    """Grava de novo o PDF na pasta dos mapas (quando falhou no registro)."""
    _require_sede()
    envio = _envio_or_404(envio_id)
    if E.salvar_novamente(envio, current_user, current_app.config["MAPAS_DIR"]):
        flash(f"Mapa {envio.codigo} salvo na pasta: {envio.arquivo}.", "success")
    else:
        flash(f"Mapa {envio.codigo} não foi salvo na pasta: {envio.arquivo_erro}", "danger")
    return redirect(url_for("modulo5.index"))


@bp.route("/envio/dispensar", methods=["POST"])
@login_required
def envio_dispensar():
    """Tira um notebook da lista de pendentes de envio (justificativa obrigatória). JSON."""
    _require_sede()
    try:
        item = E.dispensar(request.form.get("receipt_item_id", type=int) or 0, request.form.get("motivo", ""),
                           current_user)
    except E.EnvioError as exc:
        db.session.rollback()
        return jsonify({"ok": False, "erro": str(exc)})
    return jsonify({"ok": True, "patrimonio": item.patrimonio})
