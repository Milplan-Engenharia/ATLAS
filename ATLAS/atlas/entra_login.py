"""Login com conta Microsoft da organização (Entra ID), configurado em Configurações > Login Microsoft.

Dois fluxos, escolhidos automaticamente pelo endereço do ATLAS:
- Redirecionamento (authorization code + PKCE): o usuário vai à tela de login da Microsoft e volta
  para /login/microsoft/retorno. O Entra ID só aceita endereço de retorno HTTPS (ou localhost),
  então vale quando ATLAS_BASE_URL é https:// ou quando o ATLAS é aberto em localhost.
- Código de dispositivo: enquanto o ATLAS está em HTTP, ele mostra um código que o usuário digita
  em microsoft.com/devicelogin; a tela consulta o andamento até a Microsoft confirmar. Exige
  "Permitir fluxos de cliente público" no registro do aplicativo.

Em ambos, o ATLAS lê o perfil em GET /me (Graph, permissão delegada User.Read) e só aceita
membros do tenant configurado (convidados e contas pessoais são recusados).

Acesso: a conta é procurada pelo id do Entra (`User.entra_oid`); sem vínculo, pelo e-mail do
cadastro (UPN ou mail) — assim usuários já existentes mantêm login e histórico. Quem não tem
cadastro vira um pedido de acesso ("pendente", sem acesso) até um administrador aprovar em
Usuários; os administradores recebem um e-mail se houver conta de aviso configurada.

Com `MicrosoftLoginConfig.enabled`, o login por usuário e senha deixa de valer. Recuperação, se
o login Microsoft parar: `flask --app run.py login-microsoft --desligar` no servidor.
"""
import base64
import hashlib
import json
import re
import secrets
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from urllib.parse import urlencode

import requests
from flask import current_app, render_template, request, url_for

from atlas.extensions import db
from atlas.models import EmailLog, MicrosoftLoginConfig, User
from atlas.security import decrypt_secret

AUTHORITY = "https://login.microsoftonline.com"
GRAPH_ME = ("https://graph.microsoft.com/v1.0/me?$select=id,userPrincipalName,mail,givenName,surname,"
            "displayName,userType,accountEnabled")
SCOPES = "openid profile email User.Read"
TIMEOUT = 20
CALLBACK_PATH = "/login/microsoft/retorno"
LOCAL_HOSTS = ("localhost", "127.0.0.1")

METHOD_REDIRECT = "redirect"
METHOD_DEVICE = "device"


class EntraLoginError(Exception):
    pass


# --- configuração ------------------------------------------------------------------------


def get_config() -> MicrosoftLoginConfig:
    cfg = db.session.get(MicrosoftLoginConfig, 1)
    if cfg is None:
        cfg = MicrosoftLoginConfig(id=1, enabled=False, use_sharepoint_app=True)
        db.session.add(cfg)
        db.session.commit()
    return cfg


def credentials(cfg: MicrosoftLoginConfig | None = None) -> tuple[str, str, str] | None:
    """(tenant, client_id, client_secret) do aplicativo usado no login, ou None se incompleto."""
    cfg = cfg or get_config()
    if cfg.use_sharepoint_app:
        from atlas.unlock_requests import get_config as get_sharepoint_config

        sp = get_sharepoint_config()
        tenant, client_id, secret_enc = sp.tenant_id, sp.client_id, sp.client_secret_encrypted
    else:
        tenant, client_id, secret_enc = cfg.tenant_id, cfg.client_id, cfg.client_secret_encrypted
    if not (tenant and client_id):
        return None
    return tenant, client_id, decrypt_secret(secret_enc) if secret_enc else ""


def is_configured() -> bool:
    try:
        return credentials() is not None
    except Exception:  # segredo que não decifra etc.: tratado como não configurado
        return False


def password_login_allowed() -> bool:
    """Usuário e senha valem enquanto o login só com conta Microsoft não estiver ligado."""
    return not get_config().enabled


def redirect_uri() -> str:
    """Endereço de retorno do fluxo de redirecionamento (cadastrado no aplicativo do Entra ID)."""
    host = request.host.split(":")[0].lower()
    base = request.host_url if host in LOCAL_HOSTS else current_app.config["BASE_URL"]
    return base.rstrip("/") + CALLBACK_PATH


