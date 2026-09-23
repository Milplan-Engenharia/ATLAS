"""Sincronização dos caches locais (Absolute + EMC) usada pelo botão "Atualizar
dados". Mesma lógica de cache para as duas integrações: upsert por chave estável
da fonte + registro de `SyncState` (data/hora, quem atualizou, quantidade).

Compartilhado entre módulos — todo módulo cujo "Atualizar dados" precise desses
dados deve chamar `sync_all`, em vez de duplicar a lógica de sincronização.
"""
from dataclasses import dataclass
from datetime import datetime

from sami.absolute_client import AbsoluteApiError, AbsoluteClient, parse_absolute_datetime
from sami.emc_client import EmcApiError, EmcClient
from sami.emc_lookup import normalize_serial_key
from sami.extensions import db
from sami.models import AbsoluteCredential, Device, EmcContractItem, EmcCredential, SyncState
from sami.security import decrypt_secret


@dataclass
class SyncResult:
    absolute_count: int | None = None
    absolute_error: str | None = None
    emc_count: int | None = None
    emc_error: str | None = None


def _get_or_create_sync_state(source: str) -> SyncState:
    state = SyncState.query.filter_by(source=source).first()
    if state is None:
        state = SyncState(source=source)
        db.session.add(state)
    return state


def sync_absolute(performed_by: str) -> tuple[int | None, str | None]:
    cred = db.session.get(AbsoluteCredential, 1)
    if not cred or not cred.is_configured():
        return None, "credenciais não configuradas."

    try:
        secret_key = decrypt_secret(cred.secret_key_encrypted)
        client = AbsoluteClient(cred.token_id, secret_key, cred.region)
        devices = client.list_devices()
    except AbsoluteApiError as exc:
        return None, str(exc)
    except Exception as exc:
        return None, f"erro inesperado: {exc}"

    seen_uids = set()
    for item in devices:
        device_uid = item.get("deviceUid")
        if not device_uid:
            continue
        seen_uids.add(device_uid)

        device = db.session.get(Device, device_uid)
        if device is None:
            device = Device(device_uid=device_uid)
            db.session.add(device)

        device.esn = item.get("esn")
        device.device_name = item.get("deviceName")
        device.serial_number = item.get("serialNumber")
        device.current_username = item.get("currentUsername")
        device.agent_status = item.get("agentStatus")
        # deviceStatus só vem preenchido (objeto {type, reported, emailContacts})
        # quando o dispositivo está reportado como MISSING/STOLEN no Absolute.
        device_status = item.get("deviceStatus")
        device.device_status = device_status.get("type") if isinstance(device_status, dict) else device_status

        operating_system = item.get("operatingSystem") or {}
        device.os_name = operating_system.get("name")
        device.os_build = operating_system.get("build")

        device.last_connected_at = parse_absolute_datetime(item.get("lastConnectedDateTimeUtc"))

        device.last_synced_at = datetime.utcnow()

    state = _get_or_create_sync_state("absolute")
    state.last_synced_at = datetime.utcnow()
    state.last_synced_by = performed_by
    state.device_count = len(seen_uids)

    return len(seen_uids), None


def sync_emc(performed_by: str) -> tuple[int | None, str | None]:
    cred = db.session.get(EmcCredential, 1)
    if not cred or not cred.is_configured():
        return None, "credenciais não configuradas."

    try:
        api_key = decrypt_secret(cred.api_key_encrypted)
        client = EmcClient(cred.cnpj, api_key)
        items = client.list_contract_items()
    except EmcApiError as exc:
        return None, str(exc)
    except Exception as exc:
        return None, f"erro inesperado: {exc}"

    seen_series = set()
    for item in items:
        serie = str(item.get("serie") or "").strip()
        if not serie:
            continue
        seen_series.add(serie)

        contract_item = db.session.get(EmcContractItem, serie)
        if contract_item is None:
            contract_item = EmcContractItem(serie=serie)
            db.session.add(contract_item)

        contract_item.serial_key = normalize_serial_key(serie)
        contract_item.numero_contrato = str(item.get("numeroContrato") or "")
        contract_item.imobilizado = str(item.get("imobilizado") or "")
        contract_item.modelo = item.get("modelo")
        contract_item.valor = item.get("valor")
        contract_item.data_inicio = item.get("dataInicio")
        contract_item.cnpj = item.get("cnpj")
        contract_item.last_synced_at = datetime.utcnow()

    state = _get_or_create_sync_state("emc")
    state.last_synced_at = datetime.utcnow()
    state.last_synced_by = performed_by
    state.device_count = len(seen_series)

    return len(seen_series), None


def sync_all(performed_by: str) -> SyncResult:
    result = SyncResult()
    result.absolute_count, result.absolute_error = sync_absolute(performed_by)
    result.emc_count, result.emc_error = sync_emc(performed_by)
    db.session.commit()
    return result
