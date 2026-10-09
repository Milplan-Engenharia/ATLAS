"""E-mails automáticos do SAMI (Configurações > Notificações).

1. Relatório de inconformidades por filial/obra: periodicidade + horário, conta remetente,
   destinatários e módulos por filial, chave por filial e chave geral. Modelo do e-mail
   editável (assunto e corpo HTML com marcadores {{ ... }}).
2. Solicitações de desbloqueio aguardando aprovação do termo:
   - aviso a cada nova solicitação desbloqueada pelo formulário (`notify_new_pending`,
     chamado ao fim de `unlock_requests.process_requests` e pela tarefa agendada, que
     também reenvia avisos que falharam);
   - relatório periódico com todas as que ainda aguardam aprovação.

Agendamento: a tarefa "SAMI - E-mails" (scripts/enviar_emails.py) roda `run_scheduled` a cada
poucos minutos; cada envio periódico sai uma vez por ocorrência do agendamento (horário de
Brasília). Se o servidor estava desligado no horário, sai assim que voltar, desde que ainda
dentro de CATCH_UP — senão espera a próxima ocorrência.

Todo envio (ok ou erro) vai para `email_log`.
"""
import calendar
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timedelta

from flask import current_app, render_template
from markupsafe import Markup, escape

from sami.emc_lookup import branch_names
from sami.extensions import db
from sami.inconformidades import DESCRIPTIONS, DETAIL_LABELS, REPORT_MODULES, branch_report, collect, module_label
from sami.mailer import MailError, send_mail, split_addresses
from sami.models import (
    ApprovalNotificationConfig,
    ApprovalNotificationRecipient,
    EmailAccount,
    EmailLog,
    InconformityReportBranch,
    InconformityReportConfig,
    UnlockRequest,
)
from sami.timezone import now_brasilia, to_brasilia

log = logging.getLogger(__name__)

SCHEDULED = "agendado"
CATCH_UP = timedelta(hours=12)
# Aviso de nova aprovação que falhou: a tarefa tenta de novo só depois deste intervalo.
RETRY_AFTER_ERROR = timedelta(minutes=30)

WEEKDAY_LABELS = ["Segunda", "Terça", "Quarta", "Quinta", "Sexta", "Sábado", "Domingo"]
WEEKDAY_SHORT = ["Seg", "Ter", "Qua", "Qui", "Sex", "Sáb", "Dom"]

# --- modelo do e-mail de inconformidades -----------------------------------------------

DEFAULT_SUBJECT = "SAMI | Inconformidades das máquinas da filial {{ filial }} ({{ data }})"
DEFAULT_BODY = """<p>Olá,</p>
<p>Segue o relatório de inconformidades das máquinas da filial <strong>{{ filial }}</strong>,
gerado pelo SAMI em {{ data }}: <strong>{{ total }}</strong> inconformidade(s) em
<strong>{{ maquinas }}</strong> máquina(s).</p>
{{ resumo }}
{{ tabelas }}
<p>Pedimos que as máquinas listadas sejam regularizadas o quanto antes. Em caso de dúvida,
procure a equipe de TI da sede.</p>
<p style="color:#6c757d;font-size:12px;">Mensagem automática do SAMI. Não responda este e-mail.</p>"""

# Marcadores do modelo: nome -> descrição (tela de edição do modelo).
PLACEHOLDERS = {
    "filial": "Nome da filial/obra",
    "data": "Data do envio (dd/mm/aaaa)",
    "total": "Quantidade de inconformidades",
    "maquinas": "Quantidade de máquinas com inconformidade",
    "resumo": "Lista com a quantidade por módulo",
    "tabelas": "Tabelas com as máquinas de cada módulo",
}
PLACEHOLDER_RE = re.compile(r"\{\{\s*(\w+)\s*\}\}")


def fill_placeholders(template: str, values: dict, html: bool = True) -> str:
    """Troca os marcadores {{ nome }}; marcador desconhecido fica como está."""

    def replace(match):
        name = match.group(1)
        if name not in values:
            return match.group(0)
        value = values[name]
        return str(value) if (not html or isinstance(value, Markup)) else str(escape(value))

    return PLACEHOLDER_RE.sub(replace, template or "")


# --- configuração (linhas únicas) ------------------------------------------------------


