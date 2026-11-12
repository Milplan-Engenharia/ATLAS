"""Aviso de novos colaboradores admitidos às TIs de obra (Configurações > Notificações > Avisos).

Lê a view de cadastro de colaboradores do Protheus (funcionalidade "Cadastro de colaboradores"
em Configurações > Conexões > Protheus) na periodicidade da fonte "colaboradores"
(atlas/agendamento.py; quem executa é a tarefa "ATLAS - E-mails", notifications.run_scheduled).

Novo = registro (empresa + filial + matrícula) que ainda não está em `employee_admissions`, sem
DEMISSA e com ADMISSA nos últimos MAX_AGE_DAYS dias — a data evita tratar como admissão uma
transferência, que cria registro novo com a admissão antiga. A primeira leitura só guarda
quem já existe, sem avisar ninguém; para avisar o passado existe o envio retroativo.

Cada filial recebe um e-mail só com os seus colaboradores, nos contatos do cadastro único
(Configurações > Geral > Contatos das Filiais); uma obra dentro de uma filial é identificada
pelo prefixo do centro de custo (notifications.branch_for). A chave do registro continua sendo
a filial do Protheus, para mudar a regra da obra não fazer ninguém parecer novo. Filial sem
contato ou envio que falhou fica pendente e sai na próxima leitura. Do cadastro só são guardados os campos do e-mail: o CPF
(RA_CIC) e o e-mail do colaborador, que a view também traz, não são lidos.
"""
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

from flask import render_template

from atlas.extensions import db
from atlas.faturamento import _date, filial_fmt
from atlas.models import EmailLog, EmployeeAdmission, NewHireNotificationConfig, SyncState
from atlas.notifications import SCHEDULED, _send_logged, _singleton, _wrap, branch_for, branch_recipients
from atlas.timezone import now_brasilia, today_brasilia

FEATURE = "colaboradores"
MAX_AGE_DAYS = 45
RETROACTIVE_MAX_DAYS = 365
REQUIRED_COLUMNS = ("FILIAL", "MAT", "NOME", "ADMISSA", "DEMISSA", "FUNCAO", "SETOR")


class ColaboradoresError(Exception):
    pass


@dataclass
class Employee:
    empresa: str
    filial: str  # no formato do ATLAS (M.902)
    matricula: str
    nome: str | None
    cargo: str | None
    setor: str | None
    admissao: date | None
    demissao: date | None
    centro_custo: str | None = None

    @property
    def key(self) -> tuple[str, str, str]:
        return self.empresa, self.filial, self.matricula


@dataclass
class SendSummary:
    people: int = 0
    emails: int = 0
    no_contact: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors

    @property
    def message(self) -> str:
        parts = [f"{self.people} colaborador(es) em {self.emails} e-mail(s)"]
        if self.no_contact:
            parts.append(f"sem contato cadastrado: {', '.join(sorted(self.no_contact))}")
        parts.extend(self.errors)
        return "; ".join(parts)


def get_config() -> NewHireNotificationConfig:
    return _singleton(NewHireNotificationConfig)


def _clean(value, size: int) -> str | None:
    text = str(value).strip() if value is not None else ""
    return text[:size] or None


def employees_from_rows(rows: list[dict]) -> list[Employee]:
    """Registros da view (colunas por nome, sem diferenciar maiúsculas)."""
    result = []
    for raw in rows:
        row = {str(k or "").strip().upper(): v for k, v in raw.items()}
        missing = [c for c in REQUIRED_COLUMNS if c not in row]
        if missing:
            raise ColaboradoresError(f"a view de colaboradores não tem a(s) coluna(s) {', '.join(missing)}")
        codigo, matricula = _clean(row["FILIAL"], 10), _clean(row["MAT"], 20)
        if not codigo or not matricula:
            continue
        result.append(Employee(
            empresa=_clean(row.get("EMPRESA"), 10) or "",
            filial=filial_fmt(codigo) or codigo,
            matricula=matricula,
            nome=_clean(row["NOME"], 120),
            cargo=_clean(row["FUNCAO"], 120),
            setor=_clean(row["SETOR"], 120),
            admissao=_date(row["ADMISSA"]),
            demissao=_date(row["DEMISSA"]),
            centro_custo=_clean(row.get("CENTRO_CUSTO"), 30),
        ))
    return result


