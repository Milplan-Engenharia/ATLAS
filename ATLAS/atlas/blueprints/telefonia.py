"""Telefonia > Faturamento — rateio da conta das operadoras entre obras/filiais e sede.

Tela inicial: faturamentos (operadora, conta, competência), "Novo faturamento" (escolha da
operadora e arquivos dela) e as regras de centro de custo. Detalhe: período do rateio,
conferência com a fatura, linhas do Protheus, valores unitários por centro de custo, custos por
linha, rateio, exportação em .xlsx e fechamento. Regras e cálculos em atlas/telefonia.py.
"""
import re
from datetime import datetime
from decimal import Decimal, InvalidOperation

from flask import Blueprint, Response, abort, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required

from atlas import telefonia as tel
from atlas.auth import require_permission
from atlas.extensions import db
from atlas.models import TelecomBilling

bp = Blueprint("telefonia_faturamento", __name__, url_prefix="/telefonia/faturamento")
# Só administradores e quem tem a permissão "Faturamento" no cadastro de usuários.
bp.before_request(require_permission("faturamento"))

MODULE_ID = "telefonia_faturamento"


def _upload(name: str) -> tuple[str, bytes] | None:
    file = request.files.get(name)
    if not file or not file.filename:
        return None
    data = file.read(tel.MAX_UPLOAD + 1)
    if len(data) > tel.MAX_UPLOAD:
        raise tel.TelefoniaError(f"{file.filename}: arquivo maior que 30 MB.")
    return file.filename, data


def _money(text: str | None) -> Decimal | None:
    """"20.501,07", "20501.07" ou "1000" -> Decimal; vazio -> None."""
    text = (text or "").strip().replace("R$", "").strip()
    if not text:
        return None
    if "," in text or re.match(r"^-?\d{1,3}(\.\d{3})+$", text):
        # Formato brasileiro: 1.234,56 ou só milhar (1.000).
        text = text.replace(".", "").replace(",", ".")
    try:
        return Decimal(text).quantize(Decimal("0.01"))
    except InvalidOperation:
        raise tel.TelefoniaError(f"Valor inválido: \"{text}\" (ex.: 1.234,56).") from None


def _unit_value(text: str | None) -> Decimal | None:
    """Valor unitário do rateio: número (não R$), maior que zero — é o divisor do total do centro
    de custo. "1000", "1.000", "12,5" -> Decimal; vazio -> None."""
    text = (text or "").strip()
    if not text:
        return None
    if "," in text or re.match(r"^\d{1,3}(\.\d{3})+$", text):
        text = text.replace(".", "").replace(",", ".")
    try:
        value = Decimal(text).quantize(Decimal("0.01"))
    except InvalidOperation:
        raise tel.TelefoniaError(f"Valor unitário inválido: \"{text}\" (ex.: 1000 ou 12,5).") from None
    if value <= 0:
        raise tel.TelefoniaError(f"Valor unitário deve ser maior que zero (\"{text}\").")
    return value


def _date(text: str | None):
    text = (text or "").strip()
    return datetime.strptime(text, "%Y-%m-%d").date() if re.match(r"^\d{4}-\d{2}-\d{2}$", text) else None


def _billing_or_404(billing_id: int) -> TelecomBilling:
    billing = db.session.get(TelecomBilling, billing_id)
    if billing is None:
        abort(404)
    return billing


def _detail(billing: TelecomBilling, anchor: str = ""):
    return redirect(url_for("telefonia_faturamento.detalhe", billing_id=billing.id) + anchor)


def _open_or_redirect(billing: TelecomBilling):
    if billing.is_closed:
        flash("Faturamento fechado: reabra para alterar.", "warning")
        return _detail(billing)
    return None


