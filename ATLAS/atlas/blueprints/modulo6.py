"""Módulo 6 — Softwares.

Softwares instalados em cada máquina (Easy Inventory — computadores ligados às máquinas do
Absolute pelo número de série, cache `installed_software`, `data_sync.sync_softwares`)
conferidos contra a blacklist/whitelist cadastrada em Configurações > Easy Inventory
(`atlas/software_rules.py`):

- blacklist: software que não deveria estar instalado — a máquina vira inconformidade;
- whitelist: software que não precisa ser exibido aqui.

Duas visões, alternadas por uma chave na tela (`?visao=`):
- "inconformidades" (padrão): uma linha por máquina com software em blacklist, com a
  mesma seleção + bloqueio/desbloqueio confirmado e audit_log dos outros módulos;
- "todos": todas as máquinas, expansíveis para ver os softwares instalados (a lista de
  cada máquina é carregada sob demanda, em `/dispositivo/<uid>`, para a página não
  carregar o inventário inteiro de uma vez). Administradores marcam ali softwares para a
  blacklist/whitelist; "Confirmar" leva a uma tela de confirmação (`/softwares/confirmar`)
  antes de gravar (`/softwares/aplicar`), com log em Registro > Listas de softwares.

Mesmas regras de listagem do resto do ATLAS: só máquinas com agente ativo no Absolute
(bloqueio/desbloqueio continuam pelo Absolute); Filial/Patrimônio pela EMC. "Último
inventário" = data do último inventário do computador no Easy Inventory.
"""
import csv
import io
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from flask import Blueprint, Response, abort, current_app, flash, jsonify, redirect, render_template, request, url_for
from flask_login import current_user, login_required

from atlas.block_actions import (
    LAST_ACTION_LABELS,
    freeze_devices,
    last_action_label,
    latest_audit_by_device,
    remove_freeze,
)
from atlas.emc_lookup import branch_names, build_emc_columns_by_device
from atlas.extensions import db
from atlas.models import (
    AbsoluteCredential,
    Device,
    EasyInventoryComputer,
    EasyInventoryCredential,
    InstalledSoftware,
    SoftwareFirstSeen,
    SoftwareRule,
    SoftwareRuleLog,
    SyncState,
)
from atlas.software_rules import (
    LIST_LABELS,
    STATUS_BLACKLIST,
    STATUS_WHITELIST,
    SoftwareClassifier,
    add_rule,
    clean_rule_name,
    normalize_name,
    rule_conflict,
)
from atlas.sync_ui import flash_sync_wait, run_sync_all, sync_blocked_until
from atlas.table_filters import apply_filters, choice_options, read_filters_from_args
from atlas.preferencias import get_pref, set_pref
from atlas.timezone import format_brasilia

bp = Blueprint("modulo6", __name__, url_prefix="/modulo6")

MODULE_ID = "modulo6"

VISAO_INCONFORMIDADES = "inconformidades"
VISAO_TODOS = "todos"

# Colunas filtráveis (as do Módulo 1 + software; "situacao" só na visão "todos").
FILTER_COLUMNS = [
    "device_name",
    "serial_number",
    "current_username",
    "filial",
    "imobilizado",
    "software",
    "situacao",
    "last_action",
]
CHOICE_COLUMNS = ("filial", "situacao", "last_action")

SITUACAO_INCONFORME = "Com inconformidade"
SITUACAO_OK = "Sem inconformidade"
SITUACAO_SEM_INVENTARIO = "Sem inventário de software"
SITUACAO_LABELS = (SITUACAO_INCONFORME, SITUACAO_OK, SITUACAO_SEM_INVENTARIO)

# Seção "Instalados recentemente pela primeira vez no parque": períodos (dias) da tela.
RECENT_PERIODS = (7, 15, 30, 60, 90)
RECENT_DEFAULT_DAYS = 30


