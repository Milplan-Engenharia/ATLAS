"""Acompanhamentos > Microsoft: contas de e-mail, licenças e histórico de alterações (substitui o
Power BI MSLicenses e os scripts Export-M365UsersMailbox.ps1 / Audit-M365LicenseChanges.py).

Leitura (`sync_accounts`: tarefa "ATLAS - Licencas M365", junto das quantidades, e o "Atualizar
dados" da tela):
- contas e licenças: Graph GET /users + /subscribedSkus (convidados #EXT# ficam de fora);
- caixa de e-mail: GET /reports/getMailboxUsageDetail (cota, % usado, última atividade);
- filial e situação: view de colaboradores do Protheus (a mesma do Faturamento), pelo e-mail ou
  UPN. Conta fora da view com código de obra no endereço (suprimentos.m446@): a obra do código.
  "E-mails com centro de custo fixo" das Configurações valem antes disso, como no Faturamento, mas só
  na exibição (`build_panel`): mudar a configuração vale na hora e não vira transferência.

Cada leitura é comparada com a anterior (`M365Account`) e as diferenças viram ocorrências
(`M365AccountEvent`): conta incluída/excluída (com as licenças que tinha), licença
incluída/removida e transferência (a filial do colaborador mudou no Protheus).

Histórico anterior ao ATLAS (`import_history`, uma vez, na migração): Auditoria_Licencas.csv até
07/12/2026 08:31 e o estado das contas no mesmo instante. A primeira leitura compara com esse
estado, então o que mudou até a instalação entra no histórico com a data dessa leitura. O CSV
não tinha filial nem as licenças das contas excluídas: saem dos snapshots diários do Faturamento.

As licenças exibidas são as que têm nome e não estão como "Nunca" em Configurações > Microsoft
(gratuitas ficam de fora). A inconsistência considera todas as licenças da conta.
"""
import csv
import io
import re
from bisect import bisect_right
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path

from atlas import m365
from atlas.extensions import db
from atlas.faturamento import (
    FaturamentoError,
    _bool,
    _date,
    _graph_client,
    branch_from_email,
    filial_fmt,
    fixed_accounts,
    read_protheus_view,
)
from atlas.models import (
    M365Account,
    M365AccountEvent,
    M365Snapshot,
    M365SnapshotEmployee,
    M365SnapshotLicense,
    SyncState,
)
from atlas.sharepoint_client import SharePointError
from atlas.timezone import to_brasilia

SYNC_SOURCE = "m365_contas"
GIB = 1024 ** 3
DATA_DIR = Path(__file__).parent / "data"
HISTORY_SEED = DATA_DIR / "m365_auditoria_contas.csv"
ACCOUNTS_SEED = DATA_DIR / "m365_contas_base.csv"
SEED_AT = datetime(2026, 12, 7, 8, 31, 3)  # Brasília: última execução da auditoria nos arquivos

# Licenças que não deveriam estar na mesma conta (mesma regra do Power BI: "contém").
INCONSISTENT_PAIRS = (
    ("Office_365_E3", "EXCHANGEDESKLESS"),
    ("Office_365_E3", "EXCHANGESTANDARD"),
    ("MICROSOFT_365_BUSINESS_STANDARD_NO_TEAMS", "EXCHANGESTANDARD"),
    ("MICROSOFT_365_BUSINESS_STANDARD_NO_TEAMS", "Office_365_E3"),
    ("MICROSOFT_365_BUSINESS_STANDARD_NO_TEAMS", "EXCHANGEDESKLESS"),
    ("M365_F1_COMM", "EXCHANGEDESKLESS"),
    ("EXCHANGESTANDARD", "EXCHANGEDESKLESS"),
)


class MicrosoftPanelError(Exception):
    pass


def is_inconsistent(skus) -> bool:
    text = ";".join(skus)
    return any(a in text and b in text for a, b in INCONSISTENT_PAIRS)


def clean_name(name: str | None) -> str:
    """ "Ada Silva - Milplan Engª." -> "Ada Silva"."""
    return re.sub(r"\s*-\s*Milplan\b.*$", "", name or "", flags=re.I).strip() or (name or "").strip()