@bp.route("/")
@login_required
def index():
    billings = TelecomBilling.query.order_by(TelecomBilling.competencia.desc(), TelecomBilling.operator).all()
    totals = {}
    for b in billings:
        totals[b.id] = db.session.query(db.func.sum(tel.TelecomCharge.value)).filter_by(billing_id=b.id).scalar()
    return render_template(
        "telefonia_faturamento.html",
        module_id=MODULE_ID,
        billings=billings,
        totals=totals,
        config=tel.get_config(),
        operators=TelecomBilling.OPERATORS,
        readers=tel.READERS,
        competencia_label=tel.competencia_label,
    )


@bp.route("/importar", methods=["POST"])
@login_required
def importar():
    operator = request.form.get("operadora", "")
    try:
        upload = _upload("arquivo")
        if upload is None:
            raise tel.TelefoniaError("Escolha o arquivo da conta da operadora.")
        competencia = (request.form.get("competencia") or "").strip() or None
        billing, parsed = tel.import_invoice(
            operator, upload[0], upload[1], current_user.username, competencia,
            _date(request.form.get("periodo_inicio")), _date(request.form.get("periodo_fim")),
            _money(request.form.get("total_fatura")), _date(request.form.get("vencimento")),
        )
    except tel.TelefoniaError as exc:
        db.session.rollback()
        flash(str(exc), "danger")
        return redirect(url_for("telefonia_faturamento.index"))
    flash(f"Conta {billing.operator_label} {billing.account} de {tel.competencia_label(billing.competencia)} importada: "
          f"{parsed.rows:,} lançamento(s)".replace(",", ".")
          + f" em {len({c['line'] for c in parsed.charges if c['line']})} linha(s), total {tel_money(parsed.total)}.", "success")
    if tel.protheus_view_ready() and not tel.TelecomAssignment.query.filter_by(billing_id=billing.id).first():
        try:
            count = tel.load_assignments(billing, current_user.username)
            flash(f"{count} registro(s) de linhas lidos da view do Protheus.", "success")
        except tel.TelefoniaError as exc:
            db.session.rollback()
            flash(str(exc), "warning")
    return _detail(billing)


def tel_money(value) -> str:
    from atlas.faturamento import money

    return money(value)


@bp.route("/regras", methods=["POST"])
@login_required
def regras():
    config = tel.get_config()
    config.sede_group = ", ".join(tel.cost_center_list(request.form.get("sede_group")))[:255]
    config.no_general_share = ", ".join(tel.cost_center_list(request.form.get("no_general_share")))[:255]
    config.updated_at, config.updated_by = datetime.utcnow(), current_user.username
    db.session.commit()
    flash("Regras de centro de custo gravadas. Valem para os faturamentos em conferência.", "success")
    return redirect(request.form.get("voltar") or url_for("telefonia_faturamento.index"))


@bp.route("/<int:billing_id>")
@login_required
def detalhe(billing_id):
    billing = _billing_or_404(billing_id)
    result = tel.calculate(billing)
    return render_template(
        "telefonia_faturamento_detalhe.html",
        module_id=MODULE_ID,
        billing=billing,
        result=result,
        label=tel.competencia_label(billing.competencia),
        categories=tel.CATEGORIES,
        general_categories=tel.GENERAL_CATEGORIES,
        protheus_ready=tel.protheus_view_ready(),
        config=tel.get_config(),
        sede=tel.SEDE,
        assignments=tel.TelecomAssignment.query.filter_by(billing_id=billing.id).count(),
    )


@bp.route("/<int:billing_id>/parametros", methods=["POST"])
@login_required
def parametros(billing_id):
    billing = _billing_or_404(billing_id)
    blocked = _open_or_redirect(billing)
    if blocked:
        return blocked
    try:
        start, end = _date(request.form.get("periodo_inicio")), _date(request.form.get("periodo_fim"))
        if not (start and end):
            raise tel.TelefoniaError("Informe o início e o fim do período do rateio.")
        if start > end:
            raise tel.TelefoniaError("O início do período do rateio é depois do fim.")
        billing.period_start, billing.period_end = start, end
        billing.invoice_total = _money(request.form.get("total_fatura"))
        billing.due_date = _date(request.form.get("vencimento"))
        billing.adjustment = _money(request.form.get("ajuste")) or Decimal("0")
    except tel.TelefoniaError as exc:
        db.session.rollback()
        flash(str(exc), "danger")
        return _detail(billing)
    billing.updated_at, billing.updated_by = datetime.utcnow(), current_user.username
    db.session.commit()
    flash("Parâmetros gravados e rateio recalculado.", "success")
    return _detail(billing)


