"""Microsoft > Movimentações de Licenças — licenças do Microsoft 365 e solicitações do widget.

Fonte das quantidades: Microsoft Graph `GET /subscribedSkus` (a mesma do Widget de Licenças e
do Export-M365LicenseUsage.ps1): `prepaidUnits.enabled` = contratadas, `consumedUnits` = em uso.
O ATLAS lê com um aplicativo do Entra ID (client credentials, permissão de aplicativo
Organization.Read.All) e guarda:

- `m365_skus`: quantidade atual de cada licença e como ela aparece (nome, exibir, alerta);
- `m365_sku_history`: uma linha a cada mudança — linha do tempo e variação mês a mês.

Leituras: pela tarefa "ATLAS - Licencas M365" (scripts/sync_fontes.py m365 --agendado), pelo
botão "Atualizar agora" do módulo e sob demanda pelos widgets (`ensure_fresh`, no máximo uma
leitura do Graph por MIN_REFRESH_SECONDS, por mais widgets que estejam abertos).

Solicitações: o solicitante pede pelo widget, os responsáveis pelo provisionamento são
avisados nos widgets deles (eventos em `m365_request_events`), confirmam o atendimento e o
solicitante vê o "Atendida". Papéis em Configurações > Microsoft (`m365_participants`).
"""
import csv
import logging
import threading
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path

from atlas.config import is_test_mode
from atlas.extensions import db
from atlas.models import (
    M365Config,
    M365LicenseRequest,
    M365Participant,
    M365RequestEvent,
    M365Sku,
    M365SkuHistory,
    SharePointConfig,
    SyncState,
    User,
)
from atlas.security import decrypt_secret
from atlas.sharepoint_client import SharePointClient, SharePointError
from atlas.timezone import BRASILIA, now_brasilia, to_brasilia

MIN_REFRESH_SECONDS = 60
# Intervalo mínimo entre dois "Reenviar notificação" da mesma solicitação.
RESEND_MIN_MINUTES = 5
MAX_QUANTITY = 1000
SYNC_SOURCE = "m365"

# Licenças do config.json do widget antes da integração com o ATLAS (ponto de partida da
# lista em Configurações > Microsoft > Widget de Licenças).
DEFAULT_SKUS = [
    ("M365_F1_COMM", "M365 F1", M365Sku.SHOW_ALWAYS),
    ("Office_365_E3_(no_Teams)", "Office 365 E3 (no Teams)", M365Sku.SHOW_ALWAYS),
    ("MICROSOFT_365_BUSINESS_STANDARD_NO_TEAMS", "M365 Business Standard", M365Sku.SHOW_ALWAYS),
    ("EXCHANGEDESKLESS", "Exchange Kiosk", M365Sku.SHOW_ALWAYS),
    ("PROJECTPROFESSIONAL", "MSProject Pro", M365Sku.SHOW_ALWAYS),
    ("MICROSOFT_365_COPILOT_FOR_BUSINESS", "M365 Copilot For Business", M365Sku.SHOW_ALWAYS),
    ("EXCHANGESTANDARD", "Exchange Standard", M365Sku.SHOW_ALWAYS),
    ("POWER_BI_PRO", "Power BI Pro", M365Sku.SHOW_ALWAYS),
    ("POWERAPPS_PER_USER", "Power Apps PER USER", M365Sku.SHOW_ALWAYS),
    ("PBI_PREMIUM_PER_USER", "Power BI Premium", M365Sku.SHOW_ALWAYS),
    ("MICROSOFT_365_COPILOT_DEPT", "M365 Copilot (Depto.)", M365Sku.SHOW_NEVER),
    ("PROJECT_PLAN3_DEPT", "Project Plan 3 (Depto.)", M365Sku.SHOW_NEVER),
]

# Alterações de licenças feitas antes de o ATLAS coletar (registro "Alterações de Licenças",
# 27/08 a 26/10/2026, sem as que deram erro): importadas uma vez, na primeira leitura do Graph.
HISTORY_SEED = Path(__file__).parent / "data" / "m365_historico_licencas.csv"

_refresh_lock = threading.Lock()
log = logging.getLogger(__name__)


class M365Error(Exception):
    pass


