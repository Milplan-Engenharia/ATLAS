"""Acompanhamentos > EMC: painel dos equipamentos locados da EMC por obra.

Fontes (todas locais, nenhuma chamada a API ao abrir a tela):
- itens ativos: cache da API de Itens de Contrato (`EmcContractItem`), obra pelo de-para
  contrato -> filial de Configurações > EMC (`EmcContractBranch`);
- devolvidos: saídas detectadas na comparação dos snapshots diários (`EmcMovement`, tipo
  "saida") e os itens das devoluções da Solicitar Devolução (`ReturnRequestItem`), com o
  andamento de cada um;
- evolução mensal: o último snapshot de cada mês (`EmcSnapshot`/`EmcSnapshotItem`) e, no mês
  corrente, o cache atual;
- orçamento: valor total estimado e meses previstos de cada obra (Configurações > EMC);
  limite mensal = valor total / meses.

O usuário de obra só recebe os dados das obras dele (`atlas.obras.user_filiais`). A tela
filtra e cruza os dados no navegador (como um painel do Power BI): `build_panel` devolve
tudo de uma vez, já restrito.
"""
from datetime import date, datetime

from atlas.device_type import RENTAL_LABELS, rental_tipo
from atlas.emc_lookup import normalize_serial_key
from atlas.models import (
    EmcContractBranch,
    EmcContractItem,
    EmcMovement,
    EmcSnapshot,
    EmcSnapshotItem,
    ReturnRequest,
    ReturnRequestItem,
    SyncState,
)
from atlas.obras import user_filiais
from atlas.timezone import to_brasilia, today_brasilia

TIPO_OUTROS = "Outros"
STATUS_DEVOLVIDO = "Devolvido à EMC"


# --- formatação / leitura de valores (também usadas em Configurações > EMC) -----------------

def parse_money(text: str | None) -> float | None:
    """ "1.234.567,89", "1234567.89", "R$ 1.500" -> float; vazio -> None (ValueError se inválido)."""
    t = (text or "").replace("R$", "").replace(" ", "").replace(" ", "").strip()
    if not t:
        return None
    if "," in t:
        t = t.replace(".", "").replace(",", ".")
    elif t.count(".") > 1 or (t.count(".") == 1 and len(t.split(".")[1]) == 3):
        t = t.replace(".", "")  # "1.500" = mil e quinhentos (milhar), não 1,5
    return float(t)


def brl_plain(value) -> str:
    """Filtro Jinja `|brl_plain`: 1234.5 -> "1.234,50" (vazio para None)."""
    if value is None or value == "":
        return ""
    return f"{float(value):,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")


def months_between(start: date, end: date) -> int:
    """Meses de `start` a `end` (final incluído), mês parcial conta inteiro:
    01/01–31/12 = 12; 15/01–14/07 = 6; 15/01–20/07 = 7."""
    from datetime import timedelta

    c = end + timedelta(days=1)
    months = (c.year - start.year) * 12 + (c.month - start.month) + (1 if c.day > start.day else 0)
    return max(1, months)


def _iso_from_br(text: str | None) -> str | None:
    """ "29/09/2021" (data da EMC) -> "2021-09-29"."""
    try:
        return datetime.strptime((text or "").strip()[:10], "%d/%m/%Y").date().isoformat()
    except ValueError:
        return None


def _tipo(modelo: str | None) -> str:
    return RENTAL_LABELS.get(rental_tipo(modelo), TIPO_OUTROS)


# --- "Atualizar dados" (só sede) ----------------------------------------------------------