@dataclass
class DeviceSoftware:
    """Resumo dos softwares de uma máquina, já com as regras aplicadas."""

    visible: int = 0  # instalações exibidas (fora da whitelist)
    hidden: int = 0  # instalações escondidas pela whitelist
    # (nome, versão, regra) dos softwares em blacklist, sem repetição.
    blacklisted: list[tuple[str, str | None, str]] = field(default_factory=list)
    visible_names: list[str] = field(default_factory=list)
    last_scan_at: datetime | None = None

    @property
    def total(self) -> int:
        return self.visible + self.hidden

    @property
    def situacao(self) -> str:
        if self.blacklisted:
            return SITUACAO_INCONFORME
        return SITUACAO_OK if self.total else SITUACAO_SEM_INVENTARIO


def _ei_by_device() -> dict:
    """device_uid -> data do último inventário no Easy Inventory (máquinas ligadas pelo
    número de série; com mais de um computador, o inventário mais recente)."""
    result = {}
    for uid, last in db.session.query(EasyInventoryComputer.device_uid, EasyInventoryComputer.last_inventory).filter(
        EasyInventoryComputer.device_uid.isnot(None)
    ):
        if uid not in result or (last and (result[uid] is None or last > result[uid])):
            result[uid] = last
    return result


def _visao() -> str:
    return VISAO_TODOS if request.args.get("visao") == VISAO_TODOS else VISAO_INCONFORMIDADES


def _summaries(devices, classifier: SoftwareClassifier) -> dict[str, DeviceSoftware]:
    uids = {d.device_uid for d in devices}
    summaries = {uid: DeviceSoftware() for uid in uids}
    seen_blacklisted: set[tuple[str, str, str | None]] = set()
    rows = db.session.query(
        InstalledSoftware.device_uid,
        InstalledSoftware.app_name,
        InstalledSoftware.app_version,
        InstalledSoftware.last_scan_at,
    ).order_by(InstalledSoftware.app_name.asc())
    for device_uid, app_name, app_version, last_scan_at in rows:
        summary = summaries.get(device_uid)
        if summary is None:
            continue  # máquina sem agente ativo (fora das listagens)
        if last_scan_at and (summary.last_scan_at is None or last_scan_at > summary.last_scan_at):
            summary.last_scan_at = last_scan_at

        result = classifier.classify(app_name)
        if result.status == STATUS_WHITELIST:
            summary.hidden += 1
            continue
        summary.visible += 1
        summary.visible_names.append(app_name)
        if result.status == STATUS_BLACKLIST and (device_uid, app_name, app_version) not in seen_blacklisted:
            seen_blacklisted.add((device_uid, app_name, app_version))
            summary.blacklisted.append((app_name, app_version, result.rule))
    return summaries


def _build_listing(visao: str):
    """Máquinas da visão escolhida + tudo que a tela/exportação precisam, com os filtros
    da querystring aplicados."""
    classifier = SoftwareClassifier()
    devices = Device.active_query().order_by(Device.device_name.asc()).all()
    summaries = _summaries(devices, classifier)
    if visao == VISAO_INCONFORMIDADES:
        devices = [d for d in devices if summaries[d.device_uid].blacklisted]
    total_count = len(devices)

    latest_audit = latest_audit_by_device(MODULE_ID)
    filial_by_device, imobilizado_by_device = build_emc_columns_by_device(devices)
    last_action_by_device = {uid: last_action_label(audit) for uid, audit in latest_audit.items()}

    filters = read_filters_from_args(FILTER_COLUMNS, CHOICE_COLUMNS)
    if visao == VISAO_INCONFORMIDADES:
        filters["situacao"] = []  # todas as linhas são inconformidade
    filter_options = {
        "filial": choice_options([*branch_names(), *filial_by_device.values()], none_label="Sem filial mapeada"),
        "situacao": [(s, s) for s in SITUACAO_LABELS],
        "last_action": choice_options(LAST_ACTION_LABELS, none_label="Nenhuma ação"),
    }

    def software_text(d):
        summary = summaries[d.device_uid]
        if visao == VISAO_INCONFORMIDADES:
            return "\n".join(name for name, _version, _rule in summary.blacklisted)
        return "\n".join(summary.visible_names)

    getters = {
        "device_name": lambda d: d.device_name,
        "serial_number": lambda d: d.serial_number,
        "current_username": lambda d: d.current_username,
        "filial": lambda d: filial_by_device.get(d.device_uid),
        "imobilizado": lambda d: imobilizado_by_device.get(d.device_uid),
        "software": software_text,
        "situacao": lambda d: summaries[d.device_uid].situacao,
        "last_action": lambda d: last_action_by_device.get(d.device_uid),
    }
    devices = apply_filters(devices, filters, getters)

    return {
        "devices": devices,
        "total_count": total_count,
        "summaries": summaries,
        "filters": filters,
        "filter_options": filter_options,
        "latest_audit": latest_audit,
        "last_action_by_device": last_action_by_device,
        "filial_by_device": filial_by_device,
        "imobilizado_by_device": imobilizado_by_device,
        "classifier": classifier,
        "ei_by_device": _ei_by_device(),
    }


