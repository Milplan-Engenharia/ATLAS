"""Licenças de software contratadas (Softwares > Contratados).

Fontes (tabela `software_licenses`, model SoftwareLicense):
- Protheus: view configurada em Configurações > Conexões > Protheus para a funcionalidade
  "Softwares contratados" (padrão VIEW_BI_TI_SOFT, tabela ZZY). `sync_from_protheus`
  regrava a cópia local: upsert por ZZY_CODIGO + poda do que a view não trouxe mais (nunca
  apaga se a view vier vazia — mesma salvaguarda dos outros caches);
- SAMI: importação de planilha .xlsx/.csv (`import_file`) e cadastro na tela. A
  atualização do Protheus nunca mexe nessas.

Colunas reconhecidas (view e planilha): os nomes da view (ZZY_GRUPO, ZZY_CODIGO, ...) ou os
rótulos da tela (Grupo, Código, Software...), sem diferenciar maiúsculas/acentos.
IDENT = "<centro de custo> - <matrícula> - <nome>" do colaborador que usa a licença.
"""
import csv
import io
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import date, datetime

from sami.extensions import db
from sami.models import LicenseLog, SoftwareLicense, SyncState
from sami.security import decrypt_secret, encrypt_secret
from sami.timezone import today_brasilia

PROTHEUS_FEATURE = "contratados"
SYNC_SOURCE = "protheus"  # SyncState/SourceSchedule da fonte "View do Protheus"

EXPIRING_DAYS = 30  # "vencendo": faltam até 30 dias (tela Início, situação, filtro)

SITUACAO_VENCIDA = "Vencida"
SITUACAO_VENCENDO = f"Vence em até {EXPIRING_DAYS} dias"
SITUACAO_EM_DIA = "Em dia"
SITUACAO_SEM_VENCIMENTO = "Sem vencimento"
SITUACAO_LABELS = (SITUACAO_VENCIDA, SITUACAO_VENCENDO, SITUACAO_EM_DIA, SITUACAO_SEM_VENCIMENTO)

USO_EM_USO = "Em uso"
USO_LIVRE = "Sem colaborador"


def _key(text: str) -> str:
    """Nome de coluna comparável: sem acentos, minúsculo, só letras/números."""
    text = unicodedata.normalize("NFKD", str(text or ""))
    text = "".join(ch for ch in text if not unicodedata.combining(ch)).casefold()
    return re.sub(r"[^a-z0-9]", "", text)


# campo do model -> nomes aceitos (view do Protheus e cabeçalhos de planilha).
COLUMN_ALIASES = {
    "grupo": ("ZZY_GRUPO", "Grupo"),
    "codigo": ("ZZY_CODIGO", "Código", "Codigo", "Código da licença"),
    "descricao": ("ZZY_DESCRI", "Software", "Descrição", "Descricao"),
    "license_key": ("ZZY_LICENC", "Chave", "Chave de ativação", "Licença", "Licenca", "Chave da licença"),
    "locado": ("ZZY_LOCADO", "Locado", "Locada", "Alugada"),
    "nota_fiscal": ("ZZY_NF", "NF", "Nota fiscal", "Nota"),
    "fornecedor": ("ZZY_FORNEC", "Fornecedor"),
    "data_nf": ("ZZY_DTNF", "Data NF", "Data da NF", "Data da nota", "Data nota fiscal"),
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
    "grupo": 50, "codigo": 50, "descricao": 255, "nota_fiscal": 50, "fornecedor": 255,
    "filial_compra": 50, "status": 50, "ident": 500, "centro_custo": 50, "matricula": 20, "colaborador": 255,
}


# --- conversão de valores --------------------------------------------------------------


def clean_text(value) -> str | None:
    if value is None:
        return None
    if isinstance(value, float) and value.is_integer():
        value = int(value)  # planilha: NF/código numéricos viram 57318.0
    text = " ".join(str(value).split()) if not isinstance(value, str) else value.strip()
    return text or None


def parse_date(value) -> date | None:
    """Datas do Protheus (AAAAMMDD), da planilha (dd/mm/aaaa, aaaa-mm-dd ou célula de data)."""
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


def parse_bool(value) -> bool | None:
    text = _key(value)
    if not text:
        return None
    if text in ("s", "sim", "y", "yes", "1", "true", "verdadeiro", "x"):
        return True
    if text in ("n", "nao", "no", "0", "false", "falso"):
        return False
    raise ValueError(f"valor inválido para Locado: \"{value}\" (use S ou N)")


