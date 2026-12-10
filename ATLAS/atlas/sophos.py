"""Dispositivos > Endpoint de Segurança (Sophos Central): regras do módulo.

Sincronização (`sync`, botão "Sincronizar agora" e tarefa "ATLAS - Sophos", 1x por dia de
madrugada): lê as máquinas e as políticas do Sophos (só leitura — atlas/sophos_client.py),
liga cada máquina do Sophos à do Absolute, regrava `sophos_endpoints`, atualiza o histórico de
situações e registra a execução em `sophos_sync_log`. No modo de teste (ATLAS_MODO_TESTE) a API
não é chamada: a sincronização lê uma fixture (`fixture_endpoints`).

Ligação (o Sophos só informa o número de série em Mac):
1. MAC: os MACs da máquina do Sophos x os do computador do Easy Inventory, que está ligado à
   máquina do Absolute pelo número de série. MACs virtuais/de VPN, administrados localmente ou
   compartilhados (o mesmo MAC em mais de um computador — dock station, adaptador USB) são
   ignorados (atlas/mac_address.py);
2. número de série (Mac);
3. nome da máquina (Easy Inventory ou Absolute), só quando o nome aponta para uma máquina só.

Situação de cada máquina com agente ativo no Absolute (`situations`):
- Protegida: ligada a uma máquina do Sophos sem nenhum problema abaixo;
- Sophos com problema: saúde ruim/ameaças, serviço parado ou ausente, proteção contra
  adulteração desligada ou sem comunicar há mais de `stale_days` dias;
- Sem Sophos: tem inventário no Easy Inventory, mas nenhuma máquina do Sophos ligada;
- Sem inventário: nem Easy Inventory nem Sophos — não dá para concluir.
"""
import json
import os
import zlib
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from atlas.config import INSTANCE_DIR, is_test_mode
from atlas.extensions import db
from atlas.mac_address import is_virtual_mac, normalize_mac, split_macs
from atlas.models import Device, EasyInventoryComputer, SophosConfig, SophosEndpoint, SophosStatusPeriod, SophosSyncLog, SyncState
from atlas.security import decrypt_secret
from atlas.sophos_client import SophosApiError, SophosClient

SYNC_SOURCE = "sophos"  # SyncState.source e agendamento (Configurações > Conexões > Sophos)

SITUACAO_PROTEGIDA = "Protegida"
SITUACAO_PROBLEMA = "Sophos com problema"
SITUACAO_SEM_SOPHOS = "Sem Sophos"
SITUACAO_SEM_INVENTARIO = "Sem inventário"
SITUACOES = (SITUACAO_SEM_SOPHOS, SITUACAO_PROBLEMA, SITUACAO_SEM_INVENTARIO, SITUACAO_PROTEGIDA)
# Entram na visão "inconformidades" e no relatório por filial.
INCONFORMES = (SITUACAO_SEM_SOPHOS, SITUACAO_PROBLEMA)
SITUACAO_COLORS = {SITUACAO_PROTEGIDA: "success", SITUACAO_PROBLEMA: "warning", SITUACAO_SEM_SOPHOS: "danger",
                   SITUACAO_SEM_INVENTARIO: "secondary"}

MOTIVO_SAUDE = "Saúde ruim / ameaças"
MOTIVO_SERVICO = "Serviço parado ou ausente"
MOTIVO_ADULTERACAO = "Proteção contra adulteração desligada"
MOTIVO_SEM_COMUNICAR = "Sem comunicar com o Sophos"
MOTIVOS = (MOTIVO_SAUDE, MOTIVO_SERVICO, MOTIVO_ADULTERACAO, MOTIVO_SEM_COMUNICAR)

BAD_HEALTH = ("bad", "suspicious")
BAD_SERVICE = ("stopped", "missing")
HEALTH_LABELS = {"good": "Boa", "suspicious": "Suspeita", "bad": "Ruim", "unknown": "Desconhecida"}
SERVICE_LABELS = {"running": "Em execução", "stopped": "Parado", "missing": "Ausente"}
PRODUCT_LABELS = {"coreAgent": "Core Agent", "interceptX": "Intercept X", "xdr": "XDR", "endpointProtection": "Endpoint Protection",
                  "deviceEncryption": "Device Encryption", "mtr": "MDR", "ztna": "ZTNA"}

