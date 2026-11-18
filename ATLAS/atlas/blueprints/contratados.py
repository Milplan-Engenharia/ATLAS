"""Softwares > Contratados — gestão das licenças de software contratadas (fonte única: ATLAS).

- Lista com resumo por software, indicadores (vencendo, vencidas, pendências de cadastro,
  colaboradores desligados, valor vigente), filtros e exportação CSV (sem chaves).
- Ficha da licença: dados, histórico de compras/renovações, de colaboradores e de alterações,
  com as ações do dia a dia — Renovar e Trocar colaborador.
- Operações em massa nas licenças marcadas na lista (excluir do mesmo software, renovar com o
  mesmo vencimento), sempre com tela de confirmação.
- Cadastro/edição (código "SIGLA-NNNN" gerado pelo ATLAS) e catálogo de softwares e
  fornecedores (renomear, CNPJ, mesclar fornecedores duplicados).
- Atualização em massa por planilha .xlsx: inclui e altera licenças, sempre com o relatório do
  que será incluído/alterado antes de confirmar (como a confirmação de bloqueio de máquinas).
  "Baixar para atualizar" gera a planilha no mesmo formato, com as licenças da lista.
- Cópia única da VIEW_BI_TI_SOFT do Protheus com padronização (prévia + confirmação, só
  administradores) — atlas/licencas_migracao.py.

Permissão "Licenças de software" (User.PERMISSIONS): alterar licenças/catálogo e ver chaves
(o olho busca a chave em `/chaves`; cada chave exibida vai para Registro > Licenças).
Regras em atlas/licencas.py.
"""
import csv
import io
import os
import re
import secrets
import time
from collections import defaultdict
from datetime import datetime

from flask import Blueprint, Response, abort, flash, jsonify, redirect, render_template, request, session, url_for
from flask_login import current_user, login_required

from atlas import licencas as L
from atlas import licencas_m365 as MS
from atlas import licencas_migracao as M
from atlas.config import INSTANCE_DIR
from atlas.extensions import db
from atlas.models import (
    LicenseAssignment,
    LicenseLog,
    LicenseRenewal,
    SoftwareLicense,
    SoftwareProduct,
    SoftwareSupplier,
)
from atlas.table_filters import apply_filters, choice_options, read_filters_from_args
from atlas.timezone import today_brasilia

bp = Blueprint("contratados", __name__, url_prefix="/softwares/contratados")

MODULE_ID = "contratados"
PERMISSION = "licencas"
MAX_IMPORT_BYTES = 5 * 1024 * 1024
MAX_KEYS_PER_REQUEST = 1000
# Planilha enviada fica guardada entre o relatório e a confirmação (apagada ao confirmar,
# cancelar ou depois de um dia).
IMPORT_DIR = os.path.join(INSTANCE_DIR, "importacoes_licencas")
IMPORT_MAX_AGE = 24 * 3600
IMPORT_SESSION_KEY = "licencas_importacao"
XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

FILTER_COLUMNS = [
    "descricao",
    "codigo",
    "colaborador",
    "matricula",
    "centro_custo",
    "nota_fiscal",
    "grupo",
    "fornecedor",
    "situacao",
    "uso",
    "pendencia",
    "locado",
    "filial_compra",
    "setor",
    "origem",
]
CHOICE_COLUMNS = ("grupo", "fornecedor", "situacao", "uso", "pendencia", "locado", "filial_compra", "setor", "origem")
ORIGEM_M365 = SoftwareLicense.ORIGIN_LABELS[SoftwareLicense.ORIGIN_M365]  # "Microsoft 365"

LOCADO_LABELS = {"S": "Sim", "N": "Não"}
PENDENCIA_SIM = "Com pendência de cadastro"
PENDENCIA_NAO = "Cadastro completo"


def can_manage() -> bool:
    return current_user.is_authenticated and current_user.has_permission(PERMISSION)


@bp.app_context_processor
def _inject():
    return {"can_manage_licenses": can_manage, "brl": L.format_money}


def _denied(back: str | None = None):
    if not can_manage():
        flash("É preciso a permissão \"Licenças de software\" para alterar licenças ou ver chaves de ativação.", "danger")
        return redirect(back or url_for("contratados.index"))
    return None


def _locado_key(lic) -> str | None:
    return None if lic.locado is None else ("S" if lic.locado else "N")


