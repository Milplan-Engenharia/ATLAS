"""Cruzamento Absolute/Protheus x EMC pelo número de série.

Regra de negócio: a chave de conciliação é o número de série, considerando
sempre apenas os últimos 8 dígitos do número de série informado pela EMC.
"""
from sami.models import EmcContractBranch, EmcContractItem


def normalize_serial_key(serial: str | None) -> str:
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
