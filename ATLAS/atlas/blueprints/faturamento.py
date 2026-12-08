"""Microsoft > Faturamento — rateio da fatura da Lattine entre obras/filiais e sede.

Tela inicial: faturamentos por competência, novo snapshot do ambiente Microsoft (a lista fica em
Configurações > Licenças M365) e o mapa de
licenças do pedido. Detalhe da competência: conferência (pedido x NF x rateio), escolha do
snapshot, rateio total, de licenças e de armazenamento, exportação em .xlsx e fechamento.
Regras e cálculos em atlas/faturamento.py.
"""
import json
import re
from datetime import datetime
from decimal import Decimal, InvalidOperation

from flask import Blueprint, Response, abort, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required

from atlas import faturamento as fat
from atlas import m365
from atlas.auth import require_permission
from atlas.extensions import db
from atlas.models import LattineBilling, LattineBillingItem, LattineCostMerge, LattineSkuMap, M365Snapshot

bp = Blueprint("faturamento", __name__, url_prefix="/microsoft/faturamento")
# Só administradores e quem tem a permissão "Faturamento" no cadastro de usuários.
bp.before_request(require_permission("faturamento"))

MODULE_ID = "faturamento"


@bp.app_template_filter("brl")
def brl(value):
    return fat.money(value)


def _upload(name: str) -> tuple[str, bytes] | None:
    file = request.files.get(name)
    if not file or not file.filename:
        return None
    data = file.read(fat.MAX_UPLOAD + 1)
    if len(data) > fat.MAX_UPLOAD:
        raise fat.FaturamentoError(f"{file.filename}: arquivo maior que 20 MB.")
    return file.filename, data


def _billing_or_404(competencia: str) -> LattineBilling:
    billing = LattineBilling.query.filter_by(competencia=competencia).first()
    if billing is None:
        abort(404)
    return billing


@bp.route("/")
@login_required
def index():
    fat.ensure_default_map()
    billings = LattineBilling.query.order_by(LattineBilling.competencia.desc()).all()
    totals = {}
    for b in billings:
        totals[b.id] = round(sum(float(i.valor or 0) for i in b.items), 2)
    return render_template(
        "faturamento.html",
        module_id=MODULE_ID,
        billings=billings,
        totals=totals,
        sku_map=sorted(LattineSkuMap.query.all(), key=lambda m: m.order_name),
        tipo_labels=LattineSkuMap.TIPO_LABELS,
        graph_ready=m365.is_ready(),
        protheus_ready=fat.protheus_view_ready(),
        rules=fat.RULES,
    )


@bp.route("/importar", methods=["POST"])
@login_required
def importar():
    competencia = (request.form.get("competencia") or "").strip() or None
    try:
        upload = _upload("arquivo")
        if upload is None:
            raise fat.FaturamentoError("Escolha a planilha do pedido da Lattine.")
        billing, warnings = fat.import_order(upload[0], upload[1], current_user.username, competencia)
    except fat.FaturamentoError as exc:
        db.session.rollback()
        flash(str(exc), "danger")
        return redirect(url_for("faturamento.index"))
    flash(f"Pedido de {fat.competencia_label(billing.competencia)} importado: {len(billing.items)} linha(s).", "success")
    for text in warnings:
        flash(text, "warning")
    return redirect(url_for("faturamento.detalhe", competencia=billing.competencia))


@bp.route("/snapshots/graph", methods=["POST"])
@login_required
def snapshot_graph():
    try:
        snap = fat.capture_snapshot(current_user.username, _upload("protheus"), request.form.get("observacao"))
    except fat.FaturamentoError as exc:
        db.session.rollback()
        flash(f"Snapshot não gravado: {exc}", "danger")
    else:
        flash(f"{snap.label} gravado: {snap.accounts_count} conta(s), {snap.assignments_count} licença(s) atribuída(s), "
              f"{snap.sites_count} site(s), {snap.employees_count} registro(s) do Protheus.", "success")
        from atlas import licencas_m365

        flash(licencas_m365.after_snapshot(snap), "info")
    return redirect(request.form.get("voltar") or url_for("faturamento.index"))


@bp.route("/snapshots/arquivos", methods=["POST"])
@login_required
def snapshot_arquivos():
    try:
        licencas, armazenamento = _upload("licencas"), _upload("armazenamento")
        if licencas is None or armazenamento is None:
            raise fat.FaturamentoError("Envie o CSV das licenças e o do armazenamento.")
        snap = fat.import_snapshot(current_user.username, licencas, _upload("skus"), armazenamento,
                                   _upload("protheus"), request.form.get("observacao"))
    except fat.FaturamentoError as exc:
        db.session.rollback()
        flash(f"Snapshot não gravado: {exc}", "danger")
    else:
        flash(f"{snap.label} importado: {snap.accounts_count} conta(s), {snap.assignments_count} licença(s) atribuída(s), "
              f"{snap.sites_count} site(s), {snap.employees_count} registro(s) do Protheus.", "success")
    return redirect(url_for("faturamento.index"))