def _join(skus) -> str:
    return ";".join(sorted(skus))


# --- filial e situação pela view de colaboradores ------------------------------------------


def employees_by_email(rows) -> dict[str, list[dict]]:
    """Registros da view (dicts de faturamento.read_protheus_view) por e-mail em minúsculas."""
    result = defaultdict(list)
    for row in rows:
        if row["email"]:
            result[row["email"].strip().lower()].append(row)
    return result


def _best_record(records: list[dict], current: str | None, on: date | None) -> dict:
    """Registro que vale para a conta. Um colaborador tem um registro por filial em que passou.

    Hoje (`on=None`): o sem demissão — com mais de um, o da filial em que a conta já está (durante
    a transferência os dois podem ficar abertos e a filial não pode ficar alternando), senão o de
    admissão mais recente; só demitidos, o da demissão mais recente.
    Numa data passada: o que estava em vigor (o que terminou primeiro depois da data)."""
    if on:
        valid = [r for r in records if (not r["admissao"] or r["admissao"] <= on) and (not r["demissao"] or r["demissao"] >= on)]
        if valid:
            return min(valid, key=lambda r: (r["demissao"] or date.max, r["filial"] or ""))
    active = [r for r in records if not r["demissao"]]
    if active:
        same = [r for r in active if current and filial_fmt(r["filial"]) == current]
        return max(same or active, key=lambda r: (r["admissao"] or date.min, r["filial"] or ""))
    return max(records, key=lambda r: (r["demissao"], r["admissao"] or date.min, r["filial"] or ""))


def branch_and_status(keys: set[str], by_email: dict[str, list[dict]], current: str | None = None,
                      on: date | None = None) -> tuple[str | None, str | None, str]:
    """(filial, origem da filial, situação do colaborador) de uma conta pelos e-mails dela."""
    records = [r for key in sorted(keys) for r in by_email.get(key, ())]
    if records:
        status = M365Account.SITUACAO_DESLIGADO if all(r["demissao"] for r in records) else M365Account.SITUACAO_ATIVO
        filial = filial_fmt(_best_record(records, current, on)["filial"])
        if filial:
            return filial, M365Account.FILIAL_PROTHEUS, status
    else:
        status = M365Account.SITUACAO_SEM_CADASTRO
    coded = branch_from_email(keys)
    return (coded[0], M365Account.FILIAL_EMAIL, status) if coded else (None, None, status)


def _keys(upn: str | None, mail: str | None) -> set[str]:
    return {k.strip().lower() for k in (upn, mail) if k and k.strip()}


# --- leitura do Graph ----------------------------------------------------------------------


@dataclass
class SyncResult:
    accounts: int = 0
    events: int = 0
    warnings: list[str] = field(default_factory=list)

    @property
    def summary(self) -> str:
        text = f"{self.accounts} conta(s) lidas, {self.events} ocorrência(s) nova(s) no histórico."
        return " ".join([text, *self.warnings])


def _number(value) -> float | None:
    text = str(value or "").strip().replace(",", ".")
    try:
        return float(text) if text else None
    except ValueError:
        return None


def _mailboxes(client) -> dict[str, dict]:
    """UPN -> cota, % usado e última atividade (relatório de uso das caixas de e-mail)."""
    text = client._get_text("/reports/getMailboxUsageDetail(period='D30')")
    result = {}
    for line in csv.DictReader(io.StringIO(text)):
        upn = (line.get("User Principal Name") or "").strip().lower()
        if not upn or (line.get("Is Deleted") or "").strip().lower() == "true":
            continue
        used = _number(line.get("Storage Used (Byte)")) or 0
        quota = _number(line.get("Prohibit Send/Receive Quota (Byte)"))
        result[upn] = {
            "quota_gb": round(quota / GIB, 2) if quota else None,
            "used_pct": round(used / quota * 100, 1) if quota else None,
            "last_activity": _date(line.get("Last Activity Date")),
        }
    return result


