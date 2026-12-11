import csv
import io
import os
import re
import subprocess
import sys
from datetime import datetime

from flask import Blueprint, Response, abort, current_app, flash, jsonify, redirect, render_template, request, url_for
from flask_login import current_user, login_required

from atlas.absolute_client import REGIONS, AbsoluteApiError, AbsoluteClient
from atlas.agendamento import SOURCES, get_schedule, last_sync_at, next_run, read_schedule_form, schedule_summary
from atlas.auth import require_admin
from atlas.blueprints.notificacoes import inconformity_counts as notificacoes_counts
from atlas.blueprints.notificacoes import settings_context as notificacoes_context
from atlas.config import BASE_DIR
from atlas.data_sync import device_by_serial, softwares_running_since
from atlas.easy_inventory_client import BASE_URL as EI_BASE_URL
from atlas.easy_inventory_client import EasyInventoryApiError, EasyInventoryClient, serial_from
from atlas.emc_client import EmcApiError, EmcClient
from atlas.emc_lookup import build_emc_info_by_serial, normalize_serial_key
from atlas.extensions import db
from atlas.models import (
    AbsoluteCredential,
    Device,
    EasyInventoryComputer,
    EasyInventoryCredential,
    EmcContractBranch,
    EmcCredential,
    EmcReceipt,
    EmcSnapshot,
    InstalledSoftware,
    ProtheusApiConfig,
    ProtheusAssetSend,
    ProtheusCredential,
    SoftwareRule,
    SoftwareRuleLog,
    SyncState,
)
from atlas.software_rules import LIST_LABELS, add_rule, clean_rule_name, normalize_name, remove_rule, rule_conflict
from atlas import emc_snapshots, protheus_api, protheus_patrimonios, sophos
from atlas.protheus import FEATURES as PROTHEUS_FEATURES
from atlas.protheus import ProtheusError, get_views, preview, sql_error, test_connection, view_name_error
from atlas.security import decrypt_secret, encrypt_secret
from atlas.sharepoint_client import SharePointError
from atlas.timezone import brasilia_day_start_utc, format_brasilia
from atlas.comprovantes_emc import client_for as receipt_client_for
from atlas.comprovantes_emc import get_config as get_receipt_config
from atlas.comprovantes_emc import is_ready as receipts_ready
from atlas.unlock_requests import client_for
from atlas.unlock_requests import get_config as get_sharepoint_config

bp = Blueprint("settings", __name__, url_prefix="/configuracoes")
# Credenciais e mapeamentos: só administradores (inclui o CSV de inconsistências).
bp.before_request(require_admin)


def _get_absolute_credential() -> AbsoluteCredential:
    cred = db.session.get(AbsoluteCredential, 1)
    if cred is None:
        cred = AbsoluteCredential(id=1)
        db.session.add(cred)
        db.session.commit()
    return cred


def _get_protheus_credential() -> ProtheusCredential:
    cred = db.session.get(ProtheusCredential, 1)
    if cred is None:
        cred = ProtheusCredential(id=1)
        db.session.add(cred)
        db.session.commit()
    return cred


def _get_emc_credential() -> EmcCredential:
    cred = db.session.get(EmcCredential, 1)
    if cred is None:
        cred = EmcCredential(id=1)
        db.session.add(cred)
        db.session.commit()
    return cred


@bp.route("/", methods=["GET"])
@login_required
def index():
    absolute_cred = _get_absolute_credential()
    protheus_cred = _get_protheus_credential()
    emc_cred = _get_emc_credential()
    branch_mappings = EmcContractBranch.query.order_by(EmcContractBranch.filial.asc()).all()
    software_rules = SoftwareRule.query.order_by(db.func.lower(SoftwareRule.name).asc()).all()
    # Nomes distintos do inventário (cache do Módulo 6): sugestões ao digitar e, por
    # regra, quais softwares instalados ela pega — para o analista ver se ficou ampla demais.
    known_software = [
        name for (name,) in db.session.query(InstalledSoftware.app_name).distinct().order_by(InstalledSoftware.app_name)
    ]
    normalized_known = [(normalize_name(name), name) for name in known_software]
    # Normaliza cada regra uma vez (dentro do laço interno eram regras × nomes chamadas).
    matches_by_rule = {}
    for rule in software_rules:
        key = normalize_name(rule.name)
        matches_by_rule[rule.id] = [name for norm, name in normalized_known if key in norm]
    sp_config = get_sharepoint_config()
    return render_template(
        "settings.html",
        cr_config=get_receipt_config(),
        cr_receipts=EmcReceipt.query.order_by(EmcReceipt.received_at.desc()).limit(15).all(),
        cr_ready=receipts_ready(get_receipt_config()),
        sp_config=sp_config,
        absolute_cred=absolute_cred,
        protheus_cred=protheus_cred,
        protheus_api=protheus_api.get_config(),
        protheus_api_auth_labels=ProtheusApiConfig.AUTH_LABELS,
        protheus_fila=protheus_patrimonios.queue_counts(),
        protheus_features=PROTHEUS_FEATURES,
        protheus_views=get_views(),
        emc_cred=emc_cred,
        emc_snapshots=EmcSnapshot.query.order_by(EmcSnapshot.taken_at.desc()).all(),
        emc_snapshot_sources=EmcSnapshot.SOURCE_LABELS,
        emc_snapshot_counts=emc_snapshots.counts(),
        branch_mappings=branch_mappings,
        regions=REGIONS,
        blacklist=[r for r in software_rules if r.list_type == SoftwareRule.BLACKLIST],
        whitelist=[r for r in software_rules if r.list_type == SoftwareRule.WHITELIST],
        known_software=known_software,
        matches_by_rule=matches_by_rule,
        source_schedules=_source_schedule_items(),
        mapas=_mapas_info(),
        **notificacoes_context(),
        **m365_settings_context(),
        **login_settings_context(),
        **patch_notes_settings_context(),
        **_ei_context(),
        sophos_cfg=sophos.get_config(),
        sophos_last_log=sophos.recent_logs(1)[0] if sophos.recent_logs(1) else None,
    )


def _mapas_info() -> dict:
    """Pasta dos mapas de movimentação (Envio à Obra) — ATLAS_MAPAS_DIR / ATLAS_MAPAS_DESDE do .env."""
    pasta = current_app.config["MAPAS_DIR"]
    state = SyncState.query.filter_by(source="despachos").first()
    return {
        "pasta": pasta,
        "desde": current_app.config["MAPAS_DESDE"],
        # Visto pela conta do serviço web; a tarefa pode rodar com outra conta (a que sincroniza a pasta).
        "acessivel": os.path.isdir(pasta),
        "itens": state.device_count if state else None,
    }


def _source_schedule_items() -> dict:
    """Card "Atualização automática" de cada fonte (templates/_agenda.html::source_schedule_card)."""
    items = {}
    for key, source in SOURCES.items():
        schedule = get_schedule(key)
        items[key] = {
            "source": source,
            "schedule": schedule,
            "summary": schedule_summary(schedule),
            "next_run": next_run(schedule),
            "last_sync": last_sync_at(key),
        }
    return items


# Aba de Configurações > Conexões de cada fonte (âncora do redirect depois de salvar).
SOURCE_TABS = {"nfs": "#agenda-nfs", "absolute": "#agenda-absolute", "softwares": "#agenda-softwares", "emc": "#agenda-emc",
               "protheus": "#agenda-protheus", "sharepoint": "#agenda-sharepoint",
               "comprovantes": "#agenda-comprovantes", "despachos": "#agenda-despachos", "colaboradores": "#agenda-colaboradores",
               "m365": "#agenda-m365", "sophos": "#agenda-sophos", "snapshot": "#agenda-snapshot", "emc_snapshot": "#agenda-emc_snapshot"}


