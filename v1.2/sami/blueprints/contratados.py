"""Softwares > Contratados — licenças de software contratadas pela empresa.

Lista as licenças (cópia da view do Protheus + cadastradas no SAMI — sami/licencas.py) com o
colaborador que usa cada uma, um resumo por software (quantas temos, em uso, livres,
vencendo) e os mesmos filtros/exportação dos outros módulos.

Chave de ativação: nunca vai no HTML da lista. O ícone de olho (só administradores) pede a
chave ao servidor (`/chaves`), que registra quem viu em Registro > Licenças. A exportação
CSV não leva as chaves.

Licenças do Protheus são só leitura aqui (a fonte é o Protheus); as cadastradas no SAMI
(importação de planilha ou "Nova licença") são editáveis por administradores.
"""
import csv
import io
from collections import defaultdict
from datetime import datetime

from flask import Blueprint, Response, abort, flash, jsonify, redirect, render_template, request, url_for
from flask_login import current_user, login_required

from sami.extensions import db
from sami.licencas import (
    COLUMN_ALIASES,
    EXPIRING_DAYS,
    SITUACAO_LABELS,
    SITUACAO_VENCENDO,
    SITUACAO_VENCIDA,
    USO_EM_USO,
    USO_LIVRE,
    apply_record,
    days_left,
    import_file,
    log,
    record_from_row,
    reveal_key,
    situacao,
    sync_from_protheus,
    uso,
)
from sami.models import LicenseLog, ProtheusCredential, SoftwareLicense, SyncState
from sami.table_filters import apply_filters, choice_options, read_filters_from_args
from sami.timezone import today_brasilia

bp = Blueprint("contratados", __name__, url_prefix="/softwares/contratados")

MODULE_ID = "contratados"
MAX_IMPORT_BYTES = 5 * 1024 * 1024
MAX_KEYS_PER_REQUEST = 1000

FILTER_COLUMNS = [
    "descricao",
    "codigo",
    "colaborador",
    "matricula",
    "centro_custo",
    "fornecedor",
    "nota_fiscal",
    "grupo",
    "situacao",
    "uso",
    "locado",
    "filial_compra",
    "status",
    "origem",
]
CHOICE_COLUMNS = ("grupo", "situacao", "uso", "locado", "filial_compra", "status", "origem")

LOCADO_LABELS = {"S": "Sim", "N": "Não"}

# Campos do formulário de cadastro/edição (licenças do SAMI).
FORM_FIELDS = ("grupo", "codigo", "descricao", "locado", "nota_fiscal", "fornecedor", "data_nf", "data_fim",
               "filial_compra", "status", "centro_custo", "matricula", "colaborador", "observacao")


def _admin_only():
    if not current_user.is_admin:
        flash("Só administradores do SAMI podem alterar licenças ou ver chaves de ativação.", "danger")
        return redirect(url_for("contratados.index"))
    return None


def _locado_key(lic: SoftwareLicense) -> str | None:
    return None if lic.locado is None else ("S" if lic.locado else "N")


def _listing():
    licenses = SoftwareLicense.query.order_by(SoftwareLicense.descricao.asc(), SoftwareLicense.codigo.asc()).all()
    total_count = len(licenses)
    today = today_brasilia()

    filters = read_filters_from_args(FILTER_COLUMNS, CHOICE_COLUMNS)
    filter_options = {
        "grupo": choice_options([lic.grupo for lic in licenses], none_label="Sem grupo"),
        "situacao": [(s, s) for s in SITUACAO_LABELS],
        "uso": [(USO_EM_USO, USO_EM_USO), (USO_LIVRE, USO_LIVRE)],
        "locado": choice_options(LOCADO_LABELS, LOCADO_LABELS, none_label="Não informado"),
        "filial_compra": choice_options([lic.filial_compra for lic in licenses], none_label="Sem filial"),
        "status": choice_options([lic.status for lic in licenses], none_label="Sem status"),
        "origem": choice_options(SoftwareLicense.ORIGIN_LABELS, SoftwareLicense.ORIGIN_LABELS),
    }
    getters = {
        "descricao": lambda lic: lic.descricao,
        "codigo": lambda lic: lic.codigo,
        "colaborador": lambda lic: lic.colaborador,
        "matricula": lambda lic: lic.matricula,
        "centro_custo": lambda lic: lic.centro_custo,
        "fornecedor": lambda lic: lic.fornecedor,
        "nota_fiscal": lambda lic: lic.nota_fiscal,
        "grupo": lambda lic: lic.grupo,
        "situacao": lambda lic: situacao(lic, today),
        "uso": uso,
        "locado": _locado_key,
        "filial_compra": lambda lic: lic.filial_compra,
        "status": lambda lic: lic.status,
        "origem": lambda lic: lic.origin,
    }
    filtered = apply_filters(licenses, filters, getters)
    return licenses, filtered, total_count, filters, filter_options, today