def split_ident(ident: str | None) -> tuple[str | None, str | None, str | None]:
    """"0447 - 117738 - MANASSES DE LAIA CASSIM" -> ("0447", "117738", "MANASSES DE LAIA CASSIM")."""
    text = clean_text(ident)
    if not text:
        return None, None, None
    parts = [p.strip() for p in text.split(" - ", 2)]
    if len(parts) == 3:
        return parts[0] or None, parts[1] or None, parts[2] or None
    return None, None, text  # formato inesperado: mostra tudo como nome


def record_from_row(row: dict) -> dict:
    """Linha (view ou planilha, já com chaves = campos do model) -> valores do model."""
    record = {}
    for name in ("grupo", "codigo", "descricao", "nota_fiscal", "fornecedor", "filial_compra", "status",
                 "ident", "centro_custo", "matricula", "colaborador"):
        value = clean_text(row.get(name))
        record[name] = value[: TEXT_LIMITS[name]] if value else None
    record["observacao"] = clean_text(row.get("observacao"))
    record["license_key"] = clean_text(row.get("license_key"))
    record["locado"] = parse_bool(row.get("locado"))
    record["data_nf"] = parse_date(row.get("data_nf"))
    record["data_fim"] = parse_date(row.get("data_fim"))
    if record["ident"]:
        cc, matricula, nome = split_ident(record["ident"])
        record["centro_custo"] = record["centro_custo"] or cc
        record["matricula"] = record["matricula"] or matricula
        record["colaborador"] = record["colaborador"] or nome
    return record


def apply_record(lic: SoftwareLicense, record: dict) -> None:
    for name, value in record.items():
        if name == "license_key":
            lic.license_key_encrypted = encrypt_secret(value) if value else None
        elif name == "observacao" and lic.origin == SoftwareLicense.ORIGIN_PROTHEUS:
            continue
        else:
            setattr(lic, name, value)


def map_columns(names) -> dict[int, str]:
    """posição da coluna -> campo do model (colunas desconhecidas são ignoradas)."""
    mapping = {}
    for index, name in enumerate(names):
        field_name = _ALIAS_TO_FIELD.get(_key(name))
        if field_name and field_name not in mapping.values():
            mapping[index] = field_name
    return mapping


# --- situação ----------------------------------------------------------------------------


def days_left(lic: SoftwareLicense, today: date | None = None) -> int | None:
    if lic.data_fim is None:
        return None
    return (lic.data_fim - (today or today_brasilia())).days


def situacao(lic: SoftwareLicense, today: date | None = None) -> str:
    left = days_left(lic, today)
    if left is None:
        return SITUACAO_SEM_VENCIMENTO
    if left < 0:
        return SITUACAO_VENCIDA
    if left <= EXPIRING_DAYS:
        return SITUACAO_VENCENDO
    return SITUACAO_EM_DIA


def uso(lic: SoftwareLicense) -> str:
    return USO_EM_USO if (lic.colaborador or lic.matricula) else USO_LIVRE


def expiring(days: int = EXPIRING_DAYS, today: date | None = None) -> list[SoftwareLicense]:
    """Licenças que vencem de hoje até `days` dias, da mais próxima para a mais distante."""
    today = today or today_brasilia()
    rows = SoftwareLicense.query.filter(SoftwareLicense.data_fim.isnot(None), SoftwareLicense.data_fim >= today).all()
    return sorted((lic for lic in rows if days_left(lic, today) <= days), key=lambda lic: (lic.data_fim, lic.descricao or ""))


def reveal_key(lic: SoftwareLicense, performed_by: str) -> str | None:
    """Chave em claro + registro de quem viu (sem commit)."""
    if not lic.license_key_encrypted:
        return None
    log(LicenseLog.ACTION_VIEW_KEY, performed_by, lic)
    return decrypt_secret(lic.license_key_encrypted)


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


# --- Protheus ----------------------------------------------------------------------------


@dataclass
class SyncResult:
    count: int | None = None
    removed: int = 0
    skipped: int = 0  # linhas sem código
    error: str | None = None


