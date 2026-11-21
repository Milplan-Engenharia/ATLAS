"""Sininho do topo: notificações de cada usuário (tabela user_notifications).

Todo e-mail que o ATLAS manda passa por notifications._send_logged, que chama `record` com os
destinatários (para e cópia): cada endereço que é de um usuário ativo do ATLAS vira uma
notificação dele, com o assunto, o começo do texto, o corpo do e-mail e, quando quem enviou
informa, o caminho da tela no ATLAS (`link`). Grava também quando o e-mail falhou ou não saiu por
causa do modo de teste: o aviso dentro do ATLAS não depende do e-mail.

Fora do sininho: código de verificação do login (é segredo) e o e-mail de teste da conta.

Lida: ao abrir a notificação (rota avisos.abrir) ou em "Marcar todas como lidas". O número no
sininho é o de não lidas.
"""
import html as html_lib
import re
from datetime import datetime, timedelta

from sqlalchemy import func

from atlas.extensions import db
from atlas.models import EmailLog, User, UserNotification

EXCLUDED_KINDS = {EmailLog.KIND_VERIFICACAO, EmailLog.KIND_TESTE}
DROPDOWN_SIZE = 8
PAGE_SIZE = 50
# Corpo guardado para "Ver e-mail" (relatórios grandes ficam truncados no sininho; o e-mail segue inteiro).
MAX_HTML = 400_000
# Notificações mais antigas que isso são apagadas (tarefa de limpeza em `purge_old`).
RETENTION_DAYS = 180

_TAG_RE = re.compile(r"<(script|style)\b.*?</\1>|<[^>]+>", re.I | re.S)


def plain_summary(html: str, size: int = 300) -> str:
    """Começo do texto do e-mail, sem tags (descrição curta no sininho)."""
    text = html_lib.unescape(_TAG_RE.sub(" ", html or ""))
    text = " ".join(text.split())
    return text if len(text) <= size else text[: size - 1].rstrip() + "…"


def clean_title(subject: str) -> str:
    """Tira o prefixo "ATLAS | " dos assuntos (no sininho já está dentro do ATLAS)."""
    subject = " ".join((subject or "").split())
    return re.sub(r"^ATLAS\s*\|\s*", "", subject) or "Notificação do ATLAS"


def users_for_addresses(addresses) -> list[User]:
    wanted = {a.strip().lower() for a in addresses or [] if a and a.strip()}
    if not wanted:
        return []
    return User.query.filter(func.lower(User.email).in_(wanted), User.active.is_(True)).all()


def record_users(kind: str, users, subject: str, html: str, link: str | None = None,
                 email_status: str | None = None) -> int:
    """Uma notificação para cada usuário. Não faz commit (quem chama faz). Devolve quantas gravou."""
    if kind in EXCLUDED_KINDS:
        return 0
    title = clean_title(subject)[:500]
    summary = plain_summary(html) or None
    body = (html or "")[:MAX_HTML] or None
    seen = set()
    for user in users:
        if user is None or user.id in seen or not user.active:
            continue
        seen.add(user.id)
        db.session.add(UserNotification(user_id=user.id, kind=kind, title=title, summary=summary, html=body,
                                        link=(link or None) and link[:500], email_status=email_status))
    return len(seen)


def record(kind: str, addresses, subject: str, html: str, link: str | None = None,
           email_status: str | None = None) -> int:
    """Notificação para os usuários do ATLAS entre os endereços (para e cópia de um e-mail)."""
    if kind in EXCLUDED_KINDS:
        return 0
    return record_users(kind, users_for_addresses(addresses), subject, html, link, email_status)


def record_now(kind: str, addresses, subject: str, html: str, link: str | None = None,
               email_status: str | None = None) -> int:
    """`record` com commit — para quem não envia e-mail (modo de teste)."""
    count = record(kind, addresses, subject, html, link, email_status)
    if count:
        db.session.commit()
    return count


def _base(user):
    return UserNotification.query.filter_by(user_id=user.id)


def unread_count(user) -> int:
    if not user or not user.is_authenticated:
        return 0
    return _base(user).filter(UserNotification.read_at.is_(None)).count()


def recent(user, limit: int = DROPDOWN_SIZE) -> list[UserNotification]:
    if not user or not user.is_authenticated:
        return []
    return _base(user).order_by(UserNotification.created_at.desc(), UserNotification.id.desc()).limit(limit).all()


def page(user, number: int = 1, only_unread: bool = False):
    query = _base(user)
    if only_unread:
        query = query.filter(UserNotification.read_at.is_(None))
    return query.order_by(UserNotification.created_at.desc(), UserNotification.id.desc()).paginate(
        page=max(number, 1), per_page=PAGE_SIZE, error_out=False)


def get_for(user, notification_id: int) -> UserNotification | None:
    return _base(user).filter_by(id=notification_id).first()


def mark_read(notification: UserNotification) -> None:
    if notification.read_at is None:
        notification.read_at = datetime.utcnow()
        db.session.commit()


def mark_all_read(user) -> int:
    count = _base(user).filter(UserNotification.read_at.is_(None)).update(
        {UserNotification.read_at: datetime.utcnow()}, synchronize_session=False)
    db.session.commit()
    return count


def purge_old(days: int = RETENTION_DAYS) -> int:
    cutoff = datetime.utcnow() - timedelta(days=days)
    count = UserNotification.query.filter(UserNotification.created_at < cutoff).delete(synchronize_session=False)
    db.session.commit()
    return count