def login_method() -> str:
    """Redirecionamento quando o retorno pode ser HTTPS (ou localhost); senão, código de dispositivo."""
    uri = redirect_uri()
    host = uri.split("//", 1)[-1].split("/")[0].split(":")[0].lower()
    return METHOD_REDIRECT if uri.startswith("https://") or host in LOCAL_HOSTS else METHOD_DEVICE


# --- conversa com o Entra ID -------------------------------------------------------------

_issuers: dict[str, str] = {}


def _issuer(tenant: str) -> str:
    """Emissor esperado nos tokens do tenant (aceita o tenant configurado como GUID ou domínio)."""
    if tenant not in _issuers:
        try:
            response = requests.get(f"{AUTHORITY}/{tenant}/v2.0/.well-known/openid-configuration", timeout=TIMEOUT)
        except requests.RequestException as exc:
            raise EntraLoginError(f"falha de conexão com a Microsoft: {exc}") from exc
        if response.status_code != 200:
            raise EntraLoginError(f"tenant \"{tenant}\" não encontrado na Microsoft")
        _issuers[tenant] = response.json()["issuer"]
    return _issuers[tenant]


def _token_request(tenant: str, data: dict) -> dict:
    try:
        response = requests.post(f"{AUTHORITY}/{tenant}/oauth2/v2.0/token", data=data, timeout=TIMEOUT)
    except requests.RequestException as exc:
        raise EntraLoginError(f"falha de conexão com a Microsoft: {exc}") from exc
    try:
        body = response.json()
    except ValueError:
        body = {}
    if response.status_code != 200:
        body.setdefault("error", f"HTTP {response.status_code}")
    return body


def _error_text(body: dict) -> str:
    description = (body.get("error_description") or "").split("\r\n")[0]
    return f"{body.get('error')}: {description}" if description else str(body.get("error"))


def _id_token_claims(id_token: str) -> dict:
    # O id_token vem direto do endpoint de token da Microsoft (HTTPS, autenticado pelo TLS), por
    # isso só os campos são conferidos, sem validar a assinatura (OpenID Connect Core, 3.1.3.7).
    try:
        payload = id_token.split(".")[1]
        return json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    except (IndexError, ValueError) as exc:
        raise EntraLoginError("resposta inválida da Microsoft (id_token)") from exc


@dataclass
class Profile:
    oid: str
    upn: str
    mail: str
    first_name: str
    last_name: str
    display_name: str


def _profile(tokens: dict, tenant: str, client_id: str, nonce: str | None = None) -> Profile:
    if "error" in tokens:
        raise EntraLoginError(_error_text(tokens))
    claims = _id_token_claims(tokens.get("id_token", ""))
    if claims.get("aud") != client_id or claims.get("iss") != _issuer(tenant):
        raise EntraLoginError("o login não é do aplicativo/organização configurados")
    if claims.get("exp", 0) < time.time() - 300:
        raise EntraLoginError("o login expirou; tente de novo")
    if nonce is not None and claims.get("nonce") != nonce:
        raise EntraLoginError("resposta de login não corresponde a esta tentativa; tente de novo")
    try:
        response = requests.get(GRAPH_ME, headers={"Authorization": f"Bearer {tokens['access_token']}"}, timeout=TIMEOUT)
    except (KeyError, requests.RequestException) as exc:
        raise EntraLoginError(f"não foi possível ler o perfil no Microsoft Graph: {exc}") from exc
    if response.status_code != 200:
        raise EntraLoginError(f"não foi possível ler o perfil no Microsoft Graph (HTTP {response.status_code}); "
                              "o aplicativo precisa da permissão delegada User.Read")
    me = response.json()
    upn = (me.get("userPrincipalName") or "").lower()
    if me.get("userType", "Member") != "Member" or "#ext#" in upn:
        raise EntraLoginError("contas convidadas não têm acesso ao ATLAS; use a sua conta da organização")
    if me.get("id") != claims.get("oid"):
        raise EntraLoginError("perfil do Microsoft Graph não corresponde ao login")
    return Profile(
        oid=me["id"],
        upn=upn,
        mail=(me.get("mail") or "").lower(),
        first_name=(me.get("givenName") or "").strip(),
        last_name=(me.get("surname") or "").strip(),
        display_name=(me.get("displayName") or "").strip(),
    )


# Fluxo de redirecionamento --------------------------------------------------------------