@bp.route("/agenda/<source>", methods=["POST"])
@login_required
def save_source_schedule(source):
    """Periodicidade da atualização automática de uma fonte (Configurações > Conexões)."""
    if source not in SOURCES:
        abort(404)
    target = redirect(url_for("settings.index") + SOURCE_TABS.get(source, f"#agenda-{source}"))
    schedule = get_schedule(source)
    label = SOURCES[source].label
    if request.form.get("action") == "run_now":
        schedule.run_requested_at = datetime.utcnow()
        schedule.run_requested_by = current_user.username
        db.session.commit()
        flash(f"{label}: execução pedida. A tarefa \"{SOURCES[source].task}\" atualiza na próxima verificação (em até {SOURCES[source].check_minutes} min).", "success")
        return target

    error = read_schedule_form(schedule, request.form, f"src_{source}_", SOURCES[source].min_interval)
    if error:
        db.session.rollback()
        flash(f"{label}: {error}", "danger")
        return target
    schedule.enabled = bool(request.form.get("enabled"))
    schedule.updated_at = datetime.utcnow()
    schedule.updated_by = current_user.username
    db.session.commit()
    state = f"ligada — {schedule_summary(schedule).lower()}" if schedule.enabled else "desligada"
    flash(f"{label}: atualização automática {state}.", "success")
    return target


@bp.route("/absolute", methods=["POST"])
@login_required
def save_absolute():
    cred = _get_absolute_credential()

    region = request.form.get("region", "absolute")
    token_id = request.form.get("token_id", "").strip()
    secret_key = request.form.get("secret_key", "")
    expires_at = request.form.get("expires_at", "")

    if region not in REGIONS:
        flash("Região inválida.", "danger")
        return redirect(url_for("settings.index"))

    if not token_id:
        flash("Informe o Token ID (Client ID) do Absolute.", "danger")
        return redirect(url_for("settings.index"))

    cred.region = region
    cred.token_id = token_id
    # Só sobrescreve a secret key se o analista digitou uma nova
    # (o campo é sempre exibido em branco por segurança).
    if secret_key:
        cred.secret_key_encrypted = encrypt_secret(secret_key)

    if expires_at:
        try:
            cred.expires_at = datetime.strptime(expires_at, "%Y-%m-%d").date()
        except ValueError:
            flash("Data de validade inválida.", "danger")
            return redirect(url_for("settings.index"))
    else:
        cred.expires_at = None

    cred.updated_at = datetime.utcnow()
    cred.updated_by = current_user.username
    db.session.commit()

    flash("Credenciais do Absolute salvas.", "success")
    return redirect(url_for("settings.index"))


@bp.route("/absolute/testar", methods=["POST"])
@login_required
def test_absolute():
    cred = _get_absolute_credential()

    if not cred.is_configured():
        flash("Configure e salve as credenciais do Absolute antes de testar.", "warning")
        return redirect(url_for("settings.index"))

    try:
        secret_key = decrypt_secret(cred.secret_key_encrypted)
        client = AbsoluteClient(cred.token_id, secret_key, cred.region)
        client.test_connection()
    except AbsoluteApiError as exc:
        flash(f"Falha ao conectar no Absolute: {exc}", "danger")
    except Exception as exc:  # cifra corrompida, chave ausente, etc.
        flash(f"Erro inesperado ao testar a conexão: {exc}", "danger")
    else:
        flash("Conexão com o Absolute validada com sucesso.", "success")

    return redirect(url_for("settings.index"))


@bp.route("/absolute/inconsistencias-contratuais.csv")
@login_required
def inconsistencias_contratuais_csv():
    """Máquinas que existem no Absolute mas não têm item de contrato correspondente
    na EMC, cruzando pelo número de série (últimos 8 dígitos, mesma regra do
    restante do ATLAS — ver `atlas/emc_lookup.py`). Só considera máquinas com o
    agente ativo no Absolute (Device.active_query)."""
    emc_info_by_serial = build_emc_info_by_serial()
    devices = Device.active_query().order_by(Device.device_name.asc()).all()

    buffer = io.StringIO()
    writer = csv.writer(buffer, delimiter=";")
    writer.writerow(["numero_serie", "nome_maquina", "ultimo_usuario_logado", "data_ultimo_login_sincronizacao"])

    for d in devices:
        key = normalize_serial_key(d.serial_number)
        if key and key in emc_info_by_serial:
            continue  # tem item de contrato correspondente na EMC — não é inconsistência

        writer.writerow(
            [
                d.serial_number,
                d.device_name,
                d.current_username,
                format_brasilia(d.last_connected_at, "%Y-%m-%d %H:%M:%S"),
            ]
        )

    return Response(
        buffer.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": "attachment; filename=atlas_inconsistencias_contratuais.csv"},
    )


@bp.route("/absolute/softwares", methods=["POST"])
@login_required
def add_software_rule():
    """Adiciona um software à blacklist ou à whitelist do Módulo 6 (com log no Registro)."""
    list_type = request.form.get("list_type", "")
    name = clean_rule_name(request.form.get("name"))

    problem = rule_conflict(list_type, name, SoftwareRule.query.all())
    if problem:
        flash(f"\"{name}\" não adicionado: {problem}." if name else "Informe o nome do software.", "warning")
        return redirect(url_for("settings.index") + SOFTWARES_ANCHOR)

    add_rule(list_type, name, current_user.username, SoftwareRuleLog.ORIGIN_SETTINGS)
    db.session.commit()
    flash(f"\"{name}\" adicionado à {LIST_LABELS[list_type]}.", "success")
    return redirect(url_for("settings.index") + SOFTWARES_ANCHOR)


@bp.route("/absolute/softwares/<int:rule_id>/excluir", methods=["POST"])
@login_required
def delete_software_rule(rule_id):
    rule = db.session.get(SoftwareRule, rule_id)
    if rule:
        name, label = rule.name, LIST_LABELS.get(rule.list_type, rule.list_type)
        remove_rule(rule, current_user.username, SoftwareRuleLog.ORIGIN_SETTINGS)
        db.session.commit()
        flash(f"\"{name}\" removido da {label}.", "success")
    return redirect(url_for("settings.index") + SOFTWARES_ANCHOR)


# Arquivo das listas (exportar/importar): CSV ";" em UTF-8 com BOM (abre direto no Excel).
RULES_CSV_HEADER = ["lista", "software"]
RULES_IMPORT_MAX_BYTES = 2_000_000


def rules_csv(rules) -> str:
    buffer = io.StringIO()
    writer = csv.writer(buffer, delimiter=";")
    writer.writerow(RULES_CSV_HEADER)
    for rule in rules:
        writer.writerow([rule.list_type, rule.name])
    return "﻿" + buffer.getvalue()


def parse_rules_csv(raw: bytes) -> list[tuple[int, str, str]]:
    """[(linha, lista, nome)] do arquivo exportado (aceita ";" ou "," e UTF-8 ou Windows-1252)."""
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw.decode("cp1252", errors="replace")
    first = text.splitlines()[0] if text else ""
    reader = csv.reader(io.StringIO(text), delimiter=";" if first.count(";") >= first.count(",") else ",")
    rows = []
    for number, row in enumerate(reader, start=1):
        if not row or not any(cell.strip() for cell in row):
            continue
        if number == 1 and [c.strip().casefold() for c in row[:2]] == RULES_CSV_HEADER:
            continue
        list_type = (row[0] if row else "").strip().casefold()
        name = clean_rule_name(row[1] if len(row) > 1 else "")
        rows.append((number, list_type, name))
    return rows


@bp.route("/softwares/listas.csv")
@login_required
def export_software_rules():
    """Blacklist e whitelist num CSV — para levar as listas de um ATLAS a outro (ex.: teste -> produção)."""
    rules = SoftwareRule.query.order_by(SoftwareRule.list_type, db.func.lower(SoftwareRule.name)).all()
    return Response(
        rules_csv(rules),
        mimetype="text/csv",
        headers={"Content-Disposition": "attachment; filename=atlas_listas_softwares.csv"},
    )