def read_view() -> list[Employee]:
    from atlas import protheus  # pymssql só é carregado quando o Protheus é usado

    view = protheus.get_views().get(FEATURE)
    if view is None or not (view.view_name or view.custom_sql):
        raise ColaboradoresError("informe a view em Configurações > Conexões > Protheus (\"Cadastro de colaboradores\")")
    try:
        query = protheus.build_query(view.view_name or "", view.custom_sql)
        conn = protheus.connect()
    except protheus.ProtheusError as exc:
        raise ColaboradoresError(f"Protheus: {exc}") from exc
    try:
        cursor = conn.cursor()
        cursor.execute(query)
        columns = [col[0] or "" for col in cursor.description or []]
        rows = [dict(zip(columns, row)) for row in cursor.fetchall()]
    except Exception as exc:
        raise ColaboradoresError(f"Protheus: erro na consulta: {protheus._db_message(exc)}") from exc
    finally:
        try:
            conn.rollback()
        finally:
            conn.close()
    return employees_from_rows(rows)


LOOKUP_LIMIT = 20


def _matricula_variants(matricula: str) -> list[str]:
    """"123" também procura "000123" (MAT do Protheus tem 6 posições com zeros à esquerda)."""
    mat = re.sub(r"\s", "", matricula or "")[:20]
    variants = [mat]
    if mat.isdigit() and len(mat) < 6:
        variants.append(mat.zfill(6))
    return [v for v in dict.fromkeys(variants) if v]


def find_by_matricula(matricula: str) -> list[dict]:
    """Colaboradores com a matrícula informada na view de colaboradores (VIEW_BI_TI_SRA) —
    preenchimento do nome no formulário de desbloqueio. Uma matrícula pode existir em mais de
    uma filial; os ativos vêm primeiro. Itens: {"nome", "filial", "demitido"}.

    Filtra no SQL Server (consulta da funcionalidade como subconsulta); se a consulta
    personalizada não puder ser subconsulta (ex.: tem ORDER BY), lê tudo e filtra aqui."""
    from atlas import protheus  # pymssql só é carregado quando o Protheus é usado

    variants = _matricula_variants(matricula)
    if not variants:
        return []
    view = protheus.get_views().get(FEATURE)
    if view is None or not (view.view_name or view.custom_sql):
        raise ColaboradoresError("view de colaboradores não configurada (Configurações > Conexões > Protheus)")
    try:
        base = protheus.build_query(view.view_name or "", view.custom_sql)
        conn = protheus.connect()
    except protheus.ProtheusError as exc:
        raise ColaboradoresError(f"Protheus: {exc}") from exc
    placeholders = ", ".join(["%s"] * len(variants))
    try:
        cursor = conn.cursor()
        try:
            cursor.execute(
                f"SELECT TOP {LOOKUP_LIMIT} * FROM ({base}) AS q WHERE LTRIM(RTRIM(CAST(q.MAT AS varchar(20)))) IN ({placeholders})",
                tuple(variants),
            )
            columns = [col[0] or "" for col in cursor.description or []]
            raw_rows = [dict(zip(columns, row)) for row in cursor.fetchall()]
        except Exception:  # noqa: BLE001 — consulta que não aceita ser subconsulta
            conn.rollback()
            cursor = conn.cursor()
            cursor.execute(base)
            columns = [col[0] or "" for col in cursor.description or []]
            wanted = set(variants)
            raw_rows = []
            for row in cursor.fetchall():
                record = dict(zip(columns, row))
                upper = {str(k or "").strip().upper(): v for k, v in record.items()}
                if str(upper.get("MAT") or "").strip() in wanted:
                    raw_rows.append(record)
    except Exception as exc:
        raise ColaboradoresError(f"Protheus: erro na consulta: {protheus._db_message(exc)}") from exc
    finally:
        try:
            conn.rollback()
        finally:
            conn.close()

    found = []
    for raw in raw_rows:
        row = {str(k or "").strip().upper(): v for k, v in raw.items()}
        nome = _clean(row.get("NOME"), 200)
        if not nome:
            continue
        codigo = _clean(row.get("FILIAL"), 10)
        found.append({
            "nome": nome,
            "filial": (filial_fmt(codigo) or codigo) if codigo else "",
            "demitido": bool(_date(row.get("DEMISSA"))),
        })
    found.sort(key=lambda e: (e["demitido"], e["nome"]))
    return found


def _mark_read() -> None:
    state = SyncState.query.filter_by(source=FEATURE).first()
    if state is None:
        state = SyncState(source=FEATURE)
        db.session.add(state)
    state.last_synced_at = datetime.utcnow()
    state.last_synced_by = "agendado"
    state.device_count = EmployeeAdmission.query.count()


def _email(filial: str, people: list, days: int | None) -> tuple[str, str]:
    today = now_brasilia().strftime("%d/%m/%Y")
    subject = (
        f"ATLAS | Colaboradores admitidos nos últimos {days} dia(s) na filial {filial} ({today})"
        if days
        else f"ATLAS | Novos colaboradores admitidos na filial {filial} ({today})"
    )
    people = sorted(people, key=lambda p: (p.admissao or date.min, p.nome or ""), reverse=True)
    html = render_template("email/colaboradores_admitidos.html", filial=filial, people=people, days=days, data=today)
    return subject, _wrap(html)