class LicensesClient(SharePointClient):
    """Mesmo login de aplicativo do Graph do SharePoint, para ler as licenças do tenant."""

    PERMISSION_HINT = (
        "o aplicativo precisa da permissão de aplicativo Organization.Read.All (ou Directory.Read.All), "
        "com consentimento do administrador"
    )

    def subscribed_skus(self) -> list[dict]:
        """[{"sku", "total", "consumed", "subscriptions"}] de todas as licenças do tenant."""
        result = []
        url = "/subscribedSkus"
        for _ in range(20):
            body = self._get(url)
            for item in body.get("value", []):
                sku = item.get("skuPartNumber")
                if not sku:
                    continue
                prepaid = item.get("prepaidUnits") or {}
                result.append({
                    "sku": sku,
                    "total": int(prepaid.get("enabled") or 0),
                    "consumed": int(item.get("consumedUnits") or 0),
                    "subscriptions": [str(i).lower() for i in item.get("subscriptionIds") or []],
                })
            url = body.get("@odata.nextLink")
            if not url:
                break
        return result


# --- configuração -------------------------------------------------------------------------


def get_config() -> M365Config:
    config = db.session.get(M365Config, 1)
    if config is None:
        config = M365Config(id=1)
        db.session.add(config)
        db.session.commit()
    return config


def credentials(config: M365Config) -> tuple[str, str, str] | None:
    """(tenant, client, segredo) do aplicativo escolhido, ou None se faltar algo."""
    if config.use_sharepoint_app:
        sp = db.session.get(SharePointConfig, 1)
        if sp is None or not sp.is_configured():
            return None
        return sp.tenant_id, sp.client_id, decrypt_secret(sp.client_secret_encrypted)
    if not (config.tenant_id and config.client_id and config.client_secret_encrypted):
        return None
    return config.tenant_id, config.client_id, decrypt_secret(config.client_secret_encrypted)


def is_ready(config: M365Config | None = None) -> bool:
    return credentials(config or get_config()) is not None


def client_for(config: M365Config) -> LicensesClient | None:
    creds = credentials(config)
    return LicensesClient(*creds) if creds else None


def ensure_default_skus() -> None:
    """Primeira vez: cadastra as licenças que o widget já exibia (nomes e visibilidade)."""
    if M365Sku.query.first() is not None:
        return
    for sku, name, show in DEFAULT_SKUS:
        db.session.add(M365Sku(sku=sku, display_name=name, show=show))
    db.session.commit()


# --- leitura do Graph ---------------------------------------------------------------------


@dataclass
class RefreshResult:
    count: int = 0  # licenças lidas
    changed: int = 0  # licenças com quantidade diferente da leitura anterior
    error: str | None = None

    @property
    def summary(self) -> str:
        if self.error:
            return self.error
        return f"{self.count} licença(s) lidas do Microsoft 365, {self.changed} com quantidade alterada."


def refresh() -> RefreshResult:
    """Lê o Graph agora e grava as quantidades (e o histórico do que mudou). Faz commit.
    Banco ocupado: refaz a leitura e a gravação, até 5 tentativas (atlas/db_retry.py)."""
    from atlas.db_retry import with_lock_retry

    return with_lock_retry(_refresh_once, "Leitura das licenças do Microsoft 365")