def _listing():
    licenses = SoftwareLicense.query.order_by(SoftwareLicense.descricao.asc(), SoftwareLicense.codigo.asc()).all()
    today = today_brasilia()
    directory = L.employees()
    uso_by_id = {lic.id: L.uso(lic, directory) for lic in licenses}
    # Setor do colaborador (SETOR da VIEW_BI_TI_SRA, último snapshot com a view do Protheus).
    setor_by_id = {}
    for lic in licenses:
        employee = L.employee_for(lic, directory) if (lic.matricula or lic.colaborador) else None
        setor_by_id[lic.id] = employee.setor if employee else None
    # Origem "Microsoft 365" = licenças dos softwares mapeados (geridas pela sincronização M365).
    m365_ids = MS.mapped_product_ids()
    pend_by_id = {lic.id: L.pendencias(lic, m365_ids) for lic in licenses}
    origem_by_id = {lic.id: ORIGEM_M365 if lic.product_id in m365_ids
                    else SoftwareLicense.ORIGIN_LABELS.get(lic.origin, lic.origin) for lic in licenses}

    filters = read_filters_from_args(FILTER_COLUMNS, CHOICE_COLUMNS)
    filter_options = {
        "grupo": choice_options([lic.grupo for lic in licenses], none_label="Sem sigla"),
        "fornecedor": choice_options([lic.fornecedor for lic in licenses], none_label="Sem fornecedor"),
        "situacao": [(s, s) for s in L.SITUACAO_LABELS],
        "uso": [(u, u) for u in (L.USO_EM_USO, L.USO_LIVRE, L.USO_DESLIGADO)],
        "pendencia": [(PENDENCIA_SIM, PENDENCIA_SIM), (PENDENCIA_NAO, PENDENCIA_NAO)],
        "locado": choice_options(LOCADO_LABELS, LOCADO_LABELS, none_label="Não informado"),
        "filial_compra": choice_options([lic.filial_compra for lic in licenses], none_label="Sem filial"),
        "setor": choice_options(list(setor_by_id.values()), none_label="Sem setor"),
        "origem": [(o, o) for o in sorted(set(origem_by_id.values()) | {ORIGEM_M365})],
    }
    getters = {
        "descricao": lambda lic: lic.descricao,
        "codigo": lambda lic: lic.codigo,
        "colaborador": lambda lic: lic.colaborador,
        "matricula": lambda lic: lic.matricula,
        "centro_custo": lambda lic: lic.centro_custo,
        "nota_fiscal": lambda lic: lic.nota_fiscal,
        "grupo": lambda lic: lic.grupo,
        "fornecedor": lambda lic: lic.fornecedor,
        "situacao": lambda lic: L.situacao(lic, today),
        "uso": lambda lic: uso_by_id[lic.id],
        "pendencia": lambda lic: PENDENCIA_SIM if pend_by_id[lic.id] else PENDENCIA_NAO,
        "locado": _locado_key,
        "filial_compra": lambda lic: lic.filial_compra,
        "setor": lambda lic: setor_by_id[lic.id],
        "origem": lambda lic: origem_by_id[lic.id],
    }
    filtered = apply_filters(licenses, filters, getters)
    return {
        "all": licenses, "filtered": filtered, "filters": filters, "filter_options": filter_options, "today": today,
        "uso_by_id": uso_by_id, "pend_by_id": pend_by_id, "origem_by_id": origem_by_id, "setor_by_id": setor_by_id,
    }


def _summary(licenses, today, uso_by_id) -> list[dict]:
    groups = defaultdict(lambda: {"total": 0, "em_uso": 0, "livres": 0, "desligados": 0, "vencidas": 0, "vencendo": 0,
                                  "perpetuas": 0, "valor": 0, "proximo": None, "sigla": None})
    for lic in licenses:
        g = groups[lic.descricao or "(sem software)"]
        g["sigla"] = lic.grupo
        g["total"] += 1
        u = uso_by_id[lic.id]
        g["em_uso" if u == L.USO_EM_USO else ("livres" if u == L.USO_LIVRE else "desligados")] += 1
        sit = L.situacao(lic, today)
        g["vencidas"] += sit == L.SITUACAO_VENCIDA
        g["vencendo"] += sit == L.SITUACAO_VENCENDO
        g["perpetuas"] += sit == L.SITUACAO_PERPETUA
        g["valor"] += lic.valor_centavos or 0
        if lic.data_fim and not lic.perpetua and lic.data_fim >= today and (g["proximo"] is None or lic.data_fim < g["proximo"]):
            g["proximo"] = lic.data_fim
    return [dict(software=name, **v) for name, v in sorted(groups.items(), key=lambda kv: kv[0].lower())]


@bp.route("/")
@login_required
def index():
    data = _listing()
    licenses, today = data["all"], data["today"]
    cfg = M.get_config()
    db.session.commit()  # cria a linha de configuração na primeira vez
    sits = [L.situacao(lic, today) for lic in licenses]
    return render_template(
        "contratados.html",
        licenses=data["filtered"],
        total_count=len(licenses),
        filters=data["filters"],
        filter_options=data["filter_options"],
        summary=_summary(data["filtered"], today, data["uso_by_id"]),
        today=today,
        uso_by_id=data["uso_by_id"],
        pend_by_id=data["pend_by_id"],
        situacao=L.situacao,
        days_left=L.days_left,
        expiring_days=L.EXPIRING_DAYS,
        L=L,
        counts={
            "total": len(licenses),
            "softwares": len({lic.descricao for lic in licenses}),
            "em_uso": sum(1 for u in data["uso_by_id"].values() if u == L.USO_EM_USO),
            "livres": sum(1 for u in data["uso_by_id"].values() if u == L.USO_LIVRE),
            "desligados": sum(1 for u in data["uso_by_id"].values() if u == L.USO_DESLIGADO),
            "vencendo": sits.count(L.SITUACAO_VENCENDO),
            "vencidas": sits.count(L.SITUACAO_VENCIDA),
            "pendencias": sum(1 for p in data["pend_by_id"].values() if p),
            "valor": sum(lic.valor_centavos or 0 for lic in licenses if L.situacao(lic, today) != L.SITUACAO_VENCIDA),
        },
        migration=cfg,
        PENDENCIA_SIM=PENDENCIA_SIM,
        origem_by_id=data["origem_by_id"],
        setor_by_id=data["setor_by_id"],
        ORIGEM_M365=ORIGEM_M365,
        m365=MS.overview(),
    )


# --- sincronização com o Microsoft 365 (atlas/licencas_m365.py) ------------------------------


@bp.route("/m365/sincronizar", methods=["POST"])
@login_required
def m365_sincronizar():
    """Botão "Sincronizar com Microsoft 365": mesma rotina do snapshot, sobre o último snapshot."""
    denied = _denied()
    if denied:
        return denied
    if MS.get_state().initial_loaded_at is None:
        db.session.rollback()
        return redirect(url_for("contratados.m365_previa"))
    try:
        result = MS.run(current_user.username)
    except Exception as exc:  # noqa: BLE001
        db.session.rollback()
        flash(f"Sincronização com o Microsoft 365 não concluída: {exc}", "danger")
        return redirect(url_for("contratados.index"))
    plan = result.plan
    if plan is not None and plan.guarded:
        flash("Sincronização com travas: nada foi excluído nem liberado. Confira em \"Revisar e confirmar\". "
              + result.message, "warning")
    else:
        flash(f"Sincronização com o Microsoft 365: {result.message}.", "success" if result.applied else "info")
    return redirect(url_for("contratados.index"))


