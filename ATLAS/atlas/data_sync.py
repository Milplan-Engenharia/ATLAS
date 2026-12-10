"""Sincronização dos caches locais (Absolute + EMC) usada pelo botão "Atualizar
dados". Mesma lógica de cache para as duas integrações: upsert por chave estável
da fonte + registro de `SyncState` (data/hora, quem atualizou, quantidade).

Compartilhado entre módulos — todo módulo cujo "Atualizar dados" precise desses
dados deve chamar `sync_all`, em vez de duplicar a lógica de sincronização.
"""
import logging
import os
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime, time

from atlas.absolute_client import AbsoluteApiError, AbsoluteClient, parse_absolute_datetime
from atlas.config import INSTANCE_DIR
from atlas.mac_address import macs_from
from atlas.easy_inventory_client import EasyInventoryApiError, EasyInventoryClient, serial_from
from atlas.emc_client import EmcApiError, EmcClient
from atlas.emc_lookup import normalize_serial_key
from atlas.extensions import db
from atlas.mapas_movimentacao import normalize_patrimonio, read_all_maps
from atlas.models import (
    AbsoluteCredential,
    DispatchItem,
    Device,
    EasyInventoryComputer,
    EasyInventoryCredential,
    EmcContractItem,
    EmcCredential,
    InstalledSoftware,
    SoftwareFirstSeen,
    SyncState,
)
from atlas.security import decrypt_secret
from atlas.software_rules import normalize_name

log = logging.getLogger(__name__)


@dataclass
class SyncResult:
    absolute_count: int | None = None  # dispositivos com agente ativo (= total do painel do Absolute)
    absolute_inactive: int = 0  # devolvidos pela API com agente desativado (fora das listagens)
    absolute_removed: int = 0
    absolute_error: str | None = None
    emc_count: int | None = None
    emc_removed: int = 0
    emc_error: str | None = None
    ei_computers: int | None = None  # computadores do Easy Inventory (nomes das máquinas)
    ei_renamed: int = 0  # máquinas cujo nome exibido mudou
    ei_users: int = 0  # máquinas cujo usuário logado mudou
    ei_error: str | None = None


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
        # Nome e usuário do Absolute guardados à parte; os exibidos (device_name e
        # current_username) vêm de apply_device_names (Easy Inventory primeiro), no fim desta sincronização.
        device.absolute_device_name = item.get("deviceName")
        device.absolute_username = item.get("currentUsername")
        if device.name_source != Device.NAME_SOURCE_EASY_INVENTORY or not device.device_name:
            device.device_name = device.absolute_device_name
            device.current_username = device.absolute_username
            device.name_source = Device.NAME_SOURCE_ABSOLUTE
        device.serial_number = item.get("serialNumber")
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
    db.session.flush()
    apply_device_names()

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
    had_cache = db.session.query(EmcContractItem.serie).first() is not None
    new_items = []  # itens que não estavam no cache (Solicitar Locação: remessa pela API)
    for item in items:
        serie = str(item.get("serie") or "").strip()
        if not serie:
            continue
        seen_series.add(serie)

        contract_item = db.session.get(EmcContractItem, serie)
        if contract_item is None:
            contract_item = EmcContractItem(serie=serie)
            db.session.add(contract_item)
            new_items.append(contract_item)

        contract_item.serial_key = normalize_serial_key(serie)
        contract_item.numero_contrato = str(item.get("numeroContrato") or "")
        contract_item.imobilizado = str(item.get("imobilizado") or "")
        contract_item.modelo = item.get("modelo")
        contract_item.valor = item.get("valor")
        contract_item.data_inicio = item.get("dataInicio")
        contract_item.cnpj = item.get("cnpj")
        nf = item.get("nfRemessa")
        contract_item.nf_remessa = str(nf).strip()[:20] if nf not in (None, "") else None
        troca = item.get("dataTroca")
        contract_item.data_troca = str(troca).strip()[:20] if troca not in (None, "") else None
        contract_item.last_synced_at = datetime.utcnow()

    # Mesma poda do sync_absolute: remove itens de contrato que a EMC não retornou mais
    # (contrato encerrado, item excluído etc.), pelo mesmo motivo de não deixar dado morto
    # no cache — o que aqui também evita "Filial"/"Patrimônio" desatualizados nos módulos.
    removed = 0
    if seen_series:
        removed = EmcContractItem.query.filter(EmcContractItem.serie.notin_(seen_series)).delete(
            synchronize_session=False
        )

    if had_cache and new_items:
        # Reserva do XML da NF-e: item novo com nfRemessa ainda sem remessa gera a remessa e entra
        # no saldo das solicitações de locação. O primeiro sync (cache vazio) não gera nada.
        try:
            from atlas.locacoes import register_api_items

            with db.session.begin_nested():
                register_api_items(new_items)
        except Exception:
            log.exception("Solicitar Locação: erro ao registrar remessas pela API da EMC")

    state = _get_or_create_sync_state("emc")
    state.last_synced_at = datetime.utcnow()
    state.last_synced_by = performed_by
    state.device_count = len(seen_series)

    return len(seen_series), removed, None


