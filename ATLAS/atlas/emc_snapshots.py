"""Snapshots da API de Itens de Contrato da EMC (Configurações > Conexões > EMC).

Mesmo modelo dos snapshots do ambiente Microsoft (atlas/faturamento.py): a tarefa
"ATLAS - Snapshot EMC" (scripts/sync_fontes.py emc_snapshot) guarda todo dia, no horário de
Configurações, tudo o que a API devolveu — os campos conhecidos e o JSON completo de cada item —
e apaga os diários mais antigos que a retenção (1 a MAX_RETENTION_DAYS dias). Os tirados na tela
("Tirar snapshot agora") só saem quando alguém exclui.

Cada snapshot novo é comparado com o anterior para o histórico de movimentação dos itens entre
obras (atlas/emc_movimentos.py, em Dispositivos > Geral), que fica guardado mesmo depois que a
retenção apaga os snapshots.
"""
import json
from datetime import datetime, timedelta

from atlas.emc_client import EmcApiError, EmcClient
from atlas.emc_lookup import normalize_serial_key
from atlas.extensions import db
from atlas.models import EmcCredential, EmcSnapshot, EmcSnapshotItem
from atlas.security import decrypt_secret
from atlas.timezone import today_brasilia

MAX_RETENTION_DAYS = 180


class EmcSnapshotError(Exception):
    pass


def _text(value, size: int) -> str | None:
    if value in (None, ""):
        return None
    return str(value)[:size]


def _float(value) -> float | None:
    try:
        return float(value) if value not in (None, "") else None
    except (TypeError, ValueError):
        return None


def fetch_items() -> list[dict]:
    cred = db.session.get(EmcCredential, 1)
    if not cred or not cred.is_configured():
        raise EmcSnapshotError("credenciais da EMC não configuradas.")
    try:
        return EmcClient(cred.cnpj, decrypt_secret(cred.api_key_encrypted)).list_contract_items()
    except EmcApiError as exc:
        raise EmcSnapshotError(str(exc)) from exc
    except Exception as exc:  # cifra corrompida, resposta fora do formato etc.
        raise EmcSnapshotError(f"erro inesperado: {exc}") from exc


def save_snapshot(items: list[dict], username: str, source: str = EmcSnapshot.SOURCE_MANUAL,
                  note: str | None = None) -> EmcSnapshot:
    """Grava os itens devolvidos pela API como um snapshot. Faz commit."""
    if not isinstance(items, list):
        raise EmcSnapshotError("a API da EMC não devolveu uma lista de itens.")
    snap = EmcSnapshot(taken_by=username[:80], source=source, collected_on=today_brasilia(), note=_text(note, 255))
    db.session.add(snap)
    db.session.flush()
    rows, contracts, total = [], set(), 0.0
    for item in items:
        if not isinstance(item, dict):
            continue
        serie = _text(str(item.get("serie") or "").strip(), 100)
        contract = _text(item.get("numeroContrato"), 50)
        value = _float(item.get("valor"))
        if contract:
            contracts.add(contract)
        total += value or 0
        rows.append({
            "snapshot_id": snap.id,
            "serie": serie,
            "serial_key": normalize_serial_key(serie) if serie else None,
            "numero_contrato": contract,
            "imobilizado": _text(item.get("imobilizado"), 50),
            "modelo": _text(item.get("modelo"), 255),
            "valor": value,
            "data_inicio": _text(item.get("dataInicio"), 20),
            "cnpj": _text(item.get("cnpj"), 20),
            "raw": json.dumps(item, ensure_ascii=False, default=str),
        })
    if rows:
        db.session.bulk_insert_mappings(EmcSnapshotItem, rows)
    snap.items_count, snap.contracts_count, snap.total_value = len(rows), len(contracts), round(total, 2)
    db.session.commit()
    from atlas.emc_movimentos import safe_process_pending

    safe_process_pending()
    return snap


def capture_snapshot(username: str, source: str = EmcSnapshot.SOURCE_MANUAL, note: str | None = None) -> EmcSnapshot:
    return save_snapshot(fetch_items(), username, source, note)


def delete_snapshot(snap: EmcSnapshot) -> None:
    EmcSnapshotItem.query.filter_by(snapshot_id=snap.id).delete()
    db.session.delete(snap)
    db.session.commit()


def prune_snapshots(retention_days: int) -> int:
    """Apaga os snapshots diários (agendados e os do "Atualizar dados" de Acompanhamentos > EMC)
    com mais de `retention_days` dias. Faz commit."""
    limit = datetime.utcnow() - timedelta(days=retention_days)
    old = EmcSnapshot.query.filter(EmcSnapshot.source.in_((EmcSnapshot.SOURCE_SCHEDULED, EmcSnapshot.SOURCE_PANEL)),
                                   EmcSnapshot.taken_at < limit).all()
    for snap in old:
        EmcSnapshotItem.query.filter_by(snapshot_id=snap.id).delete()
        db.session.delete(snap)
    db.session.commit()
    return len(old)


def retention_days() -> int:
    cred = db.session.get(EmcCredential, 1)
    return (cred.snapshot_retention_days if cred else None) or 90


def daily_snapshot(performed_by: str) -> str:
    """Tarefa "ATLAS - Snapshot EMC": snapshot do dia e limpeza dos diários fora da retenção."""
    snap = capture_snapshot(performed_by, EmcSnapshot.SOURCE_SCHEDULED)
    removed = prune_snapshots(retention_days())
    return (f"{snap.label}: {snap.items_count} item(ns) em {snap.contracts_count} contrato(s); "
            f"{removed} snapshot(s) diário(s) fora da retenção apagado(s).")


def counts() -> dict:
    return {
        "diarios": EmcSnapshot.query.filter_by(source=EmcSnapshot.SOURCE_SCHEDULED).count(),
        "mais_antigo": db.session.query(db.func.min(EmcSnapshot.taken_at))
        .filter(EmcSnapshot.source == EmcSnapshot.SOURCE_SCHEDULED).scalar(),
    }