def refresh_all(username: str) -> list[tuple[str, str]]:
    """Atualiza tudo o que o painel usa e devolve as mensagens (categoria, texto):
    1. itens de contrato da EMC (cache: itens ativos, custos, aquisições, mês atual);
    2. snapshot do dia (histórico mensal e devolvidos detectados nas saídas): substitui o do
       mesmo dia feito por este botão, para não acumular, e processa as movimentações;
    3. andamento das devoluções (view do Protheus + API da EMC).
    Uma etapa com erro não impede as outras."""
    from atlas.data_sync import sync_emc
    from atlas.devolucoes import check_status
    from atlas.emc_snapshots import EmcSnapshotError, delete_snapshot, fetch_items, save_snapshot
    from atlas.extensions import db

    messages = []
    count, removed, error = sync_emc(username)
    if error:
        db.session.rollback()
        messages.append(("danger", f"Itens de contrato da EMC: {error}"))
    else:
        db.session.commit()
        extra = f" ({removed} removido(s))" if removed else ""
        messages.append(("success", f"Itens de contrato da EMC: {count} item(ns) atualizados{extra}."))

    try:
        items = fetch_items()
        for old in EmcSnapshot.query.filter_by(source=EmcSnapshot.SOURCE_PANEL, collected_on=today_brasilia()).all():
            delete_snapshot(old)
        snap = save_snapshot(items, username, EmcSnapshot.SOURCE_PANEL, "Atualizar dados (Acompanhamentos > EMC)")
        messages.append(("success", f"Histórico: {snap.label} gravado ({snap.items_count} item(ns)); movimentações conferidas."))
    except EmcSnapshotError as exc:
        db.session.rollback()
        messages.append(("danger", f"Histórico (snapshot da EMC): {exc}"))

    result = check_status()
    messages.append(("warning" if result.errors else "success", f"Devoluções: {result.summary}"))
    return messages


# --- painel ------------------------------------------------------------------------------

def build_panel(user=None) -> dict:
    allowed = user_filiais(user)
    allowed_set = set(allowed) if allowed is not None else None
    mappings = EmcContractBranch.query.order_by(EmcContractBranch.filial).all()
    filial_by_contract = {m.numero_contrato: m.filial for m in mappings}

    def obra_of(contrato: str | None) -> str:
        return filial_by_contract.get(contrato) or (f"Contrato {contrato}" if contrato else "Sem contrato")

    def visible(obra: str) -> bool:
        return allowed_set is None or obra in allowed_set

    # Itens ativos.
    itens = []
    active_series = set()
    data_inicio_by_serie = {}
    for it in EmcContractItem.query.all():
        obra = obra_of(it.numero_contrato)
        data_inicio_by_serie[it.serie] = _iso_from_br(it.data_inicio)
        active_series.add(it.serie)
        if not visible(obra):
            continue
        itens.append({
            "o": obra,
            "s": normalize_serial_key(it.serie),
            "p": it.imobilizado or "",
            "m": it.modelo or "",
            "t": _tipo(it.modelo),
            "d": data_inicio_by_serie[it.serie],
            "v": round(it.valor or 0, 2),
            "nf": it.nf_remessa if it.nf_remessa not in (None, "", "0") else "",
        })

    devolvidos = _devolvidos(obra_of, visible, data_inicio_by_serie, active_series)

    obras = []
    for m in mappings:
        if not visible(m.filial):
            continue
        obras.append({
            "o": m.filial,
            "contrato": m.numero_contrato,
            "total": m.orcamento_total,
            "meses": m.meses_previstos,
            "inicio": m.inicio_previsto.isoformat() if m.inicio_previsto else None,
            "fim": m.fim_previsto.isoformat() if m.fim_previsto else None,
            "limite": round(m.limite_mensal, 2) if m.limite_mensal else None,
        })

    sync = SyncState.query.filter_by(source="emc").first()
    updated = to_brasilia(sync.last_synced_at) if sync and sync.last_synced_at else None
    return {
        "updated": updated.strftime("%d/%m/%Y %H:%M:%S") if updated else None,
        "today": today_brasilia().isoformat(),
        "itens": itens,
        "devolvidos": devolvidos,
        "obras": obras,
        "historico": _historico(obra_of, visible, itens),
    }


