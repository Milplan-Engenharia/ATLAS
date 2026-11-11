"""API do Widget de Licenças (cliente Windows do módulo Microsoft > Movimentações de Licenças).

O widget entra com usuário e senha do ATLAS (`POST /api/m365/login`) e recebe um token, que
guarda cifrado na máquina (DPAPI) e manda em `Authorization: Bearer <token>`. No banco fica
só o hash do token (`m365_api_tokens`); sessões podem ser encerradas em Configurações >
Microsoft. Só usuários ativos com papel no widget (solicitante e/ou responsável) entram.

Rotas (JSON):
    POST /api/m365/login                         {usuario, senha, maquina}
    POST /api/m365/logout
    GET  /api/m365/estado?atualizar=1&desde=<id>  licenças + solicitações + eventos novos
    POST /api/m365/solicitacoes                  {sku, quantidade, observacao}
    POST /api/m365/solicitacoes/<id>/reenviar
    POST /api/m365/solicitacoes/<id>/atender     {observacao}
    POST /api/m365/solicitacoes/<id>/ciente
Datas em UTC, ISO 8601 com "Z".
"""
import hashlib
import secrets
import threading
import time
from datetime import datetime, timedelta
from functools import wraps

from flask import Blueprint, g, jsonify, request, url_for

from atlas import m365
from atlas.extensions import db
from atlas.models import M365ApiToken, M365LicenseRequest, M365RequestEvent, M365Sku, User

bp = Blueprint("m365_api", __name__, url_prefix="/api/m365")

# Token sem uso por mais que isso deixa de valer (widget pede login de novo).
TOKEN_IDLE_DAYS = 30
# Proteção contra tentativa de senha: N erros do mesmo login/IP numa janela bloqueiam por um tempo.
MAX_FAILURES = 5
FAILURE_WINDOW = 300  # s

_failures: dict[str, list[float]] = {}
_failures_lock = threading.Lock()


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _iso(dt: datetime | None) -> str | None:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ") if dt else None


def _error(message: str, status: int = 400, code: str | None = None):
    return jsonify({"ok": False, "erro": message, "codigo": code}), status


def _too_many(key: str) -> bool:
    now = time.monotonic()
    with _failures_lock:
        recent = [t for t in _failures.get(key, []) if now - t < FAILURE_WINDOW]
        _failures[key] = recent
        return len(recent) >= MAX_FAILURES


def _register_failure(key: str) -> None:
    with _failures_lock:
        _failures.setdefault(key, []).append(time.monotonic())


def _user_payload(user: User) -> dict:
    requester, provisioner = m365.roles(user)
    return {
        "login": user.username,
        "nome": user.full_name or user.username,
        "solicitante": requester,
        "responsavel": provisioner,
    }


def token_required(view):
    @wraps(view)
    def wrapper(*args, **kwargs):
        header = request.headers.get("Authorization", "")
        token = header[7:].strip() if header.lower().startswith("bearer ") else ""
        row = M365ApiToken.query.filter_by(token_hash=_hash(token)).first() if token else None
        now = datetime.utcnow()
        if row is None or row.revoked_at is not None:
            return _error("Sessão encerrada. Entre novamente com seu usuário do ATLAS.", 401, "login")
        if row.last_used_at and now - row.last_used_at > timedelta(days=TOKEN_IDLE_DAYS):
            return _error("Sessão expirada por falta de uso. Entre novamente.", 401, "login")
        user = row.user
        if not user.is_active:
            return _error("Usuário desativado no ATLAS.", 401, "login")
        requester, provisioner = m365.roles(user)
        if not (requester or provisioner):
            return _error("Seu usuário não está habilitado no Widget de Licenças (Configurações > Microsoft do ATLAS).", 403, "sem_papel")
        if not row.last_used_at or now - row.last_used_at > timedelta(minutes=5):
            row.last_used_at = now  # grava no máximo a cada 5 min (o widget consulta a cada 30 s)
            db.session.commit()
        g.m365_user = user
        g.m365_roles = (requester, provisioner)
        return view(*args, **kwargs)

    return wrapper