def _summary(licenses, today) -> list[dict]:
    """Resumo por software (descrição): quantas licenças, em uso, livres, vencidas,
    vencendo e o próximo vencimento."""
    groups = defaultdict(lambda: {"total": 0, "em_uso": 0, "livres": 0, "vencidas": 0, "vencendo": 0,
                                  "proximo": None, "grupos": set()})
    for lic in licenses:
        g = groups[lic.descricao or "(sem descrição)"]
        g["total"] += 1
        g["em_uso" if uso(lic) == USO_EM_USO else "livres"] += 1
        sit = situacao(lic, today)
        if sit == SITUACAO_VENCIDA:
            g["vencidas"] += 1
        elif sit == SITUACAO_VENCENDO:
            g["vencendo"] += 1
        if lic.data_fim and lic.data_fim >= today and (g["proximo"] is None or lic.data_fim < g["proximo"]):
            g["proximo"] = lic.data_fim
        if lic.grupo:
            g["grupos"].add(lic.grupo)
    return [dict(software=name, **values) for name, values in sorted(groups.items(), key=lambda kv: kv[0].lower())]


@bp.route("/")
@login_required
def index():
    licenses, filtered, total_count, filters, filter_options, today = _listing()
    protheus_cred = db.session.get(ProtheusCredential, 1)
    return render_template(
        "contratados.html",
        licenses=filtered,
        total_count=total_count,
        filters=filters,
        filter_options=filter_options,
        summary=_summary(filtered, today),
        today=today,
        situacao=situacao,
        days_left=days_left,
        expiring_days=EXPIRING_DAYS,
        situacao_vencida=SITUACAO_VENCIDA,
        situacao_vencendo=SITUACAO_VENCENDO,
        counts={
            "total": total_count,
            "em_uso": sum(1 for lic in licenses if uso(lic) == USO_EM_USO),
            "livres": sum(1 for lic in licenses if uso(lic) == USO_LIVRE),
            "vencendo": sum(1 for lic in licenses if situacao(lic, today) == SITUACAO_VENCENDO),
            "vencidas": sum(1 for lic in licenses if situacao(lic, today) == SITUACAO_VENCIDA),
            "softwares": len({lic.descricao for lic in licenses}),
        },
        sync_state=SyncState.query.filter_by(source="protheus").first(),
        protheus_configured=bool(protheus_cred and protheus_cred.is_configured()),
        origin_labels=SoftwareLicense.ORIGIN_LABELS,
        import_columns=[aliases[-1] if name != "ident" else "IDENT" for name, aliases in COLUMN_ALIASES.items()],
    )


@bp.route("/atualizar", methods=["POST"])
@login_required
def atualizar():
    result = sync_from_protheus(current_user.username)
    if result.error:
        db.session.rollback()
        flash(f"Protheus: {result.error}", "danger")
    else:
        db.session.commit()
        extra = f" ({result.skipped} linha(s) sem código ignorada(s))" if result.skipped else ""
        flash(f"Protheus: {result.count} licença(s) atualizadas, {result.removed} removida(s) da cópia local.{extra}", "success")
    return redirect(url_for("contratados.index"))


