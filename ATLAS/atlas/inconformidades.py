"""Inconformidades dos módulos agrupadas por filial/obra — relatório por e-mail
(Configurações > Notificações, atlas/notifications.py).

Usa a mesma regra de cada módulo (as funções das próprias telas), as mesmas máquinas
(só agente ativo no Absolute) e a mesma filial (contrato da EMC -> de-para Filiais x
contrato). Máquinas sem filial mapeada não entram em nenhum relatório.

Módulos com inconformidade por máquina: Nome do Dispositivo (1), Windows 10 (4), Endpoint de
Segurança (sophos) e Softwares (6). No Endpoint de Segurança a máquina só entra depois de
`SophosConfig.report_days` dias sem Sophos ou com o Sophos com problema (histórico de situações).
O Envio à Obra (5) não tem inconformidade — é a liberação das máquinas despachadas.

Além das máquinas, cada filial pode receber (chave por filial, como os módulos):
- "licencas": licenças de software dos usuários da obra que vencem dentro da maior antecedência
  do aviso de licenças (só softwares com o aviso ligado no Catálogo);
- "telefonia": linhas da view de movimentação das linhas do Protheus com colaborador demitido
  (RA_DEMISSA) e sem devolução (ZZ4_DTFIM em branco), menos as da lista de exceções
  (Configurações > Notificações > Telefonia).

Carência (Configurações > Notificações, `InconformityReportConfig.grace_days`): a máquina só é
contabilizada depois de N dias da data em que o item foi incluído na EMC (`dataInicio` do item
de contrato) — dá tempo à obra de ajustar uma máquina recém-entregue. Item sem data na EMC
entra normalmente.
"""
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

from atlas.catalog import MODULE_LABELS
from atlas.emc_lookup import build_emc_columns_by_device, normalize_serial_key
from atlas.extensions import db
from atlas.models import Device, EmcContractItem, InconformityReportConfig
from atlas.timezone import today_brasilia

REPORT_MODULES = ("modulo1", "modulo4", "sophos", "modulo6", "licencas", "telefonia")
# Inconformidades por máquina (Absolute + EMC). As outras são listas próprias (TABLE_HEADERS).
DEVICE_MODULES = ("modulo1", "modulo4", "sophos", "modulo6")

# Itens que não são módulos do menu: rótulo da coluna/seção.
EXTRA_LABELS = {
    "licencas": "Licenças de software vencendo",
    "telefonia": "Linhas de colaboradores demitidos",
}

# Título da coluna de detalhe de cada módulo no e-mail.
DETAIL_LABELS = {
    "modulo1": "Nome esperado",
    "modulo4": "Sistema operacional",
    "sophos": "Situação do Sophos",
    "modulo6": "Softwares não permitidos",
}

# Colunas das listas que não são de máquinas.
TABLE_HEADERS = {
    "licencas": ("Vencimento", "Faltam", "Software", "Código", "Fornecedor", "Colaborador", "Centro de custo"),
    "telefonia": ("Linha", "Colaborador", "Matrícula", "Demissão", "Com a linha desde", "Aparelho"),
}

# O que é a inconformidade, em uma linha (resumo do e-mail).
DESCRIPTIONS = {
    "modulo1": "Nome da máquina fora do padrão EMC + número de patrimônio",
    "modulo4": "Máquina ainda no Windows 10 (fim do suporte da Microsoft)",
    "sophos": "Máquina sem o Sophos (antivírus corporativo) ou com o Sophos com problema",
    "modulo6": "Software não permitido (blacklist da TI) instalado",
    "licencas": "Licença de software dos usuários da obra vencendo (softwares com o aviso ligado no Catálogo)",
    "telefonia": "Linha telefônica ainda com colaborador demitido no Protheus (demissão preenchida e sem data de devolução)",
}

UNITS = {"licencas": "licença(s)", "telefonia": "linha(s)"}


@dataclass
class Row:
    device_name: str | None
    serial_number: str | None
    imobilizado: str | None
    current_username: str | None
    last_connected_at: datetime | None
    detail: str
    emc_since: date | None = None  # inclusão do item na EMC (dataInicio)


@dataclass
class BranchReport:
    filial: str
    rows_by_module: dict[str, list[Row]] = field(default_factory=dict)
    # Listas que não são de máquinas (licenças, linhas): módulo -> linhas já em texto (TABLE_HEADERS).
    tables: dict[str, list[tuple]] = field(default_factory=dict)
    # Módulo que não pôde ser conferido (ex.: Protheus fora do ar) -> motivo, avisado no e-mail.
    errors: dict[str, str] = field(default_factory=dict)

    @property
    def total(self) -> int:
        return sum(len(rows) for rows in self.rows_by_module.values()) + sum(len(r) for r in self.tables.values())

    @property
    def device_total(self) -> int:
        """Máquinas distintas (a mesma pode ter inconformidade em mais de um módulo)."""
        return len({row.serial_number or row.device_name for rows in self.rows_by_module.values() for row in rows})

    @property
    def sections(self) -> list[str]:
        """Módulos do relatório, na ordem de REPORT_MODULES."""
        return [m for m in REPORT_MODULES if m in self.rows_by_module or m in self.tables]

    def count(self, module_id: str) -> int:
        return len(self.rows_by_module.get(module_id) or self.tables.get(module_id) or [])