@bp.route("/login", methods=["POST"])
def login():
    data = request.get_json(silent=True) or {}
    username = str(data.get("usuario") or "").strip()
    password = str(data.get("senha") or "")
    key = f"{request.remote_addr}|{username.lower()}"
    if _too_many(key):
        return _error("Muitas tentativas com senha errada. Aguarde alguns minutos.", 429)
    user = User.query.filter(db.func.lower(User.username) == username.lower()).first() if username else None
    if user is None or not user.check_password(password):
        _register_failure(key)
        return _error("Usuário ou senha inválidos.", 401)
    if not user.is_active:
        return _error("Usuário desativado. Procure um administrador do ATLAS.", 403)
    requester, provisioner = m365.roles(user)
    if not (requester or provisioner):
        return _error("Seu usuário não está habilitado no Widget de Licenças. Peça a um administrador do ATLAS "
                      "para incluí-lo em Configurações > Microsoft.", 403, "sem_papel")
    token = secrets.token_urlsafe(32)
    db.session.add(M365ApiToken(user_id=user.id, token_hash=_hash(token),
                                machine=str(data.get("maquina") or "")[:120] or None, last_used_at=datetime.utcnow()))
    db.session.commit()
    return jsonify({"ok": True, "token": token, "usuario": _user_payload(user)})


@bp.route("/logout", methods=["POST"])
def logout():
    header = request.headers.get("Authorization", "")
    token = header[7:].strip() if header.lower().startswith("bearer ") else ""
    row = M365ApiToken.query.filter_by(token_hash=_hash(token)).first() if token else None
    if row is not None and row.revoked_at is None:
        row.revoked_at = datetime.utcnow()
        row.revoked_by = row.user.username
        db.session.commit()
    return jsonify({"ok": True})


def _request_payload(req: M365LicenseRequest, user: User, names: dict) -> dict:
    return {
        "id": req.id,
        "sku": req.sku,
        "nome": req.sku_name,
        "quantidade": req.quantity,
        "observacao": req.reason,
        "status": req.status,
        "solicitante": req.requested_by,
        "solicitanteNome": names.get(req.requested_by, req.requested_by),
        "solicitadoEm": _iso(req.requested_at),
        "ultimoAviso": _iso(req.last_notified_at),
        "avisos": req.notify_count,
        "podeReenviarEm": _iso((req.last_notified_at or req.requested_at) + timedelta(minutes=m365.RESEND_MIN_MINUTES)),
        "atendidoPor": names.get(req.done_by, req.done_by) if req.done_by else None,
        "atendidoEm": _iso(req.done_at),
        "obsAtendimento": req.done_note,
        "canceladoPor": names.get(req.cancelled_by, req.cancelled_by) if req.cancelled_by else None,
        "canceladoEm": _iso(req.cancelled_at),
        "minha": req.requested_by == user.username,
    }


def _event_text(event: M365RequestEvent, names: dict) -> tuple[str, str]:
    req = event.request
    who = names.get(event.performed_by, event.performed_by)
    item = f"{req.quantity} × {req.sku_name}"
    if event.kind == M365RequestEvent.CREATED:
        return "Nova solicitação de licenças", f"{who} pediu {item}." + (f" {req.reason}" if req.reason else "")
    if event.kind == M365RequestEvent.RESENT:
        return "Solicitação aguardando atendimento", f"{who} reenviou o pedido de {item} (aviso nº {req.notify_count})."
    if event.kind == M365RequestEvent.DONE:
        return "Solicitação atendida", f"{who} atendeu seu pedido de {item}." + (f" {event.note}" if event.note else "")
    if event.kind == M365RequestEvent.DELETED:
        if event.performed_by == req.requested_by:
            return "Solicitação excluída", f"{who} excluiu o pedido de {item}: não é mais preciso provisionar."
        return "Solicitação excluída", f"{who} excluiu seu pedido de {item}." + (f" {event.note}" if event.note else "")
    return "Solicitação cancelada", f"{who} cancelou seu pedido de {item}." + (f" {event.note}" if event.note else "")