@bp.route("/m365/atualizar", methods=["POST"])
@login_required
def m365_atualizar():
    """Botão "Atualizar agora": snapshot Microsoft na hora (contas e licenças do Graph + view de
    colaboradores do Protheus, ligadas pelo e-mail) e a sincronização sobre ele."""
    from atlas import faturamento as fat
    from atlas.models import M365Snapshot

    denied = _denied()
    if denied:
        return denied
    try:
        snap = fat.capture_snapshot(current_user.username, note="Atualizar agora (Softwares > Contratados)",
                                    source=M365Snapshot.SOURCE_LICENSES)
    except fat.FaturamentoError as exc:
        db.session.rollback()
        flash(f"Não foi possível ler o Microsoft 365 / Protheus agora: {exc}", "danger")
        return redirect(url_for("contratados.index"))
    flash(f"{snap.label} lido agora: {snap.accounts_count} conta(s), {snap.assignments_count} licença(s) atribuída(s), "
          f"{snap.employees_count} registro(s) do Protheus.", "success")
    if MS.get_state().initial_loaded_at is None:
        db.session.rollback()
        return redirect(url_for("contratados.m365_previa"))
    try:
        result = MS.run(current_user.username, snap)
    except Exception as exc:  # noqa: BLE001
        db.session.rollback()
        flash(f"Sincronização com o Microsoft 365 não concluída: {exc}", "danger")
        return redirect(url_for("contratados.index"))
    if result.plan is not None and result.plan.guarded:
        flash("Sincronização com travas: nada foi excluído nem liberado. Confira em \"Revisar e confirmar\". "
              + result.message, "warning")
    else:
        flash(f"Licenças atualizadas: {result.message}.", "success" if result.applied else "info")
    return redirect(url_for("contratados.index"))


@bp.route("/m365/previa", methods=["GET", "POST"])
@login_required
def m365_previa():
    """Pré-visualização: carga inicial (primeira execução) ou execução retida pelas travas.
    Mostra tudo que será feito e só grava depois da confirmação (como a importação por planilha)."""
    denied = _denied()
    if denied:
        return denied
    state = MS.get_state()
    initial = state.initial_loaded_at is None
    plan = MS.build_plan(forced=not initial)
    if plan is None or not MS.mappings():
        db.session.rollback()
        flash("Sem snapshot Microsoft ou sem SKU mapeado em Configurações > Microsoft.", "warning")
        return redirect(url_for("contratados.index"))
    if request.method == "POST":
        if request.form.get("plano", "") != plan.fingerprint():
            db.session.rollback()
            return render_template("contratados_m365.html", plan=plan, initial=initial, state=state,
                                   fingerprint=plan.fingerprint(), kind_labels=MS.KIND_LABELS,
                                   notice="As licenças ou o snapshot mudaram desde a pré-visualização. "
                                          "Confira a pré-visualização atualizada e confirme de novo.")
        summary = MS.apply_plan(plan, current_user.username, initial=initial)
        db.session.commit()
        flash(("Carga inicial gravada: " if initial else "Sincronização confirmada: ") + summary + ".", "success")
        return redirect(url_for("contratados.index"))
    db.session.rollback()
    return render_template("contratados_m365.html", plan=plan, initial=initial, state=state,
                           fingerprint=plan.fingerprint(), kind_labels=MS.KIND_LABELS, notice=None)


@bp.route("/chaves", methods=["POST"])
@login_required
def chaves():
    """Chaves de ativação pedidas pelo olho (permissão "Licenças de software"); cada chave
    entregue fica registrada em Registro > Licenças."""
    if not can_manage():
        return jsonify(error="É preciso a permissão \"Licenças de software\" para ver as chaves."), 403
    data = request.get_json(silent=True) or {}
    ids = [i for i in data.get("ids", []) if isinstance(i, int)][:MAX_KEYS_PER_REQUEST]
    keys = {}
    for lic in SoftwareLicense.query.filter(SoftwareLicense.id.in_(ids)).all() if ids else []:
        try:
            keys[lic.id] = L.reveal_key(lic, current_user.username)
        except Exception:
            keys[lic.id] = None  # cifra corrompida: não derruba as demais
    db.session.commit()
    return jsonify(keys={str(k): v for k, v in keys.items()})


@bp.route("/colaboradores")
@login_required
def colaboradores():
    """Busca de colaboradores (view do Protheus no último snapshot) para trocar o usuário."""
    q = L._key(request.args.get("q", ""))
    if len(q) < 2:
        return jsonify(items=[])
    items = []
    for matricula, people in L.employees().items():
        for e in people:
            if q in L._key(e.nome) or q in L._key(matricula):
                items.append({"matricula": e.matricula, "nome": e.nome, "centro_custo": e.centro_custo or "",
                              "filial": e.filial or "", "demitido": e.demitido})
    items.sort(key=lambda i: (i["demitido"], i["nome"]))
    return jsonify(items=items[:25])


# --- ficha da licença e ações do dia a dia ------------------------------------------------


def _license_or_404(license_id: int) -> SoftwareLicense:
    lic = db.session.get(SoftwareLicense, license_id)
    if lic is None:
        abort(404)
    return lic


