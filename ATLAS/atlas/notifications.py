"""E-mails automáticos do ATLAS (Configurações > Notificações).

1. Relatório de inconformidades por filial/obra: periodicidade + horário, conta remetente,
   destinatários e módulos por filial, chave por filial e chave geral. Modelo do e-mail
   editável (assunto e corpo HTML com marcadores {{ ... }}).
3. Licenças de software vencendo (Softwares > Contratados), só dos softwares com o aviso ligado
   no Catálogo; a sede recebe tudo e cada filial as licenças dos seus usuários: uma conferência por dia, no
   horário configurado; cada licença recebe um aviso por antecedência marcada (30, 15, 10,
   5 dias — `LicenseAlertSent`). Se a licença já passou de uma antecedência quando o aviso
   foi ligado (ex.: faltam 12 dias), sai só o aviso da menor antecedência alcançada.
2. Solicitações de desbloqueio aguardando aprovação do termo:
   - aviso a cada nova solicitação desbloqueada pelo formulário (`notify_new_pending`,
     chamado ao fim de `unlock_requests.process_requests` e pela tarefa agendada, que
     também reenvia avisos que falharam);
   - relatório periódico com todas as que ainda aguardam aprovação.

Agendamento: a tarefa "ATLAS - E-mails" (scripts/enviar_emails.py) roda `run_scheduled` a cada
poucos minutos; cada envio periódico sai uma vez por ocorrência do agendamento (horário de
Brasília). Se o servidor estava desligado no horário, sai assim que voltar, desde que ainda
dentro de agendamento.CATCH_UP — senão espera a próxima ocorrência (atlas/agendamento.py).

Todo envio (ok ou erro) vai para `email_log`.
"""
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timedelta

from flask import current_app, render_template
from markupsafe import Markup, escape

from atlas.agendamento import claim, due_occurrence, finish
from atlas.config import is_test_mode
from atlas.emc_lookup import branch_names
from atlas.extensions import db
from atlas.inconformidades import (DESCRIPTIONS, DETAIL_LABELS, REPORT_MODULES, TABLE_HEADERS, branch_report, collect,
                                  module_label, unit)
from atlas.mailer import MailError, send_mail, split_addresses
from atlas.models import (
    ApprovalNotificationConfig,
    ApprovalNotificationRecipient,
    EmailAccount,
    EmailLog,
    BranchContact,
    InconformityReportBranch,
    InconformityReportConfig,
    LicenseAlertSent,
    LicenseNotificationConfig,
    LicenseNotificationRecipient,
    SoftwareLicense,
    UnlockRequest,
)
from atlas.timezone import now_brasilia

log = logging.getLogger(__name__)

SCHEDULED = "agendado"
# Aviso de nova aprovação que falhou: a tarefa tenta de novo só depois deste intervalo.
RETRY_AFTER_ERROR = timedelta(minutes=30)

# --- modelo do e-mail de inconformidades -----------------------------------------------

DEFAULT_SUBJECT = "ATLAS | Inconformidades das máquinas da filial {{ filial }} ({{ data }})"
DEFAULT_BODY = """<p>Olá,</p>
<p>Segue o relatório de inconformidades das máquinas da filial <strong>{{ filial }}</strong>,
gerado pelo ATLAS em {{ data }}: <strong>{{ total }}</strong> inconformidade(s) em
<strong>{{ maquinas }}</strong> máquina(s).</p>
{{ resumo }}
{{ tabelas }}
<p>Pedimos que as máquinas listadas sejam regularizadas o quanto antes. Em caso de dúvida,
procure a equipe de TI da sede.</p>
<p style="color:#6c757d;font-size:12px;">Mensagem automática do ATLAS. Não responda este e-mail.</p>"""