@bp.route("/estado")
@token_required
def estado():
    user = g.m365_user
    if request.args.get("atualizar") == "1":
        m365.ensure_fresh()
    config = m365.get_config()
    m365.ensure_default_skus()
    names = m365.user_names()

    skus = [
        {"sku": s.sku, "nome": s.name, "total": s.total or 0, "usado": s.consumed or 0,
         "exibir": s.show, "alerta": s.alert, "nomeado": bool(s.display_name)}
        for s in M365Sku.query.filter(M365Sku.total.isnot(None)).all()
    ]
    # Sem "desde" (widget acabou de abrir): nenhum evento, só o último id para acompanhar dali em diante.
    try:
        since = int(request.args["desde"]) if "desde" in request.args else None
    except ValueError:
        since = None
    events = []
    if since is not None:
        for event in m365.widget_events(user, since):
            title, text = _event_text(event, names)
            events.append({"id": event.id, "tipo": event.kind, "solicitacaoId": event.request_id, "titulo": title, "texto": text})

    return jsonify({
        "ok": True,
        "usuario": _user_payload(user),
        "config": {
            "titulo": config.widget_title,
            "intervaloMinutos": max(1, config.widget_interval_minutes or 1),
            "alertaPadrao": config.alert_default or 0,
            "exibirOutrasComSaldoNegativo": bool(config.show_unmapped_negative),
        },
        "licencas": {
            "atualizado": _iso(config.last_success_at),
            "erro": config.last_error,
            "skus": skus,
        },
        "solicitaveis": [{"sku": s.sku, "nome": s.name} for s in m365.requestable_skus()],
        "responsaveis": m365.provisioner_names(),
        "solicitacoes": [_request_payload(r, user, names) for r in m365.widget_requests(user)],
        "eventos": events,
        "ultimoEvento": m365.last_event_id(),
        "urlModulo": url_for("m365.index", _external=True),
    })


def _get_request(request_id: int) -> M365LicenseRequest | None:
    return db.session.get(M365LicenseRequest, request_id)


@bp.route("/solicitacoes", methods=["POST"])
@token_required
def criar():
    if not g.m365_roles[0]:
        return _error("Seu usuário não é solicitante no Widget de Licenças.", 403)
    data = request.get_json(silent=True) or {}
    try:
        req = m365.create_request(g.m365_user.username, data.get("sku"), data.get("quantidade"), data.get("observacao"))
    except m365.M365Error as exc:
        return _error(str(exc))
    return jsonify({"ok": True, "id": req.id, "ultimoEvento": m365.last_event_id()})


@bp.route("/solicitacoes/<int:request_id>/reenviar", methods=["POST"])
@token_required
def reenviar(request_id):
    req = _get_request(request_id)
    if req is None:
        return _error("Solicitação não encontrada.", 404)
    try:
        m365.resend(req, g.m365_user.username)
    except m365.M365Error as exc:
        return _error(str(exc))
    return jsonify({"ok": True, "ultimoEvento": m365.last_event_id()})


@bp.route("/solicitacoes/<int:request_id>/atender", methods=["POST"])
@token_required
def atender(request_id):
    if not g.m365_roles[1]:
        return _error("Seu usuário não é responsável pelo provisionamento no Widget de Licenças.", 403)
    req = _get_request(request_id)
    if req is None:
        return _error("Solicitação não encontrada.", 404)
    data = request.get_json(silent=True) or {}
    try:
        m365.fulfill(req, g.m365_user.username, data.get("observacao"))
    except m365.M365Error as exc:
        return _error(str(exc))
    return jsonify({"ok": True, "ultimoEvento": m365.last_event_id()})


@bp.route("/solicitacoes/<int:request_id>/excluir", methods=["POST"])
@token_required
def excluir(request_id):
    # Pelo widget só o próprio solicitante exclui, e só pendente; administradores excluem no portal.
    req = _get_request(request_id)
    if req is None:
        return _error("Solicitação não encontrada.", 404)
    if req.requested_by != g.m365_user.username:
        return _error("Só quem fez a solicitação pode excluí-la.", 403)
    if req.status != M365LicenseRequest.STATUS_PENDING:
        return _error("Só solicitações pendentes podem ser excluídas.")
    try:
        m365.delete(req, g.m365_user.username)
    except m365.M365Error as exc:
        return _error(str(exc))
    return jsonify({"ok": True, "ultimoEvento": m365.last_event_id()})


@bp.route("/solicitacoes/<int:request_id>/ciente", methods=["POST"])
@token_required
def ciente(request_id):
    req = _get_request(request_id)
    if req is None:
        return _error("Solicitação não encontrada.", 404)
    try:
        m365.acknowledge(req, g.m365_user.username)
    except m365.M365Error as exc:
        return _error(str(exc))
    return jsonify({"ok": True})