def _singleton(model):
    row = db.session.get(model, 1)
    if row is None:
        row = model(id=1)
        db.session.add(row)
        db.session.commit()
    return row


def get_inconformity_config() -> InconformityReportConfig:
    return _singleton(InconformityReportConfig)


def get_approval_config() -> ApprovalNotificationConfig:
    return _singleton(ApprovalNotificationConfig)


def sync_branches() -> list[InconformityReportBranch]:
    """Uma linha de configuração por filial do de-para Filiais x contrato (criada desligada,
    com todos os módulos marcados). Filial que saiu do de-para some da tela, mas a
    configuração fica guardada caso ela volte."""
    names = branch_names()
    existing = {b.filial: b for b in InconformityReportBranch.query.all()}
    created = False
    for name in names:
        if name not in existing:
            existing[name] = InconformityReportBranch(filial=name, enabled=False, modules=",".join(REPORT_MODULES))
            db.session.add(existing[name])
            created = True
    if created:
        db.session.commit()
    return [existing[name] for name in names]


def approval_recipients() -> list[str]:
    return [r.email for r in ApprovalNotificationRecipient.query.order_by(ApprovalNotificationRecipient.email).all()]


# --- agendamento -----------------------------------------------------------------------


def _parse_time(value: str) -> tuple[int, int]:
    hour, _, minute = (value or "08:00").partition(":")
    return int(hour), int(minute or 0)


def _runs_on(cfg, day) -> bool:
    if cfg.frequency == cfg.FREQ_DAILY:
        return day.weekday() in cfg.weekday_list
    if cfg.frequency == cfg.FREQ_MONTHLY:
        last_day = calendar.monthrange(day.year, day.month)[1]
        return day.day == min(cfg.month_day or 1, last_day)
    return day.weekday() == (cfg.week_day or 0)


def _occurrence(cfg, day) -> datetime:
    hour, minute = _parse_time(cfg.send_time)
    return datetime(day.year, day.month, day.day, hour, minute)


def last_occurrence(cfg, now_local: datetime) -> datetime | None:
    """Ocorrência mais recente (Brasília) até agora."""
    for back in range(0, 63):
        day = (now_local - timedelta(days=back)).date()
        if _runs_on(cfg, day):
            occurrence = _occurrence(cfg, day)
            if occurrence <= now_local:
                return occurrence
    return None


def next_occurrence(cfg, now_local: datetime | None = None) -> datetime | None:
    now_local = now_local or now_brasilia()
    for ahead in range(0, 63):
        day = (now_local + timedelta(days=ahead)).date()
        if _runs_on(cfg, day):
            occurrence = _occurrence(cfg, day)
            if occurrence > now_local:
                return occurrence
    return None


def due_occurrence(cfg, now_local: datetime | None = None) -> datetime | None:
    """Ocorrência que ainda não foi executada (dentro de CATCH_UP), ou None."""
    now_local = now_local or now_brasilia()
    occurrence = last_occurrence(cfg, now_local)
    if occurrence is None or now_local - occurrence > CATCH_UP:
        return None
    last_run = to_brasilia(cfg.last_run_at)
    if last_run and last_run >= occurrence:
        return None
    return occurrence


def schedule_summary(cfg) -> str:
    time = cfg.send_time or "08:00"
    if cfg.frequency == cfg.FREQ_DAILY:
        days = cfg.weekday_list
        if days == [0, 1, 2, 3, 4]:
            label = "de segunda a sexta"
        elif len(days) == 7:
            label = "todos os dias"
        else:
            label = ", ".join(WEEKDAY_SHORT[d] for d in days) or "nenhum dia marcado"
        return f"Diária ({label}) às {time}"
    if cfg.frequency == cfg.FREQ_MONTHLY:
        return f"Mensal, dia {cfg.month_day} às {time}"
    return f"Semanal, {WEEKDAY_LABELS[cfg.week_day or 0].lower()} às {time}"


# --- registro e envio ------------------------------------------------------------------


@dataclass
class SendResult:
    status: str  # "ok" | "erro" | "vazio" | "ignorado"
    message: str

    @property
    def ok(self) -> bool:
        return self.status in ("ok", "vazio")