@bp.route("/chaves", methods=["POST"])
@login_required
def chaves():
    """Chaves de ativação das licenças pedidas (ícone de olho). Só administradores; cada
    chave entregue fica registrada em Registro > Licenças."""
    if not current_user.is_admin:
        return jsonify(error="Só administradores podem ver as chaves de ativação."), 403
    data = request.get_json(silent=True) or {}
    ids = [i for i in data.get("ids", []) if isinstance(i, int)][:MAX_KEYS_PER_REQUEST]
    keys = {}
    for lic in SoftwareLicense.query.filter(SoftwareLicense.id.in_(ids)).all() if ids else []:
        try:
            keys[lic.id] = reveal_key(lic, current_user.username)
        except Exception:
            keys[lic.id] = None  # cifra corrompida: não derruba as demais
    db.session.commit()
    return jsonify(keys={str(k): v for k, v in keys.items()})


# --- cadastro no SAMI ------------------------------------------------------------------


def _license_or_404(license_id: int) -> SoftwareLicense:
    lic = db.session.get(SoftwareLicense, license_id)
    if lic is None:
        abort(404)
    return lic


@bp.route("/nova", methods=["GET", "POST"])
@bp.route("/<int:license_id>/editar", methods=["GET", "POST"])
@login_required
def form(license_id=None):
    denied = _admin_only()
    if denied:
        return denied
    lic = _license_or_404(license_id) if license_id else None
    if lic is not None and not lic.editable:
        flash("Licenças do Protheus são alteradas no próprio Protheus.", "warning")
        return redirect(url_for("contratados.index"))

    if request.method == "POST":
        row = {name: request.form.get(name) for name in FORM_FIELDS}
        new_key = request.form.get("license_key", "").strip()
        try:
            record = record_from_row(row)
        except ValueError as exc:
            flash(str(exc).capitalize() + ".", "danger")
            return render_template("contratados_form.html", lic=lic, values=request.form)
        if not record["codigo"]:
            flash("Informe o código da licença.", "danger")
            return render_template("contratados_form.html", lic=lic, values=request.form)
        duplicate = SoftwareLicense.query.filter(
            SoftwareLicense.origin == SoftwareLicense.ORIGIN_SAMI,
            SoftwareLicense.codigo == record["codigo"],
            SoftwareLicense.id != (lic.id if lic else 0),
        ).first()
        if duplicate:
            flash(f"Já existe uma licença cadastrada no SAMI com o código {record['codigo']}.", "danger")
            return render_template("contratados_form.html", lic=lic, values=request.form)

        record.pop("ident", None)
        record.pop("license_key", None)
        if new_key or request.form.get("clear_key"):
            record["license_key"] = new_key or None  # vazio no campo = mantém a chave atual
        creating = lic is None
        if creating:
            lic = SoftwareLicense(origin=SoftwareLicense.ORIGIN_SAMI, codigo=record["codigo"], created_by=current_user.username)
            db.session.add(lic)
        else:
            lic.updated_at = datetime.utcnow()
            lic.updated_by = current_user.username
        apply_record(lic, record)
        db.session.flush()
        log(LicenseLog.ACTION_CREATE if creating else LicenseLog.ACTION_UPDATE, current_user.username, lic,
            "chave alterada" if "license_key" in record and not creating else None)
        db.session.commit()
        flash(f"Licença {lic.codigo} {'cadastrada' if creating else 'alterada'}.", "success")
        return redirect(url_for("contratados.index"))

    return render_template("contratados_form.html", lic=lic, values=None)


@bp.route("/<int:license_id>/excluir", methods=["POST"])
@login_required
def excluir(license_id):
    denied = _admin_only()
    if denied:
        return denied
    lic = _license_or_404(license_id)
    if not lic.editable:
        flash("Licenças do Protheus só saem do SAMI quando saem da view do Protheus.", "warning")
        return redirect(url_for("contratados.index"))
    log(LicenseLog.ACTION_DELETE, current_user.username, lic)
    db.session.delete(lic)
    db.session.commit()
    flash(f"Licença {lic.codigo} excluída.", "success")
    return redirect(url_for("contratados.index"))


