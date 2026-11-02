"""Licenças de software contratadas (Softwares > Contratados).

Desde nov/2026 o SAMI é a fonte única das licenças: a VIEW_BI_TI_SOFT do Protheus (tabela ZZY)
é copiada uma única vez e padronizada (sami/licencas_migracao.py); daí em diante cadastro,
renovação, troca de colaborador e importação de planilha são feitos aqui.

Boas práticas de identificação (para não voltar a ter duplicidade):
- software = catálogo `SoftwareProduct` com sigla única (ex.: "AEC") e nome único;
- fornecedor = catálogo `SoftwareSupplier`, identificado pelo CNPJ quando conhecido e com
  nome único (variações como "TOTAL CAD COMERCIO E" x "TOTALCAD COMERCIO E" são unificadas
  pela chave de `supplier_key`);
- licença = código "<SIGLA>-<NNNN>" gerado pelo SAMI (`next_code`), único; o ZZY_CODIGO
  original fica em `codigo_legado`;
- histórico: compras/renovações em `LicenseRenewal`, colaboradores em `LicenseAssignment`,
  auditoria (quem viu chave, quem alterou) em `LicenseLog`.

Automação (foco do SAMI): renovação sugere vencimento = data da NF + 12 meses quando a licença
não é perpétua; colaborador é buscado na view de colaboradores do Protheus (último snapshot
diário do Faturamento Microsoft), que também aponta licenças com colaborador desligado.
"""
import calendar
import csv
import io
import re
import unicodedata
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal, InvalidOperation

from sami.extensions import db
from sami.models import (
    LicenseAssignment,
    LicenseLog,
    LicenseRenewal,
    M365Snapshot,
    M365SnapshotEmployee,
    SoftwareLicense,
    SoftwareProduct,
    SoftwareSupplier,
)
from sami.security import decrypt_secret, encrypt_secret
from sami.timezone import today_brasilia

PROTHEUS_FEATURE = "contratados"

EXPIRING_DAYS = 30  # "vencendo": faltam até 30 dias (tela Início, situação, filtro)
RENEWAL_MONTHS = 12  # vencimento sugerido = data da NF + 12 meses (licença não perpétua)
CODE_DIGITS = 4

SITUACAO_VENCIDA = "Vencida"
SITUACAO_VENCENDO = f"Vence em até {EXPIRING_DAYS} dias"
SITUACAO_EM_DIA = "Em dia"
SITUACAO_PERPETUA = "Perpétua"
SITUACAO_INDEFINIDA = "Vencimento não informado"
SITUACAO_LABELS = (SITUACAO_VENCIDA, SITUACAO_VENCENDO, SITUACAO_EM_DIA, SITUACAO_PERPETUA, SITUACAO_INDEFINIDA)

USO_EM_USO = "Em uso"
USO_LIVRE = "Sem colaborador"
USO_DESLIGADO = "Colaborador desligado"


def _key(text) -> str:
    """Texto comparável: sem acentos, minúsculo, só letras/números."""
    text = unicodedata.normalize("NFKD", str(text or ""))
    text = "".join(ch for ch in text if not unicodedata.combining(ch)).casefold()
    return re.sub(r"[^a-z0-9]", "", text)


# campo do model -> nomes aceitos nos cabeçalhos (view do Protheus e planilhas).
COLUMN_ALIASES = {
    "grupo": ("ZZY_GRUPO", "Grupo", "Sigla"),
    "codigo": ("ZZY_CODIGO", "Código", "Codigo", "Código da licença"),
    "descricao": ("ZZY_DESCRI", "Software", "Descrição", "Descricao"),
    "license_key": ("ZZY_LICENC", "Chave", "Chave de ativação", "Licença", "Licenca", "Chave da licença"),
    "locado": ("ZZY_LOCADO", "Locado", "Locada", "Alugada"),
    "perpetua": ("Perpétua", "Perpetua", "Licença perpétua"),
    "valor": ("Valor", "Valor pago", "Preço", "Preco", "Valor da licença"),
    "nota_fiscal": ("ZZY_NF", "NF", "Nota fiscal", "Nota"),
    "fornecedor": ("ZZY_FORNEC", "Fornecedor"),
    "cnpj": ("CNPJ", "CNPJ do fornecedor"),
    "data_nf": ("ZZY_DTNF", "Data NF", "Data da NF", "Data da nota", "Data nota fiscal", "Emissão"),
    "data_fim": ("ZZY_DTFIM", "Vencimento", "Data fim", "Data de vencimento", "Validade"),
    "filial_compra": ("ZZY_FILCOM", "Filial compra", "Filial da compra", "Filial"),
    "status": ("ZZY_STATUS", "Status"),
    "ident": ("IDENT", "Identificação", "Identificacao"),
    "centro_custo": ("Centro de custo", "CC"),
    "matricula": ("Matrícula", "Matricula"),
    "colaborador": ("Colaborador", "Nome", "Usuário", "Usuario"),
    "observacao": ("Observação", "Observacao", "Obs"),
}
_ALIAS_TO_FIELD = {_key(alias): name for name, aliases in COLUMN_ALIASES.items() for alias in aliases}