def sync_from_protheus(performed_by: str) -> SyncResult:
    """Regrava as licenças de origem Protheus a partir da view configurada (sem commit)."""
    from sami import protheus  # pymssql só é carregado quando o Protheus é usado

    result = SyncResult()
    view = protheus.get_views().get(PROTHEUS_FEATURE)
    try:
        query = protheus.build_query(view.view_name or "", view.custom_sql)
        conn = protheus.connect()
    except protheus.ProtheusError as exc:
        result.error = str(exc)
        return result
    try:
        cursor = conn.cursor()
        cursor.execute(query)
        columns = [col[0] or "" for col in cursor.description or []]
        rows = cursor.fetchall()
    except Exception as exc:
        result.error = f"erro na consulta: {protheus._db_message(exc)}"
        return result
    finally:
        try:
            conn.rollback()
        finally:
            conn.close()

    mapping = map_columns(columns)
    if "codigo" not in mapping.values():
        result.error = "a view não tem a coluna ZZY_CODIGO (código da licença)"
        return result

    existing = {
        lic.codigo: lic
        for lic in SoftwareLicense.query.filter_by(origin=SoftwareLicense.ORIGIN_PROTHEUS).all()
    }
    seen = set()
    now = datetime.utcnow()
    for raw in rows:
        row = {name: raw[index] for index, name in mapping.items()}
        try:
            record = record_from_row(row)
        except ValueError:
            # Data/flag fora do padrão numa linha do Protheus: grava o resto, sem o campo.
            record = record_from_row({k: v for k, v in row.items() if k not in ("data_nf", "data_fim", "locado")})
        if not record["codigo"]:
            result.skipped += 1
            continue
        record.pop("observacao", None)
        lic = existing.get(record["codigo"])
        if lic is None:
            lic = SoftwareLicense(origin=SoftwareLicense.ORIGIN_PROTHEUS, codigo=record["codigo"], created_by=performed_by[:80])
            db.session.add(lic)
            existing[record["codigo"]] = lic
        apply_record(lic, record)
        lic.last_synced_at = now
        seen.add(record["codigo"])

    if seen:
        for codigo, lic in existing.items():
            if codigo not in seen:
                db.session.delete(lic)
                result.removed += 1

    state = SyncState.query.filter_by(source=SYNC_SOURCE).first()
    if state is None:
        state = SyncState(source=SYNC_SOURCE)
        db.session.add(state)
    state.last_synced_at = now
    state.last_synced_by = performed_by[:80]
    state.device_count = len(seen)
    result.count = len(seen)
    return result


# --- planilha ----------------------------------------------------------------------------


@dataclass
class ImportResult:
    created: int = 0
    updated: int = 0
    errors: list[str] = field(default_factory=list)

    @property
    def total(self) -> int:
        return self.created + self.updated


def _read_rows(filename: str, data: bytes) -> tuple[list, list[list]]:
    """(cabeçalho, linhas) de um .xlsx ou .csv."""
    name = filename.lower()
    if name.endswith(".xlsx"):
        from openpyxl import load_workbook

        try:
            workbook = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
        except Exception as exc:
            raise ValueError(f"não foi possível abrir a planilha: {exc}") from exc
        sheet = workbook.worksheets[0]
        rows = [list(r) for r in sheet.iter_rows(values_only=True)]
        workbook.close()
    elif name.endswith(".csv"):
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
    """Importa a planilha como licenças de origem SAMI: código já cadastrado no SAMI é
    atualizado, código novo é incluído. Qualquer linha com erro cancela a importação inteira
    (nada é gravado) — corrija a planilha e envie de novo. Sem commit."""
    result = ImportResult()
    header, rows = _read_rows(filename, data)
    mapping = map_columns(header)
    if "codigo" not in mapping.values():
        raise ValueError("a planilha precisa de uma coluna \"Código\" (ou ZZY_CODIGO)")

    # Só as colunas que a planilha tem: faltar a coluna "Chave" não apaga a chave já cadastrada.
    present = set(mapping.values())
    if "ident" in present:
        present |= {"centro_custo", "matricula", "colaborador"}

    existing = {lic.codigo: lic for lic in SoftwareLicense.query.filter_by(origin=SoftwareLicense.ORIGIN_SAMI).all()}
    seen = set()
    records = []
    for line, raw in enumerate(rows, start=2):
        row = {name: (raw[index] if index < len(raw) else None) for index, name in mapping.items()}
        try:
            record = record_from_row(row)
        except ValueError as exc:
            result.errors.append(f"linha {line}: {exc}")
            continue
        if not record["codigo"]:
            result.errors.append(f"linha {line}: código vazio")
            continue
        if record["codigo"] in seen:
            result.errors.append(f"linha {line}: código {record['codigo']} repetido na planilha")
            continue
        seen.add(record["codigo"])
        records.append({k: v for k, v in record.items() if k in present})
    if result.errors:
        return result

    now = datetime.utcnow()
    for record in records:
        lic = existing.get(record["codigo"])
        if lic is None:
            lic = SoftwareLicense(origin=SoftwareLicense.ORIGIN_SAMI, codigo=record["codigo"],
                                  created_by=performed_by[:80], created_at=now)
            db.session.add(lic)
            result.created += 1
        else:
            result.updated += 1
            lic.updated_at = now
            lic.updated_by = performed_by[:80]
        apply_record(lic, record)
    log(LicenseLog.ACTION_IMPORT, performed_by, detail=f"{filename}: {result.created} incluída(s), {result.updated} atualizada(s)")
    return result