@bp.route("/softwares/importar", methods=["POST"])
@login_required
def import_software_rules():
    """Importa o CSV de listas: só ADICIONA o que falta (nunca remove), com log de cada
    inclusão no Registro (origem "Importação"). Linhas já cadastradas são ignoradas; nome
    que já está na outra lista não é movido — aparece no resumo para decidir à mão."""
    upload = request.files.get("arquivo")
    raw = upload.read(RULES_IMPORT_MAX_BYTES + 1) if upload and upload.filename else b""
    if not raw:
        flash("Selecione o arquivo CSV das listas de softwares.", "warning")
        return redirect(url_for("settings.index") + SOFTWARES_ANCHOR)
    if len(raw) > RULES_IMPORT_MAX_BYTES:
        flash("Arquivo grande demais para uma lista de softwares.", "warning")
        return redirect(url_for("settings.index") + SOFTWARES_ANCHOR)

    rules = SoftwareRule.query.all()
    added = {SoftwareRule.BLACKLIST: 0, SoftwareRule.WHITELIST: 0}
    existing, conflicts, invalid = 0, [], []
    for number, list_type, name in parse_rules_csv(raw):
        problem = rule_conflict(list_type, name, rules)
        if problem is None:
            rules.append(add_rule(list_type, name, current_user.username, SoftwareRuleLog.ORIGIN_IMPORT))
            added[list_type] += 1
        elif problem.startswith("já está na") and "remova" not in problem:
            existing += 1
        elif "remova" in problem:
            conflicts.append(f"\"{name}\" ({problem.split(' — ')[0]})")
        else:
            invalid.append(f"linha {number}: {problem}")
    db.session.commit()

    total = sum(added.values())
    flash(
        f"Importação concluída: {total} regra(s) adicionada(s) "
        f"({added[SoftwareRule.WHITELIST]} na whitelist, {added[SoftwareRule.BLACKLIST]} na blacklist); "
        f"{existing} já cadastrada(s).",
        "success" if total or existing else "warning",
    )
    if conflicts:
        flash(
            f"{len(conflicts)} nome(s) não importado(s) por estarem na outra lista: "
            + "; ".join(conflicts[:10]) + ("; …" if len(conflicts) > 10 else ""),
            "warning",
        )
    if invalid:
        flash(f"{len(invalid)} linha(s) inválida(s): " + "; ".join(invalid[:10]) + ("; …" if len(invalid) > 10 else ""), "warning")
    return redirect(url_for("settings.index") + SOFTWARES_ANCHOR)


# ---------------------------------------------------------------------------
# Easy Inventory (fonte dos softwares instalados — tela Softwares e blacklist/whitelist)
# ---------------------------------------------------------------------------
EI_TAB = "#tab-easy-inventory"
SOFTWARES_ANCHOR = "#softwares"  # blacklist/whitelist, na aba do Easy Inventory


def _get_ei_credential() -> EasyInventoryCredential:
    cred = db.session.get(EasyInventoryCredential, 1)
    if cred is None:
        cred = EasyInventoryCredential(id=1)
        db.session.add(cred)
        db.session.commit()
    return cred


def _ei_context() -> dict:
    computers = EasyInventoryComputer.query.count()
    return {
        "ei_cred": _get_ei_credential(),
        "ei_computers": computers,
        "ei_matched": EasyInventoryComputer.query.filter(EasyInventoryComputer.device_uid.isnot(None)).count(),
        "ei_without_serial": EasyInventoryComputer.query.filter(EasyInventoryComputer.serial_number.is_(None)).count(),
        "ei_running_since": softwares_running_since(),
    }


@bp.route("/easy-inventory", methods=["POST"])
@login_required
def save_easy_inventory():
    cred = _get_ei_credential()
    base_url = request.form.get("base_url", "").strip().rstrip("/") or EI_BASE_URL
    if not base_url.startswith("https://"):
        flash("O endereço da API do Easy Inventory deve começar com https://.", "danger")
        return redirect(url_for("settings.index") + EI_TAB)
    id_company = request.form.get("id_company", "").strip()
    if id_company and not id_company.isdigit():
        flash("O id da empresa deve ser um número (ou fique em branco para todas).", "danger")
        return redirect(url_for("settings.index") + EI_TAB)
    cred.base_url = base_url
    cred.id_company = int(id_company) if id_company else None
    cred.serial_field = " ".join(request.form.get("serial_field", "").split()) or None
    token = request.form.get("token", "").strip()
    # Só sobrescreve o token se o analista digitou um novo (o campo é exibido em branco).
    if token:
        cred.token_encrypted = encrypt_secret(token)
    cred.updated_at = datetime.utcnow()
    cred.updated_by = current_user.username
    db.session.commit()
    flash("Configuração do Easy Inventory salva.", "success")
    return redirect(url_for("settings.index") + EI_TAB)


@bp.route("/easy-inventory/sincronizar", methods=["POST"])
@login_required
def sync_easy_inventory():
    """Roda scripts/sync_softwares.py em segundo plano (o mesmo da tarefa "ATLAS - Softwares"):
    leva alguns minutos; o resultado fica em logs/sync_softwares.log e na linha "Softwares" da
    tela Softwares. Funciona também no modo de teste (a tarefa agendada não roda nele)."""
    if not _get_ei_credential().is_configured():
        flash("Informe e salve o token do Easy Inventory antes de atualizar.", "warning")
        return redirect(url_for("settings.index") + EI_TAB)
    since = softwares_running_since()
    if since:
        flash(f"Já há uma atualização de softwares em andamento (desde {format_brasilia(since, '%H:%M')}).", "warning")
        return redirect(url_for("settings.index") + EI_TAB)
    script = os.path.join(BASE_DIR, "scripts", "sync_softwares.py")
    flags = 0
    if os.name == "nt":
        flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
    subprocess.Popen([sys.executable, script, "--por", current_user.username], cwd=BASE_DIR, creationflags=flags,
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True)
    flash("Atualização dos softwares iniciada em segundo plano (leva alguns minutos). Acompanhe na tela Softwares "
          "(linha \"Softwares (Easy Inventory)\") ou no log logs/sync_softwares.log.", "success")
    return redirect(url_for("settings.index") + EI_TAB)


@bp.route("/easy-inventory/testar", methods=["POST"])
@login_required
def test_easy_inventory():
    """Lê a 1ª página de computadores: confirma o token e mostra de onde sai o número de
    série (a documentação da API não traz esse campo explicitamente)."""
    cred = _get_ei_credential()
    if not cred.is_configured():
        flash("Informe e salve o token do Easy Inventory antes de testar.", "warning")
        return redirect(url_for("settings.index") + EI_TAB)
    try:
        client = EasyInventoryClient(decrypt_secret(cred.token_encrypted), cred.id_company, cred.base_url)
        pages = client.total_pages("computer")
        computers = client.page("computer", 1) if pages else []
    except EasyInventoryApiError as exc:
        flash(f"Falha ao conectar no Easy Inventory: {exc}", "danger")
        return redirect(url_for("settings.index") + EI_TAB)
    except Exception as exc:  # cifra corrompida etc.
        flash(f"Erro inesperado ao testar o Easy Inventory: {exc}", "danger")
        return redirect(url_for("settings.index") + EI_TAB)
    if not computers:
        flash(f"Token aceito, mas o Easy Inventory não devolveu computadores ({pages} página(s)).", "warning")
        return redirect(url_for("settings.index") + EI_TAB)
    serials = [serial_from(c, cred.serial_field) for c in computers]
    found = [s for s in serials if s]
    find_device = device_by_serial()
    matched = sum(1 for s in found if find_device(s))
    keys = sorted({k for c in computers for k, v in c.items() if not isinstance(v, (dict, list))})
    custom = sorted({f.get("name") for c in computers for f in (c.get("fields") or []) if isinstance(f, dict) and f.get("name")})
    flash(
        f"Conexão com o Easy Inventory validada: {pages} página(s) de computadores. Na 1ª página, "
        f"{len(found)} de {len(computers)} computador(es) com número de série "
        f"({'campo ' + repr(cred.serial_field) if cred.serial_field else 'detecção automática'}"
        f"{', ex.: ' + ', '.join(found[:3]) if found else ''}); {matched} ligado(s) a máquinas do Absolute.",
        "success" if found else "warning",
    )
    if len(found) < len(computers):
        flash("Campos do computador: " + ", ".join(keys)
              + (". Campos personalizados: " + ", ".join(custom) if custom else ". Nenhum campo personalizado.")
              + " Se o número de série estiver em outro campo, informe-o em \"Campo do número de série\".", "info")
    return redirect(url_for("settings.index") + EI_TAB)