@dataclass
class RecentSoftware:
    """Linha da seção "Instalados recentemente pela primeira vez no parque"."""

    first_seen: SoftwareFirstSeen
    status: str | None  # STATUS_BLACKLIST | None (os da whitelist não são exibidos)
    rule: str | None
    devices: list = field(default_factory=list)  # Device com agente ativo que têm o software
    versions: set = field(default_factory=set)


def _recent_period() -> int:
    try:
        days = int(request.args.get("novos_dias", RECENT_DEFAULT_DAYS))
    except ValueError:
        days = RECENT_DEFAULT_DAYS
    return days if days in RECENT_PERIODS else RECENT_DEFAULT_DAYS


def _recent_softwares(days: int, classifier: SoftwareClassifier):
    """([RecentSoftware], escondidos_pela_whitelist): softwares cuja primeira aparição no
    parque (`software_first_seen`) foi nos últimos `days` dias, mais recentes primeiro."""
    since = datetime.utcnow() - timedelta(days=days)
    recent = (
        SoftwareFirstSeen.query.filter(SoftwareFirstSeen.first_seen_at >= since)
        .order_by(SoftwareFirstSeen.first_seen_at.desc())
        .all()
    )
    items: dict[str, RecentSoftware] = {}
    hidden = 0
    for first_seen in recent:
        result = classifier.classify(first_seen.name)
        if result.status == STATUS_WHITELIST:
            hidden += 1
            continue
        items[first_seen.name_key] = RecentSoftware(first_seen, result.status, result.rule)
    if not items:
        return [], hidden

    devices_by_uid = {d.device_uid: d for d in Device.active_query().all()}
    rows = db.session.query(InstalledSoftware.device_uid, InstalledSoftware.app_name, InstalledSoftware.app_version)
    for device_uid, app_name, app_version in rows:
        item = items.get(normalize_name(app_name)[:500])
        device = devices_by_uid.get(device_uid)
        if item is None or device is None:
            continue
        if device not in item.devices:
            item.devices.append(device)
        if app_version:
            item.versions.add(app_version)
    for item in items.values():
        item.devices.sort(key=lambda d: (d.device_name or "").lower())
    return list(items.values()), hidden


# ---------------------------------------------------------------------------
# Último estado da tela, por usuário (tabela user_preferences — atlas/preferencias.py).
#
# - Visão, filtros e período de "Instalados recentemente" ficam na querystring: cada
#   abertura com parâmetros grava o estado; abrir /modulo6/ sem parâmetros (menu, tela
#   Início, redirect depois de bloquear/marcar) restaura o último estado salvo.
# - Links da própria tela que levariam ao estado padrão (sem parâmetros: "Limpar filtros",
#   voltar para "apenas inconformidades", período padrão) levam ESTADO_PADRAO, para não
#   serem confundidos com "abrir a tela" e restaurarem o estado antigo.
# - Seções abertas/recolhidas (Filtros, Instalados recentemente) são gravadas pelo
#   navegador a cada clique (`/preferencias/secao`).
# ---------------------------------------------------------------------------
PREF_QUERY = "modulo6.query"
PREF_SECOES = "modulo6.secoes"
SECOES = ("filtros", "novos")
ESTADO_PADRAO = "padrao"  # ?padrao=1


def _state_args(args) -> dict[str, list[str]]:
    """Parâmetros que compõem o estado salvo (sem o marcador e sem filtros vazios)."""
    return {
        k: [v for v in args.getlist(k) if v]
        for k in args
        if k != ESTADO_PADRAO and any(args.getlist(k))
    }