def _refresh_once() -> RefreshResult:
    config = get_config()
    ensure_default_skus()
    client = client_for(config)
    now = datetime.utcnow()
    config.last_checked_at = now
    if client is None:
        config.last_error = "Conexão com o Microsoft 365 não configurada (Configurações > Microsoft)."
        db.session.commit()
        return RefreshResult(error=config.last_error)
    try:
        items = client.subscribed_skus()
    except SharePointError as exc:
        config.last_error = str(exc)
        db.session.commit()
        return RefreshResult(error=config.last_error)

    result = RefreshResult(count=len(items))
    by_sku = {s.sku.lower(): s for s in M365Sku.query.all()}
    seen = set()
    for item in items:
        key = item["sku"].lower()
        if key in seen:
            continue
        seen.add(key)
        row = by_sku.get(key)
        if row is None:
            # Licença nova no tenant: só aparece no widget se ficar com saldo negativo (como antes).
            row = M365Sku(sku=item["sku"], display_name="", show=M365Sku.SHOW_NEGATIVE)
            db.session.add(row)
        if row.total != item["total"] or row.consumed != item["consumed"]:
            result.changed += 1
            db.session.add(M365SkuHistory(sku=row.sku, total=item["total"], consumed=item["consumed"], captured_at=now))
        row.total = item["total"]
        row.consumed = item["consumed"]
        row.last_seen_at = now
    if items:
        # Licença que deixou de vir do Graph (assinatura encerrada): passa a 0 contratadas.
        # Com resposta vazia não mexe em nada (falha momentânea não zera o histórico).
        for key, row in by_sku.items():
            if key not in seen and row.total:
                result.changed += 1
                db.session.add(M365SkuHistory(sku=row.sku, total=0, consumed=0, captured_at=now))
                row.total = row.consumed = 0
    config.last_success_at = now
    config.last_error = None
    state = SyncState.query.filter_by(source=SYNC_SOURCE).first()
    if state is None:
        state = SyncState(source=SYNC_SOURCE)
        db.session.add(state)
    state.last_synced_at = now
    state.device_count = len(seen)
    db.session.commit()
    if not imported_history_exists() and HISTORY_SEED.exists():
        try:
            log.info(import_history(HISTORY_SEED, items))
        except Exception:  # o histórico antigo não pode impedir a leitura atual
            db.session.rollback()
            log.exception("Falha ao importar o histórico de licenças de %s", HISTORY_SEED)
    return result


def imported_history_exists() -> bool:
    return M365SkuHistory.query.filter_by(origin=M365SkuHistory.ORIGIN_IMPORTED).first() is not None


def import_history(path: Path, items: list[dict] | None = None) -> str:
    """Grava na linha do tempo as alterações anteriores ao início da coleta. Faz commit.

    O CSV (data em Brasília, usuario, licenca, sku, assinatura, de, para) traz a quantidade de
    cada assinatura antes e depois de cada alteração; uma licença pode ter várias assinaturas.
    A quantidade da licença em cada momento = soma das assinaturas do registro + o restante
    (assinaturas sem alteração no período), calculado para bater com a primeira leitura do
    Graph. Por isso precisa de uma leitura antes, e alterações posteriores a ela são ignoradas
    (já estão na coleta). A licença de cada assinatura vem do Graph (`items`) quando ele a
    informa; senão, da coluna sku. Substitui o que tiver sido importado antes.
    """
    sku_by_subscription = {sub: item["sku"] for item in items or [] for sub in item.get("subscriptions", [])}
    known = {s.sku.lower(): s.sku for s in M365Sku.query.all()}
    events = defaultdict(list)  # sku -> [(quando UTC, assinatura, de, para, quem)]
    with open(path, encoding="utf-8-sig", newline="") as f:
        for line in csv.DictReader(f):
            subscription = line["assinatura"].strip().lower()
            sku = sku_by_subscription.get(subscription) or line["sku"].strip()
            when = brasilia_to_utc(datetime.strptime(line["data"].strip(), "%d/%m/%Y %H:%M"))
            events[known.get(sku.lower(), sku)].append(
                (when, subscription, int(line["de"]), int(line["para"]), line["usuario"].strip())
            )
    if not events:
        return "Nenhuma alteração no arquivo."
    start = min(e[0] for evs in events.values() for e in evs) - timedelta(minutes=1)

    M365SkuHistory.query.filter_by(origin=M365SkuHistory.ORIGIN_IMPORTED).delete()
    report = []
    for sku, evs in sorted(events.items()):
        evs.sort(key=lambda e: e[0])
        anchor = (
            M365SkuHistory.query.filter(M365SkuHistory.sku == sku, M365SkuHistory.origin.is_(None))
            .order_by(M365SkuHistory.captured_at.asc(), M365SkuHistory.id.asc())
            .first()
        )
        if anchor is None:
            report.append(f"{sku}: sem leitura do Graph para ancorar, não importada")
            continue

        def logged_total(when):
            # Quantidade vigente de cada assinatura do registro: o "para" da última alteração até
            # `when` ou, antes da primeira, o "de" dela.
            value = {}
            for at, sub, before, after, _ in evs:
                if at <= when:
                    value[sub] = after
                else:
                    value.setdefault(sub, before)
            return sum(value.values())

        rest = anchor.total - logged_total(anchor.captured_at)
        previous = logged_total(start) + rest
        db.session.add(M365SkuHistory(sku=sku, total=previous, consumed=0, captured_at=start,
                                      origin=M365SkuHistory.ORIGIN_IMPORTED))
        count = 0
        for at, _, _, _, who in evs:
            if at >= anchor.captured_at:
                break
            total = logged_total(at) + rest
            if total != previous:
                db.session.add(M365SkuHistory(sku=sku, total=total, consumed=0, captured_at=at,
                                              origin=M365SkuHistory.ORIGIN_IMPORTED, changed_by=who))
                count += 1
                previous = total
        report.append(f"{sku}: {count} alteração(ões)")
    db.session.commit()
    return "Histórico de licenças importado — " + "; ".join(report) + "."