# ---------------------------------------------------------------------------
# Sophos Central (Dispositivos > Endpoint de Segurança) — só leitura
# ---------------------------------------------------------------------------
SOPHOS_TAB = "#tab-sophos"


def _int_field(name: str, default: int, low: int, high: int) -> int | None:
    value = request.form.get(name, "").strip()
    if not value:
        return default
    if not value.isdigit() or not low <= int(value) <= high:
        return None
    return int(value)


@bp.route("/sophos", methods=["POST"])
@login_required
def save_sophos():
    cfg = sophos.get_config()
    client_id = request.form.get("client_id", "").strip()
    secret = request.form.get("client_secret", "").strip()
    if not client_id:
        flash("Informe o Client ID da credencial do Sophos Central.", "danger")
        return redirect(url_for("settings.index") + SOPHOS_TAB)
    if not secret and not cfg.client_secret_encrypted:
        flash("Informe o Client Secret da credencial do Sophos Central.", "danger")
        return redirect(url_for("settings.index") + SOPHOS_TAB)
    stale_days = _int_field("stale_days", cfg.stale_days or 15, 1, 365)
    report_days = _int_field("report_days", cfg.report_days or 15, 0, 365)
    if stale_days is None or report_days is None:
        flash("Os dias devem ser números inteiros (sem comunicar: 1 a 365; prazo do relatório: 0 a 365).", "danger")
        return redirect(url_for("settings.index") + SOPHOS_TAB)
    if client_id != cfg.client_id:
        cfg.tenant_id = cfg.data_region = None  # outra credencial: o whoami preenche de novo
    cfg.client_id = client_id[:255]
    # Só sobrescreve o segredo se o analista digitou um novo (o campo é exibido em branco).
    if secret:
        cfg.client_secret_encrypted = encrypt_secret(secret)
    cfg.stale_days = stale_days
    cfg.report_days = report_days
    cfg.updated_at = datetime.utcnow()
    cfg.updated_by = current_user.username
    db.session.commit()
    flash("Configuração do Sophos salva.", "success")
    return redirect(url_for("settings.index") + SOPHOS_TAB)


@bp.route("/sophos/testar", methods=["POST"])
@login_required
def test_sophos():
    """Pede o token, lê o whoami (tenant e região) e a 1ª página de máquinas — só leitura.
    No modo de teste a API do Sophos não é chamada."""
    from atlas.config import is_test_mode
    from atlas.sophos_client import SophosApiError

    cfg = sophos.get_config()
    if is_test_mode():
        flash("ATLAS em modo de teste: a API do Sophos não é chamada (a sincronização usa a fixture). "
              "Teste a conexão no ATLAS do servidor.", "warning")
        return redirect(url_for("settings.index") + SOPHOS_TAB)
    if not cfg.is_configured():
        flash("Informe e salve o Client ID e o Client Secret antes de testar.", "warning")
        return redirect(url_for("settings.index") + SOPHOS_TAB)
    try:
        client = sophos.client_for(cfg)
        client.whoami()
        body = client._request(f"{client.data_region}/endpoint/v1/endpoints", {"pageSize": 1, "pageTotal": "true"})
    except SophosApiError as exc:
        flash(f"Falha ao conectar no Sophos: {exc}", "danger")
        return redirect(url_for("settings.index") + SOPHOS_TAB)
    except Exception as exc:  # cifra corrompida etc.
        flash(f"Erro inesperado ao testar o Sophos: {exc}", "danger")
        return redirect(url_for("settings.index") + SOPHOS_TAB)
    cfg.tenant_id, cfg.data_region = client.tenant_id, client.data_region
    db.session.commit()
    total = (body.get("pages") or {}).get("items")
    flash(f"Conexão com o Sophos validada: tenant {client.tenant_id}, região {client.data_region}"
          f"{f', {total} máquina(s)' if total is not None else ''}.", "success")
    return redirect(url_for("settings.index") + SOPHOS_TAB)


# ---------------------------------------------------------------------------
# SharePoint (solicitações de desbloqueio pelo formulário das filiais)
# ---------------------------------------------------------------------------

SP_TAB = "#sharepoint"


def _sharepoint_choices(config):
    """(listas do site, colunas da lista escolhida, erro) para os campos da aba —
    consultados no Graph ao abrir Configurações, só quando já há login e site."""
    if not config.is_configured() or not config.site_id:
        return [], [], None
    try:
        client = client_for(config)
        client.timeout = 15
        lists = client.lists(config.site_id)
        columns = client.columns(config.site_id, config.list_id) if config.list_id else []
    except SharePointError as exc:
        return [], [], str(exc)
    except Exception as exc:  # cifra corrompida etc.
        return [], [], f"erro inesperado: {exc}"
    return sorted(lists, key=lambda item: (item["displayName"] or "").lower()), columns, None


@bp.route("/sharepoint/lista", methods=["GET"])
@login_required
def sharepoint_choices():
    """Card "Lista e colunas do formulário" da aba SharePoint, pedido pela página ao abrir a
    aba: as listas e colunas vêm do Graph, e a tela de Configurações não espera por ele."""
    config = get_sharepoint_config()
    sp_lists, sp_columns, sp_error = _sharepoint_choices(config)
    return render_template("_settings_sharepoint_lista.html", sp_config=config, sp_lists=sp_lists,
                           sp_columns=sp_columns, sp_error=sp_error)


@bp.route("/inconformidades/contagens", methods=["GET"])
@login_required
def inconformity_counts():
    """Coluna "Atuais" de Notificações > Inconformidades, pedida pela página ao abrir a aba
    (o cálculo percorre dispositivos, licenças e colaboradores de todas as filiais)."""
    return jsonify({str(k): v for k, v in notificacoes_counts().items()})


def _sp_redirect():
    return redirect(url_for("settings.index") + SP_TAB)


@bp.route("/sharepoint", methods=["POST"])
@login_required
def save_sharepoint():
    """Login (aplicativo do Entra ID) + URL do site. Resolve o site no Graph ao salvar."""
    config = get_sharepoint_config()
    tenant_id = request.form.get("tenant_id", "").strip()
    client_id = request.form.get("client_id", "").strip()
    client_secret = request.form.get("client_secret", "")
    site_url = request.form.get("site_url", "").strip()
    expires_at = request.form.get("secret_expires_at", "")

    if not tenant_id or not client_id or not site_url:
        flash("Informe o ID do locatário (tenant), o ID do aplicativo (client) e a URL do site.", "danger")
        return _sp_redirect()

    config.tenant_id = tenant_id
    config.client_id = client_id
    if client_secret:
        config.client_secret_encrypted = encrypt_secret(client_secret)
    try:
        config.secret_expires_at = datetime.strptime(expires_at, "%Y-%m-%d").date() if expires_at else None
    except ValueError:
        flash("Data de validade do segredo inválida.", "danger")
        return _sp_redirect()
    if site_url != config.site_url:
        # Outro site: a lista e as colunas apontadas deixam de valer.
        config.site_id = config.list_id = config.list_name = config.list_web_url = None
        config.col_patrimonio = config.col_serie = config.col_termo = None
    config.site_url = site_url
    config.updated_at = datetime.utcnow()
    config.updated_by = current_user.username
    db.session.commit()

    if not config.is_configured():
        flash("Dados salvos. Informe também o segredo do aplicativo (client secret).", "warning")
        return _sp_redirect()
    try:
        site = client_for(config).resolve_site(site_url)
    except SharePointError as exc:
        flash(f"Dados salvos, mas não foi possível acessar o site: {exc}", "danger")
        return _sp_redirect()
    config.site_id = site["id"]
    db.session.commit()
    flash(f"Login validado e site \"{site['displayName']}\" encontrado. Escolha a lista e as colunas abaixo.", "success")
    return _sp_redirect()