TEXT_LIMITS = {
    "grupo": 20, "codigo": 50, "descricao": 255, "nota_fiscal": 50, "fornecedor": 255,
    "filial_compra": 50, "status": 50, "ident": 500, "centro_custo": 50, "matricula": 20, "colaborador": 255,
}


# --- padronização de valores -----------------------------------------------------------


def clean_text(value) -> str | None:
    """Texto sem espaços sobrando (inclusive os de preenchimento dos campos CHAR do Protheus)."""
    if value is None:
        return None
    if isinstance(value, float) and value.is_integer():
        value = int(value)  # planilha: NF/código numéricos viram 57318.0
    text = " ".join(str(value).split())
    return text or None


def upper_text(value) -> str | None:
    text = clean_text(value)
    return text.upper() if text else None


def parse_date(value) -> date | None:
    """Datas do Protheus (AAAAMMDD), de planilhas (dd/mm/aaaa, aaaa-mm-dd ou célula de data)."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip()
    if not text or set(text) <= {"0", " ", "/", "-"}:
        return None
    for fmt in ("%Y%m%d", "%d/%m/%Y", "%Y-%m-%d", "%d/%m/%y", "%d-%m-%Y", "%Y-%m-%d %H:%M:%S", "%d/%m/%Y %H:%M:%S"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    raise ValueError(f"data inválida: \"{text}\" (use dd/mm/aaaa)")


def parse_bool(value, field_label: str = "Locado") -> bool | None:
    text = _key(value)
    if not text:
        return None
    if text in ("s", "sim", "y", "yes", "1", "true", "verdadeiro", "x"):
        return True
    if text in ("n", "nao", "no", "0", "false", "falso"):
        return False
    raise ValueError(f"valor inválido para {field_label}: \"{value}\" (use S ou N)")


def parse_money(value) -> int | None:
    """Valor em reais -> centavos. Aceita "1.234,56", "1234,56", "1234.56", "R$ 1.234,56" e números."""
    if value is None:
        return None
    if isinstance(value, (int, float, Decimal)):
        amount = Decimal(str(value))
    else:
        text = re.sub(r"[^\d,.\-]", "", str(value))
        if not text:
            return None
        if "," in text:  # padrão brasileiro: ponto = milhar, vírgula = decimal
            text = text.replace(".", "").replace(",", ".")
        elif text.count(".") > 1:
            text = text.replace(".", "")
        try:
            amount = Decimal(text)
        except InvalidOperation:
            raise ValueError(f"valor inválido: \"{value}\" (use 1.234,56)") from None
    if amount < 0:
        raise ValueError("o valor não pode ser negativo")
    return int((amount * 100).quantize(Decimal("1")))


def format_money(cents: int | None) -> str:
    if cents is None:
        return ""
    reais, centavos = divmod(abs(int(cents)), 100)
    return f"R$ {reais:,}".replace(",", ".") + f",{centavos:02d}"


def only_digits(value) -> str:
    return re.sub(r"\D", "", str(value or ""))


def normalize_cnpj(value) -> str | None:
    digits = only_digits(value)
    if not digits:
        return None
    if len(digits) != 14:
        raise ValueError(f"CNPJ inválido: \"{value}\" (14 dígitos)")
    return digits


def normalize_nf(value) -> str | None:
    """Número da NF sem zeros à esquerda ("00043062" -> "43062"); séries com letras ficam como estão."""
    text = upper_text(value)
    if not text:
        return None
    return str(int(text)) if text.isdigit() else text


def normalize_sigla(value) -> str | None:
    """Sigla do software: só letras/números, maiúsculas ("zwcad " -> "ZWCAD")."""
    text = re.sub(r"[^A-Z0-9]", "", (upper_text(value) or "").translate(str.maketrans("ÁÀÂÃÉÊÍÓÔÕÚÇ", "AAAAEEIOOOUC")))
    return text[:20] or None


CODE_RE = re.compile(r"^([A-Z]+?)[\s\-_.]*0*(\d+)$")


def split_code(code) -> tuple[str, int] | None:
    """"AEC   0020" -> ("AEC", 20); "NAVISW0012" -> ("NAVISW", 12); "AEC-0021" -> ("AEC", 21)."""
    text = upper_text(code)
    if not text:
        return None
    match = CODE_RE.match(text.replace(" ", ""))
    if not match:
        return None
    return match.group(1), int(match.group(2))


def format_code(sigla: str, number: int) -> str:
    return f"{sigla}-{number:0{CODE_DIGITS}d}"


def next_code(sigla: str, reserved: set[str] | None = None) -> str:
    """Próximo código livre da sigla (maior número usado + 1)."""
    numbers = [0]
    for (code,) in db.session.query(SoftwareLicense.codigo).filter(SoftwareLicense.codigo.like(f"{sigla}-%")):
        parts = split_code(code)
        if parts and parts[0] == sigla:
            numbers.append(parts[1])
    for code in reserved or ():
        parts = split_code(code)
        if parts and parts[0] == sigla:
            numbers.append(parts[1])
    return format_code(sigla, max(numbers) + 1)


SUPPLIER_STOPWORDS = {
    "LTDA", "ME", "EPP", "EIRELI", "SA", "S/A", "SS", "COMERCIO", "COM", "E", "DE", "DA", "DO", "DOS", "DAS",
    "SERVICOS", "SERV", "INFORMATICA", "TECNOLOGIA", "SISTEMAS", "SOFTWARE", "SOFTWARES", "BRASIL", "DISTRIBUIDORA",
    "IMPORTACAO", "EXPORTACAO", "MICROINFORMATICA", "SOLUCOES",
}


def supplier_key(name) -> str:
    """Chave para unificar grafias do mesmo fornecedor: sem acentos, sem pontuação, sem
    palavras genéricas ("COMERCIO", "LTDA"...) e sem espaços — "TOTAL CAD COMERCIO E" e
    "TOTALCAD COMERCIO E" viram "TOTALCAD"."""
    text = unicodedata.normalize("NFKD", str(name or "").upper())
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    words = [w for w in re.split(r"[^A-Z0-9/]+", text) if w and w not in SUPPLIER_STOPWORDS]
    key = re.sub(r"[^A-Z0-9]", "", "".join(words))
    return key or re.sub(r"[^A-Z0-9]", "", text)


def split_ident(ident) -> tuple[str | None, str | None, str | None]:
    """"0447 - 117738 - MANASSES DE LAIA CASSIM" -> ("0447", "117738", "MANASSES DE LAIA CASSIM")."""
    text = clean_text(ident)
    if not text:
        return None, None, None
    parts = [p.strip() for p in text.split(" - ", 2)]
    if len(parts) == 3:
        return parts[0] or None, parts[1] or None, upper_text(parts[2])
    return None, None, upper_text(text)


def add_months(day: date, months: int) -> date:
    month = day.month - 1 + months
    year = day.year + month // 12
    month = month % 12 + 1
    return date(year, month, min(day.day, calendar.monthrange(year, month)[1]))


def suggested_due_date(data_nf: date | None) -> date | None:
    return add_months(data_nf, RENEWAL_MONTHS) if data_nf else None


# --- linhas (view, planilha, formulário) -> valores padronizados -------------------------


def record_from_row(row: dict, strict: bool = True) -> tuple[dict, list[str]]:
    """Linha (chaves = campos de COLUMN_ALIASES) -> valores padronizados e avisos.

    strict=True: data/valor/flag inválidos levantam ValueError (planilha, formulário);
    strict=False: o campo inválido fica vazio e vira aviso (cópia da view do Protheus)."""
    warnings: list[str] = []

    def lenient(func, value, label):
        try:
            return func(value)
        except ValueError as exc:
            if strict:
                raise
            warnings.append(f"{label} ignorado ({exc})")
            return None

    record = {
        "grupo": normalize_sigla(row.get("grupo")),
        "codigo": upper_text(row.get("codigo")),
        "descricao": upper_text(row.get("descricao")),
        "license_key": clean_text(row.get("license_key")),
        "locado": lenient(parse_bool, row.get("locado"), "Locado"),
        "perpetua": lenient(lambda v: parse_bool(v, "Perpétua"), row.get("perpetua"), "Perpétua"),
        "valor_centavos": lenient(parse_money, row.get("valor"), "Valor"),
        "nota_fiscal": normalize_nf(row.get("nota_fiscal")),
        "fornecedor": upper_text(row.get("fornecedor")),
        "cnpj": lenient(normalize_cnpj, row.get("cnpj"), "CNPJ"),
        "data_nf": lenient(parse_date, row.get("data_nf"), "Data da NF"),
        "data_fim": lenient(parse_date, row.get("data_fim"), "Vencimento"),
        "filial_compra": upper_text(row.get("filial_compra")),
        "status": upper_text(row.get("status")),
        "ident": clean_text(row.get("ident")),
        "centro_custo": clean_text(row.get("centro_custo")),
        "matricula": clean_text(row.get("matricula")),
        "colaborador": upper_text(row.get("colaborador")),
        "observacao": clean_text(row.get("observacao")),
    }
    if record["ident"]:
        cc, matricula, nome = split_ident(record["ident"])
        record["centro_custo"] = record["centro_custo"] or cc
        record["matricula"] = record["matricula"] or matricula
        record["colaborador"] = record["colaborador"] or nome
    for name, limit in TEXT_LIMITS.items():
        if record.get(name) and len(record[name]) > limit:
            record[name] = record[name][:limit]
    if record["data_fim"] and record["perpetua"]:
        warnings.append("marcada como perpétua mas com vencimento: vencimento mantido, perpétua desmarcada")
        record["perpetua"] = False
    if record["data_fim"] and record["perpetua"] is None:
        record["perpetua"] = False
    return record, warnings


def map_columns(names) -> dict[int, str]:
    """posição da coluna -> campo (colunas desconhecidas são ignoradas)."""
    mapping = {}
    for index, name in enumerate(names):
        field_name = _ALIAS_TO_FIELD.get(_key(name))
        if field_name and field_name not in mapping.values():
            mapping[index] = field_name
    return mapping


# --- catálogos (software e fornecedor) ------------------------------------------------


def find_product(nome: str | None = None, sigla: str | None = None) -> SoftwareProduct | None:
    if sigla:
        product = SoftwareProduct.query.filter_by(sigla=normalize_sigla(sigla)).first()
        if product:
            return product
    if nome:
        key = _key(nome)
        for product in SoftwareProduct.query.all():
            if _key(product.nome) == key:
                return product
    return None


def get_or_create_product(nome: str | None, sigla: str | None, performed_by: str) -> SoftwareProduct | None:
    nome, sigla = upper_text(nome), normalize_sigla(sigla)
    product = find_product(nome, sigla)
    if product or not (nome or sigla):
        return product
    sigla = sigla or normalize_sigla(re.sub(r"\s+", "", nome or ""))[:10]
    base, n = sigla, 2
    while SoftwareProduct.query.filter_by(sigla=sigla).first():  # sigla ocupada por outro nome
        sigla, n = f"{base}{n}", n + 1
    product = SoftwareProduct(sigla=sigla, nome=nome or sigla, created_by=performed_by[:80])
    db.session.add(product)
    db.session.flush()
    return product


def find_supplier(nome: str | None = None, cnpj: str | None = None) -> SoftwareSupplier | None:
    if cnpj:
        supplier = SoftwareSupplier.query.filter_by(cnpj=cnpj).first()
        if supplier:
            return supplier
    if nome:
        key = supplier_key(nome)
        for supplier in SoftwareSupplier.query.all():
            if supplier_key(supplier.nome) == key:
                return supplier
    return None


def get_or_create_supplier(nome: str | None, cnpj: str | None, performed_by: str) -> SoftwareSupplier | None:
    nome = upper_text(nome)
    supplier = find_supplier(nome, cnpj)
    if supplier:
        if cnpj and not supplier.cnpj and not SoftwareSupplier.query.filter_by(cnpj=cnpj).first():
            supplier.cnpj = cnpj
        return supplier
    if not nome:
        return None
    supplier = SoftwareSupplier(nome=nome, cnpj=cnpj, created_by=performed_by[:80])
    db.session.add(supplier)
    db.session.flush()
    return supplier


def link_product(lic: SoftwareLicense, product: SoftwareProduct | None) -> None:
    lic.product = product
    lic.product_id = product.id if product else None
    lic.descricao = product.nome if product else lic.descricao
    lic.grupo = product.sigla if product else lic.grupo


def link_supplier(lic: SoftwareLicense, supplier: SoftwareSupplier | None) -> None:
    lic.supplier = supplier
    lic.supplier_id = supplier.id if supplier else None
    lic.fornecedor = supplier.nome if supplier else None


def save_product(product: SoftwareProduct, nome: str, sigla: str, fabricante: str | None, perpetua_padrao,
                 performed_by: str) -> str | None:
    """Cria/altera um software do catálogo; renomear atualiza a cópia nas licenças.
    A sigla não muda depois de criada (forma os códigos das licenças)."""
    nome, sigla = upper_text(nome), normalize_sigla(sigla)
    if not nome:
        return "informe o nome do software"
    if product.id is None and not sigla:
        return "informe a sigla (ex.: AEC) — ela forma o código das licenças"
    other = find_product(nome=nome)
    if other and other.id != product.id:
        return f"já existe o software \"{other.nome}\" (sigla {other.sigla})"
    if product.id is None:
        if SoftwareProduct.query.filter_by(sigla=sigla).first():
            return f"a sigla {sigla} já está em uso"
        product.sigla = sigla
        product.created_by = performed_by[:80]
        db.session.add(product)
    else:
        product.updated_at = datetime.utcnow()
        product.updated_by = performed_by[:80]
    product.nome = nome
    product.fabricante = upper_text(fabricante)
    product.perpetua_padrao = perpetua_padrao
    db.session.flush()
    SoftwareLicense.query.filter_by(product_id=product.id).update({"descricao": product.nome, "grupo": product.sigla})
    return None


def save_supplier(supplier: SoftwareSupplier, nome: str, cnpj_raw: str | None, performed_by: str) -> str | None:
    nome = upper_text(nome)
    if not nome:
        return "informe o nome do fornecedor"
    try:
        cnpj = normalize_cnpj(cnpj_raw)
    except ValueError as exc:
        return str(exc)
    for other in SoftwareSupplier.query.all():
        if other.id != supplier.id and (other.nome == nome or (cnpj and other.cnpj == cnpj)):
            return f"já existe o fornecedor \"{other.nome}\"" + (f" (CNPJ {other.cnpj_fmt})" if other.cnpj else "")
    if supplier.id is None:
        supplier.created_by = performed_by[:80]
        db.session.add(supplier)
    else:
        supplier.updated_at = datetime.utcnow()
        supplier.updated_by = performed_by[:80]
    supplier.nome = nome
    supplier.cnpj = cnpj
    db.session.flush()
    SoftwareLicense.query.filter_by(supplier_id=supplier.id).update({"fornecedor": supplier.nome})
    return None


def merge_suppliers(keep: SoftwareSupplier, remove: SoftwareSupplier) -> int:
    """Junta dois fornecedores duplicados (licenças e histórico passam para `keep`)."""
    moved = SoftwareLicense.query.filter_by(supplier_id=remove.id).update({"supplier_id": keep.id, "fornecedor": keep.nome})
    LicenseRenewal.query.filter_by(supplier_id=remove.id).update({"supplier_id": keep.id})
    if remove.cnpj and not keep.cnpj:
        cnpj, remove.cnpj = remove.cnpj, None
        db.session.flush()
        keep.cnpj = cnpj
    db.session.delete(remove)
    return moved


# --- situação ----------------------------------------------------------------------------


def days_left(lic: SoftwareLicense, today: date | None = None) -> int | None:
    if lic.data_fim is None or lic.perpetua:
        return None
    return (lic.data_fim - (today or today_brasilia())).days


def situacao(lic: SoftwareLicense, today: date | None = None) -> str:
    if lic.perpetua:
        return SITUACAO_PERPETUA
    left = days_left(lic, today)
    if left is None:
        return SITUACAO_INDEFINIDA
    if left < 0:
        return SITUACAO_VENCIDA
    if left <= EXPIRING_DAYS:
        return SITUACAO_VENCENDO
    return SITUACAO_EM_DIA


def pendencias(lic: SoftwareLicense) -> list[str]:
    """O que falta no cadastro para a licença ficar completa."""
    found = []
    if not lic.product_id:
        found.append("software fora do catálogo")
    if lic.perpetua is None:
        found.append("defina se é perpétua ou informe o vencimento")
    elif not lic.perpetua and not lic.data_fim:
        found.append("sem data de vencimento")
    if not lic.supplier_id:
        found.append("sem fornecedor")
    if lic.valor_centavos is None:
        found.append("sem valor pago")
    return found


def expiring(days: int = EXPIRING_DAYS, today: date | None = None) -> list[SoftwareLicense]:
    """Licenças com vencimento de hoje até `days` dias (perpétuas não entram)."""
    today = today or today_brasilia()
    rows = SoftwareLicense.query.filter(
        SoftwareLicense.data_fim.isnot(None), SoftwareLicense.data_fim >= today, SoftwareLicense.perpetua.isnot(True)
    ).all()
    return sorted((lic for lic in rows if days_left(lic, today) <= days), key=lambda lic: (lic.data_fim, lic.descricao or ""))


# --- colaboradores (view do Protheus, pelo snapshot diário do Faturamento Microsoft) -------


@dataclass(frozen=True)
class Employee:
    matricula: str
    nome: str
    centro_custo: str | None
    filial: str | None
    demitido: bool
    demissao: date | None


def employees() -> dict[str, list[Employee]]:
    """matrícula -> colaboradores do snapshot mais recente que tem a view de colaboradores
    (a mesma matrícula pode existir em mais de uma filial)."""
    snapshot = (
        M365Snapshot.query.filter(M365Snapshot.employees_count > 0).order_by(M365Snapshot.taken_at.desc()).first()
    )
    result: dict[str, list[Employee]] = {}
    if snapshot is None:
        return result
    for e in M365SnapshotEmployee.query.filter_by(snapshot_id=snapshot.id).all():
        if not e.matricula or not e.nome:
            continue
        situacao_txt = _key(e.situacao)
        demitido = bool(e.demissao) or situacao_txt.startswith("demit") or situacao_txt == "d"
        result.setdefault(e.matricula.strip(), []).append(
            Employee(e.matricula.strip(), upper_text(e.nome), clean_text(e.centro_custo), clean_text(e.filial),
                     demitido, e.demissao)
        )
    return result


def employee_for(lic: SoftwareLicense, directory: dict[str, list[Employee]]) -> Employee | None:
    """Colaborador da licença no cadastro do Protheus: pela matrícula e, havendo mais de um,
    pelo nome."""
    candidates = directory.get((lic.matricula or "").strip()) or []
    if len(candidates) == 1:
        return candidates[0]
    name = _key(lic.colaborador)
    return next((e for e in candidates if _key(e.nome) == name), None)


def uso(lic: SoftwareLicense, directory: dict[str, list[Employee]] | None = None) -> str:
    if not (lic.colaborador or lic.matricula):
        return USO_LIVRE
    if directory:
        employee = employee_for(lic, directory)
        if employee and employee.demitido:
            return USO_DESLIGADO
    return USO_EM_USO


# --- operações do dia a dia -------------------------------------------------------------


def log(action: str, performed_by: str, lic: SoftwareLicense | None = None, detail: str | None = None) -> None:
    db.session.add(
        LicenseLog(
            action=action,
            license_id=lic.id if lic else None,
            origin=lic.origin if lic else None,
            codigo=lic.codigo if lic else None,
            descricao=lic.descricao if lic else None,
            detail=detail,
            performed_by=performed_by[:80],
        )
    )


def reveal_key(lic: SoftwareLicense, performed_by: str) -> str | None:
    """Chave em claro + registro de quem viu (sem commit)."""
    if not lic.license_key_encrypted:
        return None
    log(LicenseLog.ACTION_VIEW_KEY, performed_by, lic)
    return decrypt_secret(lic.license_key_encrypted)


def set_key(lic: SoftwareLicense, key: str | None) -> None:
    lic.license_key_encrypted = encrypt_secret(key) if key else None


def renew(lic: SoftwareLicense, *, data_nf: date | None, nota_fiscal: str | None, valor_centavos: int | None,
          supplier: SoftwareSupplier | None, perpetua: bool, data_fim: date | None, observacao: str | None,
          performed_by: str, source: str = LicenseRenewal.SOURCE_MANUAL) -> LicenseRenewal:
    """Registra um período contratado (compra ou renovação) e o torna o vigente na licença.
    Sem vencimento informado numa licença não perpétua, usa data da NF + 12 meses."""
    if not perpetua and data_fim is None:
        data_fim = suggested_due_date(data_nf)
    renewal = LicenseRenewal(
        license_id=lic.id, supplier_id=supplier.id if supplier else None, nota_fiscal=nota_fiscal, data_nf=data_nf,
        valor_centavos=valor_centavos, perpetua=perpetua, data_fim=None if perpetua else data_fim,
        data_fim_anterior=lic.data_fim, source=source, observacao=observacao, created_by=performed_by[:80],
    )
    db.session.add(renewal)
    lic.nota_fiscal, lic.data_nf, lic.valor_centavos = nota_fiscal, data_nf, valor_centavos
    lic.perpetua = perpetua
    lic.data_fim = None if perpetua else data_fim
    if supplier is not None:
        link_supplier(lic, supplier)
    lic.updated_at = datetime.utcnow()
    lic.updated_by = performed_by[:80]
    return renewal


def assign(lic: SoftwareLicense, *, matricula: str | None, colaborador: str | None, centro_custo: str | None,
           desde: date | None, observacao: str | None, performed_by: str, source: str = "manual") -> None:
    """Troca (ou libera, sem colaborador) quem usa a licença, fechando o uso anterior."""
    desde = desde or today_brasilia()
    current = LicenseAssignment.query.filter_by(license_id=lic.id, ended_on=None).all()
    for a in current:
        a.ended_on = desde
    if not current and (lic.matricula or lic.colaborador):
        # Uso anterior sem histórico (ex.: veio da view): registra para não perder quem era.
        db.session.add(LicenseAssignment(license_id=lic.id, matricula=lic.matricula, colaborador=lic.colaborador,
                                         centro_custo=lic.centro_custo, ended_on=desde, source="migracao",
                                         created_by=performed_by[:80]))
    if matricula or colaborador:
        db.session.add(LicenseAssignment(license_id=lic.id, matricula=matricula, colaborador=colaborador,
                                         centro_custo=centro_custo, started_on=desde, source=source,
                                         observacao=observacao, created_by=performed_by[:80]))
    lic.matricula, lic.colaborador, lic.centro_custo = matricula, colaborador, centro_custo
    lic.updated_at = datetime.utcnow()
    lic.updated_by = performed_by[:80]


# --- planilha ----------------------------------------------------------------------------


@dataclass
class ImportResult:
    created: int = 0
    updated: int = 0
    errors: list[str] = field(default_factory=list)


def read_table(filename: str, data: bytes) -> tuple[list, list[list]]:
    """(cabeçalho, linhas) de um .xlsx ou .csv."""
    name = filename.lower()
    if name.endswith(".xlsx"):
        from openpyxl import load_workbook

        try:
            workbook = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
        except Exception as exc:
            raise ValueError(f"não foi possível abrir a planilha: {exc}") from exc
        rows = [list(r) for r in workbook.worksheets[0].iter_rows(values_only=True)]
        workbook.close()
    elif name.endswith(".csv"):
        text = None
        for encoding in ("utf-8-sig", "cp1252"):
            try:
                text = data.decode(encoding)
                break
            except UnicodeDecodeError:
                continue
        sample = text[:4096]
        delimiter = ";" if sample.count(";") >= sample.count(",") else ","
        rows = [list(r) for r in csv.reader(io.StringIO(text), delimiter=delimiter)]
    else:
        raise ValueError("envie um arquivo .xlsx ou .csv")
    rows = [r for r in rows if any(clean_text(v) for v in r)]
    if not rows:
        raise ValueError("a planilha está vazia")
    return rows[0], rows[1:]


def import_file(filename: str, data: bytes, performed_by: str) -> ImportResult:
    """Importa licenças de uma planilha. Código já cadastrado (padrão "SIGLA-NNNN" ou o código
    antigo do Protheus) é atualizado; linha sem código ganha o próximo código da sigla.
    Colunas ausentes e células vazias não alteram nada; qualquer linha com erro cancela tudo.
    Sem commit."""
    result = ImportResult()
    header, rows = read_table(filename, data)
    mapping = map_columns(header)
    present = set(mapping.values())
    if not present & {"descricao", "grupo", "codigo"}:
        raise ValueError("a planilha precisa da coluna Software (ou Sigla/Código)")
    if "ident" in present:
        present |= {"centro_custo", "matricula", "colaborador"}

    by_code = {lic.codigo: lic for lic in SoftwareLicense.query.all()}
    by_legacy = {_key(lic.codigo_legado): lic for lic in by_code.values() if lic.codigo_legado}
    parsed = []
    seen = set()
    for line, raw in enumerate(rows, start=2):
        row = {name: (raw[index] if index < len(raw) else None) for index, name in mapping.items()}
        try:
            record, _warnings = record_from_row(row)
        except ValueError as exc:
            result.errors.append(f"linha {line}: {exc}")
            continue
        code = record["codigo"]
        if code:
            parts = split_code(code)
            std = format_code(*parts) if parts else code
            if std in seen:
                result.errors.append(f"linha {line}: código {code} repetido na planilha")
                continue
            seen.add(std)
        if not (record["descricao"] or record["grupo"] or (code and (by_code.get(code) or by_legacy.get(_key(code))))):
            result.errors.append(f"linha {line}: informe o software (ou a sigla)")
            continue
        parsed.append((line, record))
    if result.errors:
        return result

    reserved: set[str] = set()
    now = datetime.utcnow()
    for _line, record in parsed:
        code = record["codigo"]
        lic = None
        if code:
            parts = split_code(code)
            lic = by_code.get(format_code(*parts) if parts else code) or by_code.get(code) or by_legacy.get(_key(code))
        product = get_or_create_product(record["descricao"], record["grupo"] or (split_code(code)[0] if code and split_code(code) else None),
                                        performed_by) if ({"descricao", "grupo"} & present) else None
        if lic is None:
            sigla = product.sigla if product else normalize_sigla(record["grupo"]) or "SW"
            new_code = next_code(sigla, reserved)
            reserved.add(new_code)
            lic = SoftwareLicense(origin=SoftwareLicense.ORIGIN_SAMI, codigo=new_code, codigo_legado=code if code != new_code else None,
                                  created_by=performed_by[:80], created_at=now)
            db.session.add(lic)
            result.created += 1
        else:
            lic.updated_at, lic.updated_by = now, performed_by[:80]
            result.updated += 1
        if product:
            link_product(lic, product)
        if "fornecedor" in present or "cnpj" in present:
            link_supplier(lic, get_or_create_supplier(record["fornecedor"], record["cnpj"], performed_by))
        # Célula vazia não apaga o que já está cadastrado (só preenche ou altera).
        for name in ("locado", "perpetua", "valor_centavos", "nota_fiscal", "data_nf", "data_fim", "filial_compra",
                     "status", "centro_custo", "matricula", "colaborador", "observacao"):
            source_field = "valor" if name == "valor_centavos" else name
            if (source_field in present or (name == "perpetua" and "data_fim" in present)) and record[name] is not None:
                setattr(lic, name, record[name])
        if record["perpetua"]:
            lic.data_fim = None
        if "license_key" in present and record["license_key"]:
            set_key(lic, record["license_key"])
    log(LicenseLog.ACTION_IMPORT, performed_by, detail=f"{filename}: {result.created} incluída(s), {result.updated} atualizada(s)")
    return result


def most_common(values) -> str | None:
    counts = Counter(v for v in values if v)
    if not counts:
        return None
    best = max(counts.values())
    return sorted((v for v, c in counts.items() if c == best), key=lambda v: (-len(v), v))[0]