def start_redirect(session) -> str:
    """URL da tela de login da Microsoft; guarda state, nonce e PKCE na sessão."""
    creds = _require_credentials()
    tenant, client_id, _ = creds
    state, nonce, verifier = secrets.token_urlsafe(24), secrets.token_urlsafe(24), secrets.token_urlsafe(48)
    session["ms_auth"] = {"state": state, "nonce": nonce, "verifier": verifier, "redirect_uri": redirect_uri()}
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    query = urlencode({
        "client_id": client_id,
        "response_type": "code",
        "redirect_uri": session["ms_auth"]["redirect_uri"],
        "response_mode": "query",
        "scope": SCOPES,
        "state": state,
        "nonce": nonce,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "prompt": "select_account",
    })
    return f"{AUTHORITY}/{tenant}/oauth2/v2.0/authorize?{query}"


def finish_redirect(session, args) -> Profile:
    pending = session.pop("ms_auth", None)
    if not pending or not secrets.compare_digest(args.get("state", ""), pending["state"]):
        raise EntraLoginError("a tentativa de login expirou ou não é desta janela; tente de novo")
    if args.get("error"):
        raise EntraLoginError(args.get("error_description") or args["error"])
    tenant, client_id, secret = _require_credentials()
    tokens = _token_request(tenant, {
        "client_id": client_id,
        "client_secret": secret,
        "grant_type": "authorization_code",
        "code": args.get("code", ""),
        "redirect_uri": pending["redirect_uri"],
        "code_verifier": pending["verifier"],
        "scope": SCOPES,
    })
    return _profile(tokens, tenant, client_id, nonce=pending["nonce"])


# Fluxo de código de dispositivo ---------------------------------------------------------
# O device_code fica só no servidor (memória do processo); a sessão do navegador guarda a chave.
# Um reinício do ATLAS perde as tentativas em andamento, como já perde as sessões.

_devices: dict[str, dict] = {}
_devices_lock = threading.Lock()


def start_device(session) -> dict:
    tenant, client_id, _ = _require_credentials()
    try:
        response = requests.post(f"{AUTHORITY}/{tenant}/oauth2/v2.0/devicecode",
                                 data={"client_id": client_id, "scope": SCOPES}, timeout=TIMEOUT)
        body = response.json()
    except (requests.RequestException, ValueError) as exc:
        raise EntraLoginError(f"falha de conexão com a Microsoft: {exc}") from exc
    if response.status_code != 200:
        raise EntraLoginError(_error_text(body))
    key = secrets.token_urlsafe(24)
    now = time.time()
    with _devices_lock:
        for k in [k for k, v in _devices.items() if v["expires_at"] < now]:
            del _devices[k]
        _devices[key] = {
            "device_code": body["device_code"],
            "expires_at": now + int(body.get("expires_in", 900)),
            "interval": int(body.get("interval", 5)),
            "next_poll": now,
        }
    session["ms_device"] = key
    return {
        "user_code": body["user_code"],
        "verification_uri": body.get("verification_uri", "https://microsoft.com/devicelogin"),
        "expires_in": int(body.get("expires_in", 900)),
        "interval": int(body.get("interval", 5)),
    }


def poll_device(session) -> Profile | None:
    """Perfil quando o usuário concluiu na Microsoft; None enquanto aguarda. Erro = EntraLoginError."""
    key = session.get("ms_device")
    with _devices_lock:
        entry = _devices.get(key) if key else None
    now = time.time()
    if entry is None or entry["expires_at"] < now:
        raise EntraLoginError("o código expirou; gere um novo")
    if now < entry["next_poll"]:
        return None
    entry["next_poll"] = now + entry["interval"]
    tenant, client_id, _ = _require_credentials()
    tokens = _token_request(tenant, {
        "client_id": client_id,
        "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
        "device_code": entry["device_code"],
    })
    error = tokens.get("error")
    if error == "authorization_pending":
        return None
    if error == "slow_down":
        entry["interval"] += 5
        return None
    with _devices_lock:
        _devices.pop(key, None)
    session.pop("ms_device", None)
    if error == "authorization_declined":
        raise EntraLoginError("o login foi recusado na tela da Microsoft")
    if error == "expired_token":
        raise EntraLoginError("o código expirou; gere um novo")
    if error and "AADSTS7000218" in (tokens.get("error_description") or ""):
        raise EntraLoginError("o aplicativo do Entra ID precisa de \"Permitir fluxos de cliente público\" "
                              "ligado para o login por código")
    return _profile(tokens, tenant, client_id)


