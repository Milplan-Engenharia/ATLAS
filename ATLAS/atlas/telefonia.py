"""Telefonia > Faturamento — rateio da conta das operadoras (Vivo e Claro) entre as
obras/filiais e a sede, pelas linhas telefônicas.

Fluxo (substitui as planilhas Conta_Vivo.xlsm e Conta_VIVO_SEDE_<ano>.xlsx):

1. Importação da conta: cada operadora tem um leitor que devolve os lançamentos no formato
   comum (linha, tipo, descrição, duração, quantidade, valor). Vivo: o CSV
   "FAT_<MMAAAA>_<conta>_Detalhado.CSV" (sem cabeçalho, ';', valores com vírgula). Claro: o TXT
   detalhado "<cliente>_<conta>_<AAAA>_<MM>_..." (cabeçalho com período, vencimento e total; tabela
   com ';'). Os lançamentos são guardados somados por linha × tipo × descrição.
2. Linhas no Protheus: view de movimentação das linhas (funcionalidade "Faturamento Telefonia"
   em Configurações > Conexões > Protheus, ou o arquivo da consulta), filtrada pela operadora
   (ZAC_OPERAD: V = Vivo, C = Claro).
   Para o período do rateio (escolhido pelo analista) cada linha da conta fica com:
   - a filial de quem está com ela no fim do período (ZZ4_DTINI até o fim e ZZ4_DTFIM em branco
     ou depois dele; mais de um: o início mais recente) — também quando trocou de usuário no período;
   - senão, a de quem a devolveu dentro do período (ZZ4_DTFIM entre o início e o fim);
   - senão, sede (M.002): "DISPONIVEL" se teve uso que terminou antes do período, "SEM USO"
     se só tem registros sem colaborador, "Não encontrada" se não está na view.
3. Custos por linha nas colunas da planilha: Assinatura, SMS, Outros, Interurbano (minutos e
   valor); ligações locais e dados aparecem à parte (na conta da Vivo vêm zerados, dentro da
   franquia). Compra de aparelho (PARC/PARD), multa de cancelamento (CANC), lançamentos da conta
   sem linha (Claro) e o ajuste manual são
   custos "GERAL": divididos pelos centros de custo pelo número de linhas, exceto os da regra
   "fora dos custos gerais" (sede e M.902, como na planilha).
4. Rateio por centro de custo (os da regra "somados à sede" entram na sede), média por linha,
   participação, valor unitário (número informado pelo analista, não um valor em R$) e o consumo
   do valor unitário = total do centro de custo ÷ valor unitário.
"""
import csv
import io
import re
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal

from atlas.extensions import db
from atlas.models import TelecomAssignment, TelecomBilling, TelecomBudget, TelecomCharge, TelecomConfig

SEDE = "M.002"
PROTHEUS_FEATURE = "telefonia"
MAX_UPLOAD = 30 * 1024 * 1024
MESES = ("Janeiro", "Fevereiro", "Março", "Abril", "Maio", "Junho", "Julho", "Agosto", "Setembro", "Outubro",
         "Novembro", "Dezembro")

# Categorias de custo (ordem das colunas). As "gerais" não ficam na linha: vão para o rateio geral.
CATEGORIES = {
    "assinatura": "Assinatura",
    "sms": "SMS",
    "outros": "Outros",
    "local": "Ligações locais",
    "interurbano": "Interurbano",
    "dados": "Dados",
    "aparelho": "Compra de aparelho e outros",
    "cancelamento": "Multa de cancelamento",
}
GENERAL_CATEGORIES = ("aparelho", "cancelamento")

# Tipo do lançamento da Vivo -> categoria (o resto vai para "outros": ADL, SEE, SER, ROI...). SAF são os
# serviços do plano cobrados à parte da assinatura (gestão, Skeelo...): ficam em Assinatura, como na planilha.
VIVO_KINDS = {
    "ASS": "assinatura", "SAF": "assinatura", "INT": "assinatura", "DSS": "assinatura", "DSV": "assinatura",
    "MSN": "sms", "SMS": "sms",
    "VC1": "local",
    "VC2": "interurbano", "VC3": "interurbano",
    "DDS": "dados", "DDF": "dados",
    "PARC": "aparelho", "PARD": "aparelho",
    "CANC": "cancelamento",
}

# Tipo gravado para a Claro (o TXT não tem código: sai da Sub-Seção e da Seção) -> categoria. Mensalidades
# (plano, gestão e autosserviço) e franquias ficam em Assinatura, como as da Vivo.
CLARO_KINDS = {
    "MENS": "assinatura", "FRAN": "assinatura",
    "SMS": "sms",
    "LOC": "local",
    "INT": "interurbano",
    "DADOS": "dados",
    "PARC": "aparelho",
    "CANC": "cancelamento",
}


class TelefoniaError(Exception):
    pass


def category_of(operator: str, kind: str) -> str:
    kind = (kind or "").upper()
    if operator == "vivo":
        if kind.startswith("GER"):
            return "assinatura"
        return VIVO_KINDS.get(kind, "outros")
    if operator == "claro":
        return CLARO_KINDS.get(kind, "outros")
    return "outros"


def get_config() -> TelecomConfig:
    config = db.session.get(TelecomConfig, 1)
    if config is None:
        config = TelecomConfig(id=1)
        db.session.add(config)
        db.session.commit()
    return config


def cost_center_list(text: str | None) -> list[str]:
    """"M.017, 18; M.019" -> ["M.017", "M.018", "M.019"]."""
    result = []
    for part in re.split(r"[,;\s]+", text or ""):
        code = cost_center(part)
        if code and code not in result:
            result.append(code)
    return result


def cost_center(value: str | None) -> str:
    """Filial do Protheus (0440, 440, M.440) no formato do ATLAS (M.440); vazio se não for código."""
    digits = re.sub(r"\D", "", value or "")
    return f"M.{int(digits):03d}" if digits else ""


def normalize_line(value) -> str:
    """Número da linha só com dígitos, sem o 55 do país (DDD + número)."""
    if isinstance(value, float):
        value = f"{value:.0f}"
    digits = re.sub(r"\D", "", str(value or ""))
    if len(digits) > 11 and digits.startswith("55"):
        digits = digits[2:]
    return digits


def competencia_label(competencia: str) -> str:
    year, month = competencia.split("-")
    return f"{MESES[int(month) - 1]}/{year}"


def add_months(d: date, months: int) -> date:
    total = d.year * 12 + d.month - 1 + months
    year, month = divmod(total, 12)
    month += 1
    import calendar

    return date(year, month, min(d.day, calendar.monthrange(year, month)[1]))