class Collected(dict):
    """{filial: {módulo: [linhas]}} + os módulos que falharam (`errors`, iguais para todas as filiais)."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.errors: dict[str, str] = {}


def module_label(module_id: str) -> str:
    return EXTRA_LABELS.get(module_id) or MODULE_LABELS.get(module_id, module_id)


def unit(module_id: str) -> str:
    return UNITS.get(module_id, "máquina(s)")


def parse_emc_date(value: str | None) -> date | None:
    """dataInicio da EMC ("dd/mm/aaaa"; aceita também "aaaa-mm-dd")."""
    for fmt in ("%d/%m/%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime((value or "").strip()[:10], fmt).date()
        except ValueError:
            continue
    return None


def emc_since_by_serial() -> dict[str, date]:
    """Chave de série (últimos 8 dígitos) -> data de inclusão do item na EMC."""
    result = {}
    for serial_key, data_inicio in db.session.query(EmcContractItem.serial_key, EmcContractItem.data_inicio):
        parsed = parse_emc_date(data_inicio)
        if serial_key and parsed:
            result[serial_key] = parsed
    return result


def configured_grace_days() -> int:
    cfg = db.session.get(InconformityReportConfig, 1)
    return max(cfg.grace_days or 0, 0) if cfg else 0


def collect(modules=REPORT_MODULES, grace_days: int | None = None) -> Collected:
    """{filial: {módulo: [linhas]}} de todas as filiais com alguma inconformidade nos módulos pedidos.

    Máquinas ainda dentro da carência (incluídas na EMC há menos de `grace_days` dias; padrão:
    o valor de Configurações) ficam de fora. A telefonia lê a view do Protheus na hora: se falhar,
    o erro fica em `errors` e o relatório sai com o aviso."""
    modules = [m for m in modules if m in REPORT_MODULES]
    result = Collected(_collect_devices(modules, grace_days) if set(modules) & set(DEVICE_MODULES) else {})
    if "licencas" in modules:
        for filial, rows in expiring_licenses_by_branch().items():
            result.setdefault(filial, {})["licencas"] = rows
    if "telefonia" in modules:
        try:
            by_branch = dismissed_lines_by_branch()
        except Exception as exc:  # Protheus fora do ar, view sem a coluna etc.
            db.session.rollback()
            result.errors["telefonia"] = str(exc)
        else:
            for filial, rows in by_branch.items():
                result.setdefault(filial, {})["telefonia"] = rows
    return result


def expiring_licenses_by_branch(today: date | None = None) -> dict[str, list[tuple]]:
    """Licenças que vencem dentro da maior antecedência de Notificações > Licenças de software
    vencendo (padrão 30 dias), só dos softwares com o aviso ligado no Catálogo, na filial/obra do
    usuário da licença (a mesma regra do aviso às obras)."""
    from atlas.notifications import get_license_config, license_branches, licenses_expiring_notified

    today = today or today_brasilia()
    licenses = licenses_expiring_notified(max(get_license_config().day_list or [30]), today)
    filial_by_license = license_branches(licenses)
    result: dict[str, list[tuple]] = {}
    for lic in sorted(licenses, key=lambda l: (l.data_fim, l.descricao or "", l.codigo)):
        filial = filial_by_license.get(lic.id)
        if not filial:
            continue
        left = (lic.data_fim - today).days
        result.setdefault(filial, []).append((
            lic.data_fim.strftime("%d/%m/%Y"), "hoje" if left == 0 else f"{left} dia(s)", lic.descricao or "",
            lic.codigo, lic.fornecedor or "", " - ".join(p for p in (lic.matricula, lic.colaborador) if p),
            lic.centro_custo or "",
        ))
    return result


def dismissed_lines_by_branch(rows: list[dict] | None = None) -> dict[str, list[tuple]]:
    """Linhas da view de movimentação das linhas (Conexões > Protheus, "Faturamento Telefonia")
    cujo colaborador está demitido (RA_DEMISSA preenchida) e que continuam com ele (ZZ4_DTFIM em
    branco), na filial/obra do colaborador. Linhas da lista de exceções (Notificações > Telefonia)
    ficam de fora."""
    from atlas import telefonia as tel
    from atlas.models import TelecomReportException
    from atlas.notifications import branch_for

    rows = tel.read_assignments_view() if rows is None else rows
    if not rows:
        return {}
    keys = {str(k or "").strip().upper() for k in rows[0]}
    missing = {"ZAC_NUMERO", "RA_DEMISSA", "ZZ4_DTFIM"} - keys
    if missing:
        raise ValueError(f"a view das linhas não tem a(s) coluna(s) {', '.join(sorted(missing))}")
    ignored = {e.line for e in TelecomReportException.query.all()}
    result: dict[str, list[tuple]] = {}
    seen = set()
    for raw in rows:
        row = {str(k or "").strip().upper(): v for k, v in raw.items()}
        line = tel.normalize_line(row.get("ZAC_NUMERO"))
        dismissed = tel._date(row.get("RA_DEMISSA"))
        if not line or line in ignored or not dismissed or tel._date(row.get("ZZ4_DTFIM")):
            continue
        filial = tel.cost_center(str(row.get("RA_FILIAL") or ""))
        if not filial:
            continue
        matricula = tel._text(row.get("RA_MAT"), 20) or ""
        if (line, matricula) in seen:
            continue
        seen.add((line, matricula))
        filial = branch_for(filial, tel._text(row.get("RA_CC") or row.get("CENTRO_CUSTO"), 30))
        start = tel._date(row.get("ZZ4_DTINI"))
        result.setdefault(filial, []).append((
            tel._phone(line), (tel._text(row.get("RA_NOME"), 120) or "").title(), matricula,
            dismissed.strftime("%d/%m/%Y"), start.strftime("%d/%m/%Y") if start else "",
            tel._text(row.get("ZZ4_DESCPT"), 200) or "",
        ))
    for items in result.values():
        items.sort(key=lambda r: (datetime.strptime(r[3], "%d/%m/%Y"), r[0]))
    return result


def _collect_devices(modules: list[str], grace_days: int | None) -> dict[str, dict[str, list[Row]]]:
    # Importados aqui: os blueprints importam o Flask inteiro e não são necessários no resto do módulo.
    from atlas.blueprints.modulo1 import _is_nonconforming
    from atlas.blueprints.modulo4 import _is_windows10
    from atlas.blueprints.modulo6 import _summaries
    from atlas.software_rules import SoftwareClassifier

    devices = Device.active_query().order_by(Device.device_name.asc()).all()
    filial_by_device, imobilizado_by_device = build_emc_columns_by_device(devices)
    software = _summaries(devices, SoftwareClassifier()) if "modulo6" in modules else {}
    sophos_rows = _sophos_overdue(devices) if "sophos" in modules else {}
    grace_days = configured_grace_days() if grace_days is None else max(grace_days, 0)
    since_by_serial = emc_since_by_serial()
    # Incluída na EMC até esta data = carência cumprida.
    cutoff = today_brasilia() - timedelta(days=grace_days)

    result: dict[str, dict[str, list[Row]]] = {}
    for d in devices:
        filial = filial_by_device.get(d.device_uid)
        if not filial:
            continue
        emc_since = since_by_serial.get(normalize_serial_key(d.serial_number))
        if grace_days and emc_since and emc_since > cutoff:
            continue  # ainda na carência
        imobilizado = imobilizado_by_device.get(d.device_uid)
        found = []
        if "modulo1" in modules and _is_nonconforming(d.device_name):
            found.append(("modulo1", f"EMC{imobilizado}" if imobilizado else "EMC + nº do patrimônio"))
        if "modulo4" in modules and _is_windows10(d):
            found.append(("modulo4", d.os_name or "Windows 10"))
        if "sophos" in modules and d.device_uid in sophos_rows:
            found.append(("sophos", sophos_rows[d.device_uid]))
        if "modulo6" in modules and software.get(d.device_uid) and software[d.device_uid].blacklisted:
            names = sorted({f"{name} {version}".strip() if version else name for name, version, _ in software[d.device_uid].blacklisted})
            found.append(("modulo6", ", ".join(names)))
        for module_id, detail in found:
            row = Row(d.device_name, d.serial_number, imobilizado, d.current_username, d.last_connected_at, detail, emc_since)
            result.setdefault(filial, {}).setdefault(module_id, []).append(row)
    return result


def _sophos_overdue(devices) -> dict[str, str]:
    """{device_uid: detalhe} das máquinas sem Sophos ou com problema há pelo menos o prazo de
    Configurações > Conexões > Sophos (desde quando: histórico de situações)."""
    from atlas import sophos

    current = sophos.situations(devices)
    if not current:
        return {}
    since = sophos.since_by_device(current)
    cutoff = datetime.utcnow() - timedelta(days=max(sophos.get_config().report_days or 0, 0))
    result = {}
    for uid, sit in current.items():
        if sit.situacao in sophos.INCONFORMES and uid in since and since[uid] <= cutoff:
            result[uid] = f"{sit.detail} (desde {since[uid].strftime('%d/%m/%Y')})"
    return result


def branch_report(filial: str, modules: list[str], collected: dict | None = None) -> BranchReport:
    """Relatório de uma filial só com os módulos ligados para ela (na ordem de REPORT_MODULES)."""
    collected = collect(modules) if collected is None else collected
    by_module = collected.get(filial, {})
    errors = getattr(collected, "errors", {})
    return BranchReport(
        filial,
        {m: by_module.get(m, []) for m in DEVICE_MODULES if m in modules},
        {m: by_module.get(m, []) for m in REPORT_MODULES if m in modules and m not in DEVICE_MODULES},
        {m: errors[m] for m in modules if m in errors},
    )