def ensure_fresh(max_age_seconds: int = MIN_REFRESH_SECONDS) -> None:
    """Chamado pelos widgets: lê o Graph se a última leitura tem mais de `max_age_seconds`.
    Se outra requisição já está lendo, devolve na hora (o widget recebe o que há no banco).
    No modo de teste não lê (só o botão "Atualizar agora" do módulo)."""
    if is_test_mode():
        return
    config = get_config()
    if config.last_checked_at and datetime.utcnow() - config.last_checked_at < timedelta(seconds=max_age_seconds):
        return
    if not _refresh_lock.acquire(blocking=False):
        return
    try:
        refresh()
    except Exception as exc:  # cifra corrompida, erro inesperado: o widget mostra a mensagem
        from atlas.db_atividade import last_holders
        from atlas.db_retry import is_locked

        db.session.rollback()
        config = get_config()
        config.last_checked_at = datetime.utcnow()
        config.last_error = (("Banco do ATLAS ocupado por outra gravação em 5 tentativas; a leitura das licenças fica "
                              f"para a próxima vez. Gravando no momento: {last_holders() or '?'} "
                              "(detalhes em logs/banco_ocupado.log)")[:1000]
                             if is_locked(exc) else f"Erro inesperado ao ler as licenças: {exc}")
        try:
            db.session.commit()
        except Exception:
            db.session.rollback()
    finally:
        _refresh_lock.release()


# --- papéis ---------------------------------------------------------------------------------


def participant_for(user: User) -> M365Participant | None:
    return M365Participant.query.filter_by(user_id=user.id).first()


def roles(user: User) -> tuple[bool, bool]:
    """(solicitante, responsável) do usuário no widget."""
    p = participant_for(user)
    return (bool(p and p.is_requester), bool(p and p.is_provisioner))


def provisioner_names() -> list[str]:
    rows = (
        M365Participant.query.join(User)
        .filter(M365Participant.is_provisioner.is_(True), User.active.is_(True))
        .all()
    )
    return sorted((p.user.full_name or p.user.username) for p in rows)


def user_names() -> dict[str, str]:
    """login -> nome completo (para exibir quem pediu/atendeu)."""
    return {u.username: (u.full_name or u.username) for u in User.query.all()}


# --- solicitações ---------------------------------------------------------------------------


def _event(req: M365LicenseRequest, kind: str, username: str, note: str | None = None) -> M365RequestEvent:
    event = M365RequestEvent(request=req, kind=kind, performed_by=username, note=note or None)
    db.session.add(event)
    return event


def requestable_skus() -> list[M365Sku]:
    """Licenças que podem ser pedidas: as que têm nome em Configurações > Microsoft e não estão
    marcadas como "nunca" (gratuitas e licenças novas sem nome ficam de fora)."""
    rows = M365Sku.query.filter(M365Sku.show != M365Sku.SHOW_NEVER, M365Sku.display_name != "").all()
    return sorted(rows, key=lambda r: r.name.lower())