@bp.route("/snapshots/<int:snapshot_id>/excluir", methods=["POST"])
@login_required
def snapshot_excluir(snapshot_id):
    snap = db.session.get(M365Snapshot, snapshot_id) or abort(404)
    label = snap.label
    try:
        fat.delete_snapshot(snap)
    except fat.FaturamentoError as exc:
        flash(str(exc), "warning")
    else:
        flash(f"{label} excluído.", "success")
    # A lista dos snapshots fica em Configurações > Licenças M365.
    return redirect(url_for("settings.index") + "#m365-snapshots-lista")


@bp.route("/mapa", methods=["POST"])
@login_required
def mapa():
    """Grava o mapa de licenças do pedido (linhas existentes + uma nova)."""
    rows = {m.id: m for m in LattineSkuMap.query.all()}
    now = datetime.utcnow()
    changed = 0
    for map_id, row in rows.items():
        if request.form.get(f"excluir_{map_id}"):
            db.session.delete(row)
            changed += 1
            continue
        values = (request.form.get(f"sku_{map_id}", row.sku).strip(), request.form.get(f"tipo_{map_id}", row.tipo),
                  request.form.get(f"grupo_{map_id}", row.grupo or "").strip() or None)
        if values[1] not in LattineSkuMap.TIPO_LABELS:
            continue
        if values != (row.sku, row.tipo, row.grupo):
            row.sku, row.tipo, row.grupo = values
            row.updated_at, row.updated_by = now, current_user.username
            changed += 1
    new_name = fat._plain(request.form.get("novo_nome", ""))
    if new_name:
        if any(fat._plain(m.order_name) == new_name for m in rows.values()):
            flash(f"\"{new_name}\" já está no mapa.", "warning")
        else:
            tipo = request.form.get("novo_tipo")
            db.session.add(LattineSkuMap(
                order_name=new_name, sku=request.form.get("novo_sku", "").strip(),
                tipo=tipo if tipo in LattineSkuMap.TIPO_LABELS else LattineSkuMap.TIPO_USUARIO,
                grupo=request.form.get("novo_grupo", "").strip() or None, updated_at=now, updated_by=current_user.username,
            ))
            changed += 1
    db.session.commit()
    flash(f"Mapa de licenças gravado ({changed} alteração(ões)).", "success")
    return redirect(request.form.get("voltar") or url_for("faturamento.index") + "#mapa")


@bp.route("/<competencia>")
@login_required
def detalhe(competencia):
    billing = _billing_or_404(competencia)
    result = fat.calculate(billing)
    return render_template(
        "faturamento_detalhe.html",
        module_id=MODULE_ID,
        billing=billing,
        result=result,
        label=fat.competencia_label(competencia),
        snapshots=M365Snapshot.query.order_by(M365Snapshot.taken_at.desc()).all(),
        secao_labels=LattineBillingItem.SECAO_LABELS,
        tipo_labels=LattineSkuMap.TIPO_LABELS,
        sede=fat.SEDE,
        rules=fat.RULES,
    )


def _open_or_redirect(billing: LattineBilling):
    if billing.is_closed:
        flash("Faturamento fechado: reabra para alterar.", "warning")
        return redirect(url_for("faturamento.detalhe", competencia=billing.competencia))
    return None


@bp.route("/<competencia>/parametros", methods=["POST"])
@login_required
def parametros(competencia):
    billing = _billing_or_404(competencia)
    blocked = _open_or_redirect(billing)
    if blocked:
        return blocked
    snapshot_id = request.form.get("snapshot_id", type=int)
    if snapshot_id and db.session.get(M365Snapshot, snapshot_id):
        billing.snapshot_id = snapshot_id
    billing.nf_numero = (request.form.get("nf_numero") or "").strip()[:30] or None
    valor = (request.form.get("nf_valor") or "").strip()
    try:
        # Aceita 134.423,35 ou 134423.35.
        normalized = valor.replace(".", "").replace(",", ".") if "," in valor else valor
        billing.nf_valor = Decimal(normalized) if valor else None
    except InvalidOperation:
        flash("Valor da NF inválido (ex.: 134.423,35).", "danger")
        return redirect(url_for("faturamento.detalhe", competencia=competencia))
    vencimento = (request.form.get("nf_vencimento") or "").strip()
    billing.nf_vencimento = datetime.strptime(vencimento, "%Y-%m-%d").date() if re.match(r"^\d{4}-\d{2}-\d{2}$", vencimento) else None
    billing.updated_at, billing.updated_by = datetime.utcnow(), current_user.username
    db.session.commit()
    flash("Parâmetros gravados.", "success")
    return redirect(url_for("faturamento.detalhe", competencia=competencia))


def _filial(text: str | None) -> str | None:
    """M.430, m430 ou 430 -> M.430."""
    digits = re.sub(r"\D", "", text or "")
    return f"M.{int(digits):03d}" if digits and int(digits) <= 999 else None


