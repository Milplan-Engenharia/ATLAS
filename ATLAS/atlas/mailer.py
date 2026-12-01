"""Envio de e-mail pelas contas cadastradas em Configurações > E-mail (`EmailAccount`).

- SMTP: `smtplib`, com STARTTLS, SSL/TLS ou sem criptografia (só para relays internos).
  No Microsoft 365: smtp.office365.com, porta 587, STARTTLS, com o SMTP AUTH liberado na
  caixa do remetente (o padrão de segurança do tenant costuma bloquear).
- Microsoft 365 (Graph): POST /users/{remetente}/sendMail com login de aplicativo do Entra ID
  (permissão de aplicativo Mail.Send, com consentimento do administrador). Recomendado
  restringir o aplicativo à caixa do remetente (RBAC for Applications / Application Access
  Policy do Exchange Online), senão ele pode enviar como qualquer caixa do tenant.

Todo envio é registrado em `email_log` por quem chama (atlas/notifications.py).
"""
import html
import re
import smtplib
import ssl
from email.message import EmailMessage
from email.utils import formataddr, make_msgid
from urllib.parse import quote

import requests

from atlas.models import EmailAccount
from atlas.security import decrypt_secret
from atlas.sharepoint_client import GRAPH, SharePointClient, SharePointError

SMTP_TIMEOUT = 30
GRAPH_TIMEOUT = 30

EMAIL_RE = re.compile(r"^[^@\s;,<>]+@[^@\s;,<>]+\.[^@\s;,<>]+$")


class MailError(Exception):
    pass


def split_addresses(text: str | None) -> list[str]:
    """Endereços digitados separados por ";", "," ou quebra de linha (sem repetição)."""
    seen, result = set(), []
    for part in re.split(r"[;,\s]+", text or ""):
        part = part.strip()
        if part and part.lower() not in seen:
            seen.add(part.lower())
            result.append(part)
    return result


def invalid_addresses(addresses: list[str]) -> list[str]:
    return [a for a in addresses if not EMAIL_RE.match(a)]


def html_to_text(body: str) -> str:
    """Versão em texto simples (parte alternativa do e-mail) a partir do HTML."""
    text = re.sub(r"(?is)<(script|style).*?</\1>", "", body)
    text = re.sub(r"(?i)<br\s*/?>|</(p|div|tr|h\d|li|table)>", "\n", text)
    text = re.sub(r"(?i)</t[dh]>", "\t", text)
    text = html.unescape(re.sub(r"<[^>]+>", "", text)).replace("\xa0", " ")
    return re.sub(r"\n\s*\n+", "\n\n", text).strip()


def send_mail(account: EmailAccount, to: list[str], subject: str, html: str,
              cc: list[str] | None = None, attachments: list[tuple[str, bytes, str]] | None = None,
              inline: list[tuple[str, str, bytes, str]] | None = None) -> None:
    """Envia o e-mail (HTML + texto simples). Levanta MailError com a causa em português.
    `cc` = cópia; `attachments` = [(nome do arquivo, conteúdo, content type)]; `inline` = imagens
    embutidas no corpo [(content id, nome do arquivo, conteúdo, content type)], usadas no HTML como
    `<img src="cid:<content id>">` (aparecem sem o Outlook bloquear imagens externas)."""
    if not to:
        raise MailError("nenhum destinatário informado")
    if not account.active:
        raise MailError(f"a conta \"{account.name}\" está desativada")
    cc = [a for a in (cc or []) if a.lower() not in {t.lower() for t in to}]
    attachments = attachments or []
    inline = inline or []
    if account.provider == EmailAccount.PROVIDER_GRAPH:
        _send_graph(account, to, subject, html, cc, attachments, inline)
    else:
        _send_smtp(account, to, subject, html, cc, attachments, inline)


# --- SMTP ------------------------------------------------------------------------------