def _index_url(args: dict) -> str:
    """URL da tela com estes parâmetros; sem nenhum, marca o estado padrão explícito."""
    return url_for("modulo6.index", **(args or {ESTADO_PADRAO: 1}))


def _period_url(days: int) -> str:
    """Mesma tela (visão e filtros mantidos) com outro período na seção de novos softwares."""
    args = {k: v for k, v in _state_args(request.args).items() if k != "novos_dias"}
    if days != RECENT_DEFAULT_DAYS:
        args["novos_dias"] = [str(days)]
    return _index_url(args) + "#novos-softwares"


def _switch_url(visao: str) -> str:
    """Mesma tela na outra visão, mantendo os filtros comuns às duas."""
    args = {k: v for k, v in _state_args(request.args).items() if k not in ("visao", "f_situacao")}
    if visao == VISAO_TODOS:
        args["visao"] = [VISAO_TODOS]
    return _index_url(args)


def _clear_filters_url() -> str:
    """Botão "Limpar filtros": mantém visão e período, tira só os filtros."""
    args = {k: v for k, v in _state_args(request.args).items() if not k.startswith("f_")}
    return _index_url(args)


@bp.route("/preferencias/secao", methods=["POST"])
@login_required
def salvar_secao():
    """Seção aberta/recolhida (chamado pelo navegador ao clicar em recolher/expandir)."""
    data = request.get_json(silent=True) or {}
    secao = data.get("secao")
    if secao not in SECOES:
        return jsonify(ok=False), 400
    secoes = get_pref(current_user.id, PREF_SECOES, {}) or {}
    secoes[secao] = "aberta" if data.get("aberta") else "recolhida"
    set_pref(current_user.id, PREF_SECOES, secoes)
    return jsonify(ok=True)


@bp.route("/")
@login_required
def index():
    # Abertura "limpa" da tela: volta ao último estado salvo do usuário.
    if not request.args:
        saved = get_pref(current_user.id, PREF_QUERY, {}) or {}
        if saved:
            return redirect(url_for("modulo6.index", **saved))
    set_pref(current_user.id, PREF_QUERY, _state_args(request.args))

    visao = _visao()
    absolute_cred = db.session.get(AbsoluteCredential, 1)
    ei_cred = db.session.get(EasyInventoryCredential, 1)
    sync_states = {s.source: s for s in SyncState.query.all()}
    listing = _build_listing(visao)
    summaries = listing["summaries"]

    blacklist_count = SoftwareRule.query.filter_by(list_type=SoftwareRule.BLACKLIST).count()
    whitelist_count = SoftwareRule.query.filter_by(list_type=SoftwareRule.WHITELIST).count()
    next_sync_at = sync_blocked_until()
    recent_days = _recent_period()
    recent_items, recent_hidden = _recent_softwares(recent_days, listing["classifier"])
    recent_filial_by_device, _ = build_emc_columns_by_device({d for item in recent_items for d in item.devices})

    return render_template(
        "modulo6.html",
        visao=visao,
        **listing,
        recent_days=recent_days,
        recent_period_urls={days: _period_url(days) for days in RECENT_PERIODS},
        recent_items=recent_items,
        recent_hidden=recent_hidden,
        recent_filial_by_device=recent_filial_by_device,
        inconformes_count=sum(1 for s in summaries.values() if s.blacklisted),
        blacklisted_installs=sum(len(s.blacklisted) for s in summaries.values()),
        blacklist_count=blacklist_count,
        whitelist_count=whitelist_count,
        switch_url_todos=_switch_url(VISAO_TODOS),
        clear_filters_url=_clear_filters_url(),
        # Visão e período vão junto ao filtrar (o formulário só envia os próprios campos).
        filter_hidden={
            **({"visao": VISAO_TODOS} if visao == VISAO_TODOS else {}),
            **({"novos_dias": recent_days} if recent_days != RECENT_DEFAULT_DAYS else {}),
        },
        secoes=get_pref(current_user.id, PREF_SECOES, {}) or {},
        switch_url_inconformidades=_switch_url(VISAO_INCONFORMIDADES),
        absolute_configured=bool(absolute_cred and absolute_cred.is_configured()),
        ei_configured=bool(ei_cred and ei_cred.is_configured()),
        ei_computers=EasyInventoryComputer.query.count(),
        ei_matched=EasyInventoryComputer.query.filter(EasyInventoryComputer.device_uid.isnot(None)).count(),
        sync_state=sync_states.get("absolute"),
        emc_sync_state=sync_states.get("emc"),
        software_sync_state=sync_states.get("softwares"),
        can_sync=next_sync_at is None,
        next_sync_at=next_sync_at,
        min_sync_minutes=current_app.config["MIN_SYNC_INTERVAL_MINUTES"],
    )