FIXTURE_PATH = os.path.join(INSTANCE_DIR, "sophos_fixture.json")


# --- configuração ---------------------------------------------------------------------------


def get_config() -> SophosConfig:
    cfg = db.session.get(SophosConfig, 1)
    if cfg is None:
        cfg = SophosConfig(id=1)
        db.session.add(cfg)
        db.session.commit()
    return cfg


def client_for(cfg: SophosConfig) -> SophosClient:
    return SophosClient(cfg.client_id, decrypt_secret(cfg.client_secret_encrypted))


# --- leitura da API / fixture ---------------------------------------------------------------


def _parse_dt(value) -> datetime | None:
    """"2026-12-09T03:14:15.123Z" -> datetime UTC sem fuso."""
    if not value:
        return None
    text = str(value).strip().replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        try:
            parsed = datetime.fromisoformat(text[:19])
        except ValueError:
            return None
    if parsed.tzinfo is not None:
        parsed = (parsed - parsed.utcoffset()).replace(tzinfo=None)
    return parsed


def _clip(value, size):
    text = " ".join(str(value or "").split())
    return text[:size] or None


def fixture_endpoints() -> list[dict]:
    """Máquinas do Sophos do modo de teste (a API real nunca é chamada nele).

    Se existir instance/sophos_fixture.json (lista no formato do /endpoints), usa ela. Senão,
    monta uma a partir dos computadores do Easy Inventory do banco local, de forma determinística:
    ~85% das máquinas com Sophos, algumas com problema (saúde, serviço, adulteração, sem comunicar)
    e algumas só com o nome (sem MAC), para exercitar a ligação pelo nome."""
    if os.path.exists(FIXTURE_PATH):
        with open(FIXTURE_PATH, encoding="utf-8") as f:
            data = json.load(f)
        return data.get("items", data) if isinstance(data, dict) else data
    now = datetime.utcnow()
    items = []
    for computer in EasyInventoryComputer.query.order_by(EasyInventoryComputer.id).all():
        h = zlib.crc32(str(computer.id).encode())
        if h % 100 >= 85 or not (computer.host_name or computer.asset_name):
            continue
        macs = split_macs(computer.macs)
        last_seen = now - timedelta(hours=h % 30)
        overall = threats = services = "good"
        service_details = [{"name": "Sophos MCS Agent", "status": "running"},
                           {"name": "Sophos Endpoint Defense Service", "status": "running"}]
        tamper = True
        if h % 23 == 0:
            tamper = False
        if h % 29 == 0:
            overall = services = "bad"
            service_details[1]["status"] = "stopped"
        if h % 31 == 0:
            overall = threats = "suspicious"
        if h % 37 == 0:
            last_seen = now - timedelta(days=20 + h % 40)
        version = ("2026.2.1.3", "2025.4.0.8", "2024.1.2.1")[h % 3]
        items.append({
            "id": f"fixture-{computer.id}",
            "type": "computer",
            "hostname": computer.host_name or computer.asset_name,
            "os": {"platform": "windows", "name": "Windows 11 Pro"},
            # Uma em cada sete sem MAC: liga pelo nome.
            "macAddresses": [] if h % 7 == 0 else macs,
            "ipv4Addresses": [f"10.0.{h % 250}.{h % 200 + 10}"],
            "associatedPerson": {"name": computer.logon_name, "viaLogin": computer.logon_name},
            "health": {"overall": overall, "threats": {"status": threats},
                       "services": {"status": services, "serviceDetails": service_details}},
            "tamperProtectionEnabled": tamper,
            "assignedProducts": [{"code": "coreAgent", "version": version, "status": "installed"},
                                 {"code": "interceptX", "version": version, "status": "installed"}],
            "group": {"id": f"grupo-{h % 3}", "name": ("Obras", "Sede", "Notebooks")[h % 3]},
            "online": h % 4 != 0,
            "lastSeenAt": last_seen.isoformat() + "Z",
        })
    items.append({"id": "fixture-fora-absolute", "type": "computer", "hostname": "MAQUINA-SO-NO-SOPHOS",
                  "health": {"overall": "good"}, "tamperProtectionEnabled": True,
                  "lastSeenAt": now.isoformat() + "Z"})
    return items


