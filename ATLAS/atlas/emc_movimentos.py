"""Histórico de movimentação dos itens da EMC entre obras, a partir dos snapshots da EMC
(atlas/emc_snapshots.py). Aparece em Dispositivos > Geral (detalhes de cada máquina e o quadro
"Movimentações entre obras").

Cada snapshot ainda não processado (EmcSnapshot.movimentos_em vazio) é comparado, em ordem
cronológica, com a posição anterior de cada item (EmcItemLocation, chave = série completa):
- item que muda de contrato -> "Transferência" (contrato -> filial pelo de-para de
  Configurações > Conexões > EMC, gravado com o nome da filial no dia);
- item que aparece -> "Entrada"; item que some -> "Saída (devolvido à EMC)".
O primeiro snapshot processado só monta a posição inicial (sem movimentação). As
movimentações ficam em `emc_movements` e não somem quando a retenção apaga os snapshots.

Proteção contra resposta incompleta da API: snapshot vazio ou com menos da metade dos itens
da posição atual é marcado como processado sem gerar movimentação.

Roda ao fim de cada snapshot (`emc_snapshots.save_snapshot`) e ao abrir Dispositivos > Geral
(quando há snapshot pendente — na primeira vez processa todo o histórico guardado).
"""
import json
import logging
from datetime import datetime

from atlas.extensions import db
from atlas.models import EmcContractBranch, EmcItemLocation, EmcMovement, EmcSnapshot, EmcSnapshotItem

log = logging.getLogger(__name__)

MIN_RATIO = 0.5  # snapshot com menos itens que isso da posição atual é ignorado


def _serie_key(serie) -> str:
    return str(serie or "").strip().upper()


def _nf_remessa(raw: str | None) -> str | None:
    try:
        value = json.loads(raw or "{}").get("nfRemessa")
    except (ValueError, AttributeError):
        return None
    return str(value)[:30] if value not in (None, "", 0) else None


def pending_snapshots():
    return (EmcSnapshot.query.filter(EmcSnapshot.movimentos_em.is_(None))
            .order_by(EmcSnapshot.taken_at.asc(), EmcSnapshot.id.asc()).all())


def has_pending() -> bool:
    return db.session.query(EmcSnapshot.id).filter(EmcSnapshot.movimentos_em.is_(None)).first() is not None


def _process(snap: EmcSnapshot, branches: dict[str, str]) -> int:
    day = snap.collected_on or snap.taken_at.date()
    locations = {loc.serie: loc for loc in EmcItemLocation.query.all()}
    baseline = not locations
    current = {}
    for item in EmcSnapshotItem.query.filter_by(snapshot_id=snap.id).all():
        key = _serie_key(item.serie)
        if key:
            current[key] = item
    if not current or (locations and len(current) < MIN_RATIO * len(locations)):
        log.warning("Snapshot EMC %s ignorado no histórico de movimentação (%s itens, posição com %s).",
                    snap.id, len(current), len(locations))
        return 0

    created = 0

    def movement(kind, ref, loc=None, item=None):
        nonlocal created
        created += 1
        db.session.add(EmcMovement(
            serie=ref.serie, serial_key=ref.serial_key, imobilizado=ref.imobilizado, modelo=ref.modelo, kind=kind,
            contrato_origem=loc.numero_contrato if loc else None,
            filial_origem=branches.get(loc.numero_contrato or "") if loc else None,
            contrato_destino=item.numero_contrato if item else None,
            filial_destino=branches.get(item.numero_contrato or "") if item else None,
            nf_remessa=_nf_remessa(item.raw) if item else None,
            previous_on=loc.last_seen_on if loc else None, detected_on=day, snapshot_id=snap.id,
        ))

    for key, item in current.items():
        loc = locations.pop(key, None)
        if loc is None:
            if not baseline:
                movement(EmcMovement.KIND_ENTRADA, item, item=item)
            db.session.add(EmcItemLocation(
                serie=key, serial_key=item.serial_key, imobilizado=item.imobilizado, modelo=item.modelo,
                numero_contrato=item.numero_contrato, nf_remessa=_nf_remessa(item.raw), since=day,
                since_baseline=baseline, last_seen_on=day))
            continue
        if (loc.numero_contrato or "") != (item.numero_contrato or ""):
            movement(EmcMovement.KIND_TRANSFERENCIA, item, loc=loc, item=item)
            loc.numero_contrato, loc.since, loc.since_baseline = item.numero_contrato, day, False
            loc.nf_remessa = _nf_remessa(item.raw)
        loc.imobilizado, loc.modelo, loc.serial_key = item.imobilizado, item.modelo, item.serial_key
        loc.last_seen_on = day
    for loc in locations.values():  # não vieram neste snapshot
        movement(EmcMovement.KIND_SAIDA, loc, loc=loc)
        db.session.delete(loc)
    return created


def process_pending() -> int:
    """Processa os snapshots pendentes, um commit por snapshot. Devolve quantas movimentações
    novas foram gravadas."""
    snaps = pending_snapshots()
    if not snaps:
        return 0
    branches = {b.numero_contrato: b.filial for b in EmcContractBranch.query.all()}
    total = 0
    for snap in snaps:
        total += _process(snap, branches)
        snap.movimentos_em = datetime.utcnow()
        db.session.commit()
    return total


def safe_process_pending() -> None:
    """Para chamar de telas e tarefas: erro no histórico não derruba quem chamou."""
    try:
        if has_pending():
            process_pending()
    except Exception:
        db.session.rollback()
        log.exception("Erro ao processar o histórico de movimentação da EMC")


def history_by_serial_key(serial_keys) -> dict[str, list[EmcMovement]]:
    """Movimentações (mais recentes primeiro) por serial_key (últimos 8 caracteres da série)."""
    keys = [k for k in set(serial_keys) if k]
    result: dict[str, list[EmcMovement]] = {}
    for i in range(0, len(keys), 500):
        chunk = keys[i:i + 500]
        for m in (EmcMovement.query.filter(EmcMovement.serial_key.in_(chunk))
                  .order_by(EmcMovement.detected_on.desc(), EmcMovement.id.desc()).all()):
            result.setdefault(m.serial_key, []).append(m)
    return result


def locations_by_serial_key(serial_keys) -> dict[str, EmcItemLocation]:
    keys = [k for k in set(serial_keys) if k]
    result = {}
    for i in range(0, len(keys), 500):
        for loc in EmcItemLocation.query.filter(EmcItemLocation.serial_key.in_(keys[i:i + 500])).all():
            result[loc.serial_key] = loc
    return result


def recent_movements(limit: int = 100, filiais=None) -> list[EmcMovement]:
    """Últimas movimentações (todas, ou só as que envolvem as filiais informadas)."""
    query = EmcMovement.query
    if filiais is not None:
        names = list(filiais) or [""]
        query = query.filter(db.or_(EmcMovement.filial_origem.in_(names), EmcMovement.filial_destino.in_(names)))
    return query.order_by(EmcMovement.detected_on.desc(), EmcMovement.id.desc()).limit(limit).all()


def history_start():
    """Dia do primeiro snapshot processado (início do histórico), ou None."""
    return db.session.query(db.func.min(EmcItemLocation.since)).filter(EmcItemLocation.since_baseline.is_(True)).scalar() \
        or db.session.query(db.func.min(EmcMovement.previous_on)).scalar()