def _device_softwares(device_uid: str, classifier: SoftwareClassifier):
    """[(InstalledSoftware, Classification)] da máquina, sem os da whitelist, blacklist
    primeiro; e a quantidade escondida pela whitelist."""
    items, hidden = [], 0
    rows = InstalledSoftware.query.filter_by(device_uid=device_uid).order_by(InstalledSoftware.app_name.asc())
    for row in rows:
        result = classifier.classify(row.app_name)
        if result.status == STATUS_WHITELIST:
            hidden += 1
            continue
        items.append((row, result))
    items.sort(key=lambda item: item[1].status != STATUS_BLACKLIST)
    return items, hidden


@bp.route("/dispositivo/<device_uid>")
@login_required
def dispositivo(device_uid):
    """Softwares de uma máquina (fragmento HTML da linha expandida na visão "todos")."""
    device = db.session.get(Device, device_uid)
    if device is None:
        abort(404)
    items, hidden = _device_softwares(device_uid, SoftwareClassifier())
    ei_computer = EasyInventoryComputer.query.filter_by(device_uid=device_uid).first()
    return render_template("_modulo6_softwares.html", device=device, items=items, hidden=hidden, ei_computer=ei_computer)


def _marked_from_form() -> list[tuple[str, str]]:
    """[(lista, nome)] marcados no formulário, sem repetição. Nome marcado nas duas listas
    fica só na blacklist (a tela não deixa, mas o servidor não confia nisso)."""
    marked: dict[str, tuple[str, str]] = {}
    for list_type in (STATUS_BLACKLIST, STATUS_WHITELIST):
        for raw in request.form.getlist(list_type):
            name = clean_rule_name(raw)
            if name:
                marked.setdefault(normalize_name(name), (list_type, name))
    return list(marked.values())


def _inventory_matches(names: list[str]) -> dict[str, tuple[int, list[str]]]:
    """nome da regra -> (máquinas com agente ativo afetadas, nomes de software do
    inventário que a regra pega) — a regra é "contém", então pode pegar mais de um."""
    active = {uid for (uid,) in db.session.query(Device.device_uid).filter_by(agent_status=Device.AGENT_STATUS_ACTIVE)}
    devices_by_app: dict[str, set[str]] = defaultdict(set)
    for device_uid, app_name in db.session.query(InstalledSoftware.device_uid, InstalledSoftware.app_name):
        if device_uid in active:
            devices_by_app[app_name].add(device_uid)
    normalized = [(normalize_name(app), app, uids) for app, uids in devices_by_app.items()]

    result = {}
    for name in names:
        needle = normalize_name(name)
        devices, apps = set(), []
        for norm, app, uids in normalized:
            if needle in norm:
                devices |= uids
                apps.append(app)
        result[name] = (len(devices), sorted(apps, key=str.lower))
    return result


def _require_admin_redirect():
    """Adicionar às listas: administradores e quem tem a permissão "Licenças de software"
    (User.can_edit_software_lists). Remover regras continua só em Configurações."""
    if not current_user.can_edit_software_lists:
        flash("Só administradores e usuários com a permissão \"Licenças de software\" podem adicionar "
              "softwares à blacklist/whitelist.", "danger")
        return redirect(url_for("modulo6.index"))
    return None