FIXTURE_POLICIES = [
    {"id": "pol-base-tp", "name": "Base Policy", "type": "threat-protection", "appliesTo": {}},
    {"id": "pol-obras", "name": "Proteção - Obras", "type": "threat-protection", "priority": 1,
     "appliesTo": {"endpointGroups": ["grupo-0"]}},
]


# --- políticas ----------------------------------------------------------------------------


def _ids_in(node) -> set[str]:
    ids = set()
    if isinstance(node, str):
        ids.add(node)
    elif isinstance(node, dict):
        if isinstance(node.get("id"), str):
            ids.add(node["id"])
        for value in node.values():
            if isinstance(value, (list, dict)):
                ids |= _ids_in(value)
    elif isinstance(node, list):
        for item in node:
            ids |= _ids_in(item)
    return ids


def _is_base(policy: dict) -> bool:
    if policy.get("base") or policy.get("isBase"):
        return True
    return "base" in str(policy.get("name") or "").lower() and not _ids_in(policy.get("appliesTo"))


def policies_for(endpoint: dict, policies: list[dict]) -> list[dict]:
    """Políticas que se aplicam à máquina: as que apontam para ela, para o grupo dela ou para o
    usuário associado (a de menor prioridade de cada tipo) e, nos tipos sem nenhuma, a base."""
    keys = {endpoint.get("id"), (endpoint.get("group") or {}).get("id"), (endpoint.get("associatedPerson") or {}).get("id")}
    keys.discard(None)
    by_type: dict[str, dict] = {}
    base: dict[str, dict] = {}
    for policy in policies:
        kind = policy.get("type") or "?"
        if _is_base(policy):
            base.setdefault(kind, policy)
            continue
        if keys & _ids_in(policy.get("appliesTo")):
            current = by_type.get(kind)
            if current is None or (policy.get("priority") or 9999) < (current.get("priority") or 9999):
                by_type[kind] = policy
    for kind, policy in base.items():
        by_type.setdefault(kind, policy)
    return [{"name": p.get("name"), "type": kind, "base": _is_base(p)} for kind, p in sorted(by_type.items())]


# --- ligação --------------------------------------------------------------------------------


@dataclass
class LinkResult:
    by_endpoint: dict = field(default_factory=dict)  # id -> (device_uid, método)
    ignored_macs: set = field(default_factory=set)


def _name_keys(name: str | None) -> set[str]:
    name = (name or "").strip().upper()
    if not name:
        return set()
    return {name, name[:15]}  # o Absolute (e o NetBIOS) cortam o nome em 15 caracteres


def link_endpoints(endpoints: list[dict]) -> LinkResult:
    """Liga cada máquina do Sophos à do Absolute: MAC -> número de série -> nome."""
    from atlas.data_sync import device_by_serial

    result = LinkResult()
    computers = EasyInventoryComputer.query.all()

    ei_by_mac: dict[str, set] = {}
    for c in computers:
        for mac in split_macs(c.macs):
            ei_by_mac.setdefault(mac, set()).add(c.id)
    sophos_mac_count: dict[str, int] = {}
    for e in endpoints:
        for mac in {normalize_mac(m) for m in e.get("macAddresses") or []} - {None}:
            sophos_mac_count[mac] = sophos_mac_count.get(mac, 0) + 1
    shared = {m for m, ids in ei_by_mac.items() if len(ids) > 1} | {m for m, n in sophos_mac_count.items() if n > 1}
    all_macs = set(ei_by_mac) | set(sophos_mac_count)
    result.ignored_macs = {m for m in all_macs if m in shared or is_virtual_mac(m)}

    uid_by_ei = {c.id: c.device_uid for c in computers}
    find_serial = device_by_serial()

    uids_by_name: dict[str, set] = {}
    for uid, name, abs_name in db.session.query(Device.device_uid, Device.device_name, Device.absolute_device_name).filter(
            Device.agent_status == Device.AGENT_STATUS_ACTIVE):
        for key in _name_keys(name) | _name_keys(abs_name):
            uids_by_name.setdefault(key, set()).add(uid)
    for c in computers:
        if c.device_uid:
            for key in _name_keys(c.host_name):
                uids_by_name.setdefault(key, set()).add(c.device_uid)

    for e in endpoints:
        eid = e.get("id")
        if not eid:
            continue
        macs = {normalize_mac(m) for m in e.get("macAddresses") or []} - {None} - result.ignored_macs
        uids = {uid_by_ei.get(ei_id) for mac in macs for ei_id in ei_by_mac.get(mac, ())} - {None}
        if len(uids) == 1:
            result.by_endpoint[eid] = (uids.pop(), SophosEndpoint.LINK_MAC)
            continue
        uid = find_serial(e.get("serialNumber"))
        if uid:
            result.by_endpoint[eid] = (uid, SophosEndpoint.LINK_SERIAL)
            continue
        host = (e.get("hostname") or "").strip().upper()
        candidates = uids_by_name.get(host) or uids_by_name.get(host[:15]) or set()
        if len(candidates) == 1:
            result.by_endpoint[eid] = (next(iter(candidates)), SophosEndpoint.LINK_HOSTNAME)
    return result