def _send_logged(kind: str, account: EmailAccount | None, to: list[str], subject: str, html: str,
                 triggered_by: str, filial: str | None = None) -> SendResult:
    error = None
    if account is None:
        error = "nenhuma conta de envio selecionada"
    else:
        try:
            send_mail(account, to, subject, html)
        except MailError as exc:
            error = str(exc)
        except Exception as exc:  # cifra corrompida etc. — não derruba a tarefa
            log.exception("Erro inesperado ao enviar e-mail")
            error = f"erro inesperado: {exc}"
    db.session.add(
        EmailLog(
            kind=kind,
            filial=filial,
            account=account.display[:255] if account else None,
            recipients="; ".join(to),
            subject=subject[:500],
            status="erro" if error else "ok",
            error=error,
            triggered_by=triggered_by[:80],
        )
    )
    db.session.commit()
    if error:
        return SendResult("erro", error)
    return SendResult("ok", f"enviado para {', '.join(to)}")


def _wrap(html: str) -> str:
    return (
        '<div style="font-family:\'Segoe UI\',Arial,sans-serif;font-size:14px;line-height:1.45;color:#212529;">'
        f"{html}</div>"
    )


def send_test(account: EmailAccount, to: str, triggered_by: str) -> SendResult:
    html = render_template("email/teste.html", account=account, base_url=current_app.config["BASE_URL"])
    result = _send_logged(EmailLog.KIND_TESTE, account, [to], "SAMI | E-mail de teste", _wrap(html), triggered_by)
    account.last_test_at = datetime.utcnow()
    account.last_test_ok = result.status == "ok"
    account.last_test_error = None if result.status == "ok" else result.message
    db.session.commit()
    return result


# --- inconformidades -------------------------------------------------------------------


def build_inconformity_email(cfg: InconformityReportConfig, report, subject_template=None, body_template=None):
    """(assunto, html) do relatório de uma filial com o modelo salvo (ou o informado)."""
    tables = render_template(
        "email/inconformidades_tabelas.html",
        report=report,
        module_label=module_label,
        detail_labels=DETAIL_LABELS,
    )
    summary = render_template(
        "email/inconformidades_resumo.html", report=report, module_label=module_label, descriptions=DESCRIPTIONS
    )
    values = {
        "filial": report.filial,
        "data": now_brasilia().strftime("%d/%m/%Y"),
        "total": report.total,
        "maquinas": report.device_total,
        "resumo": Markup(summary),
        "tabelas": Markup(tables),
    }
    subject = fill_placeholders(subject_template or cfg.subject_template or DEFAULT_SUBJECT, values, html=False)
    body = fill_placeholders(body_template or cfg.body_template or DEFAULT_BODY, values)
    return " ".join(subject.split()), _wrap(body)


def send_inconformity_report(branch: InconformityReportBranch, triggered_by: str, collected=None,
                             manual: bool = False) -> SendResult:
    """Envia o relatório de uma filial. Manual: envia mesmo sem inconformidade e com a filial
    ou a chave geral desligadas (só confere conta, destinatários e módulos)."""
    cfg = get_inconformity_config()
    to = split_addresses(branch.recipients)
    if not branch.module_list:
        result = SendResult("ignorado", "nenhum módulo marcado para a filial")
    elif not to:
        result = SendResult("ignorado", "nenhum destinatário informado para a filial")
    elif cfg.account is None:
        result = SendResult("ignorado", "escolha a conta que envia os relatórios")
    else:
        report = branch_report(branch.filial, branch.module_list, collected)
        if report.total == 0 and cfg.skip_empty and not manual:
            result = SendResult("vazio", "sem inconformidades: e-mail não enviado")
        else:
            subject, html = build_inconformity_email(cfg, report)
            result = _send_logged(EmailLog.KIND_INCONFORMIDADES, cfg.account, to, subject, html, triggered_by, branch.filial)
    branch.last_sent_at = datetime.utcnow()
    branch.last_status = result.status if result.status != "ignorado" else "erro"
    branch.last_error = None if result.ok else result.message
    db.session.commit()
    return result


def run_inconformity_reports(triggered_by: str = SCHEDULED) -> list[tuple[str, SendResult]]:
    """Todas as filiais ligadas (chave geral ligada)."""
    branches = [b for b in sync_branches() if b.enabled]
    collected = collect()
    return [(b.filial, send_inconformity_report(b, triggered_by, collected)) for b in branches]