@dataclass
class SoftwaresResult:
    count: int | None = None  # instalações (computador x software) gravadas
    removed: int = 0
    error: str | None = None
    computers: int = 0  # computadores do Easy Inventory
    matched: int = 0  # ligados a uma máquina do Absolute pelo número de série
    without_serial: int = 0  # sem número de série no Easy Inventory


def _clip(value, size: int) -> str | None:
    if value in (None, ""):
        return None
    return str(value)[:size]


def _update_first_seen(rows, now: datetime) -> None:
    """Mantém `software_first_seen` (primeira aparição de cada software no parque).

    Para cada nome normalizado, a data é a detecção mais antiga entre as instalações
    atuais (data de inclusão no Easy Inventory; sem ela, agora). Uma data já gravada nunca
    avança — só recua, se a fonte informar uma mais antiga.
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


# O Easy Inventory só informa datas (sem hora). Gravadas às 12:00 UTC (09:00 de Brasília) para
# a data não mudar ao ser exibida no horário de Brasília (filtro |brt).
EI_DATE_TIME = time(12)


def _ei_date(value) -> date | None:
    """Datas do Easy Inventory: "YYYY-MM-DD" (às vezes com hora depois)."""
    try:
        return date.fromisoformat(str(value)[:10]) if value else None
    except ValueError:
        return None


def device_by_serial() -> Callable[[str | None], str | None]:
    """Número de série -> device_uid da máquina do Absolute: série inteira (sem diferenciar
    maiúsculas/espaços) e, sem ela, a chave de 8 caracteres usada com a EMC
    (`normalize_serial_key`). Máquina com agente ativo tem preferência."""
    full, short = {}, {}
    devices = Device.query.with_entities(Device.device_uid, Device.serial_number, Device.agent_status).all()
    # Ativos por último: sobrescrevem um registro desativado com a mesma série.
    for uid, serial, status in sorted(devices, key=lambda d: d.agent_status == Device.AGENT_STATUS_ACTIVE):
        if serial and serial.strip():
            full["".join(serial.split()).upper()] = uid
            short[normalize_serial_key("".join(serial.split()))] = uid

    def find(serial: str | None) -> str | None:
        if not serial:
            return None
        compact = "".join(serial.split()).upper()
        return full.get(compact) or short.get(normalize_serial_key(compact))

    return find


# Marca de execução do scripts/sync_softwares.py (impede duas atualizações ao mesmo tempo
# pelo botão "Atualizar softwares agora"); mais velha que isso = execução que morreu.
SOFTWARES_RUNNING_PATH = os.path.join(INSTANCE_DIR, "sync_softwares.running")
SOFTWARES_RUNNING_MAX_AGE = 3 * 3600


def softwares_running_since() -> datetime | None:
    try:
        mtime = os.path.getmtime(SOFTWARES_RUNNING_PATH)
    except OSError:
        return None
    if datetime.now().timestamp() - mtime > SOFTWARES_RUNNING_MAX_AGE:
        return None
    return datetime.utcfromtimestamp(mtime)


# Nome da máquina e usuário logado: o Easy Inventory é a fonte principal (atualiza mais rápido
# quando a máquina é renomeada ou troca de usuário). Só volta ao Absolute quando o último inventário do Easy Inventory é
# mais antigo que a última conexão no Absolute por mais que isso (registro abandonado no
# Easy Inventory, ex.: máquina formatada que ganhou outro cadastro).
EI_NAME_STALE_DAYS = 30


def ad_domains(devices) -> set[str]:
    """Domínios do Active Directory vistos nos usuários do Absolute ("MILPLAN\\fulano"): o prefixo
    que não é o nome da própria máquina (conta local = "MÁQUINA\\usuário") e aparece em mais de
    uma máquina. Usado para escrever o usuário do Easy Inventory no mesmo formato."""
    seen: dict[str, set] = {}
    for device in devices:
        username = device.absolute_username or ""
        prefix = username.split("\\", 1)[0].upper() if "\\" in username else ""
        name = (device.absolute_device_name or "").upper()
        if prefix and prefix not in (name, name[:15]):  # o Absolute corta o nome em 15 caracteres
            seen.setdefault(prefix, set()).add(device.device_uid)
    return {prefix for prefix, uids in seen.items() if len(uids) > 1}


def ei_username(logon: str | None, host: str | None, domains: set[str]) -> str | None:
    """Usuário do Easy Inventory ("usuário@DOMÍNIO") no formato do Absolute e do resto do ATLAS:
    "DOMÍNIO\\usuário" para conta de domínio (domains) e "MÁQUINA\\usuário" para conta local
    (grupo de trabalho — WORKGROUP, MRF...)."""
    logon = " ".join((logon or "").split())
    if not logon:
        return None
    user, _, domain = logon.rpartition("@")
    if not user:
        return logon[:255]
    prefix = domain if domain.upper() in domains or not host else host
    return f"{prefix}\\{user}"[:255]


def apply_device_names() -> tuple[int, int]:
    """Define o nome exibido (`Device.device_name`) e o usuário logado (`current_username`) de
    cada máquina: os do Easy Inventory (computador ligado pelo número de série; havendo mais de
    um, o inventariado por último) e, sem ele ou com o inventário desatualizado
    (EI_NAME_STALE_DAYS), os do Absolute. Devolve (máquinas com nome novo, com usuário novo).
    Não faz commit."""
    best: dict[str, tuple] = {}
    for uid, host, asset, logon, inventory in db.session.query(
        EasyInventoryComputer.device_uid, EasyInventoryComputer.host_name, EasyInventoryComputer.asset_name,
        EasyInventoryComputer.logon_name, EasyInventoryComputer.last_inventory,
    ).filter(EasyInventoryComputer.device_uid.isnot(None)):
        if not (host or asset):
            continue
        current = best.get(uid)
        if current is None or (inventory or date.min) > (current[2] or date.min):
            best[uid] = (host or asset, logon, inventory)

    devices = Device.query.all()
    for device in devices:
        if device.name_source != Device.NAME_SOURCE_EASY_INVENTORY:
            # Máquinas gravadas antes destas colunas: o que está lá veio do Absolute.
            if device.absolute_device_name is None:
                device.absolute_device_name = device.device_name
            if device.absolute_username is None:
                device.absolute_username = device.current_username
    domains = ad_domains(devices)

    renamed = users = 0
    for device in devices:
        name, username, source = device.absolute_device_name, device.absolute_username, Device.NAME_SOURCE_ABSOLUTE
        ei = best.get(device.device_uid)
        if ei:
            inventory, connected = ei[2], device.last_connected_at.date() if device.last_connected_at else None
            stale = inventory and connected and (connected - inventory).days > EI_NAME_STALE_DAYS
            if not stale:
                name, source = ei[0], Device.NAME_SOURCE_EASY_INVENTORY
                username = ei_username(ei[1], ei[0], domains) or username
        if not name:  # sem nome em nenhuma das fontes: mantém o que tinha
            continue
        if device.device_name != name:
            renamed += 1
            device.device_name = name
        if device.current_username != username:
            users += 1
            device.current_username = username
        device.name_source = source
    return renamed, users


def _store_ei_computers(computers: list[dict], logons: list[dict], serial_field: str | None,
                        now: datetime) -> dict[int, dict]:
    """Regrava `easy_inventory_computers` com a lista da API.004 e o usuário logado de cada
    computador (API.015, pelo `idLogon`). Não faz commit."""
    find_device = device_by_serial()
    logon_by_id = {_int_or_none(item.get("id")): item.get("name") for item in logons}
    computer_rows = {}
    for item in computers:
        ei_id = _int_or_none(item.get("id"))
        if ei_id is None:
            continue
        serial = _clip(serial_from(item, serial_field), 120)
        computer_rows[ei_id] = {
            "id": ei_id,
            "serial_number": serial,
            "last_inventory": _ei_date(item.get("lastInventory")),
            "host_name": _clip(" ".join(str(item.get("host") or "").split()), 255),
            "asset_name": _clip(" ".join(str(item.get("name") or "").split()), 255),
            "logon_name": _clip(" ".join(str(logon_by_id.get(_int_or_none(item.get("idLogon"))) or "").split()), 255),
            "macs": ",".join(macs_from(item)) or None,
            "device_uid": find_device(serial),
            "last_synced_at": now,
        }
    EasyInventoryComputer.query.delete()
    db.session.bulk_insert_mappings(EasyInventoryComputer, list(computer_rows.values()))
    db.session.flush()
    return computer_rows


def sync_ei_computers() -> tuple[int | None, int, int, str | None]:
    """Só os computadores e os logons do Easy Inventory (API.004 + API.015 — consultas leves,
    sem os softwares), para o nome e o usuário logado das máquinas acompanharem as mudanças:
    roda junto com a atualização do Absolute ("Atualizar dados" e tarefa "ATLAS - Absolute").
    Devolve (computadores, máquinas com nome novo, com usuário novo, erro). Sem credencial:
    (None, 0, 0, None) — nada a fazer. Não faz commit."""
    cred = db.session.get(EasyInventoryCredential, 1)
    if not cred or not cred.is_configured():
        return None, 0, 0, None
    try:
        client = easy_inventory_client()
        computers = client.list_computers()
        logons = client.list_logons() if computers else []
    except EasyInventoryApiError as exc:
        return None, 0, 0, str(exc)
    except Exception as exc:
        return None, 0, 0, f"erro inesperado: {exc}"
    if not computers:
        return None, 0, 0, "o Easy Inventory não devolveu nenhum computador (nomes e usuários mantidos)."
    rows = _store_ei_computers(computers, logons, cred.serial_field, datetime.utcnow())
    renamed, users = apply_device_names()
    return len(rows), renamed, users, None


def easy_inventory_client() -> EasyInventoryClient | None:
    cred = db.session.get(EasyInventoryCredential, 1)
    if not cred or not cred.is_configured():
        return None
    return EasyInventoryClient(decrypt_secret(cred.token_encrypted), cred.id_company, cred.base_url, timeout=120)


def sync_softwares(performed_by: str) -> SoftwaresResult:
    """Softwares instalados por máquina (Easy Inventory) — tela Softwares, blacklist/whitelist.

    1. computadores (API.004): grava `easy_inventory_computers` (id, número de série, nome,
       último inventário), liga cada um à máquina do Absolute pelo número de série e atualiza
       os nomes das máquinas (`apply_device_names`);
    2. catálogo (API.027) + softwares por computador (API.005): cache `installed_software`,
       uma linha por computador x software (upsert + poda do que não veio mais, com a mesma
       salvaguarda de não apagar nada quando a resposta vem vazia).
    O bloqueio/desbloqueio continua pelo Absolute. Não faz commit — quem chama decide.
    """
    result = SoftwaresResult()
    cred = db.session.get(EasyInventoryCredential, 1)
    try:
        client = easy_inventory_client()
        if client is None:
            result.error = "credenciais do Easy Inventory não configuradas."
            return result
        computers = client.list_computers()
        if not computers:
            result.error = "o Easy Inventory não devolveu nenhum computador (nada foi alterado)."
            return result
        logons = client.list_logons()
        catalog = {item.get("id"): item for item in client.list_software() if item.get("id") is not None}
        installs = client.list_computer_software()
    except EasyInventoryApiError as exc:
        result.error = str(exc)
        return result
    except Exception as exc:
        result.error = f"erro inesperado: {exc}"
        return result

    now = datetime.utcnow()
    computer_rows = _store_ei_computers(computers, logons, cred.serial_field if cred else None, now)
    apply_device_names()
    result.computers = len(computer_rows)
    result.matched = sum(1 for c in computer_rows.values() if c["device_uid"])
    result.without_serial = sum(1 for c in computer_rows.values() if not c["serial_number"])

    rows: dict[str, dict] = {}
    for item in installs:
        ei_id, software_id = _int_or_none(item.get("idComputer")), _int_or_none(item.get("idSoftware"))
        computer = computer_rows.get(ei_id)
        software = catalog.get(software_id) or catalog.get(item.get("idSoftware"))
        if computer is None or software is None:
            continue
        app_name = " ".join(str(software.get("name") or software.get("product") or "").split())
        if not app_name:
            continue
        included = _ei_date(item.get("inclusionDate"))
        included_at = datetime.combine(included, EI_DATE_TIME) if included else None
        key = f"ei:{ei_id}:{software_id}"
        rows[key] = {
            "device_app_id": key,
            "device_uid": computer["device_uid"] or f"ei:{ei_id}",
            "app_id": str(software_id),
            "app_name": app_name[:500],
            "app_publisher": _clip(software.get("vendor"), 255),
            "app_version": _clip(software.get("version"), 100),
            "install_path": None,
            "installed_at": included_at,
            "first_detected_at": included_at,
            "last_scan_at": (datetime.combine(computer["last_inventory"], EI_DATE_TIME)
                             if computer["last_inventory"] else None),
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
    if result.absolute_error is None:
        result.ei_computers, result.ei_renamed, result.ei_users, result.ei_error = sync_ei_computers()
    result.emc_count, result.emc_removed, result.emc_error = sync_emc(performed_by)
    db.session.commit()
    return result