# --- sincronização --------------------------------------------------------------------------


def _endpoint_row(e: dict, policies: list[dict], link: tuple | None, now: datetime) -> dict:
    health = e.get("health") or {}
    services = health.get("services") or {}
    person = e.get("associatedPerson") or {}
    os_info = e.get("os") or {}
    return {
        "id": str(e["id"])[:64],
        "hostname": _clip(e.get("hostname"), 255),
        "endpoint_type": _clip(e.get("type"), 30),
        "os_name": _clip(os_info.get("name") or os_info.get("platform"), 255),
        "serial_number": _clip(e.get("serialNumber"), 120),
        "macs": ",".join(m for m in (normalize_mac(x) for x in e.get("macAddresses") or []) if m) or None,
        "ipv4": _clip(", ".join(e.get("ipv4Addresses") or []), 500),
        "person_name": _clip(person.get("name"), 255),
        "person_login": _clip(person.get("viaLogin"), 255),
        "health_overall": _clip(health.get("overall"), 20),
        "health_threats": _clip((health.get("threats") or {}).get("status"), 20),
        "health_services": _clip(services.get("status"), 20),
        "services_json": json.dumps([{"name": s.get("name"), "status": s.get("status")}
                                     for s in services.get("serviceDetails") or [] if isinstance(s, dict)], ensure_ascii=False),
        "tamper_protection": e.get("tamperProtectionEnabled") if isinstance(e.get("tamperProtectionEnabled"), bool) else None,
        "products_json": json.dumps([{"code": p.get("code"), "version": p.get("version"), "status": p.get("status")}
                                     for p in e.get("assignedProducts") or [] if isinstance(p, dict)], ensure_ascii=False),
        "group_name": _clip((e.get("group") or {}).get("name"), 255),
        "policies_json": json.dumps(policies_for(e, policies), ensure_ascii=False) if policies else None,
        "online": e.get("online") if isinstance(e.get("online"), bool) else None,
        "last_seen_at": _parse_dt(e.get("lastSeenAt")),
        "last_agent_update_at": _parse_dt(e.get("lastAgentUpdateAt") or e.get("lastAgentUpdatedAt")),
        "device_uid": link[0] if link else None,
        "link_method": link[1] if link else None,
        "last_synced_at": now,
    }