def sync_accounts(username: str) -> SyncResult:
    """Lê as contas agora, compara com a leitura anterior e grava o histórico. Faz commit.
    Sem o Protheus ou o relatório de caixas, o resto é atualizado e os dados deles ficam como
    estavam (aviso no resultado); sem as contas, MicrosoftPanelError e nada muda."""
    started = datetime.utcnow()
    result = SyncResult()
    try:
        client = _graph_client()
        sku_names = {str(s.get("skuId")).lower(): s.get("skuPartNumber") for s in client.skus()}
        users = [u for u in client.users() if u.get("id") and u.get("userPrincipalName")
                 and "#EXT#" not in u["userPrincipalName"].upper()]
    except (FaturamentoError, SharePointError) as exc:
        raise MicrosoftPanelError(str(exc)) from exc
    if not users:
        raise MicrosoftPanelError("O Microsoft Graph não devolveu nenhuma conta; nada foi alterado.")
    try:
        mailboxes = _mailboxes(client)
        if not any(u["userPrincipalName"].lower() in mailboxes for u in users):
            mailboxes = None
            result.warnings.append("Caixas de e-mail não atualizadas: o relatório do Microsoft 365 não traz os nomes das "
                                   "contas (nomes ocultos nos relatórios do centro de administração).")
    except SharePointError as exc:
        mailboxes = None
        result.warnings.append(f"Caixas de e-mail não atualizadas: {exc}")
    try:
        by_email = employees_by_email(read_protheus_view())
        if not by_email:
            by_email = None
            result.warnings.append("Filiais não atualizadas: a view de colaboradores voltou vazia.")
    except FaturamentoError as exc:
        by_email = None
        result.warnings.append(f"Filiais não atualizadas: {exc}")

    db.session.rollback()
    state = SyncState.query.filter_by(source=SYNC_SOURCE).first()
    if state is None:
        state = SyncState(source=SYNC_SOURCE)
        db.session.add(state)
        db.session.commit()
    # Trava de gravação antes de ler o estado anterior: a tarefa e o botão ao mesmo tempo não
    # registram a mesma ocorrência duas vezes.
    SyncState.query.filter_by(source=SYNC_SOURCE).update({"device_count": len(users)}, synchronize_session=False)
    db.session.refresh(state)
    if state.last_synced_at and state.last_synced_at > started:
        db.session.rollback()
        result.accounts = len(users)
        result.warnings.append("Outra atualização terminou agora há pouco; esta foi descartada.")
        return result

    result.accounts = len(users)
    result.events = _apply(users, sku_names, mailboxes, by_email, started)
    state.last_synced_at = datetime.utcnow()
    state.last_synced_by = username[:80]
    db.session.commit()
    return result