def create_request(username: str, sku_code: str, quantity, reason: str | None) -> M365LicenseRequest:
    sku = M365Sku.query.filter(db.func.lower(M365Sku.sku) == (sku_code or "").lower()).first()
    if sku is None or sku.show == M365Sku.SHOW_NEVER:
        raise M365Error("Licença inválida.")
    try:
        quantity = int(quantity)
    except (TypeError, ValueError):
        raise M365Error("Informe a quantidade em números.") from None
    if not 1 <= quantity <= MAX_QUANTITY:
        raise M365Error(f"A quantidade deve ficar entre 1 e {MAX_QUANTITY}.")
    reason = (reason or "").strip()[:2000] or None
    now = datetime.utcnow()
    req = M365LicenseRequest(
        sku=sku.sku, sku_name=sku.name, quantity=quantity, reason=reason, requested_by=username,
        requested_at=now, last_notified_at=now, notify_count=1, total_at_request=sku.total,
    )
    db.session.add(req)
    _event(req, M365RequestEvent.CREATED, username, reason)
    db.session.commit()
    return req


def resend(req: M365LicenseRequest, username: str) -> None:
    if req.status != M365LicenseRequest.STATUS_PENDING:
        raise M365Error("Só solicitações pendentes podem ser reenviadas.")
    if req.requested_by != username:
        raise M365Error("Só quem fez a solicitação pode reenviar a notificação.")
    now = datetime.utcnow()
    if req.last_notified_at and now - req.last_notified_at < timedelta(minutes=RESEND_MIN_MINUTES):
        wait = req.last_notified_at + timedelta(minutes=RESEND_MIN_MINUTES) - now
        raise M365Error(f"A notificação foi enviada há pouco. Aguarde {int(wait.total_seconds() // 60) + 1} min para reenviar.")
    req.last_notified_at = now
    req.notify_count = (req.notify_count or 1) + 1
    _event(req, M365RequestEvent.RESENT, username)
    db.session.commit()


def fulfill(req: M365LicenseRequest, username: str, note: str | None = None) -> None:
    if req.status != M365LicenseRequest.STATUS_PENDING:
        raise M365Error("Esta solicitação não está mais pendente.")
    sku = M365Sku.query.filter_by(sku=req.sku).first()
    req.status = M365LicenseRequest.STATUS_DONE
    req.done_by = username
    req.done_at = datetime.utcnow()
    req.done_note = (note or "").strip()[:2000] or None
    req.total_at_done = sku.total if sku else None
    _event(req, M365RequestEvent.DONE, username, req.done_note)
    db.session.commit()


def cancel(req: M365LicenseRequest, username: str, note: str | None = None) -> None:
    if req.status != M365LicenseRequest.STATUS_PENDING:
        raise M365Error("Esta solicitação não está mais pendente.")
    req.status = M365LicenseRequest.STATUS_CANCELLED
    req.cancelled_by = username
    req.cancelled_at = datetime.utcnow()
    _event(req, M365RequestEvent.CANCELLED, username, (note or "").strip()[:2000] or None)
    db.session.commit()


def delete(req: M365LicenseRequest, username: str, note: str | None = None) -> None:
    """Exclui a solicitação (exclusão lógica: o registro e os eventos ficam para auditoria).
    Quem pode: o solicitante, pelo widget, enquanto pendente; administradores, pelo portal, em
    qualquer situação — a verificação de quem é fica com quem chama."""
    if req.status == M365LicenseRequest.STATUS_DELETED:
        raise M365Error("Esta solicitação já foi excluída.")
    req.status = M365LicenseRequest.STATUS_DELETED
    req.deleted_by = username
    req.deleted_at = datetime.utcnow()
    # Some do widget do solicitante sem pedir "OK".
    req.acknowledged_at = req.acknowledged_at or req.deleted_at
    _event(req, M365RequestEvent.DELETED, username, (note or "").strip()[:2000] or None)
    db.session.commit()


def acknowledge(req: M365LicenseRequest, username: str) -> None:
    """Solicitante deu "OK" no Atendida/Cancelada do widget: some da lista dele."""
    if req.requested_by != username:
        raise M365Error("Solicitação de outro usuário.")
    if req.status == M365LicenseRequest.STATUS_PENDING:
        raise M365Error("A solicitação ainda está pendente.")
    req.acknowledged_at = req.acknowledged_at or datetime.utcnow()
    db.session.commit()