@bp.route("/<int:license_id>")
@login_required
def detalhe(license_id):
    lic = _license_or_404(license_id)
    directory = L.employees()
    return render_template(
        "contratados_detalhe.html",
        lic=lic,
        today=today_brasilia(),
        situacao=L.situacao(lic),
        left=L.days_left(lic),
        pendencias=L.pendencias(lic),
        uso=L.uso(lic, directory),
        employee=L.employee_for(lic, directory),
        renewals=LicenseRenewal.query.filter_by(license_id=lic.id).order_by(LicenseRenewal.created_at.desc(), LicenseRenewal.id.desc()).all(),
        assignments=LicenseAssignment.query.filter_by(license_id=lic.id).order_by(LicenseAssignment.created_at.desc(), LicenseAssignment.id.desc()).all(),
        logs=LicenseLog.query.filter_by(license_id=lic.id).order_by(LicenseLog.created_at.desc()).limit(50).all(),
        suppliers=SoftwareSupplier.query.order_by(SoftwareSupplier.nome).all(),
        suggested_due=L.suggested_due_date(today_brasilia()),
        renewal_months=L.RENEWAL_MONTHS,
        source_labels=LicenseRenewal.SOURCE_LABELS,
        action_labels=LicenseLog.ACTION_LABELS,
    )


def _supplier_from_form(prefix: str = "") -> tuple[SoftwareSupplier | None, str | None]:
    """Fornecedor escolhido na lista ou um novo (nome + CNPJ) digitado no formulário."""
    value = request.form.get(f"{prefix}supplier_id", "")
    if value.isdigit():
        return db.session.get(SoftwareSupplier, int(value)), None
    nome = L.upper_text(request.form.get(f"{prefix}supplier_nome"))
    if not nome:
        return None, None
    try:
        cnpj = L.normalize_cnpj(request.form.get(f"{prefix}supplier_cnpj"))
    except ValueError as exc:
        return None, str(exc)
    return L.get_or_create_supplier(nome, cnpj, current_user.username), None


@bp.route("/<int:license_id>/renovar", methods=["POST"])
@login_required
def renovar(license_id):
    lic = _license_or_404(license_id)
    back = url_for("contratados.detalhe", license_id=lic.id)
    denied = _denied(back)
    if denied:
        return denied
    form = request.form
    try:
        data_nf = L.parse_date(form.get("data_nf"))
        valor = L.parse_money(form.get("valor"))
        perpetua = form.get("perpetua") == "1"
        data_fim = None if perpetua else L.parse_date(form.get("data_fim"))
    except ValueError as exc:
        flash(f"Renovação não registrada: {exc}.", "danger")
        return redirect(back)
    if not perpetua and not (data_fim or data_nf):
        flash("Informe a data da nota fiscal (vencimento = NF + 12 meses) ou o novo vencimento.", "danger")
        return redirect(back)
    supplier, error = _supplier_from_form()
    if error:
        flash(f"Renovação não registrada: {error}.", "danger")
        return redirect(back)
    previous = lic.data_fim
    renewal = L.renew(lic, data_nf=data_nf, nota_fiscal=L.normalize_nf(form.get("nota_fiscal")), valor_centavos=valor,
                      supplier=supplier or lic.supplier, perpetua=perpetua, data_fim=data_fim,
                      observacao=L.clean_text(form.get("observacao")), performed_by=current_user.username)
    detail = "perpétua" if perpetua else f"vencimento {previous.strftime('%d/%m/%Y') if previous else '—'} -> {renewal.data_fim:%d/%m/%Y}"
    if valor is not None:
        detail += f", {L.format_money(valor)}"
    L.log(LicenseLog.ACTION_RENEW, current_user.username, lic, detail)
    db.session.commit()
    flash(f"Licença {lic.codigo} renovada ({detail}).", "success")
    return redirect(back)


@bp.route("/<int:license_id>/colaborador", methods=["POST"])
@login_required
def trocar_colaborador(license_id):
    lic = _license_or_404(license_id)
    back = url_for("contratados.detalhe", license_id=lic.id)
    denied = _denied(back)
    if denied:
        return denied
    form = request.form
    liberar = form.get("liberar") == "1"
    matricula = None if liberar else L.clean_text(form.get("matricula"))
    nome = None if liberar else L.upper_text(form.get("colaborador"))
    cc = None if liberar else L.clean_text(form.get("centro_custo"))
    if not liberar and not (matricula or nome):
        flash("Informe o colaborador (ou marque \"Liberar a licença\").", "danger")
        return redirect(back)
    try:
        desde = L.parse_date(form.get("desde")) or today_brasilia()
    except ValueError as exc:
        flash(f"Troca não registrada: {exc}.", "danger")
        return redirect(back)
    before = f"{lic.matricula or ''} {lic.colaborador or ''}".strip() or "sem colaborador"
    L.assign(lic, matricula=matricula, colaborador=nome, centro_custo=cc, desde=desde,
             observacao=L.clean_text(form.get("observacao")), performed_by=current_user.username)
    after = f"{matricula or ''} {nome or ''}".strip() or "liberada (sem colaborador)"
    L.log(LicenseLog.ACTION_ASSIGN, current_user.username, lic, f"{before} -> {after}")
    db.session.commit()
    flash(f"Licença {lic.codigo}: {after}.", "success")
    return redirect(back)


# --- cadastro ------------------------------------------------------------------------------


