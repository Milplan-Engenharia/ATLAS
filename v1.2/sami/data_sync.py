"""Sincronização dos caches locais (Absolute + EMC) usada pelo botão "Atualizar
dados". Mesma lógica de cache para as duas integrações: upsert por chave estável
da fonte + registro de `SyncState` (data/hora, quem atualizou, quantidade).

Compartilhado entre módulos — todo módulo cujo "Atualizar dados" precise desses
dados deve chamar `sync_all`, em vez de duplicar a lógica de sincronização.
"""
import os
from dataclasses import dataclass, field
from datetime import datetime

from sami.absolute_client import AbsoluteApiError, AbsoluteClient, parse_absolute_datetime
from sami.emc_client import EmcApiError, EmcClient
from sami.emc_lookup import normalize_serial_key
from sami.extensions import db
from sami.mapas_movimentacao import normalize_patrimonio, read_all_maps
from sami.models import AbsoluteCredential, DispatchItem, Device, EmcContractItem, EmcCredential, SyncState
from sami.security import decrypt_secret


@dataclass
class SyncResult:
    absolute_count: int | None = None  # dispositivos com agente ativo (= total do painel do Absolute)
    absolute_inactive: int = 0  # devolvidos pela API com agente desativado (fora das listagens)
    absolute_removed: int = 0
    absolute_error: str | None = None
    emc_count: int | None = None
    emc_removed: int = 0
    emc_error: str | None = None


def _get_or_create_sync_state(source: str) -> SyncState:
    state = SyncState.query.filter_by(source=source).first()
    if state is None:
        state = SyncState(source=source)
        db.session.add(state)
    return state


def sync_absolute(performed_by: str) -> tuple[int | None, int, int, str | None]:
    """Retorna (ativos, desativados, removidos_do_cache, erro)."""
    cred = db.session.get(AbsoluteCredential, 1)
    if not cred or not cred.is_configured():
        return None, 0, 0, "credenciais não configuradas."

    try:
        secret_key = decrypt_secret(cred.secret_key_encrypted)
        client = AbsoluteClient(cred.token_id, secret_key, cred.region)
        devices = client.list_devices()
    except AbsoluteApiError as exc:
        return None, 0, 0, str(exc)
    except Exception as exc:
        return None, 0, 0, f"erro inesperado: {exc}"

    seen_uids = set()
    active_uids = set()
    for item in devices:
        device_uid = item.get("deviceUid")
        if not device_uid:
            continue
        seen_uids.add(device_uid)
        if item.get("agentStatus") == Device.AGENT_STATUS_ACTIVE:
            active_uids.add(device_uid)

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

    # Remove do cache local os dispositivos que não vieram mais no Absolute (desativados,
    # desenrolados, excluídos etc.) — sem isso, uma máquina removida do Absolute continuava
    # aparecendo nas telas do SAMI para sempre, com os últimos dados que tínhamos salvos.
    # Só faz a poda se a resposta trouxe algo: uma lista vazia é sinal de erro/anomalia na
    # API, não de que a frota inteira sumiu — nesse caso não apagamos nada.
    removed = 0
    if seen_uids:
        removed = Device.query.filter(Device.device_uid.notin_(seen_uids)).delete(synchronize_session=False)

    state = _get_or_create_sync_state("absolute")
    state.last_synced_at = datetime.utcnow()
    state.last_synced_by = performed_by
    # Mesmo número do painel do Absolute: só agentes ativos (os desativados continuam no
    # cache, mas não entram em nenhuma listagem — ver Device.agent_status_counts).
    state.device_count = len(active_uids)

    return len(active_uids), len(seen_uids) - len(active_uids), removed, None