# Marcadores do modelo: nome -> descrição (tela de edição do modelo).
PLACEHOLDERS = {
    "filial": "Nome da filial/obra",
    "data": "Data do envio (dd/mm/aaaa)",
    "total": "Quantidade de inconformidades",
    "maquinas": "Quantidade de máquinas com inconformidade",
    "itens": "Quantidade de licenças vencendo e linhas de demitidos",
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


def sync_contacts() -> list[BranchContact]:
    """Cadastro único de contatos: uma linha por filial do de-para Filiais x contrato, além das
    incluídas à mão. Filial nova herda os endereços que já estavam no relatório de inconformidades."""
    existing = {c.filial: c for c in BranchContact.query.all()}
    old = {b.filial: b.recipients for b in InconformityReportBranch.query.all() if b.recipients}
    created = False
    for name in {*branch_names(), *old}:
        if name not in existing:
            existing[name] = BranchContact(filial=name, recipients=old.get(name))
            db.session.add(existing[name])
            created = True
    if created:
        db.session.commit()
    return [existing[name] for name in sorted(existing)]


def branch_recipients(filial: str) -> list[str]:
    """Quem recebe os alertas da filial — todo e-mail enviado às obras usa este cadastro."""
    sync_contacts()
    contact = BranchContact.query.filter_by(filial=filial).first()
    return split_addresses(contact.recipients) if contact else []


def branch_for(filial: str | None, centro_custo: str | None) -> str | None:
    """Filial/obra que recebe o alerta de um colaborador: a obra cadastrada para o centro de
    custo dele dentro da filial (o prefixo mais longo vence) ou a própria filial."""
    code = (centro_custo or "").strip().upper()
    rules = BranchContact.query.filter(BranchContact.parent_filial == filial, BranchContact.cc_prefix.isnot(None)).all()
    matches = [rule for rule in rules if code.startswith(rule.cc_prefix)] if code else []
    return max(matches, key=lambda rule: len(rule.cc_prefix)).filial if matches else filial


def approval_recipients() -> list[str]:
    return [r.email for r in ApprovalNotificationRecipient.query.order_by(ApprovalNotificationRecipient.email).all()]


# --- registro e envio ------------------------------------------------------------------


@dataclass
class SendResult:
    status: str  # "ok" | "erro" | "vazio" | "ignorado"
    message: str

    @property
    def ok(self) -> bool:
        return self.status in ("ok", "vazio")


def _send_logged(kind: str, account: EmailAccount | None, to: list[str], subject: str, html: str,
                 triggered_by: str, filial: str | None = None, cc: list[str] | None = None,
                 attachments: list[tuple[str, bytes, str]] | None = None, link: str | None = None,
                 inline: list[tuple[str, str, bytes, str]] | None = None,
                 inline_urls: dict[str, str] | None = None) -> SendResult:
    """Envia, grava no email_log e põe no sininho de cada destinatário que é usuário do ATLAS
    (atlas/avisos.py; `link` = tela do ATLAS que a notificação abre). `inline` = imagens embutidas
    (mailer.send_mail); no sininho, cada `cid:<id>` vira o endereço de `inline_urls[id]`."""
    from atlas import avisos

    error = None
    if account is None:
        error = "nenhuma conta de envio selecionada"
    else:
        try:
            send_mail(account, to, subject, html, cc=cc, attachments=attachments, inline=inline)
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
            recipients="; ".join(to) + (f" (cópia: {'; '.join(cc)})" if cc else ""),
            subject=subject[:500],
            status="erro" if error else "ok",
            error=error,
            triggered_by=triggered_by[:80],
        )
    )
    try:
        with db.session.begin_nested():
            shown = html
            for cid, url in (inline_urls or {}).items():
                shown = shown.replace(f"cid:{cid}", url)
            avisos.record(kind, [*to, *(cc or [])], subject, shown, link=link, email_status="erro" if error else "ok")
    except Exception:  # o sininho nunca impede o registro do envio
        log.exception("Erro ao gravar a notificação do sininho")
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
    result = _send_logged(EmailLog.KIND_TESTE, account, [to], "ATLAS | E-mail de teste", _wrap(html), triggered_by)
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
        table_headers=TABLE_HEADERS,
    )
    summary = render_template(
        "email/inconformidades_resumo.html", report=report, module_label=module_label, descriptions=DESCRIPTIONS,
        unit=unit,
    )
    values = {
        "filial": report.filial,
        "data": now_brasilia().strftime("%d/%m/%Y"),
        "total": report.total,
        "maquinas": report.device_total,
        "itens": sum(len(rows) for rows in report.tables.values()),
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
    to = branch_recipients(branch.filial)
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
        f"ATLAS | Solicitação de desbloqueio aguardando aprovação: patrimônio {requests[0].patrimonio or '?'}"
        if count == 1
        else f"ATLAS | {count} solicitações de desbloqueio aguardando aprovação"
    )
    subject, html = _approval_email("email/aprovacao_nova.html", requests, subject)
    result = _send_logged(EmailLog.KIND_APROVACAO_NOVA, cfg.account, to, subject, html, triggered_by, link="/geral/#pendentes")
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
    subject = f"ATLAS | Solicitações de desbloqueio aguardando aprovação ({len(requests)})"
    subject, html = _approval_email("email/aprovacoes_relatorio.html", requests, subject)
    return _send_logged(EmailLog.KIND_APROVACOES_RELATORIO, cfg.account, to, subject, html, triggered_by,
                        link="/geral/#pendentes")