@bp.route("/nova", methods=["GET", "POST"])
@bp.route("/<int:license_id>/editar", methods=["GET", "POST"])
@login_required
def form(license_id=None):
    lic = _license_or_404(license_id) if license_id else None
    denied = _denied(url_for("contratados.detalhe", license_id=lic.id) if lic else None)
    if denied:
        return denied
    products = SoftwareProduct.query.order_by(SoftwareProduct.nome).all()
    suppliers = SoftwareSupplier.query.order_by(SoftwareSupplier.nome).all()

    def again():
        return render_template("contratados_form.html", lic=lic, values=request.form, products=products, suppliers=suppliers,
                               renewal_months=L.RENEWAL_MONTHS)

    if request.method == "POST":
        f = request.form
        product_id = f.get("product_id", "")
        product = db.session.get(SoftwareProduct, int(product_id)) if product_id.isdigit() else None
        if product is None:
            flash("Escolha o software (cadastre-o antes no Catálogo, se for novo).", "danger")
            return again()
        try:
            perpetua = {"1": True, "0": False}.get(f.get("perpetua"))
            data_fim = None if perpetua else L.parse_date(f.get("data_fim"))
            data_nf = L.parse_date(f.get("data_nf"))
            valor = L.parse_money(f.get("valor"))
            locado = L.parse_bool(f.get("locado"))
        except ValueError as exc:
            flash(str(exc)[:1].upper() + str(exc)[1:] + ".", "danger")
            return again()
        if perpetua is False and data_fim is None and data_nf:
            data_fim = L.suggested_due_date(data_nf)  # automação: NF + 12 meses
        supplier, error = _supplier_from_form()
        if error:
            flash(error[:1].upper() + error[1:] + ".", "danger")
            return again()

        creating = lic is None
        if creating:
            lic = SoftwareLicense(origin=SoftwareLicense.ORIGIN_ATLAS, codigo=L.next_code(product.sigla),
                                  created_by=current_user.username)
            db.session.add(lic)
        else:
            lic.updated_at, lic.updated_by = datetime.utcnow(), current_user.username
        old_product = lic.product_id
        L.link_product(lic, product)
        if not creating and old_product != product.id and L.split_code(lic.codigo) and L.split_code(lic.codigo)[0] != product.sigla:
            lic.codigo = L.next_code(product.sigla)  # mudou de software: código da nova sigla
        L.link_supplier(lic, supplier)
        lic.locado, lic.perpetua, lic.data_fim = locado, perpetua, data_fim
        lic.data_nf, lic.valor_centavos, lic.nota_fiscal = data_nf, valor, L.normalize_nf(f.get("nota_fiscal"))
        lic.filial_compra, lic.status = L.upper_text(f.get("filial_compra")), L.upper_text(f.get("status"))
        lic.observacao = L.clean_text(f.get("observacao"))
        new_key = f.get("license_key", "").strip()
        if new_key or f.get("clear_key"):
            L.set_key(lic, new_key or None)
        db.session.flush()
        if creating:
            if data_nf or valor is not None or data_fim or lic.nota_fiscal:
                db.session.add(LicenseRenewal(license_id=lic.id, supplier_id=lic.supplier_id, nota_fiscal=lic.nota_fiscal,
                                              data_nf=data_nf, valor_centavos=valor, perpetua=perpetua, data_fim=data_fim,
                                              source=LicenseRenewal.SOURCE_MANUAL, created_by=current_user.username))
            matricula, nome = L.clean_text(f.get("matricula")), L.upper_text(f.get("colaborador"))
            if matricula or nome:
                L.assign(lic, matricula=matricula, colaborador=nome, centro_custo=L.clean_text(f.get("centro_custo")),
                         desde=today_brasilia(), observacao=None, performed_by=current_user.username)
        L.log(LicenseLog.ACTION_CREATE if creating else LicenseLog.ACTION_UPDATE, current_user.username, lic,
              "chave alterada" if (new_key or f.get("clear_key")) and not creating else None)
        db.session.commit()
        flash(f"Licença {lic.codigo} {'cadastrada' if creating else 'alterada'}.", "success")
        return redirect(url_for("contratados.detalhe", license_id=lic.id))

    return render_template("contratados_form.html", lic=lic, values=None, products=products, suppliers=suppliers,
                           renewal_months=L.RENEWAL_MONTHS)


@bp.route("/<int:license_id>/excluir", methods=["POST"])
@login_required
def excluir(license_id):
    lic = _license_or_404(license_id)
    denied = _denied(url_for("contratados.detalhe", license_id=lic.id))
    if denied:
        return denied
    L.delete_license(lic, current_user.username)
    db.session.commit()
    flash(f"Licença {lic.codigo} excluída.", "success")
    return redirect(url_for("contratados.index"))


# --- operações em massa (licenças marcadas na lista) ------------------------------------------
# Sempre passam por uma tela de confirmação com as licenças selecionadas. Regras (conferidas
# também ao confirmar): excluir só licenças do mesmo software; renovar só licenças com o mesmo
# vencimento (todas com data definida, não perpétuas).


def _software_key(lic) -> tuple:
    return ("p", lic.product_id) if lic.product_id else ("d", lic.descricao or "")


def _due_key(lic):
    return None if lic.perpetua else lic.data_fim


def bulk_error(licenses, action: str) -> str | None:
    if not licenses:
        return "Marque ao menos uma licença na lista."
    if action == "excluir" and len({_software_key(lic) for lic in licenses}) > 1:
        return "Para excluir em massa, marque licenças de um mesmo software."
    if action == "renovar":
        dues = {_due_key(lic) for lic in licenses}
        if None in dues:
            return "Para renovar em massa, todas as licenças marcadas precisam ter vencimento definido (não perpétuas)."
        if len(dues) > 1:
            return "Para renovar em massa, marque licenças com a mesma data de vencimento."
    return None


def _selected_licenses() -> list[SoftwareLicense]:
    ids = {int(i) for i in request.form.getlist("ids") if i.isdigit()}
    if not ids:
        return []
    return (SoftwareLicense.query.filter(SoftwareLicense.id.in_(ids))
            .order_by(SoftwareLicense.descricao.asc(), SoftwareLicense.codigo.asc()).all())


def _back_to_list() -> str:
    """Volta para a lista com os mesmos filtros (só caminhos da própria lista)."""
    back = request.form.get("voltar") or ""
    base = url_for("contratados.index")
    return back if back.startswith(base) and not back.startswith("//") else base