@bp.route("/sharepoint/testar", methods=["POST"])
@login_required
def test_sharepoint():
    config = get_sharepoint_config()
    if not config.is_configured() or not config.site_url:
        flash("Salve o login e a URL do site antes de testar.", "warning")
        return _sp_redirect()
    try:
        client = client_for(config)
        site = client.resolve_site(config.site_url)
        detail = f"site \"{site['displayName']}\""
        if config.list_id:
            count = len(client.items(site["id"], config.list_id, page_size=200, max_pages=50))
            detail += f", lista \"{config.list_name}\" com {count} resposta(s)"
    except SharePointError as exc:
        flash(f"Falha ao conectar no SharePoint: {exc}", "danger")
    except Exception as exc:
        flash(f"Erro inesperado ao testar a conexão: {exc}", "danger")
    else:
        flash(f"Conexão com o SharePoint validada: {detail}.", "success")
    return _sp_redirect()


@bp.route("/sharepoint/lista", methods=["POST"])
@login_required
def save_sharepoint_list():
    """Lista + apontamento das colunas do formulário + opções do processamento."""
    config = get_sharepoint_config()
    if not config.is_configured() or not config.site_id:
        flash("Salve e valide o login e o site antes de escolher a lista.", "warning")
        return _sp_redirect()

    list_id = request.form.get("list_id", "").strip()
    try:
        lists = {item["id"]: item for item in client_for(config).lists(config.site_id)}
    except SharePointError as exc:
        flash(f"Não foi possível consultar as listas do site: {exc}", "danger")
        return _sp_redirect()
    if list_id not in lists:
        flash("Escolha uma lista do site.", "danger")
        return _sp_redirect()

    if list_id != config.list_id:
        # Lista nova: as colunas precisam ser apontadas de novo.
        config.list_id = list_id
        config.list_name = lists[list_id]["displayName"]
        config.list_web_url = lists[list_id]["webUrl"]
        config.col_patrimonio = config.col_serie = config.col_termo = None
        config.enabled = False
        config.updated_at = datetime.utcnow()
        config.updated_by = current_user.username
        db.session.commit()
        flash(f"Lista \"{config.list_name}\" selecionada. Agora aponte as colunas do formulário.", "success")
        return _sp_redirect()

    config.col_patrimonio = request.form.get("col_patrimonio") or None
    config.col_serie = request.form.get("col_serie") or None
    config.col_termo = request.form.get("col_termo") or None
    config.require_attachment = bool(request.form.get("require_attachment"))
    since = request.form.get("process_since", "")
    try:
        # Data no horário de Brasília -> início do dia em UTC (como o resto do banco).
        config.process_since = brasilia_day_start_utc(datetime.strptime(since, "%Y-%m-%d").date()) if since else None
    except ValueError:
        flash("Data inicial inválida.", "danger")
        return _sp_redirect()
    enabled = bool(request.form.get("enabled"))
    if enabled and (not config.col_patrimonio or not config.col_serie):
        flash("Aponte as colunas de patrimônio e de número de série antes de ativar.", "danger")
        enabled = False
    if enabled and not config.process_since:
        # Sem data inicial, respostas antigas da lista seriam desbloqueadas ao ativar.
        config.process_since = datetime.utcnow()
    config.enabled = enabled
    config.updated_at = datetime.utcnow()
    config.updated_by = current_user.username
    db.session.commit()
    flash("Configuração das solicitações de desbloqueio salva" + (" e ativada." if enabled else " (desativada)."), "success")
    return _sp_redirect()


# ---------------------------------------------------------------------------
# Comprovantes de entrega da EMC (e-mail -> desktops no Envio à Obra)
# ---------------------------------------------------------------------------

CR_TAB = "#comprovantes"


@bp.route("/comprovantes", methods=["POST"])
@login_required
def save_comprovantes():
    config = get_receipt_config()
    mailbox = request.form.get("mailbox", "").strip()
    sender = request.form.get("sender", "").strip()
    if "@" not in mailbox or "@" not in sender:
        flash("Informe a caixa de e-mail e o remetente (endereços completos).", "danger")
        return redirect(url_for("settings.index") + CR_TAB)
    keywords = ", ".join(k.strip().upper() for k in request.form.get("keywords", "").split(",") if k.strip())
    if not keywords:
        flash("Informe ao menos uma palavra para procurar na descrição dos itens (ex.: COMPUTADOR).", "danger")
        return redirect(url_for("settings.index") + CR_TAB)

    config.mailbox = mailbox
    config.sender = sender
    config.subject_contains = request.form.get("subject_contains", "").strip()
    config.keywords = keywords[:255]
    config.use_sharepoint_app = request.form.get("app") != "proprio"
    if not config.use_sharepoint_app:
        config.tenant_id = request.form.get("tenant_id", "").strip() or None
        config.client_id = request.form.get("client_id", "").strip() or None
        if request.form.get("client_secret"):
            config.client_secret_encrypted = encrypt_secret(request.form["client_secret"])
    since = request.form.get("process_since", "")
    try:
        config.process_since = brasilia_day_start_utc(datetime.strptime(since, "%Y-%m-%d").date()) if since else None
    except ValueError:
        flash("Data inicial inválida.", "danger")
        return redirect(url_for("settings.index") + CR_TAB)
    config.updated_at = datetime.utcnow()
    config.updated_by = current_user.username
    db.session.commit()
    if not receipts_ready(config):
        flash("Configuração salva, mas falta o login do aplicativo (Conexões > SharePoint ou os campos do aplicativo próprio).", "warning")
    else:
        flash("Configuração dos comprovantes da EMC salva. Use \"Testar conexão\" para conferir o acesso à caixa.", "success")
    return redirect(url_for("settings.index") + CR_TAB)


@bp.route("/comprovantes/nfs", methods=["POST"])
@login_required
def save_nfs():
    """NF-e de remessa de locação da EMC (XML por e-mail) — atlas/nfs_emc.py."""
    config = get_receipt_config()
    target = redirect(url_for("settings.index") + "#nfs-emc")
    sender = request.form.get("nf_sender", "").strip()
    if sender and "@" not in sender:
        flash("Informe o remetente das NF-e (endereço completo).", "danger")
        return target
    cnpj = re.sub(r"\D", "", request.form.get("nf_emitente_cnpj", ""))
    if cnpj and len(cnpj) != 14:
        flash("O CNPJ do emitente deve ter 14 dígitos.", "danger")
        return target
    since = request.form.get("nf_process_since", "")
    try:
        config.nf_process_since = brasilia_day_start_utc(datetime.strptime(since, "%Y-%m-%d").date()) if since else None
    except ValueError:
        flash("Data inicial inválida.", "danger")
        return target
    config.nf_sender = sender or None
    config.nf_subject_contains = request.form.get("nf_subject_contains", "").strip()[:255] or None
    config.nf_emitente_cnpj = cnpj or None
    config.updated_at = datetime.utcnow()
    config.updated_by = current_user.username
    db.session.commit()
    flash("Leitura das NF-e de remessa salva." + ("" if sender else " Sem remetente, a leitura fica desligada."),
          "success" if sender else "warning")
    return target


