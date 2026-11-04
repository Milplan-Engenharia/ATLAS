"""Inconformidades dos módulos agrupadas por filial/obra — relatório por e-mail
(Configurações > Notificações, sami/notifications.py).

Usa a mesma regra de cada módulo (as funções das próprias telas), as mesmas máquinas
(só agente ativo no Absolute) e a mesma filial (contrato da EMC -> de-para Filiais x
contrato). Máquinas sem filial mapeada não entram em nenhum relatório.

Módulos com inconformidade por máquina: Nome do Dispositivo (1), Windows 10 (4) e Softwares (6).
O Envio à Obra (5) não tem inconformidade — é a liberação das máquinas despachadas.

Carência (Configurações > Notificações, `InconformityReportConfig.grace_days`): a máquina só é
contabilizada depois de N dias da data em que o item foi incluído na EMC (`dataInicio` do item
de contrato) — dá tempo à obra de ajustar uma máquina recém-entregue. Item sem data na EMC
entra normalmente.
"""
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

from sami.catalog import MODULE_LABELS
from sami.emc_lookup import build_emc_columns_by_device, normalize_serial_key
from sami.extensions import db
from sami.models import Device, EmcContractItem, InconformityReportConfig
from sami.timezone import today_brasilia

REPORT_MODULES = ("modulo1", "modulo4", "modulo6")

# Título da coluna de detalhe de cada módulo no e-mail.
DETAIL_LABELS = {
    "modulo1": "Nome esperado",
    "modulo4": "Sistema operacional",
    "modulo6": "Softwares não permitidos",
}

# O que é a inconformidade, em uma linha (resumo do e-mail).
DESCRIPTIONS = {
    "modulo1": "Nome da máquina fora do padrão EMC + número de patrimônio",
    "modulo4": "Máquina ainda no Windows 10 (fim do suporte da Microsoft)",
    "modulo6": "Software não permitido (blacklist da TI) instalado",
}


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

    @property
    def total(self) -> int:
        return sum(len(rows) for rows in self.rows_by_module.values())

    @property
    def device_total(self) -> int:
        """Máquinas distintas (a mesma pode ter inconformidade em mais de um módulo)."""
        return len({row.serial_number or row.device_name for rows in self.rows_by_module.values() for row in rows})


def module_label(module_id: str) -> str:
    return MODULE_LABELS.get(module_id, module_id)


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


def collect(modules=REPORT_MODULES, grace_days: int | None = None) -> dict[str, dict[str, list[Row]]]:
    """{filial: {módulo: [linhas]}} de todas as filiais com alguma inconformidade nos módulos pedidos.

    Máquinas ainda dentro da carência (incluídas na EMC há menos de `grace_days` dias; padrão:
    o valor de Configurações) ficam de fora."""
    # Importados aqui: os blueprints importam o Flask inteiro e não são necessários no resto do módulo.
    from sami.blueprints.modulo1 import _is_nonconforming
    from sami.blueprints.modulo4 import _is_windows10
    from sami.blueprints.modulo6 import _summaries
    from sami.software_rules import SoftwareClassifier

    modules = [m for m in modules if m in REPORT_MODULES]
    devices = Device.active_query().order_by(Device.device_name.asc()).all()
    filial_by_device, imobilizado_by_device = build_emc_columns_by_device(devices)
    software = _summaries(devices, SoftwareClassifier()) if "modulo6" in modules else {}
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
        if "modulo6" in modules and software.get(d.device_uid) and software[d.device_uid].blacklisted:
            names = sorted({f"{name} {version}".strip() if version else name for name, version, _ in software[d.device_uid].blacklisted})
            found.append(("modulo6", ", ".join(names)))
        for module_id, detail in found:
            row = Row(d.device_name, d.serial_number, imobilizado, d.current_username, d.last_connected_at, detail, emc_since)
            result.setdefault(filial, {}).setdefault(module_id, []).append(row)
    return result


def branch_report(filial: str, modules: list[str], collected: dict | None = None) -> BranchReport:
    """Relatório de uma filial só com os módulos ligados para ela (na ordem de REPORT_MODULES)."""
    collected = collect(modules) if collected is None else collected
    by_module = collected.get(filial, {})
    return BranchReport(filial, {m: by_module.get(m, []) for m in REPORT_MODULES if m in modules})