def widget_requests(user: User) -> list[M365LicenseRequest]:
    """Solicitações que o widget do usuário mostra: as próprias (pendentes, ou atendidas/
    canceladas ainda sem "OK") e, para responsáveis, todas as pendentes."""
    requester, provisioner = roles(user)
    R = M365LicenseRequest
    conditions = []
    if requester:
        conditions.append(db.and_(R.requested_by == user.username,
                                  db.or_(R.status == R.STATUS_PENDING, R.acknowledged_at.is_(None))))
    if provisioner:
        conditions.append(R.status == R.STATUS_PENDING)
    if not conditions:
        return []
    return R.query.filter(db.or_(*conditions)).order_by(R.requested_at.asc()).all()


def widget_events(user: User, since_id: int) -> list[M365RequestEvent]:
    """Eventos novos que viram notificação no widget do usuário: para responsáveis, pedidos
    novos e reenviados (de outras pessoas); para o solicitante, os atendimentos/cancelamentos
    dos pedidos dele feitos por outra pessoa. Exclusão: avisa os responsáveis se o pedido ainda
    estava pendente (não precisa mais provisionar) e o solicitante, se foi outra pessoa."""
    requester, provisioner = roles(user)
    E, R = M365RequestEvent, M365LicenseRequest
    conditions = []
    if provisioner:
        conditions.append(E.kind.in_([E.CREATED, E.RESENT]))
        conditions.append(db.and_(E.kind == E.DELETED, R.done_at.is_(None), R.cancelled_at.is_(None)))
    if requester:
        conditions.append(db.and_(E.kind.in_([E.DONE, E.CANCELLED, E.DELETED]), R.requested_by == user.username))
    if not conditions:
        return []
    return (
        E.query.join(R, E.request_id == R.id)
        .filter(E.id > since_id, E.performed_by != user.username, db.or_(*conditions))
        .order_by(E.id.asc())
        .limit(50)
        .all()
    )


def last_event_id() -> int:
    return db.session.query(db.func.max(M365RequestEvent.id)).scalar() or 0


# --- números do módulo ------------------------------------------------------------------------


def month_start(d: date) -> date:
    return d.replace(day=1)