@bp.route("/softwares/confirmar", methods=["POST"])
@login_required
def confirmar_softwares():
    """Tela de confirmação das marcações de blacklist/whitelist feitas na visão "todos"."""
    denied = _require_admin_redirect()
    if denied:
        return denied

    marked = _marked_from_form()
    if not marked:
        flash("Marque ao menos um software para a blacklist ou a whitelist.", "warning")
        return redirect(url_for("modulo6.index"))

    rules = SoftwareRule.query.all()
    classifier = SoftwareClassifier(rules)
    matches = _inventory_matches([name for _list_type, name in marked])
    items = {STATUS_BLACKLIST: [], STATUS_WHITELIST: []}
    for list_type, name in sorted(marked, key=lambda m: m[1].lower()):
        machines, apps = matches[name]
        current = classifier.classify(name)
        note = None
        if list_type == STATUS_WHITELIST and current.status == STATUS_BLACKLIST:
            note = f"Continuará como inconformidade: casa com a regra \"{current.rule}\" da blacklist, que prevalece"
        elif list_type == STATUS_WHITELIST and current.status == STATUS_WHITELIST:
            note = f"Já fica oculto pela regra \"{current.rule}\" da whitelist"
        elif list_type == STATUS_BLACKLIST and current.status == STATUS_WHITELIST:
            note = f"Hoje está oculto pela regra \"{current.rule}\" da whitelist; a blacklist prevalece"
        items[list_type].append(
            {
                "name": name,
                "problem": rule_conflict(list_type, name, rules),
                "note": note,
                "machines": machines,
                "apps": apps,
            }
        )

    return render_template(
        "modulo6_confirmar_softwares.html",
        blacklist_items=items[STATUS_BLACKLIST],
        whitelist_items=items[STATUS_WHITELIST],
        valid_count=sum(1 for group in items.values() for item in group if not item["problem"]),
    )


@bp.route("/softwares/aplicar", methods=["POST"])
@login_required
def aplicar_softwares():
    denied = _require_admin_redirect()
    if denied:
        return denied

    rules = SoftwareRule.query.all()
    added = {STATUS_BLACKLIST: [], STATUS_WHITELIST: []}
    skipped = []
    for list_type, name in _marked_from_form():
        # Revalida: alguém pode ter mudado as listas entre a confirmação e o envio.
        problem = rule_conflict(list_type, name, rules)
        if problem:
            skipped.append(f"\"{name}\" ({problem})")
            continue
        rules.append(add_rule(list_type, name, current_user.username, SoftwareRuleLog.ORIGIN_MODULO6))
        added[list_type].append(name)
    db.session.commit()

    if not any(added.values()):
        flash("Nenhum software foi adicionado às listas.", "warning")
    else:
        parts = [f"{len(names)} na {LIST_LABELS[list_type]}" for list_type, names in added.items() if names]
        flash(
            f"Softwares adicionados: {' e '.join(parts)}. Alteração registrada em Registro > Listas de softwares.",
            "success",
        )
    if skipped:
        flash("Não adicionados: " + "; ".join(skipped[:10]) + (" e outros." if len(skipped) > 10 else "."), "warning")
    return redirect(url_for("modulo6.index"))


@bp.route("/sincronizar", methods=["POST"])
@login_required
def sincronizar():
    # Sem parâmetros: volta ao último estado salvo da tela (visão + filtros).
    target = url_for("modulo6.index")
    blocked_until = sync_blocked_until()
    if blocked_until:
        flash_sync_wait(blocked_until)
        return redirect(target)

    # Só dispositivos (Absolute) + EMC: lista de máquinas ativas e colunas Filial/Patrimônio.
    # O inventário de softwares é pesado e roda à parte, de madrugada (scripts/sync_softwares.py).
    run_sync_all()
    return redirect(target)


def _devices_from_form():
    device_uids = request.form.getlist("device_uids")
    if not device_uids:
        flash("Selecione ao menos uma máquina.", "warning")
        return None, None

    devices = Device.query.filter(Device.device_uid.in_(device_uids)).all()
    return devices, build_emc_columns_by_device(devices)


def _index_url_from_form() -> str:
    """Volta para a tela como estava: sem parâmetros, o index restaura o último estado
    salvo do usuário (visão e filtros), que é o de onde a ação partiu."""
    return url_for("modulo6.index")


