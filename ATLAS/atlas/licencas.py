"""Licenças de software contratadas (Softwares > Contratados).

Desde nov/2026 o ATLAS é a fonte única das licenças: a VIEW_BI_TI_SOFT do Protheus (tabela ZZY)
é copiada uma única vez e padronizada (atlas/licencas_migracao.py); daí em diante cadastro,
renovação, troca de colaborador e atualização em massa por planilha (relatório do que será
incluído/alterado + confirmação: `plan_import` / `apply_import`) são feitos aqui.

Boas práticas de identificação (para não voltar a ter duplicidade):
- software = catálogo `SoftwareProduct` com sigla única (ex.: "AEC") e nome único;
- fornecedor = catálogo `SoftwareSupplier`, identificado pelo CNPJ quando conhecido e com
  nome único (variações como "TOTAL CAD COMERCIO E" x "TOTALCAD COMERCIO E" são unificadas
  pela chave de `supplier_key`);
- licença = código "<SIGLA>-<NNNN>" gerado pelo ATLAS (`next_code`), único;
- histórico: compras/renovações em `LicenseRenewal`, colaboradores em `LicenseAssignment`,
  auditoria (quem viu chave, quem alterou) em `LicenseLog`.

Automação (foco do ATLAS): renovação sugere vencimento = data da NF + 12 meses quando a licença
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

from atlas.extensions import db
from atlas.models import (
    LicenseAssignment,
    LicenseLog,
    LicenseRenewal,
    M365Snapshot,
    M365SnapshotEmployee,
    SoftwareLicense,
    SoftwareProduct,
    SoftwareSupplier,
)
from atlas.security import decrypt_secret, encrypt_secret
from atlas.timezone import today_brasilia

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
                 performed_by: str, notify_expiry: bool = False) -> str | None:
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
    product.notify_expiry = notify_expiry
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


def pendencias(lic: SoftwareLicense, m365_ids: set[int] | None = None) -> list[str]:
    """O que falta no cadastro para a licença ficar completa.

    Licenças dos softwares mapeados ao Microsoft 365 (Configurações > Microsoft) são geridas
    pela sincronização: assinatura mensal sem vencimento nem fornecedor no cadastro, então
    esses dois itens não geram pendência. `m365_ids` evita reconsultar o mapa em listas.
    """
    if m365_ids is None:
        from . import licencas_m365  # import tardio: licencas_m365 importa este módulo
        m365_ids = licencas_m365.mapped_product_ids()
    found = []
    if not lic.product_id:
        found.append("software fora do catálogo")
    if lic.product_id in m365_ids:
        return found
    if lic.perpetua is None:
        found.append("defina se é perpétua ou informe o vencimento")
    elif not lic.perpetua and not lic.data_fim:
        found.append("sem data de vencimento")
    if not lic.supplier_id:
        found.append("sem fornecedor")
    return found  # valor pago é opcional: não gera pendência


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
    setor: str | None = None


def _mat_key(matricula) -> str:
    """Matrícula comparável: "076559", " 76559" e 76559 (planilha) são a mesma."""
    return (clean_text(matricula) or "").lstrip("0")


class EmployeeDirectory(dict):
    """matrícula -> registros do colaborador na view (a mesma matrícula pode ter mais de um:
    outra filial, readmissão), com índice por nome para achar o registro ativo de quem trocou
    de matrícula."""

    def __init__(self):
        super().__init__()
        self.by_name: dict[str, list[Employee]] = {}

    def add(self, employee: Employee) -> None:
        self.setdefault(_mat_key(employee.matricula), []).append(employee)
        self.by_name.setdefault(_key(employee.nome), []).append(employee)

    def get(self, matricula, default=None):
        return super().get(_mat_key(matricula), default)


def employees() -> EmployeeDirectory:
    """Colaboradores do snapshot mais recente que tem a view de colaboradores do Protheus.

    Desligado = DEMISSA preenchida. Registro sem data em DEMISSA = colaborador ativo (a coluna
    SITUACAO não é usada: afastamento, férias etc. não são desligamento)."""
    snapshot = (
        M365Snapshot.query.filter(M365Snapshot.employees_count > 0).order_by(M365Snapshot.taken_at.desc()).first()
    )
    result = EmployeeDirectory()
    if snapshot is None:
        return result
    rows = M365SnapshotEmployee.query.filter_by(snapshot_id=snapshot.id).all()
    # Setor (SETOR da VIEW_BI_TI_SRA): vem do snapshot; snapshots anteriores à coluna usam o
    # setor guardado pela leitura de novos admitidos (employee_admissions), pela matrícula.
    fallback = {} if any(e.setor for e in rows) else _setores_admissoes()
    for e in rows:
        if not e.matricula or not e.nome:
            continue
        setor = upper_text(e.setor) or fallback.get(_mat_key(e.matricula))
        result.add(Employee(e.matricula.strip(), upper_text(e.nome), clean_text(e.centro_custo), clean_text(e.filial),
                            e.demissao is not None, e.demissao, setor))
    return result


def _setores_admissoes() -> dict[str, str]:
    from atlas.models import EmployeeAdmission

    result = {}
    rows = (db.session.query(EmployeeAdmission.matricula, EmployeeAdmission.setor)
            .filter(EmployeeAdmission.setor.isnot(None)).order_by(EmployeeAdmission.admitted_on.asc()).all())
    for matricula, setor in rows:  # a admissão mais recente prevalece
        result[_mat_key(matricula)] = upper_text(setor)
    return result


def pick_employee(people: list[Employee], nome: str | None = None) -> Employee | None:
    """Registro que representa a pessoa: com o mesmo nome (se informado e houver) e, entre eles,
    o ativo (sem DEMISSA); só desligado se todos os registros tiverem data de demissão."""
    if nome:
        same = [e for e in people if _key(e.nome) == _key(nome)]
        people = same or (people if len(people) == 1 else [])
    if not people:
        return None
    return sorted(people, key=lambda e: (e.demitido, -(e.demissao or date.min).toordinal()))[0]


def employee_for(lic: SoftwareLicense, directory: EmployeeDirectory) -> Employee | None:
    """Colaborador da licença no cadastro do Protheus, pela matrícula (e pelo nome, se a
    matrícula tiver mais de um registro). Se o registro da matrícula estiver desligado mas
    houver registro ativo com o mesmo nome (transferência/readmissão com outra matrícula),
    vale o ativo."""
    employee = pick_employee(directory.get(lic.matricula) or [], lic.colaborador)
    if (employee is None or employee.demitido) and lic.colaborador:
        active = [e for e in directory.by_name.get(_key(lic.colaborador), []) if not e.demitido]
        if active and (employee is not None or not lic.matricula):
            return active[0]
    return employee


def uso(lic: SoftwareLicense, directory: EmployeeDirectory | None = None) -> str:
    if not (lic.colaborador or lic.matricula):
        return USO_LIVRE
    if directory:
        employee = employee_for(lic, directory)
        if employee and employee.demitido:
            return USO_DESLIGADO
    return USO_EM_USO


# --- operações do dia a dia -------------------------------------------------------------


def log(action: str, performed_by: str, lic: SoftwareLicense | None = None, detail: str | None = None,
        origin: str | None = None, descricao: str | None = None) -> None:
    """Linha do Registro > Licenças. `origin` substitui a origem da licença (ex.: "m365" nas
    movimentações da sincronização com o Microsoft 365)."""
    db.session.add(
        LicenseLog(
            action=action,
            license_id=lic.id if lic else None,
            origin=origin or (lic.origin if lic else None),
            codigo=lic.codigo if lic else None,
            descricao=lic.descricao if lic else descricao,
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
           desde: date | None, observacao: str | None, performed_by: str, source: str = "manual",
           m365_upn: str | None = None) -> None:
    """Troca (ou libera, sem colaborador) quem usa a licença, fechando o uso anterior.
    `m365_upn`: conta Microsoft 365 que passa a ocupar a licença (sincronização M365)."""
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
                                         observacao=observacao, m365_upn=m365_upn, created_by=performed_by[:80]))
    lic.matricula, lic.colaborador, lic.centro_custo = matricula, colaborador, centro_custo
    lic.updated_at = datetime.utcnow()
    lic.updated_by = performed_by[:80]


def delete_license(lic: SoftwareLicense, performed_by: str, detail: str | None = None, origin: str | None = None) -> None:
    """Exclui a licença com o histórico (compras e colaboradores), registrando no Registro
    (sem commit). Mesma rotina da ficha, da exclusão em massa e da sincronização M365."""
    log(LicenseLog.ACTION_DELETE, performed_by, lic, detail, origin=origin)
    LicenseRenewal.query.filter_by(license_id=lic.id).delete()
    LicenseAssignment.query.filter_by(license_id=lic.id).delete()
    db.session.delete(lic)


# --- planilha (atualização em massa: relatório + confirmação) ------------------------------

# Colunas da planilha do ATLAS (modelo e "Baixar para atualizar"), na ordem.
SHEET_COLUMNS = (
    ("Código", "Código da licença no ATLAS. Preenchido: atualiza a licença. Em branco: inclui uma licença nova (o código é gerado)."),
    ("Software", "Nome do software, como no Catálogo. Obrigatório para licença nova."),
    ("Sigla", "Sigla do software (opcional; software novo: forma os códigos, ex.: AEC)."),
    ("Chave", "Chave de ativação. Em branco mantém a chave cadastrada (as chaves nunca saem nas planilhas do ATLAS)."),
    ("Perpétua", "S = perpétua (sem vencimento); N = com vencimento."),
    ("Vencimento", "dd/mm/aaaa. Licença não perpétua sem vencimento: data da NF + 12 meses."),
    ("Valor", "Valor pago, em reais (1.234,56)."),
    ("Fornecedor", "Nome do fornecedor (fornecedor novo entra no Catálogo)."),
    ("CNPJ", "CNPJ do fornecedor (identifica o fornecedor nas notas fiscais)."),
    ("NF", "Número da nota fiscal."),
    ("Data NF", "dd/mm/aaaa. Nova NF sem vencimento na linha: vencimento = data da NF + 12 meses."),
    ("Locado", "S = locada/assinatura; N = não."),
    ("Filial compra", "Filial que comprou."),
    ("Status", "Status livre."),
    ("Matrícula", "Matrícula do colaborador (nome e centro de custo vêm do cadastro do Protheus quando em branco)."),
    ("Colaborador", "Nome do colaborador."),
    ("Centro de custo", "Centro de custo do colaborador."),
    ("Observação", "Substitui a observação da licença."),
)

PURCHASE_FIELDS = ("perpetua", "data_fim", "data_nf", "nota_fiscal", "valor_centavos")
SIMPLE_FIELDS = (  # campo -> rótulo no relatório
    ("valor_centavos", "Valor"),
    ("nota_fiscal", "NF"),
    ("data_nf", "Data da NF"),
    ("locado", "Locado"),
    ("filial_compra", "Filial da compra"),
    ("status", "Status"),
    ("observacao", "Observação"),
)


def _show(name: str, value) -> str:
    if value is None or value == "":
        return "—"
    if isinstance(value, date):
        return value.strftime("%d/%m/%Y")
    if name == "valor_centavos":
        return format_money(value)
    if name == "locado":
        return "Sim" if value else "Não"
    if name == "perpetua":
        return "Perpétua" if value else "Com vencimento"
    return str(value)


def _person(triple) -> str:
    matricula, nome, cc = triple
    text = " ".join(p for p in (matricula, nome) if p)
    return (text + (f" (CC {cc})" if cc else "")) if text else "sem colaborador"


@dataclass
class ImportChange:
    label: str
    before: str
    after: str


@dataclass
class ImportEntry:
    line: int
    codigo: str
    software: str
    lic_id: int | None  # None = licença nova
    changes: list[ImportChange] = field(default_factory=list)
    values: dict = field(default_factory=dict)  # campo do model -> valor a gravar
    product_ref: str | None = None  # "id:<n>" (catálogo) ou "new:<sigla>"
    supplier_ref: str | None = None  # "id:<n>" ou "new:<supplier_key>"
    supplier_nome: str | None = None
    license_key: str | None = None  # chave nova (nunca exibida)
    assignment: tuple | None = None  # (matrícula, colaborador, centro de custo) novo
    auto_due: bool = False  # vencimento calculado (NF + 12 meses)

    @property
    def is_new(self) -> bool:
        return self.lic_id is None

    @property
    def renewal(self) -> bool:
        """Mudou NF/valor/vencimento: vira um período no histórico de compras/renovações."""
        return any(name in self.values for name in PURCHASE_FIELDS)


@dataclass
class ImportPlan:
    filename: str
    entries: list[ImportEntry] = field(default_factory=list)
    unchanged: list[str] = field(default_factory=list)  # códigos sem alteração
    errors: list[str] = field(default_factory=list)
    new_products: dict[str, str] = field(default_factory=dict)  # sigla -> nome
    new_suppliers: dict[str, list] = field(default_factory=dict)  # supplier_key -> [nome, cnpj]
    supplier_cnpjs: dict[int, list] = field(default_factory=dict)  # fornecedor do catálogo sem CNPJ -> [nome, CNPJ]

    @property
    def created(self) -> list[ImportEntry]:
        return [e for e in self.entries if e.is_new]

    @property
    def updated(self) -> list[ImportEntry]:
        return [e for e in self.entries if not e.is_new]

    def fingerprint(self) -> str:
        """Identifica o relatório confirmado: se o banco (ou a planilha) mudar entre o relatório
        e a confirmação, o relatório é refeito e precisa ser confirmado de novo."""
        import hashlib
        import json

        data = json.dumps([
            [[e.line, e.codigo, e.lic_id, e.product_ref, e.supplier_ref, bool(e.license_key), e.assignment,
              sorted((k, str(v)) for k, v in e.values.items()), [(c.label, c.before, c.after) for c in e.changes]]
             for e in self.entries],
            self.unchanged, sorted(self.new_products.items()), sorted(self.new_suppliers.items()),
            sorted(self.supplier_cnpjs.items()),
        ], ensure_ascii=False, default=str)
        return hashlib.sha256(data.encode("utf-8")).hexdigest()[:16]


def read_table(filename: str, data: bytes) -> tuple[list, list[tuple[int, list]]]:
    """(cabeçalho, [(número da linha na planilha, valores)]) de um .xlsx ou .csv."""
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
        raise ValueError("envie uma planilha .xlsx (ou .csv)")
    numbered = [(n, r) for n, r in enumerate(rows, start=1) if any(clean_text(v) for v in r)]
    if not numbered:
        raise ValueError("a planilha está vazia")
    return numbered[0][1], numbered[1:]


def _free_sigla(nome: str, plan: ImportPlan) -> str:
    base = normalize_sigla(re.sub(r"\s+", "", nome))[:10] or "SW"
    sigla, n = base, 2
    while sigla in plan.new_products or SoftwareProduct.query.filter_by(sigla=sigla).first():
        sigla, n = f"{base}{n}", n + 1
    return sigla


def _plan_product(record: dict, plan: ImportPlan) -> tuple[str, str, str] | None:
    """(ref, nome, sigla) do software da linha — do catálogo ou novo. ValueError se o nome e a
    sigla apontarem para softwares diferentes."""
    nome, sigla = record["descricao"], record["grupo"]
    if not (nome or sigla):
        return None
    product = (find_product(sigla=sigla) if sigla else None) or (find_product(nome=nome) if nome else None)
    if product:
        if sigla and product.sigla != sigla:
            raise ValueError(f"o software {product.nome} tem a sigla {product.sigla}, não {sigla}")
        if nome and _key(product.nome) != _key(nome):
            raise ValueError(f"a sigla {sigla} é do software {product.nome}, não {nome} (para renomear, use o Catálogo)")
        return f"id:{product.id}", product.nome, product.sigla
    for s, n in plan.new_products.items():  # software novo que já apareceu em outra linha
        if s == sigla or (nome and _key(n) == _key(nome)):
            if (sigla and s != sigla) or (nome and _key(n) != _key(nome)):
                raise ValueError(f"o software novo {n} está com a sigla {s} em outra linha")
            return f"new:{s}", n, s
    if not nome:
        raise ValueError(f"a sigla {sigla} não está no Catálogo: informe também o nome do software")
    sigla = sigla or _free_sigla(nome, plan)
    plan.new_products[sigla] = nome
    return f"new:{sigla}", nome, sigla


def _plan_supplier(record: dict, plan: ImportPlan) -> tuple[str, str] | None:
    """(ref, nome) do fornecedor da linha — do catálogo (pelo CNPJ ou pelo nome) ou novo."""
    nome, cnpj = record["fornecedor"], record["cnpj"]
    if not (nome or cnpj):
        return None
    supplier = find_supplier(nome, cnpj)
    if supplier:
        if cnpj and supplier.cnpj and supplier.cnpj != cnpj:
            raise ValueError(f"o fornecedor {supplier.nome} tem o CNPJ {supplier.cnpj_fmt}")
        if cnpj and not supplier.cnpj:
            other = plan.supplier_cnpjs.get(supplier.id)
            if other and other[1] != cnpj:
                raise ValueError(f"o fornecedor {supplier.nome} está com outro CNPJ em outra linha")
            plan.supplier_cnpjs[supplier.id] = [supplier.nome, cnpj]
        return f"id:{supplier.id}", supplier.nome
    if not nome:
        raise ValueError(f"o CNPJ {cnpj} não está no Catálogo: informe também o nome do fornecedor")
    key = supplier_key(nome)
    planned = plan.new_suppliers.setdefault(key, [nome, None])
    if cnpj:
        if planned[1] and planned[1] != cnpj:
            raise ValueError(f"o fornecedor novo {planned[0]} está com outro CNPJ em outra linha")
        if any(k != key and v[1] == cnpj for k, v in plan.new_suppliers.items()):
            raise ValueError(f"o CNPJ {cnpj} está em dois fornecedores novos")
        planned[1] = cnpj
    return f"new:{key}", planned[0]


def plan_import(filename: str, data: bytes) -> ImportPlan:
    """Lê a planilha e monta o relatório do que será incluído/alterado, sem gravar nada.

    Código preenchido = atualiza a licença (o código precisa existir); código em branco =
    licença nova com o próximo código da sigla. Coluna ausente ou célula vazia não altera nada.
    Qualquer linha com erro impede a confirmação da planilha inteira."""
    plan = ImportPlan(filename)
    header, rows = read_table(filename, data)
    mapping = map_columns(header)
    present = set(mapping.values())
    if not present & {"descricao", "grupo", "codigo"}:
        raise ValueError("a planilha precisa da coluna Código (para atualizar) ou Software (para incluir)")
    if not rows:
        raise ValueError("a planilha não tem nenhuma licença (só o cabeçalho)")

    by_code = {lic.codigo: lic for lic in SoftwareLicense.query.all()}
    directory = employees() if present & {"matricula", "ident"} else {}
    seen: dict[str, int] = {}
    reserved: set[str] = set()
    for line, raw in rows:
        row = {name: (raw[index] if index < len(raw) else None) for index, name in mapping.items()}
        try:
            record, _warnings = record_from_row(row)
            lic = None
            if record["codigo"]:
                parts = split_code(record["codigo"])
                std = format_code(*parts) if parts else record["codigo"]
                if std in seen:
                    raise ValueError(f"código {std} repetido (também na linha {seen[std]})")
                seen[std] = line
                lic = by_code.get(std)
                if lic is None:
                    raise ValueError(f"código {record['codigo']} não está cadastrado "
                                     "(deixe o Código em branco para incluir uma licença nova)")
            product = _plan_product(record, plan)
            supplier = _plan_supplier(record, plan)
            entry = _plan_entry(line, record, lic, product, supplier, directory, reserved)
        except ValueError as exc:
            plan.errors.append(f"linha {line}: {exc}")
            continue
        if entry.is_new or entry.changes:
            plan.entries.append(entry)
        else:
            plan.unchanged.append(entry.codigo)
    return plan


def _plan_entry(line, record, lic, product, supplier, directory, reserved) -> ImportEntry:
    if lic is None:
        if product is None:
            raise ValueError("informe o Software da licença nova")
        codigo = next_code(product[2], reserved)
        reserved.add(codigo)
        entry = ImportEntry(line, codigo, product[1], None, product_ref=product[0])
    else:
        entry = ImportEntry(line, lic.codigo, lic.descricao or "", lic.id)
        if product and product[0] != f"id:{lic.product_id}":
            raise ValueError(f"a licença {lic.codigo} é do software {lic.descricao}; para trocar o software, use Editar na ficha")

    def change(name, label, new, current):
        if new != current:
            entry.values[name] = new
            entry.changes.append(ImportChange(label, _show(name, current), _show(name, new)))

    if supplier and (lic is None or supplier[0] != f"id:{lic.supplier_id}"):
        entry.supplier_ref, entry.supplier_nome = supplier
        entry.changes.append(ImportChange("Fornecedor", (lic.fornecedor if lic else None) or "—", supplier[1]))
    for name, label in SIMPLE_FIELDS:
        if record[name] is not None:
            change(name, label, record[name], getattr(lic, name) if lic else None)

    # Licenciamento: perpétua, vencimento informado ou NF + 12 meses (automação).
    perpetua = lic.perpetua if lic else None
    data_fim = lic.data_fim if lic else None
    data_nf = entry.values.get("data_nf", lic.data_nf if lic else None)
    if record["perpetua"]:
        perpetua, data_fim = True, None
    elif record["data_fim"]:
        perpetua, data_fim = False, record["data_fim"]
    elif record["perpetua"] is False or (perpetua is False and "data_nf" in entry.values):
        perpetua = False
        if data_nf and (data_fim is None or "data_nf" in entry.values):
            data_fim = suggested_due_date(data_nf)
            entry.auto_due = True
    change("perpetua", "Licenciamento", perpetua, lic.perpetua if lic else None)
    change("data_fim", "Vencimento (NF + 12 meses)" if entry.auto_due else "Vencimento", data_fim, lic.data_fim if lic else None)

    if record["license_key"]:
        current = None
        if lic and lic.license_key_encrypted:
            try:
                current = decrypt_secret(lic.license_key_encrypted)
            except Exception:
                current = None
        if record["license_key"] != current:
            entry.license_key = record["license_key"]
            entry.changes.append(ImportChange("Chave", "cadastrada" if lic and lic.has_key else "—", "nova chave"))

    # Colaborador: a pessoa é a da matrícula (ou do nome, sem matrícula); célula vazia mantém o
    # que já está cadastrado; pessoa nova completa nome/centro de custo pelo cadastro do Protheus.
    matricula, nome, cc = record["matricula"], record["colaborador"], record["centro_custo"]
    if matricula or nome or cc:
        current = (lic.matricula, lic.colaborador, lic.centro_custo) if lic else (None, None, None)
        same = (matricula and matricula == current[0]) or (not matricula and (not nome or _key(nome) == _key(current[1])))
        if same:
            new = (matricula or current[0], nome or current[1], cc or current[2])
        else:
            person = pick_employee(directory.get(matricula) or [], nome)
            new = (matricula, nome or (person.nome if person else None), cc or (person.centro_custo if person else None))
        if new != current:
            entry.assignment = new
            entry.changes.append(ImportChange("Colaborador", _person(current), _person(new)))
    return entry


def apply_import(plan: ImportPlan, performed_by: str) -> tuple[int, int]:
    """Grava o relatório confirmado (sem commit). Devolve (incluídas, alteradas)."""
    now = datetime.utcnow()
    products = {f"new:{s}": get_or_create_product(n, s, performed_by) for s, n in plan.new_products.items()}
    suppliers = {f"new:{k}": get_or_create_supplier(n, c, performed_by) for k, (n, c) in plan.new_suppliers.items()}
    for supplier_id, (_nome, cnpj) in plan.supplier_cnpjs.items():
        supplier = db.session.get(SoftwareSupplier, supplier_id)
        if supplier is not None and not supplier.cnpj:
            supplier.cnpj = cnpj

    def resolve(ref, cache, model):
        if ref is None:
            return None
        if ref not in cache:
            cache[ref] = db.session.get(model, int(ref[3:]))
        return cache[ref]

    for entry in plan.entries:
        if entry.is_new:
            lic = SoftwareLicense(origin=SoftwareLicense.ORIGIN_ATLAS, codigo=entry.codigo, created_by=performed_by[:80],
                                  created_at=now)
            db.session.add(lic)
            link_product(lic, resolve(entry.product_ref, products, SoftwareProduct))
        else:
            lic = db.session.get(SoftwareLicense, entry.lic_id)
            lic.updated_at, lic.updated_by = now, performed_by[:80]
        previous_due = lic.data_fim
        if entry.supplier_ref:
            link_supplier(lic, resolve(entry.supplier_ref, suppliers, SoftwareSupplier))
        for name, value in entry.values.items():
            setattr(lic, name, value)
        if entry.license_key:
            set_key(lic, entry.license_key)
        db.session.flush()
        if entry.renewal or (entry.is_new and entry.supplier_ref):
            db.session.add(LicenseRenewal(
                license_id=lic.id, supplier_id=lic.supplier_id, nota_fiscal=lic.nota_fiscal, data_nf=lic.data_nf,
                valor_centavos=lic.valor_centavos, perpetua=lic.perpetua, data_fim=lic.data_fim,
                data_fim_anterior=None if entry.is_new else previous_due, source=LicenseRenewal.SOURCE_IMPORT,
                created_by=performed_by[:80],
            ))
        if entry.assignment:
            matricula, nome, cc = entry.assignment
            assign(lic, matricula=matricula, colaborador=nome, centro_custo=cc, desde=None, observacao=None,
                   performed_by=performed_by, source=LicenseRenewal.SOURCE_IMPORT)
        log(LicenseLog.ACTION_CREATE if entry.is_new else LicenseLog.ACTION_IMPORT, performed_by, lic,
            f"planilha {plan.filename}, linha {entry.line}" + (": " + ", ".join(c.label for c in entry.changes) if not entry.is_new else ""))
    log(LicenseLog.ACTION_IMPORT, performed_by,
        detail=f"{plan.filename}: {len(plan.created)} incluída(s), {len(plan.updated)} alterada(s), {len(plan.unchanged)} sem alteração")
    return len(plan.created), len(plan.updated)


def sheet_xlsx(licenses: list[SoftwareLicense]) -> bytes:
    """Planilha no formato da importação (sem chaves): vazia = modelo; com licenças = baixar,
    alterar e importar de volta (atualização em massa)."""
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    wb = Workbook()
    ws = wb.active
    ws.title = "Licenças"
    head_font, head_fill = Font(bold=True, color="FFFFFF"), PatternFill("solid", fgColor="1F4E78")
    widths = (12, 30, 10, 26, 9, 12, 12, 30, 20, 10, 12, 8, 13, 12, 11, 32, 15, 40)
    for c, ((title, _help), width) in enumerate(zip(SHEET_COLUMNS, widths), start=1):
        cell = ws.cell(1, c, title)
        cell.font, cell.fill = head_font, head_fill
        ws.column_dimensions[get_column_letter(c)].width = width
    for r, lic in enumerate(licenses, start=2):
        values = (
            lic.codigo, lic.descricao, lic.grupo, None,
            None if lic.perpetua is None else ("S" if lic.perpetua else "N"), lic.data_fim, lic.valor, lic.fornecedor,
            lic.supplier.cnpj_fmt if lic.supplier and lic.supplier.cnpj else None, lic.nota_fiscal, lic.data_nf,
            None if lic.locado is None else ("S" if lic.locado else "N"), lic.filial_compra, lic.status, lic.matricula,
            lic.colaborador, lic.centro_custo, lic.observacao,
        )
        for c, value in enumerate(values, start=1):
            cell = ws.cell(r, c, value)
            if isinstance(value, date):
                cell.number_format = "DD/MM/YYYY"
            elif c == 7 and value is not None:
                cell.number_format = "#,##0.00"
            elif isinstance(value, str):
                cell.number_format = "@"  # matrícula/NF/centro de custo continuam texto ("0447")
    ws.freeze_panes = "B2"
    ws.auto_filter.ref = f"A1:{get_column_letter(len(SHEET_COLUMNS))}{max(len(licenses) + 1, 1)}"

    help_ws = wb.create_sheet("Instruções")
    help_ws.column_dimensions["A"].width, help_ws.column_dimensions["B"].width = 18, 110
    help_ws.append(["Como usar", "Preencha a aba Licenças e importe em Softwares > Contratados > Importar planilha. "
                    "O ATLAS mostra o relatório do que será incluído e alterado antes de gravar."])
    help_ws.append(["", "Célula vazia não apaga nada. Para liberar uma licença ou trocar o software, use a ficha da licença."])
    help_ws.append([])
    help_ws.append(["Coluna", "O que informar"])
    for title, text in SHEET_COLUMNS:
        help_ws.append([title, text])
    for row in help_ws.iter_rows(min_row=4, max_row=4):
        for cell in row:
            cell.font, cell.fill = head_font, head_fill
    for row in help_ws.iter_rows():
        row[1].alignment = Alignment(wrap_text=True, vertical="top")
    buffer = io.BytesIO()
    wb.save(buffer)
    return buffer.getvalue()


def most_common(values) -> str | None:
    counts = Counter(v for v in values if v)
    if not counts:
        return None
    best = max(counts.values())
    return sorted((v for v, c in counts.items() if c == best), key=lambda v: (-len(v), v))[0]