def _decode(data: bytes) -> str:
    for encoding in ("utf-8-sig", "cp1252"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise TelefoniaError("Arquivo com codificação desconhecida.")


def _number(text: str) -> float:
    text = (text or "").strip()
    if not text:
        return 0.0
    if "," in text:
        text = text.replace(".", "").replace(",", ".")
    try:
        return float(text)
    except ValueError:
        return 0.0


def _seconds(text: str) -> int:
    """Duração da Vivo ("2m30s", "1h02m03s") ou da Claro ("00:01:24") em segundos."""
    match = re.match(r"^\s*(\d+):(\d{2}):(\d{2})\s*$", text or "")
    if match:
        return int(match.group(1)) * 3600 + int(match.group(2)) * 60 + int(match.group(3))
    total = 0
    for amount, unit in re.findall(r"(\d+)\s*([hms])", (text or "").lower()):
        total += int(amount) * {"h": 3600, "m": 60, "s": 1}[unit]
    return total


# --- leitura da conta (por operadora) -----------------------------------------------------------


@dataclass
class ParsedInvoice:
    account: str = ""
    competencia: str | None = None
    invoice_start: date | None = None
    invoice_end: date | None = None
    invoice_total: Decimal | None = None  # quando o arquivo traz (Claro); a Vivo vem do PDF, digitado
    due_date: date | None = None
    charges: list[dict] = field(default_factory=list)  # somados por linha × tipo × descrição
    rows: int = 0

    @property
    def total(self) -> float:
        return round(sum(c["value"] for c in self.charges), 2)


def read_vivo_csv(filename: str, data: bytes) -> ParsedInvoice:
    """CSV detalhado da Vivo (FAT_<MMAAAA>_<conta>_Detalhado.CSV): sem cabeçalho, ';'.

    Colunas: (vazio), linha, data, hora, descrição, tipo, código, destino, duração, quantidade, valor.
    Lançamentos sem linha (ex.: "DESCONTOS E PROMOÇÕES VIVO" no início do arquivo) são da conta: ficam
    com a linha vazia e entram nos custos gerais. "Parcela do Aparelho" vem com o tipo DDS, mas é
    compra de aparelho (PARC).
    """
    if len(data) > MAX_UPLOAD:
        raise TelefoniaError("Arquivo maior que 30 MB.")
    result = ParsedInvoice()
    match = re.search(r"FAT_(\d{2})(\d{4})_(\d+)", filename, re.I)
    if match:
        result.competencia = f"{match.group(2)}-{match.group(1)}"
        result.account = match.group(3)
    sums: dict[tuple, dict] = {}
    first_subscription = None
    for row in csv.reader(io.StringIO(_decode(data)), delimiter=";"):
        if len(row) < 11 or not (normalize_line(row[1]) or _number(row[10])):
            continue
        line, kind = normalize_line(row[1]), row[5].strip().upper()
        description = " ".join(row[4].split())
        if description.lower().startswith("parcela do aparelho"):
            kind = "PARC"
        result.rows += 1
        if kind == "ASS" and row[2].strip():
            try:
                when = datetime.strptime(row[2].strip(), "%d/%m/%Y").date()
                first_subscription = min(first_subscription or when, when)
            except ValueError:
                pass
        key = (line, kind, description)
        item = sums.setdefault(key, {"line": line, "kind": kind, "description": description[:255],
                                     "count": 0, "seconds": 0, "quantity": 0.0, "value": 0.0})
        item["count"] += 1
        item["seconds"] += _seconds(row[8])
        item["quantity"] += _number(row[9])
        item["value"] += _number(row[10])
    if not sums:
        raise TelefoniaError("Nenhum lançamento reconhecido: envie o CSV detalhado da Vivo (FAT_..._Detalhado.CSV).")
    for item in sums.values():
        item["value"] = round(item["value"], 2)
    result.charges = list(sums.values())
    if first_subscription:
        # Assinaturas cobradas a partir do primeiro dia do período (ex.: 06/09 a 05/10).
        result.invoice_start = first_subscription
        result.invoice_end = add_months(first_subscription, 1) - timedelta(days=1)
    return result


def _claro_kind(subsection: str, section: str, line: str) -> str:
    """Tipo do lançamento da Claro pela Sub-Seção (agrupamento da conta) e pela Seção (descrição)."""
    sub, sec = subsection.lower(), section.lower()
    if "multa" in sec or "cancelamento" in sec:
        return "CANC"
    if "parcelamento" in sec or "aparelho" in sec or not line:
        # Lançamento da conta, sem linha: vai para os custos gerais.
        return "PARC"
    if sub.startswith("mensalidades"):
        return "MENS"
    if sub.startswith("franquias"):
        return "FRAN"
    if sub.startswith("ligações locais") or sub.startswith("ligacoes locais"):
        return "LOC"
    if sub.startswith("interurbanas"):
        return "INT"
    if sub.startswith("serviços") or sub.startswith("servicos"):
        if "internet" in sec or "(mb)" in sec:
            return "DADOS"
        if "torpedo" in sec or "sms" in sec:
            return "SMS"
        return "SERV"
    return "OUTR"


def read_claro_txt(filename: str, data: bytes) -> ParsedInvoice:
    """Conta detalhada da Claro (<cliente>_<conta>_<AAAA>_<MM>_<dia>_<n>.txt, do Minha Claro Empresas).

    Cabeçalho com "Período de Referência", "Data de Vencimento", "Valor" (total a pagar) e
    "Identificação para débito automático" (nº da conta); depois a tabela com ';' a partir da linha
    "Tel;Seção;...": linha, seção (descrição), data, hora, ..., duração/quantidade, tarifa, valor,
    valor cobrado, ..., sub-seção. Vale o "Valor Cobrado". Lançamentos sem linha (parcelamento de
    aparelho) são da conta: entram nos custos gerais.
    """
    if len(data) > MAX_UPLOAD:
        raise TelefoniaError("Arquivo maior que 30 MB.")
    result = ParsedInvoice()
    text = _decode(data)
    lines = text.splitlines()
    header_at = next((i for i, l in enumerate(lines) if l.lower().startswith("tel;")), None)
    if header_at is None:
        raise TelefoniaError("Cabeçalho \"Tel;Seção;...\" não encontrado: envie o TXT detalhado da conta da Claro.")
    head = "\n".join(lines[:header_at])
    if m := re.search(r"Refer\w*ncia:\s*(\d{2}/\d{2}/\d{4})\s*a\s*(\d{2}/\d{2}/\d{4})", head):
        result.invoice_start = datetime.strptime(m.group(1), "%d/%m/%Y").date()
        result.invoice_end = datetime.strptime(m.group(2), "%d/%m/%Y").date()
    if m := re.search(r"Vencimento:\s*(\d{2}/\d{2}/\d{4})", head):
        result.due_date = datetime.strptime(m.group(1), "%d/%m/%Y").date()
    if m := re.search(r"^Valor:\s*R\$\s*([\d.,]+)", head, re.M):
        result.invoice_total = Decimal(str(_number(m.group(1)))).quantize(Decimal("0.01"))
    if m := re.search(r"bito autom\w*tico:\s*(\d+)", head):
        result.account = m.group(1)
    name = re.search(r"(?:^|[\\/_])(\d+)_(\d+)_(\d{4})_(\d{2})_\d+", filename)
    if name:
        result.account = result.account or name.group(2)
        result.competencia = f"{name.group(3)}-{name.group(4)}"
    elif result.invoice_end:
        # Competência da nota fiscal = mês do fim do período (24/09 a 23/10 -> 10/2026).
        result.competencia = f"{result.invoice_end:%Y-%m}"

    columns = [c.strip().lower() for c in lines[header_at].split(";")]

    def col(*names: str) -> int:
        for n in names:
            if n in columns:
                return columns.index(n)
        raise TelefoniaError(f"Coluna \"{names[0]}\" não encontrada no TXT da Claro.")

    i_tel, i_sec, i_dur = col("tel"), col("seção", "secao"), col("duração/quantidade", "duracao/quantidade")
    i_val, i_sub = col("valor cobrado"), col("sub-seção", "sub-secao")
    sums: dict[tuple, dict] = {}
    for row in csv.reader(io.StringIO("\n".join(lines[header_at + 1:])), delimiter=";"):
        if len(row) <= max(i_tel, i_sec, i_dur, i_val, i_sub) or not any(c.strip() for c in row):
            continue
        line = normalize_line(row[i_tel])
        # "Plano Claro Max 2.0 : 24/09/2026 a 23/10/2026" -> "Plano Claro Max 2.0".
        description = " ".join(re.sub(r"\s*:\s*\d{2}/\d{2}/\d{4}\s*a\s*\d{2}/\d{2}/\d{4}\s*$", "", row[i_sec]).split())
        kind = _claro_kind(row[i_sub].strip(), description, line)
        result.rows += 1
        key = (line, kind, description)
        item = sums.setdefault(key, {"line": line, "kind": kind, "description": description[:255],
                                     "count": 0, "seconds": 0, "quantity": 0.0, "value": 0.0})
        item["count"] += 1
        amount = row[i_dur].strip()
        if ":" in amount:
            item["seconds"] += _seconds(amount)
        else:
            item["quantity"] += _number(amount)
        item["value"] += _number(row[i_val])
    if not sums:
        raise TelefoniaError("Nenhum lançamento reconhecido no TXT da Claro.")
    for item in sums.values():
        item["value"] = round(item["value"], 2)
    result.charges = list(sums.values())
    return result


READERS = {"vivo": read_vivo_csv, "claro": read_claro_txt}


def import_invoice(operator: str, filename: str, data: bytes, username: str, competencia: str | None = None,
                   period_start: date | None = None, period_end: date | None = None,
                   invoice_total: Decimal | None = None, due_date: date | None = None) -> tuple[TelecomBilling, ParsedInvoice]:
    """Grava a conta da operadora como faturamento da competência (substitui os lançamentos de um
    faturamento em conferência). O período do rateio vem do analista; sem ele, o da fatura."""
    if operator not in READERS:
        raise TelefoniaError("Operadora ainda não disponível.")
    parsed = READERS[operator](filename, data)
    competencia = competencia or parsed.competencia
    if not competencia or not re.match(r"^\d{4}-(0[1-9]|1[0-2])$", competencia):
        raise TelefoniaError("Não foi possível descobrir o mês da conta pelo nome do arquivo: informe a competência.")
    billing = TelecomBilling.query.filter_by(operator=operator, account=parsed.account, competencia=competencia).first()
    if billing and billing.is_closed:
        raise TelefoniaError(f"O faturamento de {competencia_label(competencia)} está fechado: reabra antes de reimportar.")
    if billing is None:
        billing = TelecomBilling(operator=operator, account=parsed.account, competencia=competencia)
        db.session.add(billing)
        db.session.flush()
        _copy_budgets_from_previous(billing)
    TelecomCharge.query.filter_by(billing_id=billing.id).delete()
    db.session.bulk_insert_mappings(TelecomCharge, [{**c, "billing_id": billing.id} for c in parsed.charges])
    billing.invoice_start, billing.invoice_end = parsed.invoice_start, parsed.invoice_end
    billing.period_start = period_start or billing.period_start or parsed.invoice_start
    billing.period_end = period_end or billing.period_end or parsed.invoice_end
    # Total a pagar e vencimento: o informado pelo analista; senão, o do arquivo (Claro).
    if invoice_total is not None or parsed.invoice_total is not None:
        billing.invoice_total = invoice_total if invoice_total is not None else parsed.invoice_total
    if due_date is not None or parsed.due_date is not None:
        billing.due_date = due_date or parsed.due_date
    billing.file_name = filename[:255]
    billing.imported_at = billing.updated_at = datetime.utcnow()
    billing.imported_by = billing.updated_by = username
    db.session.commit()
    return billing, parsed


def previous_billing(billing: TelecomBilling) -> TelecomBilling | None:
    return (TelecomBilling.query.filter(TelecomBilling.operator == billing.operator,
                                        TelecomBilling.account == billing.account,
                                        TelecomBilling.competencia < billing.competencia)
            .order_by(TelecomBilling.competencia.desc()).first())


def _copy_budgets_from_previous(billing: TelecomBilling) -> None:
    """Valores unitários do faturamento anterior como ponto de partida."""
    prev = previous_billing(billing)
    if prev is None:
        return
    for b in TelecomBudget.query.filter_by(billing_id=prev.id).all():
        db.session.add(TelecomBudget(billing_id=billing.id, cost_center=b.cost_center, value=b.value))


def delete_billing(billing: TelecomBilling) -> None:
    for model in (TelecomCharge, TelecomAssignment, TelecomBudget):
        model.query.filter_by(billing_id=billing.id).delete()
    db.session.delete(billing)
    db.session.commit()


# --- linhas no Protheus -------------------------------------------------------------------------


def _date(value) -> date | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, (int, float)):
        value = f"{value:.0f}"
    text = str(value).strip()
    if not text or set(text) <= {"0", " ", "/", "-"}:
        return None
    for fmt in ("%Y%m%d", "%d/%m/%Y", "%Y-%m-%d", "%Y-%m-%d %H:%M:%S", "%d/%m/%Y %H:%M:%S"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


def _text(value, size: int) -> str | None:
    if value is None:
        return None
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    text = " ".join(str(value).split())
    return text[:size] or None


OPERATOR_CODES = {"vivo": "V", "claro": "C"}


def assignments_from_rows(rows: list[dict], operator: str) -> list[dict]:
    """Registros da view de movimentação das linhas, só da operadora (ZAC_OPERAD)."""
    code = OPERATOR_CODES.get(operator)
    result = []
    for raw in rows:
        row = {str(k or "").strip().upper(): v for k, v in raw.items()}
        if "ZAC_NUMERO" not in row:
            raise TelefoniaError("A consulta das linhas não tem a coluna ZAC_NUMERO.")
        line = normalize_line(row.get("ZAC_NUMERO"))
        if not line:
            continue
        operad = str(row.get("ZAC_OPERAD") or "").strip().upper()
        if code and operad and operad != code:
            continue
        result.append({
            "line": line,
            "filial": _text(row.get("RA_FILIAL"), 10),
            "matricula": _text(row.get("RA_MAT"), 20),
            "nome": _text(row.get("RA_NOME"), 120),
            "start": _date(row.get("ZZ4_DTINI")),
            "end": _date(row.get("ZZ4_DTFIM")),
            "line_status": _text(row.get("ZAC_STATUS"), 5),
            "device": _text(row.get("ZZ4_DESCPT"), 200),
        })
    return result


def read_assignments_file(filename: str, data: bytes) -> list[dict]:
    """Arquivo da consulta da view (.xlsx ou .csv com ';' ou ',')."""
    if filename.lower().endswith(".xlsx"):
        from openpyxl import load_workbook

        wb = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
        rows = list(wb.worksheets[0].iter_rows(values_only=True))
        wb.close()
        if not rows:
            return []
        header = [str(h or "").strip() for h in rows[0]]
        return [dict(zip(header, r)) for r in rows[1:]]
    text = _decode(data)
    sample = text[:4096]
    return list(csv.DictReader(io.StringIO(text), delimiter=";" if sample.count(";") >= sample.count(",") else ","))


def read_assignments_view() -> list[dict]:
    from atlas import protheus  # pymssql só é carregado quando o Protheus é usado

    view = protheus.get_views().get(PROTHEUS_FEATURE)
    if view is None or not (view.view_name or view.custom_sql):
        raise TelefoniaError("Informe a view de movimentação das linhas em Configurações > Conexões > Protheus "
                             "(funcionalidade \"Faturamento Telefonia\") ou importe o arquivo da consulta.")
    try:
        query = protheus.build_query(view.view_name or "", view.custom_sql)
        conn = protheus.connect()
    except protheus.ProtheusError as exc:
        raise TelefoniaError(f"Protheus: {exc}") from exc
    try:
        cursor = conn.cursor()
        cursor.execute(query)
        columns = [col[0] or "" for col in cursor.description or []]
        rows = [dict(zip(columns, row)) for row in cursor.fetchall()]
    except Exception as exc:
        raise TelefoniaError(f"Protheus: erro na consulta: {protheus._db_message(exc)}") from exc
    finally:
        try:
            conn.rollback()
        finally:
            conn.close()
    return rows


def protheus_view_ready() -> bool:
    from atlas import protheus

    view = protheus.get_views().get(PROTHEUS_FEATURE)
    return bool(view and (view.view_name or view.custom_sql) and protheus.get_credential().is_configured())


def load_assignments(billing: TelecomBilling, username: str, upload: tuple[str, bytes] | None = None) -> int:
    """Grava no faturamento as linhas da operadora lidas da view (ou do arquivo). Faz commit."""
    rows = read_assignments_file(*upload) if upload else read_assignments_view()
    items = assignments_from_rows(rows, billing.operator)
    if not items:
        raise TelefoniaError(f"Nenhuma linha da {billing.operator_label} na consulta do Protheus.")
    TelecomAssignment.query.filter_by(billing_id=billing.id).delete()
    db.session.bulk_insert_mappings(TelecomAssignment, [{**a, "billing_id": billing.id} for a in items])
    billing.protheus_source = upload[0][:255] if upload else "view"
    billing.protheus_loaded_at = billing.updated_at = datetime.utcnow()
    billing.protheus_loaded_by = billing.updated_by = username
    db.session.commit()
    return len(items)


@dataclass
class LineOwner:
    cost_center: str
    responsible: str
    rule: str
    matricula: str = ""
    assignment: TelecomAssignment | None = None


def resolve_line(records: list[TelecomAssignment], start: date, end: date) -> LineOwner:
    """Quem paga a linha no período [start, end] (regras na docstring do módulo)."""
    if not records:
        return LineOwner(SEDE, "NÃO ENCONTRADA", "Não encontrada no Protheus")
    used = [a for a in records if a.start and a.start <= end and (a.end is None or a.end >= start)]
    returned = [a for a in used if a.end and start <= a.end <= end]
    active = [a for a in used if a.end is None or a.end > end]
    chosen, rule = None, ""
    if active:
        # Trocou de usuário no período: paga quem está com a linha no fim dele.
        chosen = max(active, key=lambda a: a.start)
        rule = "Em uso" if chosen.start < start else f"Em uso desde {chosen.start:%d/%m/%Y}"
        if returned:
            other = max(returned, key=lambda a: a.end)
            rule += (f"; antes com {(other.nome or '').title()} ({cost_center(other.filial) or SEDE}),"
                     f" devolvida em {other.end:%d/%m/%Y}")
    elif returned:
        chosen = max(returned, key=lambda a: a.end)
        rule = f"Devolvida no período ({chosen.end:%d/%m/%Y})"
    if chosen is not None:
        cc = cost_center(chosen.filial)
        if not cc:
            return LineOwner(SEDE, (chosen.nome or "").strip(), rule + " — sem filial: sede", chosen.matricula or "", chosen)
        return LineOwner(cc, (chosen.nome or "").strip(), rule, chosen.matricula or "", chosen)
    if any(a.start for a in records):
        last = max((a for a in records if a.start), key=lambda a: a.end or a.start)
        if last.start > end:
            return LineOwner(SEDE, "DISPONIVEL", f"Uso só a partir de {last.start:%d/%m/%Y}: disponível no período")
        return LineOwner(SEDE, "DISPONIVEL", "Disponível (uso terminou antes do período)")
    return LineOwner(SEDE, "SEM USO", "Sem colaborador no Protheus (nunca usada)")


# --- cálculo ------------------------------------------------------------------------------------


@dataclass
class LineCost:
    line: str
    owner: LineOwner
    values: dict = field(default_factory=lambda: defaultdict(float))
    seconds_interurbano: int = 0
    previous: float | None = None
    rank: int = 0
    previous_rank: int | None = None

    @property
    def total(self) -> float:
        return round(sum(v for k, v in self.values.items() if k not in GENERAL_CATEGORIES), 2)

    @property
    def variation(self) -> float | None:
        if self.previous is None or not self.total:
            return None
        return 1 - self.previous / self.total


@dataclass
class CostCenterShare:
    code: str
    members: list[str] = field(default_factory=list)
    lines: int = 0
    lines_total: float = 0.0
    general: float = 0.0
    rounding: float = 0.0
    budget: float | None = None

    @property
    def label(self) -> str:
        return f"{self.code} (Sede)" if self.code == SEDE else self.code

    @property
    def total(self) -> float:
        return round(self.lines_total + self.general + self.rounding, 2)

    @property
    def average(self) -> float:
        return self.total / self.lines if self.lines else 0.0

    @property
    def consumption(self) -> float | None:
        """Total do centro de custo ÷ valor unitário, com até 6 casas decimais."""
        return round(self.total / self.budget, 6) if self.budget else None


@dataclass
class Result:
    billing: TelecomBilling
    lines: list[LineCost] = field(default_factory=list)
    centers: list[CostCenterShare] = field(default_factory=list)
    general: dict = field(default_factory=dict)  # categoria geral -> valor (+ "ajuste")
    charges_total: float = 0.0
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    rules: dict = field(default_factory=dict)
    unbilled_lines: list[str] = field(default_factory=list)  # na view (em uso), fora da conta

    @property
    def general_total(self) -> float:
        return round(sum(self.general.values()), 2)

    @property
    def total(self) -> float:
        return round(self.charges_total + float(self.billing.adjustment or 0), 2)

    @property
    def invoice_difference(self) -> float | None:
        if self.billing.invoice_total is None:
            return None
        return round(float(self.billing.invoice_total) - self.total, 2)

    @property
    def ok(self) -> bool:
        return not self.errors

    def category_total(self, key: str) -> float:
        return round(sum(line.values.get(key, 0.0) for line in self.lines), 2)


def _line_costs(billing: TelecomBilling) -> dict[str, LineCost]:
    lines: dict[str, LineCost] = {}
    for c in TelecomCharge.query.filter_by(billing_id=billing.id).all():
        cost = lines.setdefault(c.line, LineCost(c.line, None))
        category = category_of(billing.operator, c.kind)
        cost.values[category] += float(c.value or 0)
        if category == "interurbano":
            cost.seconds_interurbano += c.seconds or 0
    return lines


def calculate(billing: TelecomBilling) -> Result:
    result = Result(billing=billing)
    config = get_config()
    sede_group = set(cost_center_list(config.sede_group))
    no_general = set(cost_center_list(config.no_general_share)) | {SEDE}

    lines = _line_costs(billing)
    # Lançamentos da conta sem linha (Claro: parcelamento de aparelho; Vivo: descontos e promoções)
    # só entram nos custos gerais.
    account_charges = lines.pop("", None)
    if not lines:
        result.errors.append("Importe a conta da operadora.")
        return result
    start, end = billing.period_start, billing.period_end
    if not (start and end):
        result.errors.append("Informe o período do rateio.")
        start = end = date.today()
    elif start > end:
        result.errors.append("O início do período do rateio é depois do fim.")

    records: dict[str, list] = defaultdict(list)
    for a in TelecomAssignment.query.filter_by(billing_id=billing.id).all():
        records[a.line].append(a)
    if not records:
        result.errors.append("Busque as linhas no Protheus (view de movimentação das linhas) para o período do rateio.")

    # Faturamento anterior (Total anterior e colocação anterior).
    prev = previous_billing(billing)
    prev_totals = {}
    if prev:
        prev_totals = {k: v.total for k, v in _line_costs(prev).items() if k}
    # Colocação anterior com o mesmo critério da atual: maior custo primeiro, empate pelo número da linha.
    prev_rank = {line: i for i, (line, _) in enumerate(sorted(prev_totals.items(), key=lambda kv: (-kv[1], kv[0])), start=1)}

    rules = defaultdict(int)
    for line, cost in lines.items():
        cost.owner = resolve_line(records.get(line, []), start, end)
        rules[cost.owner.rule.split(" (")[0].split(";")[0].split(" desde")[0].split(":")[0]] += 1
        cost.previous = prev_totals.get(line)
        cost.previous_rank = prev_rank.get(line)
        for key in GENERAL_CATEGORIES:
            if cost.values.get(key):
                result.general[key] = result.general.get(key, 0.0) + cost.values[key]
    result.rules = dict(sorted(rules.items(), key=lambda kv: -kv[1]))
    result.lines = sorted(lines.values(), key=lambda c: (-c.total, c.line))
    for i, cost in enumerate(result.lines, start=1):
        cost.rank = i
    result.charges_total = round(sum(sum(c.values.values()) for c in result.lines), 2)
    if account_charges:
        for key, value in account_charges.values.items():
            # Lançamentos da conta são custos gerais: o que não é multa vai para "aparelho e outros".
            key = key if key in GENERAL_CATEGORIES else "aparelho"
            result.general[key] = result.general.get(key, 0.0) + value
        result.charges_total = round(result.charges_total + sum(account_charges.values.values()), 2)
    if billing.adjustment:
        result.general["ajuste"] = float(billing.adjustment)
    result.general = {k: round(v, 2) for k, v in result.general.items()}
    in_use = {a.line for recs in records.values() for a in recs if a.start and a.start <= end and (a.end is None or a.end >= start)}
    result.unbilled_lines = sorted(in_use - set(lines))

    # Rateio por centro de custo.
    centers: dict[str, CostCenterShare] = {}

    def group_of(cc: str) -> str:
        return SEDE if cc in sede_group else cc

    for cost in result.lines:
        code = group_of(cost.owner.cost_center)
        share = centers.setdefault(code, CostCenterShare(code))
        if cost.owner.cost_center not in share.members:
            share.members.append(cost.owner.cost_center)
        share.lines += 1
        share.lines_total += cost.total
    centers.setdefault(SEDE, CostCenterShare(SEDE, [SEDE]))
    general = result.general_total
    participants = [c for c in centers.values() if c.code not in no_general and c.lines]
    total_lines = sum(c.lines for c in participants)
    if general:
        if total_lines:
            for c in participants:
                c.general = general * c.lines / total_lines
        else:
            centers[SEDE].general = general
            result.warnings.append("Nenhum centro de custo recebe custos gerais: o valor ficou com a sede.")
    budgets = {b.cost_center: float(b.value) for b in TelecomBudget.query.filter_by(billing_id=billing.id).all()}
    for c in centers.values():
        c.budget = budgets.get(c.code)
    rounded = sum(round(c.lines_total + c.general, 2) for c in centers.values())
    centers[SEDE].rounding = round(result.total - rounded, 2)
    result.centers = sorted(centers.values(), key=lambda c: (c.code == SEDE, c.code))

    if result.invoice_difference:
        result.warnings.append(f"O total da fatura difere do total importado em R$ {result.invoice_difference:,.2f}.")
    if billing.invoice_total is None:
        result.warnings.append("Informe o total a pagar da fatura para conferir com os lançamentos.")
    missing = [c.code for c in result.centers if c.budget is None and c.lines]
    if missing:
        result.warnings.append("Sem valor unitário: " + ", ".join(missing) + ".")
    if result.unbilled_lines:
        result.warnings.append(f"{len(result.unbilled_lines)} linha(s) em uso no Protheus não vieram na conta.")
    return result


def save_budgets(billing: TelecomBilling, values: dict[str, Decimal | None]) -> None:
    current = {b.cost_center: b for b in TelecomBudget.query.filter_by(billing_id=billing.id).all()}
    for code, value in values.items():
        row = current.get(code)
        if value is None:
            if row:
                db.session.delete(row)
        elif row:
            row.value = value
        else:
            db.session.add(TelecomBudget(billing_id=billing.id, cost_center=code, value=value))


# --- exportação ---------------------------------------------------------------------------------


def export_xlsx(result: Result) -> bytes:
    """Planilha do rateio (base: Conta_VIVO_SEDE), numa aba só: custos por linha do maior para o menor
    custo — "Coloc. atual" (K) é essa colocação e "Coloc. ant." (L) a da linha no faturamento
    anterior —, custos gerais, total da conta e o rateio por centro de custo."""
    from openpyxl import Workbook
    from openpyxl.formatting.rule import CellIsRule
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.worksheet.properties import PageSetupProperties

    billing = result.billing
    money = '"R$" #,##0.00;-"R$" #,##0.00;"-"'
    minutes = '#,##0.0;-#,##0.0;"-"'
    variation = "+0.0%;-0.0%;0.0%"
    phone = "[>9999999999](00) 00000-0000;(00) 0000-0000"
    navy, band, total_color, line_color = "1F3864", "F3F6FA", "D9E1F2", "D0D7E2"
    font = Font(name="Calibri", size=10)
    bold = Font(name="Calibri", size=10, bold=True)
    head_font = Font(name="Calibri", size=10, bold=True, color="FFFFFF")
    head_fill = PatternFill("solid", fgColor=navy)
    band_fill = PatternFill("solid", fgColor=band)
    total_fill = PatternFill("solid", fgColor=total_color)
    thin = Side(style="thin", color=line_color)
    thick = Side(style="medium", color=navy)
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    total_border = Border(left=thin, right=thin, top=thick, bottom=thick)
    center = Alignment(horizontal="center", vertical="center", wrap_text=True)
    left = Alignment(horizontal="left", vertical="center")

    usage = billing.invoice_start or datetime.strptime(billing.competencia + "-01", "%Y-%m-%d").date()
    prev_month = add_months(usage.replace(day=1), -1)
    wb = Workbook()
    ws = wb.active
    ws.title = f"Rateio {usage:%m-%Y}"
    ws.sheet_view.showGridLines = False

    def put(row, col, value, fnt=font, fmt=None, fill=None, align=None, brd=border):
        cell = ws.cell(row, col, value)
        cell.font = fnt
        if fmt:
            cell.number_format = fmt
        if fill:
            cell.fill = fill
        # Valores das tabelas centralizados; textos (responsável, rótulos) passam left.
        cell.alignment = align or center
        if brd:
            cell.border = brd
        return cell

    def merge(row, c1, c2, fill=None, brd=border):
        """Mescla repetindo fundo e borda nas células escondidas (senão somem no Excel)."""
        for c in range(c1 + 1, c2 + 1):
            put(row, c, None, fill=fill, brd=brd)
        ws.merge_cells(start_row=row, start_column=c1, end_row=row, end_column=c2)

    # Cabeçalho do documento
    ws.cell(1, 1, f"Conta {billing.operator_label} · {billing.account}").font = Font(name="Calibri", size=16, bold=True, color=navy)
    ws.row_dimensions[1].height = 26
    subtitle = f"Competência {MESES[usage.month - 1].lower()}/{usage.year}"
    if billing.period_start and billing.period_end:
        subtitle += f" · Rateio de {billing.period_start:%d/%m/%Y} a {billing.period_end:%d/%m/%Y}"
    subtitle += f" · {len(result.lines)} linhas"
    ws.cell(2, 1, subtitle).font = Font(name="Calibri", size=10, color="595959")

    # Custos por linha — sempre do maior para o menor custo: result.lines já vem nessa ordem e
    # cost.rank é a posição nela.
    head_row = 4
    headers = ["Telefone", "Responsável", "C/Custo", "Assinatura", "SMS", "Outros", "Interurbano\n(min)",
               "Interurbano\n(R$)", f"Total\n{MESES[usage.month - 1]}", f"Total\n{MESES[prev_month.month - 1]}",
               "Coloc.\natual", "Coloc.\nant.", "Variação"]
    for c, h in enumerate(headers, start=1):
        put(head_row, c, h, head_font, fill=head_fill, align=center)
    ws.row_dimensions[head_row].height = 30

    first = head_row + 1
    for i, cost in enumerate(result.lines):
        r = first + i
        v = cost.values
        others = v.get("outros", 0) + v.get("local", 0) + v.get("dados", 0)
        fill = band_fill if i % 2 else None
        put(r, 1, int(cost.line) if cost.line.isdigit() else cost.line, font, phone, fill)
        put(r, 2, cost.owner.responsible, font, None, fill, left)
        put(r, 3, cost.owner.cost_center, font, None, fill, center)
        put(r, 4, round(v.get("assinatura", 0), 2), font, money, fill)
        put(r, 5, round(v.get("sms", 0), 2), font, money, fill)
        put(r, 6, round(others, 2), font, money, fill)
        put(r, 7, round(cost.seconds_interurbano / 60, 2), font, minutes, fill)
        put(r, 8, round(v.get("interurbano", 0), 2), font, money, fill)
        put(r, 9, f"=H{r}+D{r}+F{r}+E{r}", bold, money, fill)
        put(r, 10, cost.previous, font, money, fill)
        put(r, 11, cost.rank, font, "0", fill, center)
        put(r, 12, cost.previous_rank, font, "0", fill, center)
        put(r, 13, f"=IFERROR(1-(J{r}/I{r}),0)" if cost.previous is not None else None, font, variation, fill)
    last = first + len(result.lines) - 1
    if result.lines:
        ws.auto_filter.ref = f"A{head_row}:M{last}"
        # Variação: aumento de custo em vermelho, redução em verde.
        ws.conditional_formatting.add(f"M{first}:M{last}", CellIsRule(operator="greaterThan", formula=["0"], font=Font(color="C00000")))
        ws.conditional_formatting.add(f"M{first}:M{last}", CellIsRule(operator="lessThan", formula=["0"], font=Font(color="2E7D32")))

    # Custos gerais e total da conta
    general_rows = [("Compra de aparelho e outros", result.general.get("aparelho", 0.0)),
                    ("Multa de cancelamento de linha", result.general.get("cancelamento", 0.0)),
                    ("Ajuste", result.general.get("ajuste", 0.0))]
    r = last + 2
    for label, value in general_rows:
        put(r, 1, label, font, align=left)
        merge(r, 1, 2)
        put(r, 3, "GERAL", font, align=center)
        put(r, 4, round(value, 2), font, money)
        put(r, 9, f"=D{r}", bold, money)
        r += 1
    total_row = r
    put(total_row, 1, "TOTAL DA CONTA", bold, fill=total_fill, align=left, brd=total_border)
    merge(total_row, 1, 2, fill=total_fill, brd=total_border)
    put(total_row, 3, None, fill=total_fill, brd=total_border)
    for c in range(4, 10):
        col = "ABCDEFGHI"[c - 1]
        put(total_row, c, f"=SUM({col}{first}:{col}{total_row - 1})", bold, minutes if c == 7 else money, total_fill, brd=total_border)
    put(total_row, 10, f"=SUM(J{first}:J{last})", bold, money, total_fill, brd=total_border)
    for c in (11, 12, 13):
        put(total_row, c, None, fill=total_fill, brd=total_border)
    ws.row_dimensions[total_row].height = 18

    # Rateio por centro de custo (colunas mescladas duas a duas: C-D, E-F, G-H, I-J)
    r = total_row + 3
    for c, h in ((3, "Centro de custo"), (5, "Total"), (7, "Linhas"), (9, "Média por linha")):
        put(r, c, h, head_font, fill=head_fill, align=center)
        merge(r, c, c + 1, fill=head_fill)
    ws.row_dimensions[r].height = 20
    rateio_first = r + 1
    rateio_last = rateio_first + len(result.centers) - 1
    for i, share in enumerate(result.centers):
        r = rateio_first + i
        fill = band_fill if i % 2 else None
        members = sorted(set(share.members) | ({SEDE} if share.code == SEDE else set()))
        cells = ((3, share.label, None, None),
                 (5, share.total, money, None),
                 (7, "=" + "+".join(f'COUNTIF($C${first}:$C${last},"{m}")' for m in members), "0", None),
                 (9, f"=IFERROR(E{r}/G{r},0)", money, None))
        for c, value, fmt, align in cells:
            put(r, c, value, font, fmt, fill, align)
            merge(r, c, c + 1, fill=fill)
    r = rateio_last + 1
    cells = ((3, "TOTAL", None, None), (5, f"=SUM(E{rateio_first}:E{rateio_last})", money, None),
             (7, f"=SUM(G{rateio_first}:G{rateio_last})", "0", None), (9, None, None, None))
    for c, value, fmt, align in cells:
        put(r, c, value, bold, fmt, total_fill, align, total_border)
        merge(r, c, c + 1, fill=total_fill, brd=total_border)
    r += 2
    for text in (
        "Custos gerais (aparelhos, multas e ajuste) divididos pelo número de linhas dos centros de custo, "
        "exceto: " + ", ".join(sorted(set(cost_center_list(get_config().no_general_share)) | {SEDE})) + ".",
        "Somados à sede: " + (", ".join(cost_center_list(get_config().sede_group)) or "—")
        + ". Centavos de arredondamento: sede. Outros = outros + ligações locais + dados.",
        "Coloc. atual: posição da linha do maior para o menor custo neste faturamento. Coloc. ant.: posição "
        "da mesma linha no faturamento anterior. Variação: em relação ao total do mês.",
    ):
        ws.cell(r, 1, text).font = Font(name="Calibri", size=9, italic=True, color="595959")
        r += 1

    widths = {"A": 17, "B": 36, "C": 11, "D": 12, "E": 11, "F": 12, "G": 12, "H": 13, "I": 14, "J": 14,
              "K": 9, "L": 9, "M": 10}
    for col, w in widths.items():
        ws.column_dimensions[col].width = w
    ws.freeze_panes = f"D{first}"

    # Impressão: paisagem, uma página de largura, cabeçalho da tabela repetido e numeração.
    ws.page_setup.orientation = "landscape"
    ws.page_setup.paperSize = ws.PAPERSIZE_A4
    ws.page_setup.fitToWidth = 1
    ws.page_setup.fitToHeight = 0
    ws.sheet_properties.pageSetUpPr = PageSetupProperties(fitToPage=True)
    ws.print_title_rows = f"{head_row}:{head_row}"
    ws.page_margins.left = ws.page_margins.right = 0.4
    ws.oddFooter.center.text = "Página &P de &N"

    buffer = io.BytesIO()
    wb.save(buffer)
    return buffer.getvalue()


def _phone(line: str) -> str:
    if len(line) == 11:
        return f"({line[:2]}) {line[2:7]}-{line[7:]}"
    if len(line) == 10:
        return f"({line[:2]}) {line[2:6]}-{line[6:]}"
    return line


def _brl(value, dash: bool = True) -> str:
    if value is None or (dash and not round(value, 2)):
        return "-"
    text = f"{abs(value):,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
    return f"{'-' if value < 0 else ''}R$ {text}"


def export_pdf(result: Result) -> bytes:
    """PDF do rateio no layout do PDF do faturamento Microsoft (A4 paisagem, todas as colunas numa
    página de largura): logotipo centralizado no cabeçalho, rateio por centro de custo, custos por
    linha (do maior para o menor custo), custos gerais e total da conta — o conteúdo da planilha."""
    from reportlab.lib import colors
    from reportlab.lib.enums import TA_CENTER, TA_LEFT
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import mm
    from reportlab.platypus import Image, KeepTogether, Paragraph, Spacer, Table, TableStyle

    from atlas.faturamento import LOGO_PATH
    from atlas.pdf import AtlasDocTemplate

    billing = result.billing
    usage = billing.invoice_start or datetime.strptime(billing.competencia + "-01", "%Y-%m-%d").date()
    prev_month = add_months(usage.replace(day=1), -1)
    competencia = f"{MESES[usage.month - 1][:3]}/{usage.year}"
    pagesize = landscape(A4)
    margin = 12 * mm
    width = pagesize[0] - 2 * margin - 12  # o Frame do reportlab tem 6 pt de padding de cada lado
    navy, grid, light, band = (colors.HexColor(c) for c in ("#1F4E78", "#BFBFBF", "#F2F2F2", "#F3F6FA"))
    red, green = colors.HexColor("#C00000"), colors.HexColor("#2E7D32")

    title = ParagraphStyle("title", fontName="Helvetica-Bold", fontSize=15, leading=19, alignment=TA_CENTER)
    sub = ParagraphStyle("sub", fontName="Helvetica", fontSize=8.5, leading=11, alignment=TA_CENTER,
                         textColor=colors.HexColor("#404040"))
    section = ParagraphStyle("section", fontName="Helvetica-Bold", fontSize=10, leading=13, textColor=navy)
    cell = ParagraphStyle("cell", fontName="Helvetica", fontSize=7, leading=8.4, alignment=TA_LEFT)
    note = ParagraphStyle("note", fontName="Helvetica-Oblique", fontSize=7, leading=9,
                          textColor=colors.HexColor("#595959"))

    details = f"Competência: {competencia}"
    if billing.period_start and billing.period_end:
        details += f" · Rateio de {billing.period_start:%d/%m/%Y} a {billing.period_end:%d/%m/%Y}"
    details += f" · {len(result.lines)} linhas"
    if not billing.is_closed:
        details += f" · <font color='#C00000'><b>{billing.status_label}</b></font>"
    logo = Image(LOGO_PATH, width=22 * mm, height=22 * mm * 96 / 123, mask="auto")
    header = Table([[logo], [Paragraph(f"Rateio telefonia {billing.operator_label} · Conta {billing.account}", title)],
                    [Paragraph(details, sub)]], colWidths=[width])
    header.setStyle(TableStyle([("ALIGN", (0, 0), (-1, -1), "CENTER"), ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                                ("BOX", (0, 0), (-1, -1), 1, navy), ("TOPPADDING", (0, 0), (0, 0), 6),
                                ("BOTTOMPADDING", (0, -1), (0, -1), 6)]))

    def style(extra=()):
        return TableStyle([
            ("FONT", (0, 0), (-1, -1), "Helvetica", 7),
            ("FONT", (0, 0), (-1, 0), "Helvetica-Bold", 7),
            ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
            ("BACKGROUND", (0, 0), (-1, 0), navy),
            ("ALIGN", (0, 0), (-1, -1), "CENTER"),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("GRID", (0, 0), (-1, -1), 0.5, grid),
            ("TOPPADDING", (0, 0), (-1, -1), 2),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 2),
            *extra,
        ])

    # Rateio por centro de custo (o resumo, como a tabela do PDF da Microsoft)
    rows = [["Centro de custo", "Linhas", "Custo das linhas", "Custos gerais", "Total", "Média por linha", "% do total"]]
    for share in result.centers:
        rows.append([share.label, share.lines, _brl(share.lines_total), _brl(share.general + share.rounding),
                     _brl(share.total), _brl(share.average),
                     f"{100 * share.total / result.total:.2f}%".replace(".", ",") if result.total else "-"])
    rows.append(["Total", sum(c.lines for c in result.centers), _brl(sum(c.lines_total for c in result.centers)),
                 _brl(result.general_total), _brl(sum(c.total for c in result.centers)), "", "100%"])
    rateio = Table(rows, colWidths=[w * width * 0.72 for w in (0.18, 0.09, 0.16, 0.15, 0.16, 0.15, 0.11)],
                   repeatRows=1, hAlign="CENTER")
    rateio.setStyle(style([("FONT", (0, -1), (-1, -1), "Helvetica-Bold", 7), ("BACKGROUND", (0, -1), (-1, -1), light),
                           ("FONTSIZE", (0, 0), (-1, -1), 8), ("TOPPADDING", (0, 0), (-1, -1), 3),
                           ("BOTTOMPADDING", (0, 0), (-1, -1), 3)]))

    # Custos por linha (colunas da planilha)
    headers = ["Telefone", "Responsável", "C/Custo", "Assinatura", "SMS", "Outros", "Interurb.\n(min)",
               "Interurb.\n(R$)", f"Total\n{MESES[usage.month - 1]}", f"Total\n{MESES[prev_month.month - 1]}",
               "Coloc.\natual", "Coloc.\nant.", "Variação"]
    rows = [headers]
    extra = []
    for i, cost in enumerate(result.lines, start=1):
        v = cost.values
        others = v.get("outros", 0) + v.get("local", 0) + v.get("dados", 0)
        variation = cost.variation
        rows.append([_phone(cost.line), Paragraph(cost.owner.responsible or "", cell), cost.owner.cost_center,
                     _brl(v.get("assinatura", 0)), _brl(v.get("sms", 0)), _brl(others),
                     f"{cost.seconds_interurbano / 60:.1f}".replace(".", ",") if cost.seconds_interurbano else "-",
                     _brl(v.get("interurbano", 0)), _brl(cost.total), _brl(cost.previous),
                     cost.rank, cost.previous_rank or "-",
                     "-" if variation is None else f"{100 * variation:+.1f}%".replace(".", ",")])
        if i % 2 == 0:
            extra.append(("BACKGROUND", (0, i), (-1, i), band))
        if variation:
            extra.append(("TEXTCOLOR", (12, i), (12, i), red if variation > 0 else green))
        extra.append(("FONT", (8, i), (8, i), "Helvetica-Bold", 7))
    general_rows = [("Compra de aparelho e outros", result.general.get("aparelho", 0.0)),
                    ("Multa de cancelamento de linha", result.general.get("cancelamento", 0.0)),
                    ("Ajuste", result.general.get("ajuste", 0.0))]
    for label, value in general_rows:
        r = len(rows)
        rows.append([label, "", "GERAL", _brl(value), "", "", "", "", _brl(value), "", "", "", ""])
        extra += [("SPAN", (0, r), (1, r)), ("ALIGN", (0, r), (1, r), "LEFT"), ("FONT", (8, r), (8, r), "Helvetica-Bold", 7)]
    general_sum = sum(v for _, v in general_rows)
    r = len(rows)
    rows.append(["TOTAL DA CONTA", "", "", _brl(result.category_total("assinatura") + general_sum),
                 _brl(result.category_total("sms")),
                 _brl(sum(result.category_total(k) for k in ("outros", "local", "dados"))),
                 f"{sum(c.seconds_interurbano for c in result.lines) / 60:,.1f}".replace(",", "X").replace(".", ",").replace("X", "."),
                 _brl(result.category_total("interurbano")),
                 _brl(sum(c.total for c in result.lines) + general_sum),
                 _brl(sum(c.previous or 0 for c in result.lines)), "", "", ""])
    extra += [("SPAN", (0, r), (1, r)), ("ALIGN", (0, r), (1, r), "LEFT"), ("FONT", (0, r), (-1, r), "Helvetica-Bold", 7),
              ("BACKGROUND", (0, r), (-1, r), light), ("LINEABOVE", (0, r), (-1, r), 1, navy),
              ("LINEBELOW", (0, r), (-1, r), 1, navy), ("ALIGN", (1, 1), (1, len(result.lines)), "LEFT")]
    fractions = (0.085, 0.19, 0.06, 0.075, 0.06, 0.07, 0.055, 0.07, 0.08, 0.08, 0.045, 0.045, 0.06)
    lines = Table(rows, colWidths=[f * width for f in fractions], repeatRows=1)
    lines.setStyle(style(extra))

    config = get_config()
    notes = [
        "Custos gerais (aparelhos, multas e ajuste) divididos pelo número de linhas dos centros de custo, exceto: "
        + ", ".join(sorted(set(cost_center_list(config.no_general_share)) | {SEDE})) + ".",
        "Somados à sede: " + (", ".join(cost_center_list(config.sede_group)) or "—")
        + ". Centavos de arredondamento: sede. Outros = outros + ligações locais + dados.",
        "Coloc. atual: posição da linha do maior para o menor custo neste faturamento. Coloc. ant.: posição da mesma "
        "linha no faturamento anterior. Variação: em relação ao total do mês (aumento em vermelho, redução em verde).",
    ]

    buffer = io.BytesIO()
    doc = AtlasDocTemplate(buffer, pagesize=pagesize, leftMargin=margin, rightMargin=margin, topMargin=margin,
                          bottomMargin=margin + 2 * mm, author="ATLAS",
                          title=f"Rateio telefonia {billing.operator_label} {billing.account} {competencia}")
    doc.build([header, Spacer(1, 5 * mm),
               KeepTogether([Paragraph("Rateio por centro de custo", section), Spacer(1, 2 * mm), rateio]),
               Spacer(1, 6 * mm), Paragraph("Custos por linha", section), Spacer(1, 2 * mm), lines,
               Spacer(1, 4 * mm), *[Paragraph(n, note) for n in notes]])
    return buffer.getvalue()