def add_months(d: date, months: int) -> date:
    total = d.year * 12 + d.month - 1 + months
    return date(total // 12, total % 12 + 1, 1)


def brasilia_to_utc(local: datetime) -> datetime:
    """Horário de Brasília naive -> UTC naive (padrão do banco)."""
    from datetime import timezone

    return local.replace(tzinfo=BRASILIA).astimezone(timezone.utc).replace(tzinfo=None)


def history_by_sku(skus: list[str]) -> dict[str, list[M365SkuHistory]]:
    rows = (
        M365SkuHistory.query.filter(M365SkuHistory.sku.in_(skus))
        .order_by(M365SkuHistory.captured_at.asc(), M365SkuHistory.id.asc())
        .all()
    )
    result = defaultdict(list)
    for row in rows:
        result[row.sku].append(row)
    return result


def value_at(rows: list[M365SkuHistory], when_utc: datetime, attr: str = "total") -> int | None:
    """Valor vigente no instante (última mudança até ele), ou None se a coleta ainda não começara."""
    value = None
    for row in rows:
        if row.captured_at > when_utc:
            break
        value = getattr(row, attr)
    return value


def collection_start() -> datetime | None:
    return db.session.query(db.func.min(M365SkuHistory.captured_at)).scalar()


def month_changes(rows: list[M365SkuHistory], start_utc: datetime, end_utc: datetime) -> tuple[int, int]:
    """(adicionadas, reduzidas) de contratadas entre as mudanças dentro do período."""
    added = removed = 0
    previous = value_at(rows, start_utc)
    for row in rows:
        if row.captured_at <= start_utc:
            continue
        if row.captured_at > end_utc:
            break
        if previous is not None and row.total != previous:
            if row.total > previous:
                added += row.total - previous
            else:
                removed += previous - row.total
        previous = row.total
    return added, removed


def monthly_variation(skus: list[M365Sku], months: int = 12) -> dict:
    """Tabela mês a mês: contratadas no fim de cada mês e a variação para o mês anterior."""
    today = now_brasilia().date()
    first = add_months(month_start(today), -(months - 1))
    month_list = [add_months(first, i) for i in range(months)]
    history = history_by_sku([s.sku for s in skus])
    start = collection_start()
    rows = []
    for sku in skus:
        hist = history.get(sku.sku, [])
        cells = []
        for m in month_list:
            m_start = brasilia_to_utc(datetime(m.year, m.month, 1))
            m_end = min(brasilia_to_utc(datetime.combine(add_months(m, 1), datetime.min.time())), datetime.utcnow())
            before = value_at(hist, m_start)
            at_end = value_at(hist, m_end) if m_start <= datetime.utcnow() else None
            added, removed = month_changes(hist, m_start, m_end)
            cells.append({
                "month": m,
                "total": at_end,
                "delta": (at_end - before) if (at_end is not None and before is not None) else None,
                "added": added,
                "removed": removed,
            })
        if any(c["total"] is not None for c in cells):
            rows.append({"sku": sku, "cells": cells})
    totals = []
    for i, m in enumerate(month_list):
        totals.append({
            "month": m,
            "added": sum(r["cells"][i]["added"] for r in rows),
            "removed": sum(r["cells"][i]["removed"] for r in rows),
        })
    return {"months": month_list, "rows": rows, "totals": totals, "collection_start": start}


def timeline(skus: list[M365Sku], start_local: datetime, end_local: datetime, metric: str) -> dict:
    """Séries em degrau (valor vigente a cada mudança) para o gráfico, no horário de Brasília."""
    start_utc, end_utc = brasilia_to_utc(start_local), brasilia_to_utc(end_local)
    history = history_by_sku([s.sku for s in skus])
    series = []
    for sku in skus:
        hist = history.get(sku.sku, [])
        if metric != "total":
            # Registros importados só têm a quantidade contratada.
            hist = [r for r in hist if r.origin is None]
        points = []

        def value(row):
            if metric == "consumed":
                return row.consumed
            if metric == "available":
                return row.total - row.consumed
            return row.total

        before = [r for r in hist if r.captured_at <= start_utc]
        if before:
            points.append([start_local.isoformat(timespec="minutes"), value(before[-1])])
        for row in hist:
            if start_utc < row.captured_at <= end_utc:
                points.append([to_brasilia(row.captured_at).isoformat(timespec="minutes"), value(row)])
        if points:
            points.append([end_local.isoformat(timespec="minutes"), points[-1][1]])
            series.append({"sku": sku.sku, "name": sku.name, "points": points})
    return {"series": series, "start": start_local.isoformat(timespec="minutes"), "end": end_local.isoformat(timespec="minutes")}


def movements(skus: list[str], start_utc: datetime, end_utc: datetime, limit: int = 200) -> list[dict]:
    """Mudanças na quantidade contratada (de -> para), mais recentes primeiro."""
    history = history_by_sku(skus)
    names = {s.sku: s.name for s in M365Sku.query.filter(M365Sku.sku.in_(skus)).all()}
    result = []
    for sku, rows in history.items():
        previous = None
        for row in rows:
            if previous is not None and row.total != previous and start_utc <= row.captured_at <= end_utc:
                result.append({
                    "at": row.captured_at, "sku": sku, "name": names.get(sku, sku),
                    "before": previous, "after": row.total, "delta": row.total - previous,
                    "by": row.changed_by,
                })
            previous = row.total
    result.sort(key=lambda m: m["at"], reverse=True)
    return result[:limit]


def average_fulfillment_hours(days: int = 90) -> tuple[float | None, int]:
    since = datetime.utcnow() - timedelta(days=days)
    done = M365LicenseRequest.query.filter(
        M365LicenseRequest.status == M365LicenseRequest.STATUS_DONE, M365LicenseRequest.done_at >= since
    ).all()
    if not done:
        return None, 0
    hours = [(r.done_at - r.requested_at).total_seconds() / 3600 for r in done]
    return sum(hours) / len(hours), len(done)


def format_duration(hours: float | None) -> str:
    if hours is None:
        return "—"
    if hours < 1:
        return f"{max(1, round(hours * 60))} min"
    if hours < 48:
        return f"{hours:.1f} h".replace(".", ",")
    return f"{hours / 24:.1f} dias".replace(".", ",")