def _send_by_branch(people: list, triggered_by: str, days: int | None = None) -> tuple[SendSummary, list]:
    """Um e-mail por filial. Devolve o resumo e quem foi enviado com sucesso."""
    account = get_config().account
    summary = SendSummary()
    sent = []
    by_branch: dict[str, list] = {}
    for person in people:
        by_branch.setdefault(branch_for(person.filial, person.centro_custo), []).append(person)
    for filial, group in sorted(by_branch.items()):
        to = branch_recipients(filial)
        if not to:
            summary.no_contact.append(filial)
            continue
        subject, html = _email(filial, group, days)
        result = _send_logged(EmailLog.KIND_COLABORADORES, account, to, subject, html, triggered_by, filial)
        if result.status == "ok":
            summary.emails += 1
            summary.people += len(group)
            sent.extend(group)
        else:
            summary.errors.append(f"{filial}: {result.message}")
    return summary, sent


def process_new_hires(triggered_by: str = SCHEDULED) -> SendSummary | str:
    """Leitura periódica. Devolve o resumo do envio, ou um texto quando não há o que enviar."""
    employees = read_view()
    known = {(r.empresa, r.filial, r.matricula) for r in db.session.query(
        EmployeeAdmission.empresa, EmployeeAdmission.filial, EmployeeAdmission.matricula)}
    first_read = not known
    now = datetime.utcnow()
    cutoff = today_brasilia() - timedelta(days=MAX_AGE_DAYS)
    for emp in employees:
        if emp.key in known:
            continue
        known.add(emp.key)
        is_new = not first_read and not emp.demissao and emp.admissao is not None and emp.admissao >= cutoff
        db.session.add(EmployeeAdmission(
            empresa=emp.empresa, filial=emp.filial, matricula=emp.matricula, nome=emp.nome, cargo=emp.cargo,
            setor=emp.setor, centro_custo=emp.centro_custo, admitted_on=emp.admissao, first_seen_at=now,
            baseline=not is_new, notified_at=None if is_new else now,
        ))
    _mark_read()
    db.session.commit()
    if first_read:
        return f"primeira leitura: {len(known)} registro(s) guardados como base, sem aviso."

    # Desligado antes de o aviso sair não precisa mais dele.
    active = {emp.key: emp for emp in employees if not emp.demissao}
    pending = [
        p for p in EmployeeAdmission.query.filter(
            EmployeeAdmission.notified_at.is_(None), EmployeeAdmission.admitted_on >= cutoff
        )
        if (p.empresa, p.filial, p.matricula) in active
    ]
    if not pending:
        return "nenhum colaborador novo."
    for person in pending:  # o centro de custo pode ter mudado desde a primeira leitura
        person.centro_custo = active[(person.empresa, person.filial, person.matricula)].centro_custo
    summary, sent = _send_by_branch(pending, triggered_by)
    for person in sent:
        person.notified_at = now
    db.session.commit()
    return summary


def send_retroactive(days: int, triggered_by: str) -> SendSummary:
    """Envia os admitidos nos últimos `days` dias (ativos), já avisados ou não, e os marca como
    avisados para a leitura periódica não repetir."""
    cutoff = today_brasilia() - timedelta(days=days)
    people = [e for e in read_view() if not e.demissao and e.admissao and e.admissao >= cutoff]
    summary, sent = _send_by_branch(people, triggered_by, days)
    rows = {(r.empresa, r.filial, r.matricula): r for r in EmployeeAdmission.query.all()}
    now = datetime.utcnow()
    for emp in sent:
        row = rows.get(emp.key)
        if row is None:
            db.session.add(EmployeeAdmission(
                empresa=emp.empresa, filial=emp.filial, matricula=emp.matricula, nome=emp.nome, cargo=emp.cargo,
                setor=emp.setor, centro_custo=emp.centro_custo, admitted_on=emp.admissao, first_seen_at=now,
                baseline=False, notified_at=now,
            ))
        elif row.notified_at is None:
            row.notified_at = now
    db.session.commit()
    return summary


def pending_summary() -> dict:
    """Para a tela (só o banco local: abrir Configurações não consulta o Protheus)."""
    cutoff = today_brasilia() - timedelta(days=MAX_AGE_DAYS)
    pending = EmployeeAdmission.query.filter(
        EmployeeAdmission.notified_at.is_(None), EmployeeAdmission.admitted_on >= cutoff
    ).all()
    return {
        "known": EmployeeAdmission.query.count(),
        "pending": len(pending),
        "pending_no_contact": sorted({
            branch for branch in (branch_for(p.filial, p.centro_custo) for p in pending) if not branch_recipients(branch)
        }),
    }