def _require_credentials() -> tuple[str, str, str]:
    creds = credentials()
    if creds is None:
        raise EntraLoginError("o login com conta Microsoft ainda não foi configurado")
    return creds


# --- cadastro e pedidos de acesso --------------------------------------------------------


def unique_username(email: str) -> str:
    """Login a partir da parte do e-mail antes do @ ("luis.kara"), com sufixo se já existir."""
    base = re.sub(r"[^a-z0-9._-]", "", email.split("@")[0].lower())[:76] or "usuario"
    base = base if len(base) >= 3 else (base + "usr")[:3]
    username, n = base, 2
    while User.query.filter(db.func.lower(User.username) == username).first() is not None:
        username, n = f"{base}{n}", n + 1
    return username


@dataclass
class LoginOutcome:
    user: User | None  # preenchido só quando pode entrar
    message: str | None = None
    category: str = "danger"


def resolve_user(profile: Profile) -> LoginOutcome:
    """Acha (ou vincula, ou cria como pedido de acesso) o usuário da conta Microsoft."""
    user = User.query.filter_by(entra_oid=profile.oid).first()
    if user is None:
        emails = {e for e in (profile.upn, profile.mail) if e}
        user = User.query.filter(db.func.lower(User.email).in_(emails)).first() if emails else None
        if user is not None and user.entra_oid and user.entra_oid != profile.oid:
            return LoginOutcome(None, "O e-mail desta conta Microsoft já está vinculado a outro usuário do ATLAS. "
                                      "Procure um administrador.")
        if user is not None:
            user.entra_oid = profile.oid
        else:
            user = _create_request(profile)
            db.session.commit()
            notify_admins(user)
            return LoginOutcome(None, "Seu pedido de acesso ao ATLAS foi registrado e aguarda a aprovação de um "
                                      "administrador. Você receberá um e-mail quando for aprovado.", "info")
    user.last_login_at = datetime.utcnow()
    db.session.commit()
    if user.access_status == User.ACCESS_PENDING:
        return LoginOutcome(None, "Seu pedido de acesso ao ATLAS ainda aguarda a aprovação de um administrador.", "info")
    if user.access_status == User.ACCESS_REJECTED:
        return LoginOutcome(None, "Seu pedido de acesso ao ATLAS foi recusado. Procure a equipe de TI.")
    if not user.is_active:
        return LoginOutcome(None, "Usuário desativado. Procure um administrador do ATLAS.")
    return LoginOutcome(user)


def _create_request(profile: Profile) -> User:
    email = profile.mail or profile.upn
    first, last = profile.first_name, profile.last_name
    if not first:
        first, _, last = (profile.display_name or email.split("@")[0]).partition(" ")
    user = User(
        username=unique_username(email),
        email=email,
        first_name=first[:80],
        last_name=last[:120],
        entra_oid=profile.oid,
        active=False,
        is_admin=False,
        perfil=User.PERFIL_SEDE,
        access_status=User.ACCESS_PENDING,
        access_requested_at=datetime.utcnow(),
    )
    user.set_password(secrets.token_urlsafe(32))  # sem senha utilizável: entra pela Microsoft
    db.session.add(user)
    return user


def _send(to: list[str], subject: str, html: str, triggered_by: str) -> None:
    from atlas.notifications import _send_logged

    account = get_config().notify_account
    if account is None or not to:
        return
    try:
        _send_logged(EmailLog.KIND_ACESSO, account, to, subject, html, triggered_by, link=url_for("usuarios.index"))
    except Exception:  # aviso é acessório: nunca derruba o login nem a aprovação
        current_app.logger.exception("Falha ao enviar aviso de pedido de acesso")


def notify_admins(user: User) -> None:
    """E-mail aos administradores ativos sobre um pedido de acesso novo (se houver conta de aviso)."""
    admins = User.query.filter(User.is_admin.is_(True), User.active.is_(True), User.email.isnot(None)).all()
    html = render_template("email/acesso_pedido.html", user=user,
                           link=current_app.config["BASE_URL"].rstrip("/") + url_for("usuarios.index"))
    _send([a.email for a in admins], f"ATLAS | Pedido de acesso de {user.full_name or user.email}", html, user.username)


def notify_approved(user: User, approved_by: str) -> None:
    if not user.email:
        return
    html = render_template("email/acesso_aprovado.html", user=user, link=current_app.config["BASE_URL"])
    _send([user.email], "ATLAS | Seu acesso foi aprovado", html, approved_by)
