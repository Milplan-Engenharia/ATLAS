"""Verificação em duas etapas no login, com código enviado por e-mail.

Ligada em Configurações > Contas de E-mail (`MfaConfig`): depois de usuário e senha corretos, o
ATLAS manda um código de 6 dígitos para o e-mail do cadastro do usuário, pela conta de envio
escolhida. Com o código certo, o navegador fica confiável por `validity_days` (padrão 90): um
cookie com um token aleatório, do qual só o hash fica no banco (`MfaTrustedDevice`). Vencido o
prazo, ou em outro navegador/computador, o código é pedido de novo.

- Código: vale CODE_TTL, aceita MAX_ATTEMPTS tentativas erradas, e um novo só pode ser pedido
  depois de RESEND_COOLDOWN. No banco fica só o HMAC (com a SECRET_KEY) do código.
- Trocar a senha (própria ou pelo cadastro) ou o e-mail do usuário encerra os navegadores
  confiáveis dele; o cadastro também tem "Exigir nova verificação".
- Falha no envio bloqueia a entrada (não deixa passar sem código). Recuperação, se a conta de
  envio parar de funcionar: `flask --app run.py mfa --desligar` no servidor.
- Vale só para o login pela tela. O Widget de Licenças (POST /api/m365/login) continua só com
  usuário e senha.
"""
import hashlib
import hmac
import math
import secrets
from datetime import datetime, timedelta

from flask import current_app, render_template, request

from atlas.extensions import db
from atlas.models import EmailLog, MfaCode, MfaConfig, MfaTrustedDevice, User

CODE_TTL = timedelta(minutes=10)
MAX_ATTEMPTS = 5
RESEND_COOLDOWN = timedelta(seconds=60)
DEFAULT_VALIDITY_DAYS = 90
MAX_VALIDITY_DAYS = 365
COOKIE_PREFIX = "atlas_mfa_"


class MfaError(Exception):
    pass


def get_config() -> MfaConfig:
    cfg = db.session.get(MfaConfig, 1)
    if cfg is None:
        cfg = MfaConfig(id=1, enabled=False, validity_days=DEFAULT_VALIDITY_DAYS)
        db.session.add(cfg)
        db.session.commit()
    return cfg


def is_enabled() -> bool:
    return bool(get_config().enabled)


def masked_email(email: str | None) -> str:
    """"luis.kara@milplan.com.br" -> "lu*******@milplan.com.br" (tela de verificação)."""
    local, _, domain = (email or "").partition("@")
    if not domain:
        return ""
    visible = local[:2] if len(local) > 2 else local[:1]
    return f"{visible}{'*' * max(len(local) - len(visible), 1)}@{domain}"


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _code_hash(user_id: int, code: str) -> str:
    key = str(current_app.config["SECRET_KEY"]).encode("utf-8")
    return hmac.new(key, f"{user_id}:{code}".encode("utf-8"), hashlib.sha256).hexdigest()


# --- navegadores confiáveis --------------------------------------------------------------


def _cookie_name(user: User) -> str:
    return f"{COOKIE_PREFIX}{user.id}"


def trusted_device(user: User) -> MfaTrustedDevice | None:
    """Navegador desta requisição, se já verificado por este usuário e dentro da validade."""
    token = request.cookies.get(_cookie_name(user), "")
    if not token:
        return None
    device = MfaTrustedDevice.query.filter_by(user_id=user.id, token_hash=_token_hash(token)).first()
    if device is None:
        return None
    if datetime.utcnow() >= device.verified_at + timedelta(days=get_config().validity_days):
        return None
    return device


def remember_device(user: User, response) -> None:
    """Grava o navegador como confiável e põe o cookie na resposta."""
    token = secrets.token_urlsafe(32)
    now = datetime.utcnow()
    db.session.add(
        MfaTrustedDevice(
            user_id=user.id,
            token_hash=_token_hash(token),
            verified_at=now,
            last_used_at=now,
            ip=(request.remote_addr or "")[:45] or None,
            user_agent=(request.user_agent.string or "")[:255] or None,
        )
    )
    db.session.commit()
    response.set_cookie(
        _cookie_name(user),
        token,
        max_age=get_config().validity_days * 86400,
        httponly=True,
        samesite="Lax",
        secure=request.is_secure,
    )