def _apply(users: list[dict], sku_names: dict, mailboxes: dict | None, by_email: dict | None, now: datetime) -> int:
    """Compara as contas lidas com as guardadas; devolve quantas ocorrências foram geradas."""
    E = M365AccountEvent
    existing = M365Account.query.all()
    # Carga inicial ou banco vazio: sem leitura anterior não há o que comparar.
    baseline = not existing
    by_id = {a.user_id: a for a in existing if a.user_id}
    by_upn = {a.upn.lower(): a for a in existing if not a.user_id}
    events = []
    seen = set()

    def log(kind, acc, skus=None, filial_from=None):
        events.append(E(at=now, kind=kind, name=acc.name, email=(acc.mail or acc.upn).lower(), filial=acc.filial,
                        filial_from=filial_from, skus=skus))

    for user in users:
        upn = user["userPrincipalName"]
        skus = {sku_names.get(str(a.get("skuId")).lower()) or str(a.get("skuId"))
                for a in user.get("assignedLicenses") or []}
        acc = by_id.get(user["id"]) or by_upn.get(upn.lower())
        new = acc is None
        if new:
            acc = M365Account(skus="")
            db.session.add(acc)
        seen.add(id(acc))
        acc.user_id, acc.upn, acc.mail = user["id"], upn[:255], (user.get("mail") or "")[:255] or None
        acc.name, acc.enabled = (user.get("displayName") or "")[:255] or None, user.get("accountEnabled")
        if mailboxes is not None:
            box = mailboxes.get(upn.lower()) or {}
            acc.quota_gb, acc.used_pct = box.get("quota_gb"), box.get("used_pct")
            acc.last_activity = box.get("last_activity")
        moved_from = None
        if by_email is not None:
            filial, source, acc.situacao = branch_and_status(_keys(upn, acc.mail), by_email, acc.filial)
            if filial:  # não achou mais: fica a última filial conhecida
                if (acc.filial and acc.filial != filial
                        and acc.filial_source == source == M365Account.FILIAL_PROTHEUS):
                    moved_from = acc.filial
                # Quem já teve filial pelo Protheus não passa para a do código do endereço.
                if source == M365Account.FILIAL_PROTHEUS or acc.filial_source != M365Account.FILIAL_PROTHEUS:
                    acc.filial, acc.filial_source = filial, source
        before = set(acc.sku_list)
        acc.skus = _join(skus)
        if baseline:
            continue
        if new:
            log(E.CONTA_INCLUIDA, acc)
        if moved_from:
            log(E.TRANSFERENCIA, acc, filial_from=moved_from)
        for sku in sorted(skus - before):
            log(E.LICENCA_INCLUIDA, acc, skus=sku)
        for sku in sorted(before - skus):
            log(E.LICENCA_REMOVIDA, acc, skus=sku)

    for acc in existing:
        if id(acc) not in seen:
            log(E.CONTA_EXCLUIDA, acc, skus=acc.skus or "")
            db.session.delete(acc)
    db.session.add_all(events)
    return len(events)


# --- histórico anterior ao ATLAS (carga única) ----------------------------------------------

_CSV_KINDS = {
    "Conta incluida": M365AccountEvent.CONTA_INCLUIDA,
    "Conta excluida": M365AccountEvent.CONTA_EXCLUIDA,
    "Licenca incluida": M365AccountEvent.LICENCA_INCLUIDA,
    "Licenca removida": M365AccountEvent.LICENCA_REMOVIDA,
}


def _csv_datetime(text: str) -> datetime:
    for fmt in ("%d/%m/%Y %H:%M:%S", "%d/%m/%Y %H:%M"):
        try:
            return datetime.strptime(text.strip(), fmt)
        except ValueError:
            continue
    raise ValueError(f"data inválida: {text}")


class _Snapshots:
    """Snapshots diários do Faturamento Microsoft, do mais antigo ao mais novo, lidos sob demanda."""

    def __init__(self):
        self.items = M365Snapshot.query.order_by(M365Snapshot.taken_at, M365Snapshot.id).all()
        self.times = [self._moment(s) for s in self.items]
        self._employees, self._licenses = {}, {}

    @staticmethod
    def _moment(snap: M365Snapshot) -> datetime:
        # Importado de arquivos: os dados são do dia da coleta, não da hora em que foi importado.
        if snap.source == M365Snapshot.SOURCE_FILES and snap.collected_on:
            return m365.brasilia_to_utc(datetime.combine(snap.collected_on, datetime.min.time()))
        return snap.taken_at

    def before(self, when: datetime) -> tuple[M365Snapshot, datetime] | None:
        pos = bisect_right(self.times, when) - 1
        return (self.items[pos], self.times[pos]) if pos >= 0 else None

    def employees_at(self, when: datetime) -> dict[str, list[dict]]:
        """Cadastro do snapshot anterior à data ou, antes do primeiro, o do primeiro."""
        if not self.items:
            return {}
        found = self.before(when)
        snap = found[0] if found else self.items[0]
        if snap.id not in self._employees:
            E = M365SnapshotEmployee
            rows = db.session.query(E.filial, E.admissao, E.demissao, E.email).filter(E.snapshot_id == snap.id)
            self._employees[snap.id] = employees_by_email(
                {"filial": f, "admissao": a, "demissao": d, "email": e} for f, a, d, e in rows)
        return self._employees[snap.id]

    def licenses(self, snap: M365Snapshot) -> dict[str, set[str]]:
        if snap.id not in self._licenses:
            result = defaultdict(set)
            L = M365SnapshotLicense
            for mail, upn, sku in db.session.query(L.mail, L.upn, L.sku).filter(L.snapshot_id == snap.id):
                for key in _keys(upn, mail):
                    result[key].add(sku)
            self._licenses[snap.id] = result
        return self._licenses[snap.id]