# --- licenças de software vencendo ----------------------------------------------------


def get_license_config() -> LicenseNotificationConfig:
    cfg = _singleton(LicenseNotificationConfig)
    # Conferência diária, todos os dias (só o horário é editável na tela).
    if cfg.frequency != cfg.FREQ_DAILY or cfg.weekdays != "0,1,2,3,4,5,6":
        cfg.frequency = cfg.FREQ_DAILY
        cfg.weekdays = "0,1,2,3,4,5,6"
        db.session.commit()
    return cfg


def license_recipients() -> list[str]:
    return [r.email for r in LicenseNotificationRecipient.query.order_by(LicenseNotificationRecipient.email).all()]


def licenses_to_alert(cfg: LicenseNotificationConfig, today=None) -> list[tuple[SoftwareLicense, int, list[int]]]:
    """[(licença, dias que faltam, antecedências a marcar como avisadas)] que ainda não
    receberam o aviso da antecedência em que estão."""
    from atlas.licencas import days_left

    today = today or now_brasilia().date()
    thresholds = cfg.day_list
    if not thresholds:
        return []
    horizon = max(thresholds)
    sent = {(a.license_id, a.data_fim, a.days) for a in LicenseAlertSent.query.all()}
    alerts = []
    rows = SoftwareLicense.query.filter(
        SoftwareLicense.data_fim.isnot(None), SoftwareLicense.data_fim >= today, SoftwareLicense.perpetua.isnot(True),
        SoftwareLicense.product.has(notify_expiry=True),
    ).all()
    for lic in rows:
        left = days_left(lic, today)
        if left > horizon:
            continue
        reached = [d for d in thresholds if left <= d]  # ex.: faltam 12 -> [30, 15]
        if (lic.id, lic.data_fim, min(reached)) in sent:
            continue
        alerts.append((lic, left, reached))
    return sorted(alerts, key=lambda a: (a[1], a[0].descricao or "", a[0].codigo))


def licenses_expiring_notified(days: int, today=None) -> list[SoftwareLicense]:
    """Licenças que vencem em até `days` dias, só dos softwares com o aviso ligado no Catálogo."""
    from atlas.licencas import expiring

    return [lic for lic in expiring(days, today) if lic.product and lic.product.notify_expiry]


def license_branches(licenses) -> dict[int, str]:
    """{id da licença: filial (M.902)} pelo cadastro do usuário da licença no Protheus.
    Licença sem usuário, ou com usuário fora do cadastro, fica sem filial (só a sede recebe)."""
    from atlas.faturamento import filial_fmt
    from atlas.licencas import employee_for, employees

    directory = employees()
    result = {}
    for lic in licenses:
        employee = employee_for(lic, directory)
        filial = filial_fmt(employee.filial) if employee else ""
        if filial:
            result[lic.id] = branch_for(filial, employee.centro_custo or lic.centro_custo)
    return result


def _license_email(items, filial: str | None, filial_by_license: dict) -> tuple[str, str]:
    where = f" na filial {filial}" if filial else ""
    subject = (
        f"ATLAS | Licença de software vencendo em {items[0][1]} dia(s){where}: {items[0][0].descricao or items[0][0].codigo}"
        if len(items) == 1
        else f"ATLAS | {len(items)} licenças de software vencendo{where}"
    )
    html = render_template(
        "email/licencas_vencendo.html",
        items=items,
        filial=filial,
        filial_by_license=filial_by_license,
        base_url=current_app.config["BASE_URL"].rstrip("/"),
        now=now_brasilia(),
    )
    return subject, _wrap(html)