@bp.route("/<competencia>/aglomeracoes", methods=["POST"])
@login_required
def aglomerar(competencia):
    """A filial destino absorve o custo da filial origem nesta competência."""
    billing = _billing_or_404(competencia)
    blocked = _open_or_redirect(billing)
    if blocked:
        return blocked
    target = redirect(url_for("faturamento.detalhe", competencia=competencia))
    origem, destino = _filial(request.form.get("origem")), _filial(request.form.get("destino"))
    if not origem or not destino:
        flash("Informe as duas filiais (ex.: M.430 e M.002).", "danger")
        return target
    destino = fat.SEDE if destino in fat.SEDE_GROUP else destino
    others = [m for m in billing.merges if m.origem != origem]
    if origem == destino:
        flash("A filial não pode absorver a si mesma.", "danger")
    elif origem == fat.SEDE or origem in fat.SEDE_GROUP:
        flash(f"{origem} já soma na sede e não pode ser absorvida por outra filial.", "danger")
    elif any(m.origem == destino or m.destino == origem for m in others):
        flash("Sem aglomeração em cadeia: uma filial absorvida não pode absorver outra.", "danger")
    else:
        row = next((m for m in billing.merges if m.origem == origem), None)
        if row:
            row.destino = destino
        else:
            db.session.add(LattineCostMerge(billing_id=billing.id, origem=origem, destino=destino,
                                            created_by=current_user.username))
        db.session.commit()
        flash(f"{destino} absorve o custo de {origem} em {fat.competencia_label(competencia)}.", "success")
    return target


@bp.route("/<competencia>/aglomeracoes/<int:merge_id>/excluir", methods=["POST"])
@login_required
def aglomeracao_excluir(competencia, merge_id):
    billing = _billing_or_404(competencia)
    blocked = _open_or_redirect(billing)
    if blocked:
        return blocked
    row = next((m for m in billing.merges if m.id == merge_id), None) or abort(404)
    origem = row.origem
    db.session.delete(row)
    db.session.commit()
    flash(f"Aglomeração de {origem} removida.", "success")
    return redirect(url_for("faturamento.detalhe", competencia=competencia))


@bp.route("/<competencia>/fechar", methods=["POST"])
@login_required
def fechar(competencia):
    billing = _billing_or_404(competencia)
    result = fat.calculate(billing)
    if not result.ok:
        flash("Resolva as pendências antes de fechar: " + " ".join(result.errors), "danger")
    else:
        # Antes de mudar a situação: as regras do armazenamento em vigor ficam gravadas na competência.
        billing.storage_rules_json = json.dumps(fat.storage_rules(billing), ensure_ascii=False)
        billing.status = LattineBilling.STATUS_CLOSED
        billing.closed_at, billing.closed_by = datetime.utcnow(), current_user.username
        db.session.commit()
        flash(f"Faturamento de {fat.competencia_label(competencia)} fechado.", "success")
    return redirect(url_for("faturamento.detalhe", competencia=competencia))


@bp.route("/<competencia>/reabrir", methods=["POST"])
@login_required
def reabrir(competencia):
    billing = _billing_or_404(competencia)
    billing.status = LattineBilling.STATUS_OPEN
    billing.storage_rules_json = None  # volta às regras de agora
    billing.updated_at, billing.updated_by = datetime.utcnow(), current_user.username
    db.session.commit()
    flash(f"Faturamento de {fat.competencia_label(competencia)} reaberto para conferência.", "success")
    return redirect(url_for("faturamento.detalhe", competencia=competencia))


@bp.route("/<competencia>/excluir", methods=["POST"])
@login_required
def excluir(competencia):
    billing = _billing_or_404(competencia)
    blocked = _open_or_redirect(billing)
    if blocked:
        return blocked
    db.session.delete(billing)
    db.session.commit()
    flash(f"Faturamento de {fat.competencia_label(competencia)} excluído (os snapshots continuam).", "success")
    return redirect(url_for("faturamento.index"))


def _export(competencia: str, render, mimetype: str, extension: str):
    billing = _billing_or_404(competencia)
    result = fat.calculate(billing)
    if result.snapshot is None or not billing.items:
        flash("Importe o pedido e escolha o snapshot antes de exportar.", "warning")
        return redirect(url_for("faturamento.detalhe", competencia=competencia))
    return Response(render(result), mimetype=mimetype,
                    headers={"Content-Disposition": f"attachment; filename=Rateio_Lattine_{competencia}.{extension}"})


@bp.route("/<competencia>/rateio.xlsx")
@login_required
def exportar(competencia):
    return _export(competencia, fat.export_xlsx,
                   "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", "xlsx")


@bp.route("/<competencia>/rateio.pdf")
@login_required
def exportar_pdf(competencia):
    return _export(competencia, fat.export_pdf, "application/pdf", "pdf")