def sync(performed_by: str) -> SophosSyncLog:
    """Sincroniza com o Sophos (ou a fixture, no modo de teste). Sempre grava o registro da
    execução e faz commit; em erro, o cache anterior é mantido."""
    log = SophosSyncLog(started_at=datetime.utcnow(), performed_by=performed_by, test_mode=is_test_mode())
    db.session.add(log)
    db.session.commit()
    notes = []
    try:
        if log.test_mode:
            endpoints, policies = fixture_endpoints(), FIXTURE_POLICIES
            notes.append("modo de teste: fixture, sem chamar a API do Sophos")
        else:
            cfg = get_config()
            if not cfg.is_configured():
                raise SophosApiError("credenciais do Sophos não configuradas (Configurações > Conexões > Sophos).")
            client = client_for(cfg)
            client.whoami()
            cfg.tenant_id, cfg.data_region = client.tenant_id, client.data_region
            endpoints = client.list_endpoints()
            try:
                policies = client.list_policies()
            except SophosApiError as exc:
                policies = []
                notes.append(f"políticas não lidas ({exc})")
        if not endpoints:
            raise SophosApiError("o Sophos não devolveu nenhuma máquina (dados anteriores mantidos).")

        now = datetime.utcnow()
        links = link_endpoints(endpoints)
        rows = {}
        for e in endpoints:
            if e.get("id"):
                rows[str(e["id"])[:64]] = _endpoint_row(e, policies, links.by_endpoint.get(e["id"]), now)
        SophosEndpoint.query.delete()
        db.session.bulk_insert_mappings(SophosEndpoint, list(rows.values()))
        db.session.flush()

        state = SyncState.query.filter_by(source=SYNC_SOURCE).first()
        if state is None:
            state = SyncState(source=SYNC_SOURCE)
            db.session.add(state)
        state.last_synced_at = now
        state.last_synced_by = performed_by
        state.device_count = len(rows)

        update_history(now)

        log.status = "ok"
        log.endpoints = len(rows)
        log.linked = sum(1 for r in rows.values() if r["device_uid"])
        log.linked_mac = sum(1 for r in rows.values() if r["link_method"] == SophosEndpoint.LINK_MAC)
        log.linked_hostname = sum(1 for r in rows.values() if r["link_method"] == SophosEndpoint.LINK_HOSTNAME)
        log.ignored_macs = len(links.ignored_macs)
        log.policies = len(policies)
        log.message = "; ".join(notes) or None
    except SophosApiError as exc:
        db.session.rollback()
        log = db.session.get(SophosSyncLog, log.id)
        log.status, log.message = "erro", str(exc)
    except Exception as exc:  # cifra corrompida, erro inesperado
        db.session.rollback()
        log = db.session.get(SophosSyncLog, log.id)
        log.status, log.message = "erro", f"erro inesperado: {exc}"
    log.finished_at = datetime.utcnow()
    db.session.commit()
    return log


def last_sync() -> SyncState | None:
    return SyncState.query.filter_by(source=SYNC_SOURCE).first()


# --- situação das máquinas ------------------------------------------------------------------


@dataclass
class Situation:
    situacao: str
    motivos: list[str] = field(default_factory=list)
    endpoint: SophosEndpoint | None = None
    endpoints: int = 0  # quantas máquinas do Sophos ligadas (reinstalação = mais de uma)
    days_unseen: int | None = None

    @property
    def motivos_text(self) -> str:
        parts = []
        for m in self.motivos:
            parts.append(f"{m} há {self.days_unseen} dias" if m == MOTIVO_SEM_COMUNICAR and self.days_unseen else m)
        return "; ".join(parts)

    @property
    def detail(self) -> str:
        return f"{self.situacao}: {self.motivos_text}" if self.motivos else self.situacao


def problems(endpoint: SophosEndpoint, stale_days: int, now: datetime | None = None) -> tuple[list[str], int | None]:
    now = now or datetime.utcnow()
    motivos = []
    if endpoint.health_overall in BAD_HEALTH or endpoint.health_threats in BAD_HEALTH:
        motivos.append(MOTIVO_SAUDE)
    services = json.loads(endpoint.services_json or "[]")
    if endpoint.health_services == "bad" or any(s.get("status") in BAD_SERVICE for s in services):
        motivos.append(MOTIVO_SERVICO)
    if endpoint.tamper_protection is False:
        motivos.append(MOTIVO_ADULTERACAO)
    days = (now - endpoint.last_seen_at).days if endpoint.last_seen_at else None
    if days is not None and days > stale_days:
        motivos.append(MOTIVO_SEM_COMUNICAR)
    return motivos, days