def _bulk_page(action: str, licenses, notice: str | None = None):
    valores = {lic.valor_centavos for lic in licenses}
    valor = valores.pop() if len(valores) == 1 else None
    data_nf = today_brasilia()
    return render_template(
        "contratados_lote.html", action=action, licenses=licenses, notice=notice, voltar=_back_to_list(),
        today=data_nf, due=_due_key(licenses[0]) if action == "renovar" else None,
        valor_comum=valor, suggested_due=L.suggested_due_date(data_nf), renewal_months=L.RENEWAL_MONTHS,
        suppliers=SoftwareSupplier.query.order_by(SoftwareSupplier.nome).all(),
        softwares=sorted({lic.descricao or "(sem software)" for lic in licenses}),
    )


def _bulk_start(action: str):
    denied = _denied(_back_to_list())
    if denied:
        return None, denied
    licenses = _selected_licenses()
    error = bulk_error(licenses, action)
    if error:
        flash(error, "danger")
        return None, redirect(_back_to_list())
    return licenses, None


@bp.route("/lote/<any(excluir, renovar):action>", methods=["POST"])
@login_required
def lote(action):
    """Tela de confirmação da operação em massa (nada é gravado aqui)."""
    licenses, response = _bulk_start(action)
    return response or _bulk_page(action, licenses)


@bp.route("/lote/excluir/confirmar", methods=["POST"])
@login_required
def lote_excluir_confirmar():
    licenses, response = _bulk_start("excluir")
    if response:
        return response
    codes = [lic.codigo for lic in licenses]
    for lic in licenses:
        L.delete_license(lic, current_user.username, "exclusão em massa")
    db.session.commit()
    flash(f"{len(codes)} licença(s) de {licenses[0].descricao or 'software sem nome'} excluída(s): {', '.join(codes)}.",
          "success")
    return redirect(_back_to_list())


@bp.route("/lote/renovar/confirmar", methods=["POST"])
@login_required
def lote_renovar_confirmar():
    licenses, response = _bulk_start("renovar")
    if response:
        return response
    form = request.form
    if form.get("vencimento_atual") != _due_key(licenses[0]).isoformat():
        return _bulk_page("renovar", licenses, "O vencimento das licenças mudou desde que a tela foi aberta. "
                                               "Confira e confirme de novo.")
    try:
        data_nf = L.parse_date(form.get("data_nf"))
        valor = L.parse_money(form.get("valor"))
        perpetua = form.get("perpetua") == "1"
        data_fim = None if perpetua else L.parse_date(form.get("data_fim"))
    except ValueError as exc:
        return _bulk_page("renovar", licenses, f"Renovação não registrada: {exc}.")
    if not perpetua and not (data_fim or data_nf):
        return _bulk_page("renovar", licenses, "Informe a data da nota fiscal (vencimento = NF + 12 meses) ou o novo vencimento.")
    supplier, error = _supplier_from_form()
    if error:
        return _bulk_page("renovar", licenses, f"Renovação não registrada: {error}.")
    previous = licenses[0].data_fim
    nota_fiscal, observacao = L.normalize_nf(form.get("nota_fiscal")), L.clean_text(form.get("observacao"))
    for lic in licenses:
        # Valor em branco: cada licença mantém o valor que já tinha.
        lic_valor = valor if valor is not None else lic.valor_centavos
        renewal = L.renew(lic, data_nf=data_nf, nota_fiscal=nota_fiscal, valor_centavos=lic_valor,
                          supplier=supplier or lic.supplier, perpetua=perpetua, data_fim=data_fim,
                          observacao=observacao, performed_by=current_user.username)
        detail = "perpétua" if perpetua else f"vencimento {previous:%d/%m/%Y} -> {renewal.data_fim:%d/%m/%Y}"
        if lic_valor is not None:
            detail += f", {L.format_money(lic_valor)}"
        L.log(LicenseLog.ACTION_RENEW, current_user.username, lic, f"{detail} (renovação em massa)")
    db.session.commit()
    novo = "perpétuas" if perpetua else f"novo vencimento {licenses[0].data_fim:%d/%m/%Y}"
    flash(f"{len(licenses)} licença(s) renovada(s) ({novo}): {', '.join(lic.codigo for lic in licenses)}.", "success")
    return redirect(_back_to_list())


# --- catálogo ------------------------------------------------------------------------------


@bp.route("/catalogo")
@login_required
def catalogo():
    counts = dict(db.session.query(SoftwareLicense.product_id, db.func.count()).group_by(SoftwareLicense.product_id).all())
    supplier_counts = dict(db.session.query(SoftwareLicense.supplier_id, db.func.count()).group_by(SoftwareLicense.supplier_id).all())
    suppliers = SoftwareSupplier.query.order_by(SoftwareSupplier.nome).all()
    similar = defaultdict(list)
    for s in suppliers:
        similar[L.supplier_key(s.nome)].append(s)
    return render_template(
        "contratados_catalogo.html",
        products=SoftwareProduct.query.order_by(SoftwareProduct.nome).all(),
        suppliers=suppliers,
        product_counts=counts,
        supplier_counts=supplier_counts,
        similar_suppliers=[group for group in similar.values() if len(group) > 1],
    )


@bp.route("/catalogo/softwares", methods=["POST"])
@bp.route("/catalogo/softwares/<int:product_id>", methods=["POST"])
@login_required
def salvar_software(product_id=None):
    back = url_for("contratados.catalogo") + "#softwares"
    denied = _denied(back)
    if denied:
        return denied
    product = db.session.get(SoftwareProduct, product_id) if product_id else SoftwareProduct()
    if product is None:
        abort(404)
    f = request.form
    error = L.save_product(product, f.get("nome"), f.get("sigla"), f.get("fabricante"),
                           {"1": True, "0": False}.get(f.get("perpetua_padrao")), current_user.username,
                           notify_expiry=bool(f.get("notify_expiry")))
    if error:
        db.session.rollback()
        flash(f"Software não salvo: {error}.", "danger")
        return redirect(back)
    L.log(LicenseLog.ACTION_CATALOG, current_user.username, detail=f"software {product.sigla} = {product.nome}")
    db.session.commit()
    flash(f"Software {product.nome} ({product.sigla}) salvo.", "success")
    return redirect(back)