@bp.route("/comprovantes/testar", methods=["POST"])
@login_required
def test_comprovantes():
    config = get_receipt_config()
    client = receipt_client_for(config)
    if client is None:
        flash("Configure o login do aplicativo antes de testar.", "warning")
        return redirect(url_for("settings.index") + CR_TAB)
    try:
        messages = client.messages_from(config.mailbox, config.sender, max_pages=5)
    except SharePointError as exc:
        flash(f"Falha ao ler a caixa {config.mailbox}: {exc}", "danger")
    except Exception as exc:
        flash(f"Erro inesperado ao testar a conexão: {exc}", "danger")
    else:
        subject = (config.subject_contains or "").lower()
        matching = [m for m in messages if subject in (m.get("subject") or "").lower()]
        flash(
            f"Caixa {config.mailbox} acessada: {len(messages)} e-mail(s) de {config.sender} na Caixa de Entrada"
            f" (até 250 conferidos), {len(matching)} com \"{config.subject_contains}\" no assunto.",
            "success",
        )
    return redirect(url_for("settings.index") + CR_TAB)


@bp.route("/protheus", methods=["POST"])
@login_required
def save_protheus():
    cred = _get_protheus_credential()

    server = request.form.get("server", "").strip()
    database = request.form.get("database", "").strip()
    username = request.form.get("username", "").strip()
    password = request.form.get("password", "")

    if not server or not username:
        flash("Informe ao menos o servidor e o usuário do Protheus.", "danger")
        return redirect(url_for("settings.index") + PROTHEUS_TAB)

    cred.server = server
    cred.database = database
    cred.username = username
    if password:
        cred.password_encrypted = encrypt_secret(password)

    cred.updated_at = datetime.utcnow()
    cred.updated_by = current_user.username
    db.session.commit()

    flash("Credenciais do Protheus salvas.", "success")
    return redirect(url_for("settings.index") + PROTHEUS_TAB)


PROTHEUS_TAB = "#protheus"
PROTHEUS_VIEWS_TAB = "#protheus-views"
PROTHEUS_API_TAB = "#protheus-api"


@bp.route("/protheus/testar", methods=["POST"])
@login_required
def test_protheus():
    try:
        detail = test_connection()
    except ProtheusError as exc:
        flash(f"Falha ao conectar no Protheus: {exc}", "danger")
    except Exception as exc:  # cifra corrompida, driver ausente etc.
        flash(f"Erro inesperado ao testar a conexão com o Protheus: {exc}", "danger")
    else:
        flash(f"Conexão com o Protheus validada: {detail}.", "success")
    return redirect(url_for("settings.index") + PROTHEUS_TAB)


@bp.route("/protheus/api", methods=["POST"])
@login_required
def save_protheus_api():
    """API REST do Protheus (registro dos patrimônios na ZZ4 — atlas/protheus_api.py e
    atlas/protheus_patrimonios.py)."""
    cfg = protheus_api.get_config()
    form = request.form
    base_url = form.get("api_base_url", "").strip().rstrip("/")
    endpoint_path = form.get("api_endpoint_path", "").strip() or ProtheusApiConfig.DEFAULT_ENDPOINT
    token_path = form.get("api_token_path", "").strip() or "/api/oauth2/v1/token"
    auth_type = form.get("api_auth_type", ProtheusApiConfig.AUTH_BASIC)
    username = form.get("api_username", "").strip()
    password = form.get("api_password", "")
    tenant_id = "".join(form.get("api_tenant_id", "").split())
    enabled = bool(form.get("api_enabled"))
    back = redirect(url_for("settings.index") + PROTHEUS_API_TAB)

    try:
        timeout = int(form.get("api_timeout", "30"))
    except ValueError:
        timeout = 0
    error = None
    if base_url and not base_url.lower().startswith(("http://", "https://")):
        error = "A URL do REST deve começar com http:// ou https:// (ex.: http://srvprotheus:8181/rest)."
    elif auth_type not in ProtheusApiConfig.AUTH_LABELS:
        error = "Tipo de autenticação inválido."
    elif not 5 <= timeout <= 300:
        error = "O tempo limite deve ficar entre 5 e 300 segundos."
    elif tenant_id and not re.match(r"^\w+,\w+$", tenant_id):
        error = "Informe o tenantId como empresa,filial (ex.: 01,0101)."
    elif enabled and not (base_url and username and (password or cfg.password_encrypted)):
        error = "Para ligar o envio, informe a URL, o usuário e a senha da API."
    if error:
        flash(error, "danger")
        return back

    turned_on = enabled and not cfg.enabled
    cfg.enabled = enabled
    cfg.base_url = base_url
    cfg.endpoint_path = "/" + endpoint_path.lstrip("/")
    cfg.token_path = "/" + token_path.lstrip("/")
    cfg.auth_type = auth_type
    cfg.username = username
    if password:
        cfg.password_encrypted = encrypt_secret(password)
    cfg.tenant_id = tenant_id
    cfg.timeout_seconds = timeout
    cfg.verify_tls = bool(form.get("api_verify_tls"))
    cfg.updated_at = datetime.utcnow()
    cfg.updated_by = current_user.username
    db.session.commit()
    flash("Configuração da API REST do Protheus salva.", "success")
    pendentes = protheus_patrimonios.queue_counts()[ProtheusAssetSend.STATUS_PENDING]
    if turned_on and pendentes:
        flash(f"Envio ligado: {pendentes} registro(s) pendente(s) vão ao Protheus na próxima execução da tarefa "
              "\"ATLAS - Solicitações\" (alguns minutos).", "info")
    return back


@bp.route("/protheus/api/testar", methods=["POST"])
@login_required
def test_protheus_api():
    cfg = protheus_api.get_config()
    try:
        detail = protheus_api.test_connection(cfg)
    except protheus_api.ProtheusApiError as exc:
        ok, message = False, str(exc)
    except Exception as exc:
        ok, message = False, f"erro inesperado: {exc}"
    else:
        ok, message = True, detail
    cfg.last_test_at = datetime.utcnow()
    cfg.last_test_ok = ok
    cfg.last_test_message = message[:1000]
    db.session.commit()
    flash(f"API REST do Protheus: {message}.", "success" if ok else "danger")
    return redirect(url_for("settings.index") + PROTHEUS_API_TAB)


@bp.route("/protheus/views", methods=["POST"])
@login_required
def save_protheus_views():
    """Nome da view de cada funcionalidade que lê o Protheus."""
    views = get_views()
    errors = []
    for feature_id, view in views.items():
        name = request.form.get(f"view_{feature_id}", "").strip()
        error = view_name_error(name)
        if error:
            errors.append(f"{PROTHEUS_FEATURES[feature_id].label}: {error}")
            continue
        if name != (view.view_name or ""):
            view.view_name = name or None
            view.updated_at = datetime.utcnow()
            view.updated_by = current_user.username
    db.session.commit()
    for error in errors:
        flash(error, "danger")
    if not errors:
        flash("Views do Protheus salvas.", "success")
    return redirect(url_for("settings.index") + PROTHEUS_VIEWS_TAB)


@bp.route("/protheus/views/<feature>/sql", methods=["POST"])
@login_required
def save_protheus_sql(feature):
    """Consulta SQL personalizada de uma funcionalidade (pop-up "Consulta e prévia")."""
    if feature not in PROTHEUS_FEATURES:
        abort(404)
    view = get_views()[feature]
    label = PROTHEUS_FEATURES[feature].label
    name = request.form.get("view_name", "").strip()
    sql = "" if request.form.get("action") == "clear" else request.form.get("sql", "").strip()
    error = view_name_error(name) or sql_error(sql)
    if error:
        flash(f"{label}: {error}.", "danger")
        return redirect(url_for("settings.index") + PROTHEUS_VIEWS_TAB)
    now = datetime.utcnow()
    if name != (view.view_name or ""):
        view.view_name = name or None
        view.updated_at, view.updated_by = now, current_user.username
    view.custom_sql = sql or None
    view.sql_updated_at, view.sql_updated_by = now, current_user.username
    db.session.commit()
    flash(f"{label}: " + ("consulta SQL personalizada salva." if sql else "volta a usar a consulta padrão (SELECT * FROM <view>)."), "success")
    return redirect(url_for("settings.index") + PROTHEUS_VIEWS_TAB)


