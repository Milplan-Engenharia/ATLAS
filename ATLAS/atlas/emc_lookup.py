"""Cruzamento Absolute/Protheus x EMC pelo número de série.

Regra de negócio: a chave de conciliação é o número de série, considerando
sempre apenas os últimos 8 dígitos do número de série informado pela EMC.
"""
from atlas.models import EmcContractBranch, EmcContractItem


def normalize_serial_key(serial: str | None) -> str:
    """Últimos 8 dígitos do número de série — chave de conciliação e também o que o ATLAS
    exibe sempre que mostra a série da EMC (filtro Jinja `|emc_serie`)."""
    if not serial:
        return ""
    return serial.strip().upper()[-8:]


def build_emc_info_by_serial() -> dict[str, dict]:
    """Mapa: chave de série (últimos 8 dígitos) -> {"filial", "imobilizado"}.

    Combina o cache local de itens de contrato da EMC (`EmcContractItem`, que já
    traz `imobilizado` diretamente) com o de-para de número de contrato -> filial
    cadastrado em Configurações.
    """
    branch_by_contract = {m.numero_contrato: m.filial for m in EmcContractBranch.query.all()}

    lookup: dict[str, dict] = {}
    for item in EmcContractItem.query.all():
        if not item.serial_key:
            continue
        lookup[item.serial_key] = {
            "filial": branch_by_contract.get(item.numero_contrato),
            "imobilizado": item.imobilizado or None,
        }
    return lookup


def get_emc_info_for_serial(serial: str | None, lookup: dict[str, dict]) -> dict:
    return lookup.get(normalize_serial_key(serial), {})


def branch_names() -> list[str]:
    """Filiais cadastradas em Configurações (opções do filtro "Filial" nas listagens)."""
    return sorted({m.filial for m in EmcContractBranch.query.all() if m.filial})


def build_emc_columns_by_device(devices) -> tuple[dict, dict]:
    """(filial_by_device, imobilizado_by_device) por device_uid, cruzando o número de
    série (últimos 8 dígitos) com o cache da EMC — colunas Filial/Patrimônio das listagens."""
    emc_info_by_serial = build_emc_info_by_serial()
    filial_by_device = {}
    imobilizado_by_device = {}
    for d in devices:
        info = get_emc_info_for_serial(d.serial_number, emc_info_by_serial)
        filial_by_device[d.device_uid] = info.get("filial")
        imobilizado_by_device[d.device_uid] = info.get("imobilizado")
    return filial_by_device, imobilizado_by_device