@bp.route("/importar", methods=["POST"])
@login_required
def importar():
    denied = _admin_only()
    if denied:
        return denied
    upload = request.files.get("arquivo")
    if upload is None or not upload.filename:
        flash("Escolha a planilha (.xlsx ou .csv).", "warning")
        return redirect(url_for("contratados.index"))
    data = upload.read(MAX_IMPORT_BYTES + 1)
    if len(data) > MAX_IMPORT_BYTES:
        flash("Planilha maior que 5 MB.", "danger")
        return redirect(url_for("contratados.index"))
    try:
        result = import_file(upload.filename, data, current_user.username)
    except ValueError as exc:
        db.session.rollback()
        flash(f"Importação cancelada: {exc}.", "danger")
        return redirect(url_for("contratados.index"))
    if result.errors:
        db.session.rollback()
        more = f" e mais {len(result.errors) - 10} erro(s)" if len(result.errors) > 10 else ""
        flash("Importação cancelada, nada foi gravado. Corrija a planilha: " + "; ".join(result.errors[:10]) + more + ".", "danger")
        return redirect(url_for("contratados.index"))
    db.session.commit()
    flash(f"Planilha importada: {result.created} licença(s) incluída(s) e {result.updated} atualizada(s).", "success")
    return redirect(url_for("contratados.index"))


@bp.route("/modelo.csv")
@login_required
def modelo_csv():
    """Planilha modelo para importação (mesmas colunas da view do Protheus)."""
    buffer = io.StringIO()
    writer = csv.writer(buffer, delimiter=";")
    writer.writerow(["ZZY_GRUPO", "ZZY_CODIGO", "ZZY_DESCRI", "ZZY_LICENC", "ZZY_LOCADO", "ZZY_NF", "ZZY_FORNEC",
                     "ZZY_DTNF", "ZZY_DTFIM", "ZZY_FILCOM", "ZZY_STATUS", "IDENT", "Observação"])
    writer.writerow(["ZWCAD", "ZWCAD 0099", "ZWCAD", "XXXX-XXXX-XXXX-XXXX", "N", "12345", "FORNECEDOR LTDA",
                     "15/01/2026", "15/01/2027", "0001", "", "0002 - 123456 - NOME DO COLABORADOR", ""])
    return Response(
        "﻿" + buffer.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": "attachment; filename=sami_modelo_licencas.csv"},
    )


@bp.route("/exportar.csv")
@login_required
def exportar_csv():
    """Licenças com os filtros atuais — sem as chaves de ativação."""
    _licenses, filtered, *_rest = _listing()
    today = today_brasilia()
    buffer = io.StringIO()
    writer = csv.writer(buffer, delimiter=";")
    writer.writerow(["grupo", "codigo", "software", "locado", "nota_fiscal", "fornecedor", "data_nf", "vencimento",
                     "situacao", "dias_para_vencer", "filial_compra", "status", "centro_custo", "matricula",
                     "colaborador", "origem", "tem_chave"])
    for lic in filtered:
        writer.writerow([
            lic.grupo, lic.codigo, lic.descricao, LOCADO_LABELS.get(_locado_key(lic) or "", ""), lic.nota_fiscal,
            lic.fornecedor, lic.data_nf.strftime("%d/%m/%Y") if lic.data_nf else "",
            lic.data_fim.strftime("%d/%m/%Y") if lic.data_fim else "", situacao(lic, today),
            days_left(lic, today) if lic.data_fim else "", lic.filial_compra, lic.status, lic.centro_custo,
            lic.matricula, lic.colaborador, SoftwareLicense.ORIGIN_LABELS.get(lic.origin, lic.origin),
            "Sim" if lic.has_key else "Não",
        ])
    return Response(
        buffer.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": "attachment; filename=sami_softwares_contratados.csv"},
    )