@bp.route("/protheus/previa", methods=["POST"])
@login_required
def preview_protheus():
    """Primeiras 50 linhas que o ATLAS enxerga com a view/consulta do pop-up (sem salvar)."""
    try:
        result = preview(request.form.get("view_name", "").strip(), request.form.get("sql", ""))
    except ProtheusError as exc:
        return jsonify(ok=False, error=str(exc))
    except Exception as exc:
        return jsonify(ok=False, error=f"erro inesperado: {exc}")
    return jsonify(
        ok=True,
        query=result.query,
        columns=result.columns,
        rows=result.rows,
        has_more=result.has_more,
        elapsed_ms=result.elapsed_ms,
    )


@bp.route("/emc", methods=["POST"])
@login_required
def save_emc():
    cred = _get_emc_credential()

    cnpj = request.form.get("cnpj", "").strip()
    api_key = request.form.get("api_key", "")

    if not cnpj:
        flash("Informe o CNPJ usado na autenticação da API da EMC.", "danger")
        return redirect(url_for("settings.index"))

    cred.cnpj = cnpj
    # Só sobrescreve a chave se o analista digitou uma nova
    # (o campo é sempre exibido em branco por segurança).
    if api_key:
        cred.api_key_encrypted = encrypt_secret(api_key)

    cred.updated_at = datetime.utcnow()
    cred.updated_by = current_user.username
    db.session.commit()

    flash("Credenciais da EMC salvas.", "success")
    return redirect(url_for("settings.index"))


@bp.route("/emc/locacao", methods=["POST"])
@login_required
def save_emc_locacao():
    """Solicitar Locação: endereços da EMC que recebem as solicitações e a conta que envia."""
    from atlas.mailer import invalid_addresses, split_addresses
    from atlas.models import EmailAccount

    cred = _get_emc_credential()
    target = redirect(url_for("settings.index") + "#emc-locacao")
    addresses = split_addresses(request.form.get("locacao_emails", ""))
    troca_addresses = split_addresses(request.form.get("troca_emails", ""))
    bad = invalid_addresses(addresses) + invalid_addresses(troca_addresses)
    if bad:
        flash(f"Endereço inválido: {', '.join(bad)}.", "danger")
        return target
    account_id = request.form.get("locacao_account_id", type=int)
    if account_id and db.session.get(EmailAccount, account_id) is None:
        flash("Conta de envio inválida.", "danger")
        return target
    cred.locacao_emails = "; ".join(addresses) or None
    cred.troca_emails = "; ".join(troca_addresses) or None
    cred.locacao_account_id = account_id or None
    cred.updated_at = datetime.utcnow()
    cred.updated_by = current_user.username
    db.session.commit()
    if addresses and account_id:
        flash("E-mails das solicitações de locação e de troca salvos." if troca_addresses else
              "E-mail das solicitações salvo (sem e-mail de troca, as trocas também vão para o de locação).", "success")
    else:
        flash("Salvo, mas as solicitações de locação só vão para a EMC com o endereço e a conta de envio preenchidos.",
              "warning")
    return target


@bp.route("/emc/locacao/modelo", methods=["GET", "POST"])
@login_required
def edit_locacao_template():
    """Modelo do e-mail da Solicitar Locação para a EMC (mesma tela do modelo das inconformidades)."""
    from atlas import locacoes as L

    return _rental_template_screen(L.KIND_LOCACAO)


@bp.route("/emc/troca/modelo", methods=["GET", "POST"])
@login_required
def edit_troca_template():
    """Modelo do e-mail da Troca (solicitação em que todas as vagas são Troca), editado à parte."""
    from atlas import locacoes as L

    return _rental_template_screen(L.KIND_TROCA)


def _rental_template_screen(kind: str):
    from atlas import locacoes as L
    from atlas.models import RentalRequest

    troca = kind == L.KIND_TROCA
    endpoint = "settings.edit_troca_template" if troca else "settings.edit_locacao_template"
    default_subject, default_body = L.DEFAULTS[kind]
    cred = _get_emc_credential()
    if request.method == "POST":
        if request.form.get("action") == "restore":
            setattr(cred, f"{kind}_subject_template", None)
            setattr(cred, f"{kind}_body_template", None)
            setattr(cred, f"{kind}_aviso_template", None)
            message = "Modelo padrão restaurado."
        else:
            subject = " ".join(request.form.get("subject", "").split())
            body = L.strip_assinatura(request.form.get("body", "").strip())  # a assinatura é fixa
            if not subject or not body:
                flash("O assunto e o corpo do e-mail não podem ficar em branco.", "danger")
                return redirect(url_for(endpoint))
            # Igual ao padrão: guarda vazio, para acompanhar melhorias futuras do modelo padrão.
            setattr(cred, f"{kind}_subject_template", None if subject == default_subject else subject[:500])
            setattr(cred, f"{kind}_body_template", None if body == default_body.strip() else body)
            # Texto do {{ aviso_chamado }}: vazio ou igual ao padrão = padrão.
            aviso = request.form.get("aviso", "").strip()
            setattr(cred, f"{kind}_aviso_template", None if aviso in ("", L.AVISO_CHAMADO_PADRAO) else aviso)
            message = "Modelo do e-mail salvo."
            if aviso and not re.search(r"\{\{\s*numero\s*\}\}", aviso):
                message += (" Atenção: o texto do aviso está sem {{ numero }} — a EMC precisa ver o código da "
                            "locação para informá-lo no TICKET do comprovante.")
            missing = [name for name, text in (("numero", subject), ("aviso_chamado", body))
                       if not re.search(r"\{\{\s*" + name + r"\s*\}\}", text)]
            if missing:
                message += (" Sem " + " e ".join("{{ " + m + " }}" for m in missing) + ", o ATLAS acrescenta sozinho o "
                            "código da locação (assunto) e o aviso do TICKET (começo do corpo): a EMC precisa dele no "
                            "comprovante de entrega.")
        setattr(cred, f"{kind}_template_updated_at", datetime.utcnow())
        setattr(cred, f"{kind}_template_updated_by", current_user.username)
        db.session.commit()
        flash(message, "success")
        return redirect(url_for(endpoint))

    recent = [r for r in (RentalRequest.query.filter(RentalRequest.deleted_at.is_(None))
                          .order_by(RentalRequest.id.desc()).limit(100).all())
              if L.is_troca(r) == troca][:30]
    subject = getattr(cred, f"{kind}_subject_template")
    body = getattr(cred, f"{kind}_body_template")
    aviso = getattr(cred, f"{kind}_aviso_template")
    return render_template(
        "email_modelo.html",
        page_title="Modelo do e-mail de solicitação de troca" if troca else "Modelo do e-mail de solicitação de locação",
        page_subtitle=("E-mail enviado ao e-mail de solicitações de troca da EMC (Configurações > Conexões > EMC; "
                       "vazio = o de locação) quando é aprovada uma solicitação em que todas as vagas são Troca, "
                       "com cópia para o solicitante e o aprovador. Com alguma vaga de Aquisição, vale o modelo da "
                       "locação." if troca else
                       "E-mail enviado à EMC quando a solicitação é aprovada (Configurações > Conexões > EMC), "
                       "com cópia para o solicitante e o \"De Acordo\" anexo. Solicitação só de Troca usa o modelo "
                       "da troca."),
        back_url=url_for("settings.index") + "#emc-locacao",
        preview_url=url_for("settings.preview_locacao_template", tipo=kind),
        preview_options=[("", "Exemplo (dados fictícios)")]
        + [(str(r.id), f"{r.numero} — {r.filial}") for r in recent],
        preview_selected="",
        updated_at=getattr(cred, f"{kind}_template_updated_at"),
        updated_by=getattr(cred, f"{kind}_template_updated_by"),
        subject=subject or default_subject,
        body=L.strip_assinatura(body or default_body),
        is_default=not subject and not body and not aviso,
        placeholders=L.PLACEHOLDERS_BY_KIND[kind],
        aviso=aviso or L.AVISO_CHAMADO_PADRAO,
        aviso_placeholders=L.AVISO_PLACEHOLDERS,
        hint="O código da locação vai sempre no assunto e o aviso {{ aviso_chamado }} sempre no corpo (se faltarem, "
             "o ATLAS acrescenta): é o código que a EMC informa no TICKET do comprovante de entrega, que liga a entrega "
             "à solicitação. A assinatura \"Atenciosamente, ATLAS — MILPLAN ENGENHARIA S.A.\" é fixa no fim do e-mail, "
             "com link para a solicitação no ATLAS (não precisa estar no corpo).",
    )