def _licenses_before(position: int, history: list[tuple], snaps: _Snapshots) -> set[str] | None:
    """Licenças da conta imediatamente antes da ocorrência `position` do histórico dela
    ([(quando UTC, tipo, licença)]): último snapshot anterior + o que mudou depois dele; sem
    snapshot, o que o próprio histórico conta. None = não há como saber."""
    E = M365AccountEvent
    when, email = history[position][0], history[position][3]
    found = snaps.before(when)
    previous = history[:position]
    if found:
        skus = set(snaps.licenses(found[0]).get(email, ()))
        known = True
        previous = [h for h in previous if h[0] > found[1]]
    else:
        skus, known = set(), False
    for _, kind, sku, _ in previous:
        if kind in (E.CONTA_INCLUIDA, E.CONTA_EXCLUIDA):
            skus, known = set(), True
        elif kind == E.LICENCA_INCLUIDA:
            skus.add(sku)
        elif kind == E.LICENCA_REMOVIDA:
            skus.discard(sku)
    return skus if known or skus else None


def import_history(history_path: Path = HISTORY_SEED, accounts_path: Path = ACCOUNTS_SEED,
                   with_accounts: bool = True) -> str:
    """Carga única do histórico e do estado das contas do Power BI. Não faz commit (a migração faz).
    with_accounts=False: só o histórico (o banco já tem contas lidas do Graph)."""
    E = M365AccountEvent
    snaps = _Snapshots()

    with open(accounts_path, encoding="utf-8-sig", newline="") as f:
        account_rows = list(csv.DictReader(f, delimiter=";"))
    with open(history_path, encoding="utf-8-sig", newline="") as f:
        history_rows = list(csv.DictReader(f, delimiter=";"))

    seed_at = m365.brasilia_to_utc(SEED_AT)
    employees = snaps.employees_at(seed_at)
    upn_by_mail = {}
    for row in account_rows:
        upn, mail = row["UserPrincipalName"].strip(), row["Mail"].strip() or None
        if mail:
            upn_by_mail[mail.lower()] = upn.lower()
        if not with_accounts:
            continue
        filial, source, situacao = branch_and_status(_keys(upn, mail), employees)
        db.session.add(M365Account(
            upn=upn, mail=mail, name=row["DisplayName"].strip() or None, enabled=_bool(row["AccountEnabled"]),
            skus=_join({s.strip() for s in row["Licenses"].split(";") if s.strip()}),
            quota_gb=_number(row["MailboxQuotaGB"]), used_pct=_number(row["MailboxUsedPct"]),
            last_activity=_date(row["LastActivityDate"]), filial=filial, filial_source=source,
            situacao=situacao if employees else None,
        ))

    by_account = defaultdict(list)
    for row in history_rows:
        row["when"] = m365.brasilia_to_utc(_csv_datetime(row["DataOcorrencia"]))
        row["email"] = row["Email"].strip().lower()
        row["kind"] = _CSV_KINDS[row["TipoOcorrencia"].strip()]
        row["sku"] = row["Licenca"].strip() or None
        timeline = by_account[row["email"]]
        row["position"] = len(timeline)
        timeline.append((row["when"], row["kind"], row["sku"], row["email"]))
    for row in history_rows:
        skus = row["sku"]
        if row["kind"] == E.CONTA_EXCLUIDA:
            found = _licenses_before(row["position"], by_account[row["email"]], snaps)
            skus = None if found is None else _join(found)
        filial, _, _ = branch_and_status(_keys(row["email"], upn_by_mail.get(row["email"])),
                                         snaps.employees_at(row["when"]), on=to_brasilia(row["when"]).date())
        db.session.add(E(at=row["when"], kind=row["kind"], name=row["Nome"].strip() or None, email=row["email"],
                         filial=filial, skus=skus, origin=E.ORIGIN_IMPORTED))

    state = SyncState.query.filter_by(source=SYNC_SOURCE).first()
    if state is None:
        db.session.add(SyncState(source=SYNC_SOURCE, last_synced_at=seed_at, last_synced_by="importação do Power BI",
                                 device_count=len(account_rows)))
    return f"{len(account_rows)} conta(s) e {len(history_rows)} ocorrência(s)"