def _devolvidos(obra_of, visible, data_inicio_by_serie: dict, active_series: set) -> list[dict]:
    rows: dict[str, dict] = {}
    saidas = EmcMovement.query.filter_by(kind=EmcMovement.KIND_SAIDA).order_by(EmcMovement.detected_on).all()
    # Data de início de quem já saiu do contrato: o último snapshot em que o item aparece.
    missing = [mv.serie for mv in saidas if not data_inicio_by_serie.get(mv.serie)]
    if missing:
        q = (EmcSnapshotItem.query.with_entities(EmcSnapshotItem.serie, EmcSnapshotItem.data_inicio)
             .filter(EmcSnapshotItem.serie.in_(missing)).order_by(EmcSnapshotItem.snapshot_id))
        for serie, inicio in q:
            data_inicio_by_serie[serie] = _iso_from_br(inicio) or data_inicio_by_serie.get(serie)
    for mv in saidas:
        obra = mv.filial_origem or obra_of(mv.contrato_origem)
        rows[mv.serie] = {
            "o": obra, "s": normalize_serial_key(mv.serie), "p": mv.imobilizado or "", "m": mv.modelo or "", "t": _tipo(mv.modelo),
            "di": data_inicio_by_serie.get(mv.serie), "ds": mv.detected_on.isoformat(), "st": STATUS_DEVOLVIDO,
            "fim": True,
        }

    # Devoluções da Solicitar Devolução: andamento de cada item (o item que já saiu dos contratos
    # da EMC fica como devolvido, com a data da saída detectada no snapshot).
    q = (ReturnRequestItem.query.join(ReturnRequest)
         .filter(ReturnRequest.deleted_at.is_(None)).order_by(ReturnRequest.requested_at))
    for item in q:
        req = item.request
        serie = item.numero_serie or item.patrimonio
        current = rows.get(serie)
        concluded = item.status == ReturnRequest.STATUS_CONCLUIDA
        if current and current["fim"]:
            current["dev"] = req.numero
            continue
        ds = to_brasilia(item.concluded_at).date().isoformat() if concluded and item.concluded_at else None
        rows[serie] = {
            "o": req.filial, "s": normalize_serial_key(item.numero_serie), "p": item.patrimonio, "m": item.modelo or "",
            "t": _tipo(item.modelo), "di": data_inicio_by_serie.get(item.numero_serie),
            "ds": ds, "st": ReturnRequest.STATUS_LABELS.get(item.status, item.status),
            "fim": concluded or (bool(item.numero_serie) and item.numero_serie not in active_series and ds is not None),
            "dev": req.numero,
            "sol": to_brasilia(req.requested_at).date().isoformat() if req.requested_at else None,
        }
    out = [r for r in rows.values() if visible(r["o"])]
    out.sort(key=lambda r: (r["ds"] or r.get("sol") or ""), reverse=True)
    return out


def _historico(obra_of, visible, itens: list[dict]) -> list[dict]:
    """Total locado por obra em cada mês: último snapshot do mês; mês corrente = cache atual.
    [{"mes": "2026-11", "obras": {"M.450": {"v": 1234.5, "n": 10}, ...}}, ...]"""
    from atlas.extensions import db

    last_by_month: dict[str, EmcSnapshot] = {}
    for snap in EmcSnapshot.query.filter(EmcSnapshot.collected_on.isnot(None)).order_by(EmcSnapshot.collected_on, EmcSnapshot.id):
        last_by_month[snap.collected_on.strftime("%Y-%m")] = snap
    current = today_brasilia().strftime("%Y-%m")
    months = []
    for month, snap in sorted(last_by_month.items()):
        if month == current:
            continue
        q = (db.session.query(EmcSnapshotItem.numero_contrato, db.func.sum(EmcSnapshotItem.valor), db.func.count())
             .filter(EmcSnapshotItem.snapshot_id == snap.id).group_by(EmcSnapshotItem.numero_contrato))
        obras = {}
        for contrato, total, n in q:
            obra = obra_of(contrato)
            if visible(obra):
                acc = obras.setdefault(obra, {"v": 0.0, "n": 0})
                acc["v"] = round(acc["v"] + (total or 0), 2)
                acc["n"] += n
        months.append({"mes": month, "obras": obras, "dia": snap.collected_on.isoformat()})
    obras = {}
    for it in itens:
        acc = obras.setdefault(it["o"], {"v": 0.0, "n": 0})
        acc["v"] = round(acc["v"] + it["v"], 2)
        acc["n"] += 1
    months.append({"mes": current, "obras": obras, "dia": today_brasilia().isoformat()})
    return months[-12:]