def _confirm(acao: str, target_endpoint: str, mostrar_mensagem: bool):
    devices, emc_columns = _devices_from_form()
    if devices is None:
        return redirect(_index_url_from_form())
    filial_by_device, imobilizado_by_device = emc_columns

    return render_template(
        "confirmar_acao.html",
        acao=acao,
        devices=devices,
        filial_by_device=filial_by_device,
        imobilizado_by_device=imobilizado_by_device,
        mostrar_mensagem=mostrar_mensagem,
        form_action=url_for(target_endpoint),
        voltar_url=_index_url_from_form(),
    )


@bp.route("/confirmar-bloqueio", methods=["POST"])
@login_required
def confirmar_bloqueio():
    return _confirm("bloqueio", "modulo6.bloquear", mostrar_mensagem=True)


@bp.route("/bloquear", methods=["POST"])
@login_required
def bloquear():
    device_uids = request.form.getlist("device_uids")
    message = request.form.get("message", "").strip()

    if not device_uids:
        flash("Nenhuma máquina selecionada.", "warning")
        return redirect(_index_url_from_form())

    success, notice = freeze_devices(MODULE_ID, device_uids, message, current_user.username)
    flash(notice, "success" if success else "danger")
    return redirect(_index_url_from_form())


@bp.route("/confirmar-desbloqueio", methods=["POST"])
@login_required
def confirmar_desbloqueio():
    return _confirm("desbloqueio", "modulo6.desbloquear", mostrar_mensagem=False)


@bp.route("/desbloquear", methods=["POST"])
@login_required
def desbloquear():
    device_uids = request.form.getlist("device_uids")

    if not device_uids:
        flash("Nenhuma máquina selecionada.", "warning")
        return redirect(_index_url_from_form())

    success, notice = remove_freeze(MODULE_ID, device_uids, current_user.username)
    flash(notice, "success" if success else "danger")
    return redirect(_index_url_from_form())


@bp.route("/exportar.csv")
@login_required
def exportar_csv():
    """Uma linha por máquina x software, da visão e dos filtros atuais: só os softwares
    em blacklist (inconformidades) ou todos fora da whitelist (todos)."""
    visao = _visao()
    listing = _build_listing(visao)
    classifier = listing["classifier"]
    devices_by_uid = {d.device_uid: d for d in listing["devices"]}
    filial_by_device = listing["filial_by_device"]
    imobilizado_by_device = listing["imobilizado_by_device"]

    buffer = io.StringIO()
    writer = csv.writer(buffer, delimiter=";")
    writer.writerow(
        [
            "device_uid",
            "device_name",
            "serial_number",
            "current_username",
            "filial",
            "imobilizado",
            "software",
            "editor",
            "versao",
            "situacao",
            "regra_blacklist",
            "data_inclusao_easy_inventory",
            "ultimo_inventario",
        ]
    )

    rows = InstalledSoftware.query.order_by(InstalledSoftware.app_name.asc()).all() if devices_by_uid else []
    rows.sort(key=lambda r: ((devices_by_uid.get(r.device_uid) and devices_by_uid[r.device_uid].device_name) or ""))
    for row in rows:
        d = devices_by_uid.get(row.device_uid)
        if d is None:
            continue
        result = classifier.classify(row.app_name)
        if result.status == STATUS_WHITELIST:
            continue
        if visao == VISAO_INCONFORMIDADES and result.status != STATUS_BLACKLIST:
            continue
        writer.writerow(
            [
                d.device_uid,
                d.device_name,
                d.serial_number,
                d.current_username,
                filial_by_device.get(d.device_uid),
                imobilizado_by_device.get(d.device_uid),
                row.app_name,
                row.app_publisher,
                row.app_version,
                "Blacklist" if result.status == STATUS_BLACKLIST else "",
                result.rule if result.status == STATUS_BLACKLIST else "",
                format_brasilia(row.installed_at, "%Y-%m-%d"),
                format_brasilia(row.last_scan_at, "%Y-%m-%d"),
            ]
        )

    filename = "atlas_modulo6_inconformidades.csv" if visao == VISAO_INCONFORMIDADES else "atlas_modulo6_softwares.csv"
    return Response(
        buffer.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": f"attachment; filename={filename}"},
    )