def send_license_alerts(triggered_by: str = SCHEDULED, manual: bool = False) -> SendResult:
    """A sede (destinatários do card) recebe a lista completa e cada filial, nos Contatos das
    Filiais, só as licenças dos seus usuários.

    Agendado: avisa as licenças que alcançaram uma antecedência ainda não avisada; a licença só
    conta como avisada se todos os envios dela deram certo (senão repete na próxima conferência).
    Manual ("Enviar agora"): lista todas as que vencem dentro da maior antecedência marcada,
    sem marcar nada como avisado."""
    cfg = get_license_config()
    if not cfg.day_list:
        return SendResult("ignorado", "marque ao menos uma antecedência (30, 15, 10 ou 5 dias)")
    if manual:
        today = now_brasilia().date()
        items = [(lic, (lic.data_fim - today).days, []) for lic in licenses_expiring_notified(max(cfg.day_list), today)]
    else:
        items = licenses_to_alert(cfg)
    if not items:
        reason = "nenhuma licença vencendo" if manual else "nenhuma licença com aviso pendente"
        return SendResult("vazio", f"{reason}: e-mail não enviado")

    sede = license_recipients()
    in_sede = {address.lower() for address in sede}
    filial_by_license = license_branches([lic for lic, _left, _reached in items])
    by_branch: dict[str, list] = {}
    for item in items:
        filial = filial_by_license.get(item[0].id)
        if filial:
            by_branch.setdefault(filial, []).append(item)

    targets = [(None, sede, items)] if sede else []
    no_contact = []
    for filial, group in sorted(by_branch.items()):
        contacts = branch_recipients(filial)
        if not contacts:
            no_contact.append(filial)
        # Quem já recebe a lista completa da sede não precisa do e-mail da filial.
        to = [address for address in contacts if address.lower() not in in_sede]
        if to:
            targets.append((filial, to, group))
    if not targets:
        return SendResult("ignorado", "nenhum destinatário: cadastre a sede ou os contatos das filiais")

    delivered, failed, errors, branches_sent = set(), set(), [], []
    for filial, to, group in targets:
        subject, html = _license_email(group, filial, filial_by_license)
        result = _send_logged(EmailLog.KIND_LICENCAS, cfg.account, to, subject, html, triggered_by, filial,
                              link="/softwares/contratados/")
        ids = {lic.id for lic, _left, _reached in group}
        if result.status == "ok":
            delivered |= ids
            if filial:
                branches_sent.append(filial)
        else:
            failed |= ids
            errors.append(f"{filial or 'sede'}: {result.message}")
    if not manual:
        for lic, _left, reached in items:
            if lic.id not in delivered or lic.id in failed:
                continue
            for days in reached:
                if not LicenseAlertSent.query.filter_by(license_id=lic.id, data_fim=lic.data_fim, days=days).first():
                    db.session.add(LicenseAlertSent(license_id=lic.id, data_fim=lic.data_fim, days=days))
        db.session.commit()

    parts = []
    if sede and not any(e.startswith("sede:") for e in errors):
        parts.append("sede")
    if branches_sent:
        parts.append(f"filial(is) {', '.join(branches_sent)}")
    message = f"enviado para {' e '.join(parts)}" if parts else "nada enviado"
    if no_contact:
        message += f"; sem contato cadastrado: {', '.join(no_contact)}"
    if errors:
        return SendResult("erro", f"{message}; falhas: {'; '.join(errors)}")
    return SendResult("ok", message)


# --- tarefa agendada -------------------------------------------------------------------


def run_scheduled(now_local: datetime | None = None) -> list[str]:
    """Executa o que estiver na hora. Devolve linhas para o log da tarefa (vazio = nada feito)."""
    if is_test_mode():
        return []
    now_local = now_local or now_brasilia()
    lines = []
    try:  # sininho do topo: notificações com mais de 180 dias saem (atlas/avisos.py)
        from atlas.avisos import purge_old

        purged = purge_old()
        if purged:
            lines.append(f"Sininho: {purged} notificação(ões) antiga(s) apagada(s).")
    except Exception:
        db.session.rollback()
        log.exception("Erro ao apagar notificações antigas do sininho")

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

    licenses = get_license_config()
    if licenses.enabled and due_occurrence(licenses, now_local):
        licenses.last_run_at = datetime.utcnow()
        db.session.commit()
        result = send_license_alerts()
        lines.append(f"Licenças vencendo: {result.status} - {result.message}")

    if claim("colaboradores"):
        lines.append(_run_new_hires())

    try:  # Envio à Obra: notebooks há 7 dias ou mais na sede sem envio (sininho da sede)
        from atlas.envio_obra import check_alerts

        line = check_alerts(now_local)
        if line:
            lines.append(line)
    except Exception:
        db.session.rollback()
        log.exception("Erro no aviso de notebooks pendentes de envio à obra")

    # Novidades: rascunho automático (Configurações > Patch notes).
    from atlas.patch_notes import run_scheduled as run_patch_notes

    lines.extend(run_patch_notes(now_local))
    return lines


def _run_new_hires() -> str:
    from atlas.colaboradores import ColaboradoresError, process_new_hires

    try:
        result = process_new_hires()
    except ColaboradoresError as exc:
        db.session.rollback()
        finish("colaboradores", False, str(exc))
        return f"Novos colaboradores: erro - {exc}"
    ok = result.ok if not isinstance(result, str) else True
    message = result if isinstance(result, str) else result.message
    finish("colaboradores", ok, message)
    return f"Novos colaboradores: {'ok' if ok else 'erro'} - {message}"
