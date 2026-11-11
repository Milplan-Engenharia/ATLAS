"""Sincronização dos caches locais (Absolute + EMC) usada pelo botão "Atualizar
dados". Mesma lógica de cache para as duas integrações: upsert por chave estável
da fonte + registro de `SyncState` (data/hora, quem atualizou, quantidade).

Compartilhado entre módulos — todo módulo cujo "Atualizar dados" precise desses
dados deve chamar `sync_all`, em vez de duplicar a lógica de sincronização.
"""
import os
from dataclasses import dataclass, field
from datetime import datetime

from atlas.absolute_client import AbsoluteApiError, AbsoluteClient, parse_absolute_datetime
from atlas.emc_client import EmcApiError, EmcClient
from atlas.emc_lookup import normalize_serial_key
from atlas.extensions import db
from atlas.mapas_movimentacao import normalize_patrimonio, read_all_maps
from atlas.models import (
    AbsoluteCredential,
    DispatchItem,
    Device,
    EmcContractItem,
    EmcCredential,
    InstalledSoftware,
    SoftwareFirstSeen,
    SyncState,
)
from atlas.security import decrypt_secret
from atlas.software_rules import normalize_name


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


def _int_or_none(value) -> int | None:
    try:
        return int(value) if value not in (None, "") else None
    except (TypeError, ValueError):
        return None


def _float_or_none(value) -> float | None:
    try:
        return float(value) if value not in (None, "") else None
    except (TypeError, ValueError):
        return None


def _apply_device_details(device: Device, item: dict) -> None:
    """IP, processador, memória e última localização (linha expandida da tela Geral)."""
    device.local_ip = _clip(item.get("localIp"), 64)
    device.public_ip = _clip(item.get("publicIp"), 64)

    cpu = item.get("cpu") if isinstance(item.get("cpu"), dict) else {}
    device.cpu_name = _clip(" ".join(str(cpu.get("name") or "").split()), 255)
    device.cpu_cores = _int_or_none(cpu.get("physicalCores"))
    device.cpu_threads = _int_or_none(cpu.get("logicalCores"))
    device.cpu_speed_mhz = _int_or_none(cpu.get("processorSpeed"))
    device.ram_bytes = _int_or_none(item.get("totalPhysicalRamBytes"))
    device.chassis_type = _int_or_none(item.get("chassisType"))

    geo_data = item.get("geoData") if isinstance(item.get("geoData"), dict) else {}
    location = geo_data.get("location") if isinstance(geo_data.get("location"), dict) else {}
    address = location.get("geoAddress") if isinstance(location.get("geoAddress"), dict) else {}
    point = location.get("point") if isinstance(location.get("point"), dict) else {}
    coordinates = point.get("coordinates") if isinstance(point.get("coordinates"), list) else []
    device.geo_city = _clip(address.get("city"), 120)
    device.geo_state = _clip(address.get("state"), 120)
    device.geo_country = _clip(address.get("country"), 120)
    # GeoJSON: coordinates = [longitude, latitude].
    device.geo_longitude = _float_or_none(coordinates[0]) if len(coordinates) == 2 else None
    device.geo_latitude = _float_or_none(coordinates[1]) if len(coordinates) == 2 else None
    device.geo_accuracy_m = _int_or_none(location.get("accuracy"))
    device.geo_updated_at = parse_absolute_datetime(location.get("lastUpdateDateTimeUtc"))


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
        _apply_device_details(device, item)

        device.last_synced_at = datetime.utcnow()

    # Remove do cache local os dispositivos que não vieram mais no Absolute (desativados,
    # desenrolados, excluídos etc.) — sem isso, uma máquina removida do Absolute continuava
    # aparecendo nas telas do ATLAS para sempre, com os últimos dados que tínhamos salvos.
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
class SoftwaresResult:
    count: int | None = None  # instalações (dispositivo x software) gravadas
    removed: int = 0
    error: str | None = None


def _clip(value, size: int) -> str | None:
    if value in (None, ""):
        return None
    return str(value)[:size]


def _update_first_seen(rows, now: datetime) -> None:
    """Mantém `software_first_seen` (primeira aparição de cada software no parque).

    Para cada nome normalizado, a data é a detecção mais antiga entre as instalações
    atuais (firstDetectDateTimeUtc; sem ela, a data de instalação; sem as duas, agora).
    Uma data já gravada nunca avança — só recua, se o Absolute informar uma mais antiga.
    """
    current: dict[str, dict] = {}
    for row in rows:
        key = normalize_name(row["app_name"])[:500]
        if not key:
            continue
        seen_at = row["first_detected_at"] or row["installed_at"] or now
        entry = current.get(key)
        if entry is None or seen_at < entry["first_seen_at"]:
            current[key] = {
                "name_key": key,
                "name": row["app_name"],
                "publisher": row["app_publisher"],
                "first_seen_at": seen_at,
                "first_device_uid": row["device_uid"],
                "last_seen_at": now,
            }

    existing = {item.name_key: item for item in SoftwareFirstSeen.query.all()}
    inserts = []
    for key, entry in current.items():
        item = existing.get(key)
        if item is None:
            inserts.append(entry)
            continue
        item.name = entry["name"]
        item.publisher = entry["publisher"] or item.publisher
        item.last_seen_at = now
        if entry["first_seen_at"] < item.first_seen_at:
            item.first_seen_at = entry["first_seen_at"]
            item.first_device_uid = entry["first_device_uid"]
    db.session.bulk_insert_mappings(SoftwareFirstSeen, inserts)