@bp.route("/catalogo/fornecedores", methods=["POST"])
@bp.route("/catalogo/fornecedores/<int:supplier_id>", methods=["POST"])
@login_required
def salvar_fornecedor(supplier_id=None):
    back = url_for("contratados.catalogo") + "#fornecedores"
    denied = _denied(back)
    if denied:
        return denied
    supplier = db.session.get(SoftwareSupplier, supplier_id) if supplier_id else SoftwareSupplier()
    if supplier is None:
        abort(404)
    error = L.save_supplier(supplier, request.form.get("nome"), request.form.get("cnpj"), current_user.username)
    if error:
        db.session.rollback()
        flash(f"Fornecedor não salvo: {error}.", "danger")
        return redirect(back)
    L.log(LicenseLog.ACTION_CATALOG, current_user.username, detail=f"fornecedor {supplier.nome}")
    db.session.commit()
    flash(f"Fornecedor {supplier.nome} salvo.", "success")
    return redirect(back)


@bp.route("/catalogo/fornecedores/<int:supplier_id>/mesclar", methods=["POST"])
@login_required
def mesclar_fornecedor(supplier_id):
    back = url_for("contratados.catalogo") + "#fornecedores"
    denied = _denied(back)
    if denied:
        return denied
    remove = db.session.get(SoftwareSupplier, supplier_id)
    target = request.form.get("target_id", "")
    keep = db.session.get(SoftwareSupplier, int(target)) if target.isdigit() else None
    if remove is None or keep is None or keep.id == remove.id:
        flash("Escolha o fornecedor que vai ficar.", "danger")
        return redirect(back)
    nome = remove.nome
    moved = L.merge_suppliers(keep, remove)
    L.log(LicenseLog.ACTION_CATALOG, current_user.username, detail=f"fornecedor {nome} mesclado em {keep.nome} ({moved} licença(s))")
    db.session.commit()
    flash(f"{nome} mesclado em {keep.nome}: {moved} licença(s) atualizada(s).", "success")
    return redirect(back)


# --- cópia única da view do Protheus ---------------------------------------------------


@bp.route("/copia-protheus", methods=["GET", "POST"])
@login_required
def copia_protheus():
    if not current_user.is_admin:
        flash("Só administradores podem fazer a cópia da view do Protheus.", "danger")
        return redirect(url_for("contratados.index"))
    cfg = M.get_config()
    if cfg.migrated_at is not None:
        flash("A cópia da view do Protheus já foi feita.", "info")
        return redirect(url_for("contratados.index"))
    try:
        result = M.plan()
    except M.MigrationError as exc:
        db.session.rollback()
        flash(f"Não foi possível ler as licenças do Protheus: {exc}.", "danger")
        return redirect(url_for("contratados.index"))
    if request.method == "POST":
        if request.form.get("plano", "") != _plan_fingerprint(result):
            db.session.rollback()
            flash("Os dados do Protheus mudaram desde a prévia. Confira a prévia atualizada e confirme de novo.", "warning")
            return redirect(url_for("contratados.copia_protheus"))
        try:
            summary = M.apply(result, current_user.username)
        except M.MigrationError as exc:
            db.session.rollback()
            flash(f"Cópia não feita: {exc}.", "danger")
            return redirect(url_for("contratados.index"))
        db.session.commit()
        flash(f"Cópia concluída: {summary['licencas']} licença(s), {summary['softwares']} software(s) e "
              f"{summary['fornecedores']} fornecedor(es) no ATLAS. A view do Protheus não será mais lida.", "success")
        return redirect(url_for("contratados.index"))
    db.session.rollback()  # a prévia não grava nada (nem produto/fornecedor)
    return render_template("contratados_copia.html", result=result, fingerprint=_plan_fingerprint(result))


def _plan_fingerprint(result) -> str:
    """Identifica a prévia confirmada (se a view mudar entre a prévia e a confirmação, pede de novo)."""
    import hashlib
    import json

    data = json.dumps([[p.codigo, p.reuse_id, sorted((k, str(v)) for k, v in p.record.items() if k != "license_key")]
                       for p in result.licenses], ensure_ascii=False)
    return hashlib.sha256(data.encode("utf-8")).hexdigest()[:16]


# --- planilha e exportação -------------------------------------------------------------


def _import_path(token: str, filename: str) -> str:
    ext = ".csv" if filename.lower().endswith(".csv") else ".xlsx"
    return os.path.join(IMPORT_DIR, f"{token}{ext}")


def _clean_old_imports() -> None:
    if not os.path.isdir(IMPORT_DIR):
        return
    for name in os.listdir(IMPORT_DIR):
        path = os.path.join(IMPORT_DIR, name)
        try:
            if time.time() - os.path.getmtime(path) > IMPORT_MAX_AGE:
                os.remove(path)
        except OSError:
            pass


def _pending_import() -> tuple[str, str] | None:
    """(nome do arquivo, caminho) da planilha deste usuário aguardando confirmação."""
    info = session.get(IMPORT_SESSION_KEY) or {}
    token, filename = info.get("token", ""), info.get("filename", "")
    if not re.fullmatch(r"[A-Za-z0-9_-]{20,64}", token) or not filename:
        return None
    path = _import_path(token, filename)
    return (filename, path) if os.path.isfile(path) else None


