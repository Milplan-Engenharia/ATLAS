import csv
import io
from datetime import datetime

from flask import Blueprint, Response, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required

from sami.absolute_client import REGIONS, AbsoluteApiError, AbsoluteClient
from sami.auth import require_admin
from sami.emc_client import EmcApiError, EmcClient
from sami.emc_lookup import build_emc_info_by_serial, normalize_serial_key
from sami.extensions import db
from sami.models import (
    AbsoluteCredential,
    Device,
    EmcContractBranch,
    EmcCredential,
    InstalledSoftware,
    ProtheusCredential,
    SoftwareRule,
)
from sami.software_rules import normalize_name
from sami.security import decrypt_secret, encrypt_secret
from sami.timezone import format_brasilia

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
    matches_by_rule = {
        rule.id: [name for norm, name in normalized_known if normalize_name(rule.name) in norm] for rule in software_rules
    }
    return render_template(
        "settings.html",
        absolute_cred=absolute_cred,
        protheus_cred=protheus_cred,
        emc_cred=emc_cred,
        branch_mappings=branch_mappings,
        regions=REGIONS,
        blacklist=[r for r in software_rules if r.list_type == SoftwareRule.BLACKLIST],
        whitelist=[r for r in software_rules if r.list_type == SoftwareRule.WHITELIST],
        known_software=known_software,
        matches_by_rule=matches_by_rule,
    )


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
    restante do SAMI — ver `sami/emc_lookup.py`). Só considera máquinas com o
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
        headers={"Content-Disposition": "attachment; filename=sami_inconsistencias_contratuais.csv"},
    )


SOFTWARE_LIST_LABELS = {SoftwareRule.BLACKLIST: "blacklist", SoftwareRule.WHITELIST: "whitelist"}


@bp.route("/absolute/softwares", methods=["POST"])
@login_required
def add_software_rule():
    """Adiciona um software à blacklist ou à whitelist do Módulo 6."""
    list_type = request.form.get("list_type", "")
    name = " ".join(request.form.get("name", "").split())

    if list_type not in SoftwareRule.LIST_TYPES:
        flash("Lista de softwares inválida.", "danger")
        return redirect(url_for("settings.index"))
    if not name:
        flash("Informe o nome do software.", "danger")
        return redirect(url_for("settings.index"))
    if len(name) > 255:
        flash("Nome do software muito longo (máximo de 255 caracteres).", "danger")
        return redirect(url_for("settings.index"))

    # Mesma comparação do Módulo 6 (sem diferenciar maiúsculas/espaços): evita duplicar
    # a regra e evita o mesmo nome nas duas listas, o que só confundiria a leitura.
    for rule in SoftwareRule.query.all():
        if normalize_name(rule.name) == normalize_name(name):
            label = SOFTWARE_LIST_LABELS[rule.list_type]
            if rule.list_type == list_type:
                flash(f"\"{rule.name}\" já está na {label}.", "warning")
            else:
                flash(f"\"{rule.name}\" já está na {label}. Remova de lá antes de adicionar aqui.", "warning")
            return redirect(url_for("settings.index"))

    db.session.add(SoftwareRule(list_type=list_type, name=name, created_by=current_user.username))
    db.session.commit()
    flash(f"\"{name}\" adicionado à {SOFTWARE_LIST_LABELS[list_type]}.", "success")
    return redirect(url_for("settings.index"))


@bp.route("/absolute/softwares/<int:rule_id>/excluir", methods=["POST"])
@login_required
def delete_software_rule(rule_id):
    rule = db.session.get(SoftwareRule, rule_id)
    if rule:
        db.session.delete(rule)
        db.session.commit()
        flash(f"\"{rule.name}\" removido da {SOFTWARE_LIST_LABELS.get(rule.list_type, rule.list_type)}.", "success")
    return redirect(url_for("settings.index"))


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
        return redirect(url_for("settings.index"))

    cred.server = server
    cred.database = database
    cred.username = username
    if password:
        cred.password_encrypted = encrypt_secret(password)

    cred.updated_at = datetime.utcnow()
    cred.updated_by = current_user.username
    db.session.commit()

    flash("Credenciais do Protheus salvas.", "success")
    return redirect(url_for("settings.index"))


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
    return redirect(url_for("settings.index"))


@bp.route("/emc/filiais/<int:mapping_id>/excluir", methods=["POST"])
@login_required
def delete_branch_mapping(mapping_id):
    mapping = db.session.get(EmcContractBranch, mapping_id)
    if mapping:
        db.session.delete(mapping)
        db.session.commit()
        flash("Mapeamento de filial removido.", "success")
    return redirect(url_for("settings.index"))