def sync_emc(performed_by: str) -> tuple[int | None, int, str | None]:
    cred = db.session.get(EmcCredential, 1)
    if not cred or not cred.is_configured():
        return None, 0, "credenciais não configuradas."

    try:
        api_key = decrypt_secret(cred.api_key_encrypted)
        client = EmcClient(cred.cnpj, api_key)
        items = client.list_contract_items()
    except EmcApiError as exc:
        return None, 0, str(exc)
    except Exception as exc:
        return None, 0, f"erro inesperado: {exc}"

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

    # Mesma poda do sync_absolute: remove itens de contrato que a EMC não retornou mais
    # (contrato encerrado, item excluído etc.), pelo mesmo motivo de não deixar dado morto
    # no cache — o que aqui também evita "Filial"/"Patrimônio" desatualizados nos módulos.
    removed = 0
    if seen_series:
        removed = EmcContractItem.query.filter(EmcContractItem.serie.notin_(seen_series)).delete(
            synchronize_session=False
        )

    state = _get_or_create_sync_state("emc")
    state.last_synced_at = datetime.utcnow()
    state.last_synced_by = performed_by
    state.device_count = len(seen_series)

    return len(seen_series), removed, None


@dataclass
class DespachosResult:
    count: int | None = None  # patrimônios gravados
    map_count: int = 0  # mapas elegíveis encontrados
    not_in_emc: int = 0
    falhas: list[tuple[str, Exception]] = field(default_factory=list)  # (arquivo, exceção)
    error: str | None = None  # erro que impediu a sincronização inteira


def sync_despachos(performed_by: str, pasta: str, desde: datetime) -> DespachosResult:
    """Relê os mapas de movimentação e regrava `dispatch_items` (Módulo 5).

    Número de série e contrato vêm do cache local da EMC (`emc_contract_items`), pelo
    `imobilizado` — quem chama deve rodar `sync_emc` antes se quiser a EMC atualizada.
    A tabela é regerada por inteiro (não há chave estável na fonte). Salvaguarda igual à
    poda dos outros syncs: se havia mapas mas nenhum pôde ser lido (ex.: SharePoint não
    sincronizado), a tabela anterior é mantida em vez de ser apagada.
    Não faz commit — quem chama decide (igual a sync_absolute/sync_emc).
    """
    result = DespachosResult()
    if not os.path.isdir(pasta):
        result.error = f"pasta dos mapas não encontrada: {pasta}"
        return result

    entries, result.map_count, result.falhas = read_all_maps(pasta, desde)
    if result.map_count and not entries and result.falhas:
        result.error = "nenhum mapa pôde ser lido; dados anteriores mantidos."
        return result

    emc_by_patrimonio = {
        normalize_patrimonio(item.imobilizado): item
        for item in EmcContractItem.query.filter(EmcContractItem.imobilizado != "").all()
    }

    DispatchItem.query.delete(synchronize_session=False)
    now = datetime.utcnow()
    for entry in entries:
        emc_item = emc_by_patrimonio.get(normalize_patrimonio(entry.patrimonio))
        if emc_item is None:
            result.not_in_emc += 1
        db.session.add(
            DispatchItem(
                patrimonio=entry.patrimonio,
                numero_serie=emc_item.serial_key if emc_item else None,
                numero_contrato=emc_item.numero_contrato if emc_item else None,
                data_modificacao=entry.data_modificacao,
                status=DispatchItem.STATUS_OK if emc_item else DispatchItem.STATUS_ERRO,
                multiplos_patrimonios=entry.multiplos,
                celula_original=entry.celula_original[:255],
                descricao=entry.descricao[:255],
                arquivo=entry.arquivo,
                linha=entry.linha,
                last_synced_at=now,
            )
        )

    state = _get_or_create_sync_state("despachos")
    state.last_synced_at = now
    state.last_synced_by = performed_by
    state.device_count = len(entries)

    result.count = len(entries)
    return result


def sync_all(performed_by: str) -> SyncResult:
    result = SyncResult()
    (
        result.absolute_count,
        result.absolute_inactive,
        result.absolute_removed,
        result.absolute_error,
    ) = sync_absolute(performed_by)
    result.emc_count, result.emc_removed, result.emc_error = sync_emc(performed_by)
    db.session.commit()
    return result