def sync_softwares(performed_by: str) -> SoftwaresResult:
    """Softwares instalados por dispositivo (Absolute) — Módulo 6.

    Mesma lógica de cache de sync_absolute: upsert por `deviceAppId` + poda do que a API
    não retornou mais (desinstalado, dispositivo removido etc.), com a mesma salvaguarda
    de não apagar nada quando a resposta vem vazia. O volume (dispositivos x softwares)
    é bem maior que o dos dispositivos, então o upsert é feito em lote (bulk_*_mappings).
    Não faz commit — quem chama decide (igual a sync_absolute/sync_emc).
    """
    result = SoftwaresResult()
    cred = db.session.get(AbsoluteCredential, 1)
    if not cred or not cred.is_configured():
        result.error = "credenciais não configuradas."
        return result

    try:
        secret_key = decrypt_secret(cred.secret_key_encrypted)
        # Páginas de 10000 linhas levam 7-15 s no Absolute (medido com ~60 mil instalações):
        # timeout maior que o padrão de 30 s para uma página lenta não derrubar o sync.
        client = AbsoluteClient(cred.token_id, secret_key, cred.region, timeout=120)
        applications = client.list_applications()
    except AbsoluteApiError as exc:
        result.error = str(exc)
        return result
    except Exception as exc:
        result.error = f"erro inesperado: {exc}"
        return result

    now = datetime.utcnow()
    rows: dict[str, dict] = {}
    for item in applications:
        device_uid = item.get("deviceUid")
        app_name = item.get("appName") or item.get("appOriginalName")
        if not device_uid or not app_name:
            continue
        # deviceAppId é a chave da própria API; o fallback só existe por segurança.
        key = item.get("deviceAppId") or f"{device_uid}|{item.get('appId') or app_name}|{item.get('appVersion') or ''}"
        key = str(key)[:128]
        rows[key] = {
            "device_app_id": key,
            "device_uid": device_uid,
            "app_id": _clip(item.get("appId"), 128),
            "app_name": str(app_name).strip()[:500],
            "app_publisher": _clip(item.get("appPublisher"), 255),
            "app_version": _clip(item.get("appVersion"), 100),
            "install_path": _clip(item.get("installPath"), 1000),
            "installed_at": parse_absolute_datetime(item.get("installDateTimeUtc")),
            "first_detected_at": parse_absolute_datetime(item.get("firstDetectDateTimeUtc")),
            "last_scan_at": parse_absolute_datetime(item.get("lastScanDateTimeUtc")),
            "last_synced_at": now,
        }

    existing = {key for (key,) in db.session.query(InstalledSoftware.device_app_id)}
    db.session.bulk_update_mappings(InstalledSoftware, [r for k, r in rows.items() if k in existing])
    db.session.bulk_insert_mappings(InstalledSoftware, [r for k, r in rows.items() if k not in existing])

    # Poda só se a resposta trouxe algo (mesma salvaguarda de sync_absolute).
    if rows:
        stale = list(existing - rows.keys())
        # Em blocos: o SQLite limita a quantidade de parâmetros por comando.
        for start in range(0, len(stale), 500):
            chunk = stale[start : start + 500]
            result.removed += InstalledSoftware.query.filter(InstalledSoftware.device_app_id.in_(chunk)).delete(
                synchronize_session=False
            )

    _update_first_seen(rows.values(), now)

    state = _get_or_create_sync_state("softwares")
    state.last_synced_at = now
    state.last_synced_by = performed_by
    state.device_count = len(rows)

    result.count = len(rows)
    return result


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
    Os itens de mapa são regerados por inteiro (não há chave estável na fonte); os desktops
    vindos dos comprovantes de entrega da EMC (origem "comprovante") não são tocados. Salvaguarda igual à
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

    DispatchItem.query.filter(DispatchItem.origem == DispatchItem.ORIGEM_MAPA).delete(synchronize_session=False)
    now = datetime.utcnow()
    for entry in entries:
        emc_item = emc_by_patrimonio.get(normalize_patrimonio(entry.patrimonio))
        if emc_item is None:
            result.not_in_emc += 1
        db.session.add(
            DispatchItem(
                origem=DispatchItem.ORIGEM_MAPA,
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