@bp.route("/emc/locacao/modelo/previa", methods=["POST"])
@login_required
def preview_locacao_template():
    """Pré-visualização (sem salvar) com o exemplo fictício ou uma solicitação existente.
    `?tipo=troca` = modelo da Troca."""
    from atlas import locacoes as L
    from atlas.models import RentalRequest
    from atlas.notifications import _wrap

    kind = L.KIND_TROCA if request.args.get("tipo") == L.KIND_TROCA else L.KIND_LOCACAO
    req = None
    request_id = request.form.get("filial", type=int)
    if request_id:
        req = db.session.get(RentalRequest, request_id)
        if req is not None and req.deleted_at is not None:
            req = None
    example = req is None
    req = req or L.example_request(kind)
    subject = L.email_subject(req, request.form.get("subject") or " ", kind=kind)
    html = _wrap(L.email_html(req, request.form.get("body") or " ", kind=kind, aviso=request.form.get("aviso")))
    note = ("Exemplo com dados fictícios." if example
            else f"Dados da solicitação {req.numero} ({req.status_label}).")
    return jsonify(subject=subject, html=html, note=note)


@bp.route("/emc/testar", methods=["POST"])
@login_required
def test_emc():
    cred = _get_emc_credential()

    if not cred.is_configured():
        flash("Configure e salve as credenciais da EMC antes de testar.", "warning")
        return redirect(url_for("settings.index"))

    try:
        api_key = decrypt_secret(cred.api_key_encrypted)
        client = EmcClient(cred.cnpj, api_key)
        client.test_connection()
    except EmcApiError as exc:
        flash(f"Falha ao conectar na EMC: {exc}", "danger")
    except Exception as exc:  # cifra corrompida, chave ausente, etc.
        flash(f"Erro inesperado ao testar a conexão: {exc}", "danger")
    else:
        flash("Conexão com a EMC validada com sucesso.", "success")

    return redirect(url_for("settings.index"))


EMC_SNAPSHOTS = "#emc-snapshots"


@bp.route("/emc/snapshots/novo", methods=["POST"])
@login_required
def take_emc_snapshot():
    try:
        snap = emc_snapshots.capture_snapshot(current_user.username, note=request.form.get("observacao"))
    except emc_snapshots.EmcSnapshotError as exc:
        db.session.rollback()
        flash(f"Snapshot da EMC não gravado: {exc}", "danger")
        return redirect(url_for("settings.index") + EMC_SNAPSHOTS)
    flash(f"{snap.label} da EMC gravado: {snap.items_count} item(ns) em {snap.contracts_count} contrato(s).", "success")
    return redirect(url_for("settings.index") + "#emc-snapshots-lista")


@bp.route("/emc/snapshots/<int:snapshot_id>/excluir", methods=["POST"])
@login_required
def delete_emc_snapshot(snapshot_id):
    snap = db.session.get(EmcSnapshot, snapshot_id) or abort(404)
    label = snap.label
    emc_snapshots.delete_snapshot(snap)
    flash(f"{label} da EMC excluído.", "success")
    return redirect(url_for("settings.index") + "#emc-snapshots-lista")


@bp.route("/emc/filiais", methods=["POST"])
@login_required
def add_branch_mapping():
    numero_contrato = request.form.get("numero_contrato", "").strip()
    filial = request.form.get("filial", "").strip()

    if not numero_contrato or not filial:
        flash("Informe o número de contrato e a filial correspondente.", "danger")
        return redirect(url_for("settings.index"))

    existing = EmcContractBranch.query.filter_by(numero_contrato=numero_contrato).first()
    if existing:
        existing.filial = filial
    else:
        db.session.add(EmcContractBranch(numero_contrato=numero_contrato, filial=filial))

    db.session.commit()
    flash("Mapeamento de filial salvo.", "success")
    return redirect(url_for("settings.index") + "#emc-filiais")


@bp.route("/emc/filiais/<int:mapping_id>/orcamento", methods=["POST"])
@login_required
def save_branch_budget(mapping_id):
    """Orçamento de locação da obra (Acompanhamentos > EMC): valor total, meses e período previstos."""
    from atlas.acompanhamento_emc import months_between, parse_money

    mapping = db.session.get(EmcContractBranch, mapping_id)
    if mapping is None:
        return redirect(url_for("settings.index") + "#emc-filiais")
    try:
        total = parse_money(request.form.get("orcamento_total", ""))
        meses_txt = request.form.get("meses_previstos", "").strip()
        meses = int(meses_txt) if meses_txt else None
        inicio = _parse_iso_date(request.form.get("inicio_previsto", ""))
        fim = _parse_iso_date(request.form.get("fim_previsto", ""))
    except ValueError:
        flash(f"{mapping.filial}: valores inválidos (valor em R$, meses inteiro e datas válidas).", "danger")
        return redirect(url_for("settings.index") + "#emc-filiais")
    if total is not None and total < 0 or meses is not None and meses <= 0:
        flash(f"{mapping.filial}: o valor não pode ser negativo e os meses precisam ser maiores que zero.", "danger")
        return redirect(url_for("settings.index") + "#emc-filiais")
    if inicio and fim and fim < inicio:
        flash(f"{mapping.filial}: o final previsto é anterior ao início.", "danger")
        return redirect(url_for("settings.index") + "#emc-filiais")
    if meses is None and inicio and fim:
        meses = months_between(inicio, fim)
    mapping.orcamento_total = total
    mapping.meses_previstos = meses
    mapping.inicio_previsto = inicio
    mapping.fim_previsto = fim
    db.session.commit()
    flash(f"Orçamento de locação da {mapping.filial} salvo.", "success")
    return redirect(url_for("settings.index") + "#emc-filiais")


def _parse_iso_date(text: str):
    from datetime import date

    text = (text or "").strip()
    return date.fromisoformat(text) if text else None


@bp.route("/emc/filiais/<int:mapping_id>/excluir", methods=["POST"])
@login_required
def delete_branch_mapping(mapping_id):
    mapping = db.session.get(EmcContractBranch, mapping_id)
    if mapping:
        db.session.delete(mapping)
        db.session.commit()
        flash("Mapeamento de filial removido.", "success")
    return redirect(url_for("settings.index"))


# Configurações > Microsoft (licenças do Microsoft 365 e Widget de Licenças): rotas no mesmo
# blueprint (só administradores), em arquivo próprio.
from atlas.blueprints.settings_m365 import settings_context as m365_settings_context  # noqa: E402

# Configurações > Login Microsoft (aplicativo do login e a chave "só conta Microsoft").
from atlas.blueprints.settings_login import settings_context as login_settings_context  # noqa: E402
from atlas.blueprints.settings_patch_notes import settings_context as patch_notes_settings_context  # noqa: E402