# --- aprovações pendentes --------------------------------------------------------------


def _approval_email(template: str, requests, subject: str):
    html = render_template(
        template, requests=requests, base_url=current_app.config["BASE_URL"].rstrip("/"), now=now_brasilia()
    )
    return subject, _wrap(html)


def pending_approvals():
    return (
        UnlockRequest.query.filter_by(status=UnlockRequest.STATUS_PENDING)
        .order_by(UnlockRequest.unlocked_at.asc(), UnlockRequest.submitted_at.asc())
        .all()
    )


def notify_new_pending(triggered_by: str = SCHEDULED) -> SendResult | None:
    """Um e-mail com as solicitações desbloqueadas ainda não avisadas (desde que o aviso foi
    ligado). None quando não há nada a fazer."""
    cfg = get_approval_config()
    if not cfg.notify_on_new:
        return None
    query = UnlockRequest.query.filter(
        UnlockRequest.status == UnlockRequest.STATUS_PENDING, UnlockRequest.notified_at.is_(None)
    )
    if cfg.notify_since:
        query = query.filter(UnlockRequest.unlocked_at >= cfg.notify_since)
    requests = query.order_by(UnlockRequest.unlocked_at.asc()).all()
    if not requests:
        return None
    if triggered_by == SCHEDULED:
        last = EmailLog.query.filter_by(kind=EmailLog.KIND_APROVACAO_NOVA).order_by(EmailLog.id.desc()).first()
        if last and last.status == "erro" and datetime.utcnow() - last.created_at < RETRY_AFTER_ERROR:
            return None
    to = approval_recipients()
    if not to:
        return SendResult("ignorado", "nenhum destinatário cadastrado")
    count = len(requests)
    subject = (
        f"SAMI | Solicitação de desbloqueio aguardando aprovação: patrimônio {requests[0].patrimonio or '?'}"
        if count == 1
        else f"SAMI | {count} solicitações de desbloqueio aguardando aprovação"
    )
    subject, html = _approval_email("email/aprovacao_nova.html", requests, subject)
    result = _send_logged(EmailLog.KIND_APROVACAO_NOVA, cfg.account, to, subject, html, triggered_by)
    if result.status == "ok":
        now = datetime.utcnow()
        for request in requests:
            request.notified_at = now
        db.session.commit()
    return result


def send_approval_report(triggered_by: str = SCHEDULED, manual: bool = False) -> SendResult:
    cfg = get_approval_config()
    to = approval_recipients()
    if not to:
        return SendResult("ignorado", "nenhum destinatário cadastrado")
    requests = pending_approvals()
    if not requests and cfg.report_skip_empty and not manual:
        return SendResult("vazio", "nenhuma solicitação aguardando aprovação: e-mail não enviado")
    subject = f"SAMI | Solicitações de desbloqueio aguardando aprovação ({len(requests)})"
    subject, html = _approval_email("email/aprovacoes_relatorio.html", requests, subject)
    return _send_logged(EmailLog.KIND_APROVACOES_RELATORIO, cfg.account, to, subject, html, triggered_by)


# --- tarefa agendada -------------------------------------------------------------------


def run_scheduled(now_local: datetime | None = None) -> list[str]:
    """Executa o que estiver na hora. Devolve linhas para o log da tarefa (vazio = nada feito)."""
    now_local = now_local or now_brasilia()
    lines = []

    cfg = get_inconformity_config()
    if cfg.enabled and due_occurrence(cfg, now_local):
        # Marca antes de enviar: outra execução ao mesmo tempo não repete o envio.
        cfg.last_run_at = datetime.utcnow()
        db.session.commit()
        for filial, result in run_inconformity_reports():
            lines.append(f"Inconformidades {filial}: {result.status} - {result.message}")
        if not lines:
            lines.append("Inconformidades: nenhuma filial ligada.")

    approvals = get_approval_config()
    if approvals.report_enabled and due_occurrence(approvals, now_local):
        approvals.last_run_at = datetime.utcnow()
        db.session.commit()
        result = send_approval_report()
        lines.append(f"Relatório de aprovações pendentes: {result.status} - {result.message}")

    result = notify_new_pending()
    if result:
        lines.append(f"Aviso de nova aprovação pendente: {result.status} - {result.message}")
    return lines