def _send_smtp(account: EmailAccount, to: list[str], subject: str, html: str, cc=(), attachments=(), inline=()) -> None:
    if not account.smtp_host:
        raise MailError("servidor SMTP não informado na conta")
    message = EmailMessage()
    message["Subject"] = subject
    message["From"] = formataddr((account.from_name or "", account.from_address))
    message["To"] = ", ".join(to)
    if cc:
        message["Cc"] = ", ".join(cc)
    message["Message-ID"] = make_msgid(domain=account.from_address.rpartition("@")[2] or None)
    message.set_content(html_to_text(html))
    message.add_alternative(html, subtype="html")
    if inline:
        html_part = message.get_payload()[1]
        for cid, name, content, content_type in inline:
            maintype, _, subtype = (content_type or "application/octet-stream").partition("/")
            html_part.add_related(content, maintype=maintype, subtype=subtype or "octet-stream", cid=f"<{cid}>",
                                  disposition="inline", filename=name)
    for name, content, content_type in attachments:
        maintype, _, subtype = (content_type or "application/octet-stream").partition("/")
        message.add_attachment(content, maintype=maintype, subtype=subtype or "octet-stream", filename=name)

    security = account.smtp_security or "starttls"
    port = account.smtp_port or (465 if security == "ssl" else 587)
    try:
        if security == "ssl":
            server = smtplib.SMTP_SSL(account.smtp_host, port, timeout=SMTP_TIMEOUT, context=ssl.create_default_context())
        else:
            server = smtplib.SMTP(account.smtp_host, port, timeout=SMTP_TIMEOUT)
        with server:
            server.ehlo()
            if security == "starttls":
                server.starttls(context=ssl.create_default_context())
                server.ehlo()
            if account.smtp_username:
                server.login(account.smtp_username, decrypt_secret(account.smtp_password_encrypted or ""))
            server.send_message(message)
    except smtplib.SMTPAuthenticationError as exc:
        raise MailError(f"usuário ou senha recusados pelo servidor SMTP ({_smtp_detail(exc)})") from exc
    except smtplib.SMTPRecipientsRefused as exc:
        raise MailError(f"destinatário(s) recusado(s) pelo servidor: {', '.join(exc.recipients)}") from exc
    except smtplib.SMTPException as exc:
        raise MailError(f"erro do servidor SMTP: {_smtp_detail(exc)}") from exc
    except (OSError, ssl.SSLError) as exc:
        raise MailError(f"falha de conexão com {account.smtp_host}:{port}: {exc}") from exc


def _smtp_detail(exc: smtplib.SMTPException) -> str:
    error = getattr(exc, "smtp_error", None)
    if isinstance(error, bytes):
        error = error.decode("utf-8", "replace")
    code = getattr(exc, "smtp_code", None)
    text = f"{code} {error}" if code and error else str(exc)
    return " ".join(text.split())[:300]


# --- Microsoft Graph -------------------------------------------------------------------


def _graph_credentials(account: EmailAccount) -> tuple[str, str, str]:
    if account.graph_use_sharepoint_app:
        from atlas.unlock_requests import get_config

        config = get_config()
        if not config.is_configured():
            raise MailError("a conta usa o aplicativo de Configurações > SharePoint, que ainda não foi configurado")
        return config.tenant_id, config.client_id, decrypt_secret(config.client_secret_encrypted)
    if not (account.graph_tenant_id and account.graph_client_id and account.graph_client_secret_encrypted):
        raise MailError("informe o tenant, o client ID e o client secret do aplicativo na conta")
    return account.graph_tenant_id, account.graph_client_id, decrypt_secret(account.graph_client_secret_encrypted)


def _send_graph(account: EmailAccount, to: list[str], subject: str, html: str, cc=(), attachments=(), inline=()) -> None:
    tenant_id, client_id, client_secret = _graph_credentials(account)
    try:
        token = SharePointClient(tenant_id, client_id, client_secret, timeout=GRAPH_TIMEOUT).access_token()
    except SharePointError as exc:
        raise MailError(str(exc)) from exc
    sender = {"emailAddress": {"address": account.from_address}}
    if account.from_name:
        sender["emailAddress"]["name"] = account.from_name
    payload = {
        "message": {
            "subject": subject,
            "body": {"contentType": "HTML", "content": html},
            "from": sender,
            "toRecipients": [{"emailAddress": {"address": address}} for address in to],
        },
        "saveToSentItems": True,
    }
    if cc:
        payload["message"]["ccRecipients"] = [{"emailAddress": {"address": address}} for address in cc]
    if attachments or inline:
        import base64

        payload["message"]["attachments"] = [
            {"@odata.type": "#microsoft.graph.fileAttachment", "name": name, "contentType": content_type,
             "contentBytes": base64.b64encode(content).decode("ascii")}
            for name, content, content_type in attachments
        ] + [
            {"@odata.type": "#microsoft.graph.fileAttachment", "name": name, "contentType": content_type,
             "contentBytes": base64.b64encode(content).decode("ascii"), "isInline": True, "contentId": cid}
            for cid, name, content, content_type in inline
        ]
    try:
        response = requests.post(
            f"{GRAPH}/users/{quote(account.from_address)}/sendMail",
            json=payload,
            headers={"Authorization": f"Bearer {token}"},
            timeout=GRAPH_TIMEOUT,
        )
    except requests.RequestException as exc:
        raise MailError(f"falha de conexão com o Microsoft Graph: {exc}") from exc
    if response.status_code == 202:
        return
    try:
        error = response.json().get("error") or {}
    except ValueError:
        error = {}
    detail = error.get("message") or f"HTTP {response.status_code}"
    if response.status_code == 403:
        detail += " — o aplicativo precisa da permissão de aplicativo Mail.Send (com consentimento do administrador)"
    elif response.status_code == 404:
        detail += f" — a caixa {account.from_address} não foi encontrada no Microsoft 365"
    raise MailError(f"envio recusado pelo Microsoft Graph: {detail}")