# --- "Atualizar dados" e painel ---------------------------------------------------------------


def refresh_all(username: str) -> list[tuple[str, str]]:
    """Quantidades contratadas/em uso + contas. Uma etapa com erro não impede a outra."""
    messages = []
    licenses = m365.refresh()
    messages.append(("danger" if licenses.error else "success", f"Licenças: {licenses.summary}"))
    try:
        result = sync_accounts(username)
        messages.append(("warning" if result.warnings else "success", f"Contas: {result.summary}"))
    except MicrosoftPanelError as exc:
        db.session.rollback()
        messages.append(("danger", f"Contas: {exc}"))
    return messages


def build_panel() -> dict:
    """Tudo o que a tela usa, de uma vez: ela filtra e cruza no navegador (como o Power BI)."""
    E = M365AccountEvent
    licenses = m365.requestable_skus()
    index = {s.sku: i for i, s in enumerate(licenses)}

    def shown(skus) -> list[int]:
        return sorted(index[s] for s in skus if s in index)

    fixed = fixed_accounts()
    accounts, key_by_email, fixed_by_email = [], {}, dict(fixed)
    for acc in M365Account.query.all():
        keys = _keys(acc.upn, acc.mail)
        fixed_branch = next((fixed[key] for key in sorted(keys) if key in fixed), None)
        for key in keys:
            key_by_email[key] = acc.id
            if fixed_branch:
                fixed_by_email[key] = fixed_branch
        visible = shown(acc.sku_list)
        if not visible and acc.quota_gb is None:
            continue  # conta técnica: sem licença e sem caixa de e-mail
        accounts.append({
            "k": acc.id, "n": clean_name(acc.name) or acc.upn, "e": acc.upn, "l": visible, "q": acc.quota_gb,
            "p": acc.used_pct, "d": acc.last_activity.isoformat() if acc.last_activity else None,
            "f": fixed_branch or acc.filial or "", "fx": bool(fixed_branch), "s": acc.situacao or "", "x": is_inconsistent(acc.sku_list),
        })

    events = []
    for ev in E.query.order_by(E.at.desc(), E.id.desc()):
        skus = [s for s in (ev.skus or "").split(";") if s]
        visible = shown(skus)
        if ev.kind in (E.LICENCA_INCLUIDA, E.LICENCA_REMOVIDA) and not visible:
            continue  # licença gratuita ou fora da lista de Configurações > Microsoft
        at = to_brasilia(ev.at)
        # A transferência é o que mudou no Protheus: mantém origem e destino reais.
        filial = ev.filial if ev.kind == E.TRANSFERENCIA else fixed_by_email.get(ev.email) or ev.filial
        events.append({
            "k": key_by_email.get(ev.email) or ev.email, "t": ev.kind, "n": clean_name(ev.name) or ev.email,
            "e": ev.email, "at": at.strftime("%Y-%m-%dT%H:%M:%S"), "f": filial or "", "de": ev.filial_from or "",
            "l": visible, "u": ev.kind == E.CONTA_EXCLUIDA and ev.skus is None,
        })

    sync = SyncState.query.filter_by(source=SYNC_SOURCE).first()
    updated = to_brasilia(sync.last_synced_at) if sync and sync.last_synced_at else None
    return {
        "updated": updated.strftime("%d/%m/%Y %H:%M:%S") if updated else None,
        "kinds": E.KIND_LABELS,
        "licencas": [{"n": s.name, "t": s.total, "u": s.consumed, "a": s.available} for s in licenses],
        "contas": accounts,
        "historico": events,
    }