@bp.route("/<int:billing_id>/protheus", methods=["POST"])
@login_required
def protheus(billing_id):
    billing = _billing_or_404(billing_id)
    blocked = _open_or_redirect(billing)
    if blocked:
        return blocked
    try:
        count = tel.load_assignments(billing, current_user.username, _upload("arquivo"))
    except tel.TelefoniaError as exc:
        db.session.rollback()
        flash(str(exc), "danger")
    else:
        flash(f"{count} registro(s) de linhas da {billing.operator_label} gravados para o rateio.", "success")
    return _detail(billing, "#linhas")


@bp.route("/<int:billing_id>/valores", methods=["POST"])
@login_required
def valores(billing_id):
    billing = _billing_or_404(billing_id)
    blocked = _open_or_redirect(billing)
    if blocked:
        return blocked
    values = {}
    try:
        for key, raw in request.form.items():
            if key.startswith("valor_"):
                values[key[len("valor_"):]] = _unit_value(raw)
    except tel.TelefoniaError as exc:
        flash(str(exc), "danger")
        return _detail(billing, "#rateio")
    tel.save_budgets(billing, values)
    billing.updated_at, billing.updated_by = datetime.utcnow(), current_user.username
    db.session.commit()
    flash("Valores unitários gravados.", "success")
    return _detail(billing, "#rateio")


@bp.route("/<int:billing_id>/fechar", methods=["POST"])
@login_required
def fechar(billing_id):
    billing = _billing_or_404(billing_id)
    result = tel.calculate(billing)
    if not result.ok:
        flash("Resolva as pendências antes de fechar: " + " ".join(result.errors), "danger")
    else:
        billing.status = TelecomBilling.STATUS_CLOSED
        billing.closed_at, billing.closed_by = datetime.utcnow(), current_user.username
        db.session.commit()
        flash("Faturamento fechado.", "success")
    return _detail(billing)


@bp.route("/<int:billing_id>/reabrir", methods=["POST"])
@login_required
def reabrir(billing_id):
    billing = _billing_or_404(billing_id)
    billing.status = TelecomBilling.STATUS_OPEN
    billing.updated_at, billing.updated_by = datetime.utcnow(), current_user.username
    db.session.commit()
    flash("Faturamento reaberto para conferência.", "success")
    return _detail(billing)


@bp.route("/<int:billing_id>/excluir", methods=["POST"])
@login_required
def excluir(billing_id):
    billing = _billing_or_404(billing_id)
    blocked = _open_or_redirect(billing)
    if blocked:
        return blocked
    tel.delete_billing(billing)
    flash("Faturamento excluído.", "success")
    return redirect(url_for("telefonia_faturamento.index"))


@bp.route("/<int:billing_id>/rateio.xlsx")
@login_required
def exportar(billing_id):
    return _export(billing_id, "xlsx")


@bp.route("/<int:billing_id>/rateio.pdf")
@login_required
def exportar_pdf(billing_id):
    return _export(billing_id, "pdf")


def _export(billing_id: int, kind: str):
    billing = _billing_or_404(billing_id)
    result = tel.calculate(billing)
    if not result.lines:
        flash("Importe a conta antes de exportar.", "warning")
        return _detail(billing)
    name = f"Conta_{billing.operator_label.upper()}_{billing.account}_{billing.competencia}.{kind}"
    if kind == "pdf":
        data, mimetype = tel.export_pdf(result), "application/pdf"
    else:
        data, mimetype = tel.export_xlsx(result), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    return Response(data, mimetype=mimetype, headers={"Content-Disposition": f"attachment; filename={name}"})