def situations(devices=None, stale_days: int | None = None) -> dict[str, Situation]:
    """{device_uid: Situation} das máquinas com agente ativo no Absolute (ou das informadas).
    Vazio enquanto o Sophos nunca foi sincronizado."""
    if not (last_sync() and last_sync().last_synced_at):
        return {}
    if devices is None:
        devices = Device.active_query().all()
    stale_days = get_config().stale_days if stale_days is None else stale_days
    endpoints_by_uid: dict[str, list] = {}
    for e in SophosEndpoint.query.filter(SophosEndpoint.device_uid.isnot(None)).all():
        endpoints_by_uid.setdefault(e.device_uid, []).append(e)
    inventoried = {uid for (uid,) in db.session.query(EasyInventoryComputer.device_uid).filter(
        EasyInventoryComputer.device_uid.isnot(None)).distinct()}
    now = datetime.utcnow()
    result = {}
    for d in devices:
        linked = endpoints_by_uid.get(d.device_uid) or []
        if linked:
            endpoint = max(linked, key=lambda e: e.last_seen_at or datetime.min)
            motivos, days = problems(endpoint, stale_days, now)
            result[d.device_uid] = Situation(SITUACAO_PROBLEMA if motivos else SITUACAO_PROTEGIDA, motivos, endpoint,
                                             len(linked), days)
        elif d.device_uid in inventoried:
            result[d.device_uid] = Situation(SITUACAO_SEM_SOPHOS)
        else:
            result[d.device_uid] = Situation(SITUACAO_SEM_INVENTARIO)
    return result


def update_history(now: datetime | None = None) -> None:
    """Fecha/abre os períodos de situação conforme a situação atual. Não faz commit."""
    now = now or datetime.utcnow()
    current = situations()
    open_periods = {p.device_uid: p for p in SophosStatusPeriod.query.filter(SophosStatusPeriod.ended_at.is_(None)).all()}
    for uid, period in open_periods.items():
        sit = current.get(uid)
        if sit is None or sit.situacao != period.situacao:
            period.ended_at = now
        else:
            period.motivos = (", ".join(sit.motivos) or None)
    for uid, sit in current.items():
        period = open_periods.get(uid)
        if period is None or period.situacao != sit.situacao:
            db.session.add(SophosStatusPeriod(device_uid=uid, situacao=sit.situacao,
                                              motivos=", ".join(sit.motivos) or None, started_at=now))
    db.session.flush()


def since_by_device(current: dict[str, Situation]) -> dict[str, datetime]:
    """Desde quando cada máquina está na situação atual (período aberto do histórico)."""
    result = {}
    for p in SophosStatusPeriod.query.filter(SophosStatusPeriod.ended_at.is_(None)).all():
        sit = current.get(p.device_uid)
        if sit and sit.situacao == p.situacao:
            result[p.device_uid] = p.started_at
    return result


def history_by_device(device_uids) -> dict[str, list[SophosStatusPeriod]]:
    """Períodos de situação de cada máquina, do mais recente ao mais antigo."""
    wanted = set(device_uids)
    result: dict[str, list] = {}
    for p in SophosStatusPeriod.query.order_by(SophosStatusPeriod.started_at.desc()).all():
        if p.device_uid in wanted:
            result.setdefault(p.device_uid, []).append(p)
    return result


def first_history_at() -> datetime | None:
    return db.session.query(db.func.min(SophosStatusPeriod.started_at)).scalar()


def nonconforming_count(devices=None) -> int | None:
    """Máquinas Sem Sophos ou com problema (indicador do Início); None sem sincronização."""
    current = situations(devices)
    if not current:
        return None
    return sum(1 for s in current.values() if s.situacao in INCONFORMES)


def recent_logs(limit: int = 10) -> list[SophosSyncLog]:
    return SophosSyncLog.query.order_by(SophosSyncLog.started_at.desc()).limit(limit).all()


def parsed(endpoint: SophosEndpoint | None) -> dict:
    """Produtos, serviços e políticas da máquina, para o detalhe da tela."""
    if endpoint is None:
        return {}
    return {
        "products": json.loads(endpoint.products_json or "[]"),
        "services": json.loads(endpoint.services_json or "[]"),
        "policies": json.loads(endpoint.policies_json or "[]"),
    }