def _discard_import() -> None:
    pending = _pending_import()
    session.pop(IMPORT_SESSION_KEY, None)
    if pending:
        try:
            os.remove(pending[1])
        except OSError:
            pass


def _import_report(plan, notice: str | None = None):
    return render_template("contratados_importar.html", plan=plan, fingerprint=plan.fingerprint(), notice=notice)


@bp.route("/importar", methods=["POST"])
@login_required
def importar():
    """Recebe a planilha e mostra o relatório do que será incluído/alterado (nada é gravado)."""
    denied = _denied()
    if denied:
        return denied
    upload = request.files.get("arquivo")
    if upload is None or not upload.filename:
        flash("Escolha a planilha (.xlsx).", "warning")
        return redirect(url_for("contratados.index"))
    data = upload.read(MAX_IMPORT_BYTES + 1)
    if len(data) > MAX_IMPORT_BYTES:
        flash("Planilha maior que 5 MB.", "danger")
        return redirect(url_for("contratados.index"))
    filename = os.path.basename(upload.filename.replace("\\", "/"))[:120]
    try:
        plan = L.plan_import(filename, data)
    except ValueError as exc:
        db.session.rollback()
        flash(f"Planilha não lida: {exc}.", "danger")
        return redirect(url_for("contratados.index"))
    db.session.rollback()  # o relatório não grava nada
    _discard_import()
    _clean_old_imports()
    if plan.entries and not plan.errors:
        os.makedirs(IMPORT_DIR, exist_ok=True)
        token = secrets.token_urlsafe(24)
        with open(_import_path(token, filename), "wb") as fh:
            fh.write(data)
        session[IMPORT_SESSION_KEY] = {"token": token, "filename": filename}
    return _import_report(plan)


@bp.route("/importar/confirmar", methods=["POST"])
@login_required
def importar_confirmar():
    denied = _denied()
    if denied:
        return denied
    pending = _pending_import()
    if pending is None:
        flash("A planilha não está mais aguardando confirmação. Envie de novo.", "warning")
        return redirect(url_for("contratados.index"))
    filename, path = pending
    with open(path, "rb") as fh:
        data = fh.read()
    try:
        plan = L.plan_import(filename, data)
    except ValueError as exc:
        db.session.rollback()
        _discard_import()
        flash(f"Planilha não lida: {exc}.", "danger")
        return redirect(url_for("contratados.index"))
    if plan.errors or plan.fingerprint() != request.form.get("relatorio", ""):
        # Alguém alterou as licenças entre o relatório e a confirmação: mostra o relatório novo.
        db.session.rollback()
        if plan.errors or not plan.entries:
            _discard_import()
        return _import_report(plan, "As licenças mudaram desde o relatório. Confira o relatório atualizado e confirme de novo.")
    created, updated = L.apply_import(plan, current_user.username)
    db.session.commit()
    _discard_import()
    flash(f"Planilha {filename} importada: {created} licença(s) incluída(s) e {updated} alterada(s).", "success")
    return redirect(url_for("contratados.index"))


@bp.route("/importar/cancelar", methods=["POST"])
@login_required
def importar_cancelar():
    _discard_import()
    flash("Importação cancelada. Nada foi gravado.", "info")
    return redirect(url_for("contratados.index"))


@bp.route("/modelo.xlsx")
@login_required
def modelo_xlsx():
    return Response(L.sheet_xlsx([]), mimetype=XLSX_MIME,
                    headers={"Content-Disposition": "attachment; filename=atlas_modelo_licencas.xlsx"})


@bp.route("/planilha.xlsx")
@login_required
def planilha_xlsx():
    """Licenças da lista (com os filtros atuais) no formato da importação — sem as chaves."""
    data = _listing()
    stamp = today_brasilia().strftime("%Y%m%d")
    return Response(L.sheet_xlsx(data["filtered"]), mimetype=XLSX_MIME,
                    headers={"Content-Disposition": f"attachment; filename=atlas_licencas_{stamp}.xlsx"})


@bp.route("/exportar.csv")
@login_required
def exportar_csv():
    """Licenças com os filtros atuais — sem as chaves de ativação."""
    data = _listing()
    today = data["today"]
    buffer = io.StringIO()
    writer = csv.writer(buffer, delimiter=";")
    writer.writerow(["codigo", "sigla", "software", "perpetua", "vencimento", "situacao",
                     "dias_para_vencer", "valor", "fornecedor", "cnpj_fornecedor", "nota_fiscal", "data_nf", "locado",
                     "filial_compra", "status", "matricula", "colaborador", "centro_custo", "setor", "uso", "pendencias",
                     "tem_chave"])
    for lic in data["filtered"]:
        writer.writerow([
            lic.codigo, lic.grupo, lic.descricao,
            "" if lic.perpetua is None else ("Sim" if lic.perpetua else "Não"),
            lic.data_fim.strftime("%d/%m/%Y") if lic.data_fim else "", L.situacao(lic, today),
            L.days_left(lic, today) if L.days_left(lic, today) is not None else "",
            f"{lic.valor:.2f}".replace(".", ",") if lic.valor is not None else "",
            lic.fornecedor, lic.supplier.cnpj_fmt if lic.supplier else "", lic.nota_fiscal,
            lic.data_nf.strftime("%d/%m/%Y") if lic.data_nf else "", LOCADO_LABELS.get(_locado_key(lic) or "", ""),
            lic.filial_compra, lic.status, lic.matricula, lic.colaborador, lic.centro_custo,
            data["setor_by_id"][lic.id] or "", data["uso_by_id"][lic.id], "; ".join(data["pend_by_id"][lic.id]), "Sim" if lic.has_key else "Não",
        ])
    return Response(buffer.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": "attachment; filename=atlas_softwares_contratados.csv"})