def revoke_devices(user: User, keep: MfaTrustedDevice | None = None) -> int:
    """Encerra os navegadores confiáveis do usuário (o próximo login neles pede código), menos
    `keep` (ex.: o navegador em que ele mesmo trocou a senha). Sem commit."""
    query = MfaTrustedDevice.query.filter(MfaTrustedDevice.user_id == user.id)
    if keep is not None:
        query = query.filter(MfaTrustedDevice.id != keep.id)
    return query.delete()


def device_summary(user: User) -> dict:
    """Navegadores confiáveis ainda válidos e a última verificação (cadastro de usuários)."""
    limit = datetime.utcnow() - timedelta(days=get_config().validity_days)
    devices = MfaTrustedDevice.query.filter(MfaTrustedDevice.user_id == user.id,
                                            MfaTrustedDevice.verified_at > limit).all()
    return {"count": len(devices), "last": max((d.verified_at for d in devices), default=None)}


def purge_expired() -> None:
    """Remove códigos vencidos e navegadores fora da validade (chamado a cada login). Sem commit."""
    now = datetime.utcnow()
    MfaCode.query.filter(MfaCode.expires_at < now).delete()
    limit = now - timedelta(days=get_config().validity_days)
    MfaTrustedDevice.query.filter(MfaTrustedDevice.verified_at < limit).delete()


# --- código por e-mail -------------------------------------------------------------------


def resend_wait_seconds(user: User) -> int:
    """Segundos até poder pedir outro código (0 = já pode)."""
    code = MfaCode.query.filter_by(user_id=user.id).order_by(MfaCode.id.desc()).first()
    if code is None:
        return 0
    remaining = (code.created_at + RESEND_COOLDOWN - datetime.utcnow()).total_seconds()
    return math.ceil(remaining) if remaining > 0 else 0


def send_code(user: User) -> None:
    """Gera um código novo (invalida o anterior) e envia para o e-mail do cadastro.
    Levanta MfaError com a mensagem para a tela."""
    # Import tardio: atlas.notifications importa muita coisa (relatórios, Protheus etc.).
    from atlas.notifications import _send_logged

    cfg = get_config()
    if not user.email:
        raise MfaError("Seu usuário não tem e-mail cadastrado para receber o código de verificação. "
                       "Procure um administrador do ATLAS.")
    if cfg.account is None or not cfg.account.active:
        raise MfaError("A verificação por e-mail está sem conta de envio ativa. Procure um administrador do ATLAS.")

    code = f"{secrets.randbelow(10**6):06d}"
    now = datetime.utcnow()
    MfaCode.query.filter_by(user_id=user.id).delete()
    db.session.add(MfaCode(user_id=user.id, code_hash=_code_hash(user.id, code), created_at=now,
                           expires_at=now + CODE_TTL, attempts=0))
    db.session.commit()

    html = render_template(
        "email/verificacao.html",
        user=user,
        code=code,
        minutes=int(CODE_TTL.total_seconds() // 60),
        validity_days=cfg.validity_days,
        ip=request.remote_addr,
        base_url=current_app.config["BASE_URL"],
    )
    # O código não vai no assunto (que fica no log de e-mails e aparece nas notificações).
    result = _send_logged(EmailLog.KIND_VERIFICACAO, cfg.account, [user.email],
                          "ATLAS | Código de verificação de acesso", html, user.username)
    if result.status != "ok":
        MfaCode.query.filter_by(user_id=user.id).delete()
        db.session.commit()
        current_app.logger.warning("Falha ao enviar código de verificação para %s: %s", user.username, result.message)
        raise MfaError("Não foi possível enviar o código de verificação por e-mail. Tente novamente em alguns "
                       "minutos ou procure um administrador do ATLAS.")


def check_code(user: User, typed: str) -> tuple[bool, str | None]:
    """(ok, mensagem de erro). Código certo é consumido; erros contam tentativa."""
    typed = "".join(ch for ch in typed if ch.isdigit())
    code = MfaCode.query.filter_by(user_id=user.id).order_by(MfaCode.id.desc()).first()
    if code is None or datetime.utcnow() >= code.expires_at:
        return False, "Código expirado. Peça um novo código."
    if code.attempts >= MAX_ATTEMPTS:
        return False, "Muitas tentativas com código errado. Peça um novo código."
    if len(typed) == 6 and hmac.compare_digest(code.code_hash, _code_hash(user.id, typed)):
        db.session.delete(code)
        db.session.commit()
        return True, None
    code.attempts += 1
    db.session.commit()
    left = MAX_ATTEMPTS - code.attempts
    if left <= 0:
        return False, "Muitas tentativas com código errado. Peça um novo código."
    return False, f"Código incorreto. Restam {left} tentativa(s)."
