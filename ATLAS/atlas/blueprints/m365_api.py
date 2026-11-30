"""API do Widget de Licenças (cliente Windows do módulo Microsoft > Movimentações de Licenças).

O widget entra com usuário e senha do ATLAS (`POST /api/m365/login`) ou com a conta Microsoft
pelo navegador (atlas/widget_login.py) e recebe um token, que
guarda cifrado na máquina (DPAPI) e manda em `Authorization: Bearer <token>`. No banco fica
só o hash do token (`m365_api_tokens`); sessões podem ser encerradas em Configurações >
Microsoft. Entram usuários ativos com papel no widget (solicitante e/ou responsável) e os
analistas da sede (perfil Sede), que recebem o aviso das solicitações de bloqueio das obras
(atlas/block_requests.py) — aviso que cada um liga/desliga no menu do widget.

Rotas (JSON):
    GET  /api/m365/login/opcoes                  quais formas de login valem agora
    POST /api/m365/login                         {usuario, senha, maquina}
    POST /api/m365/login/microsoft               {chave_hash, maquina} -> {pedido, url}
    GET  /api/m365/login/microsoft/<pedido>      (navegador) leva à tela da Microsoft
    POST /api/m365/login/microsoft/<pedido>/resultado  {chave} -> pendente | token
    POST /api/m365/logout
    GET  /api/m365/estado?atualizar=1&desde=<id>  licenças + solicitações + eventos novos
    POST /api/m365/solicitacoes                  {sku, quantidade, observacao}
    POST /api/m365/solicitacoes/<id>/reenviar
    POST /api/m365/solicitacoes/<id>/atender     {observacao}
    POST /api/m365/solicitacoes/<id>/ciente
    POST /api/m365/bloqueios/notificacoes        {ativo}  liga/desliga o aviso de bloqueios
    (em /estado, `desde_bloqueio=<id>`: solicitações de bloqueio novas depois desse id)
Datas em UTC, ISO 8601 com "Z".
"""
import hashlib
import secrets
from datetime import datetime, timedelta
from functools import wraps

from flask import Blueprint, current_app, g, jsonify, redirect, render_template, request, session, url_for

from atlas import entra_login, login_throttle, m365, widget_login
from atlas.block_requests import last_block_request_id, pending_block_requests
from atlas.extensions import db
from atlas.models import BlockRequest, M365ApiToken, M365LicenseRequest, M365RequestEvent, M365Sku, User
from atlas.preferencias import get_pref, set_pref

bp = Blueprint("m365_api", __name__, url_prefix="/api/m365")

# Token sem uso por mais que isso deixa de valer (widget pede login de novo).
TOKEN_IDLE_DAYS = 30
# Preferência do analista: aviso de novas solicitações de bloqueio no widget (padrão: ligado).
BLOCK_ALERTS_PREF = "widget.notificar_bloqueios"


def approves_blocks(user: User) -> bool:
    """Analista da sede: aprova as solicitações de bloqueio das obras (Dispositivos > Geral).
    Perfis Obra e Widget não."""
    return bool(user.is_active and user.is_sede)


def widget_allowed(user: User) -> bool:
    requester, provisioner = m365.roles(user)
    return requester or provisioner or approves_blocks(user)


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _iso(dt: datetime | None) -> str | None:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ") if dt else None


def _error(message: str, status: int = 400, code: str | None = None):
    return jsonify({"ok": False, "erro": message, "codigo": code}), status


def _user_payload(user: User) -> dict:
    requester, provisioner = m365.roles(user)
    return {
        "login": user.username,
        "nome": user.full_name or user.username,
        "solicitante": requester,
        "responsavel": provisioner,
        "aprovaBloqueios": approves_blocks(user),
    }


def _bearer() -> str:
    header = request.headers.get("Authorization", "")
    return header[7:].strip() if header.lower().startswith("bearer ") else ""


def check_token(app: str, allowed, no_role_message: str):
    """Valida o `Authorization: Bearer` de um widget. Devolve (usuário, None) ou (None, resposta
    de erro). O token só vale no widget que o abriu (`app` = M365ApiToken.APP_*); `allowed(user)`
    diz se o usuário pode usar aquele widget."""
    token = _bearer()
    row = M365ApiToken.query.filter_by(token_hash=_hash(token)).first() if token else None
    now = datetime.utcnow()
    if row is None or row.revoked_at is not None or (row.app or M365ApiToken.APP_LICENCAS) != app:
        return None, _error("Sessão encerrada. Entre novamente com seu usuário do ATLAS.", 401, "login")
    if row.last_used_at and now - row.last_used_at > timedelta(days=TOKEN_IDLE_DAYS):
        return None, _error("Sessão expirada por falta de uso. Entre novamente.", 401, "login")
    user = row.user
    if not user.is_active:
        return None, _error("Usuário desativado no ATLAS.", 401, "login")
    if not allowed(user):
        return None, _error(no_role_message, 403, "sem_papel")
    if not row.last_used_at or now - row.last_used_at > timedelta(minutes=5):
        row.last_used_at = now  # grava no máximo a cada 5 min (o widget consulta a cada 30 s)
        db.session.commit()
    return user, None


def token_required(view):
    @wraps(view)
    def wrapper(*args, **kwargs):
        user, error = check_token(M365ApiToken.APP_LICENCAS, widget_allowed,
                                  "Seu usuário não está habilitado no Widget de Licenças (Configurações > Microsoft do ATLAS).")
        if error is not None:
            return error
        g.m365_user = user
        g.m365_roles = m365.roles(user)
        return view(*args, **kwargs)

    return wrapper


NO_ROLE_MESSAGE = ("Seu usuário não está habilitado no Widget de Licenças. Peça a um administrador do ATLAS "
                   "para incluí-lo em Configurações > Microsoft.")
MICROSOFT_ONLY_MESSAGE = "O ATLAS só aceita login com a conta Microsoft da organização."
RETRY_HINT = 'Volte ao widget e clique em "Entrar com conta Microsoft" de novo.'

# Cada widget: nome (página do fim do login Microsoft), quem pode usar e a mensagem para quem não
# pode. O de Colaboradores é registrado por atlas/blueprints/colaboradores_api.py.
WIDGETS = {M365ApiToken.APP_LICENCAS: ("Widget de Licenças", widget_allowed, NO_ROLE_MESSAGE)}


def issue_token(user: User, machine, app: str = M365ApiToken.APP_LICENCAS) -> str:
    token = secrets.token_urlsafe(32)
    db.session.add(M365ApiToken(user_id=user.id, token_hash=_hash(token), app=app,
                                machine=str(machine or "")[:120] or None, last_used_at=datetime.utcnow()))
    db.session.commit()
    return token


def _issue_token(user: User, machine) -> dict:
    return {"ok": True, "token": issue_token(user, machine), "usuario": _user_payload(user)}


def microsoft_unavailable() -> str | None:
    """Motivo pelo qual o login Microsoft do widget não está disponível (None = disponível)."""
    if not entra_login.is_configured():
        return "O login com conta Microsoft ainda não foi configurado no ATLAS."
    if entra_login.login_method() != entra_login.METHOD_REDIRECT:
        return "O login com conta Microsoft no widget exige o ATLAS em HTTPS (ATLAS_BASE_URL)."
    return None


def login_options_payload() -> dict:
    reason = microsoft_unavailable()
    return {"ok": True, "senha": entra_login.password_login_allowed(), "microsoft": reason is None,
            "motivo_microsoft": reason}


@bp.route("/login/opcoes")
def login_options():
    return jsonify(login_options_payload())


def password_login(allowed, no_role_message: str):
    """Login de widget com usuário e senha do ATLAS: (usuário, None) ou (None, resposta de erro)."""
    data = request.get_json(silent=True) or {}
    username = str(data.get("usuario") or "").strip()
    password = str(data.get("senha") or "")
    # "Exigir conta Microsoft" (Configurações > Login Microsoft) vale também para o widget.
    if not entra_login.password_login_allowed():
        return None, _error(MICROSOFT_ONLY_MESSAGE, 403, "so_microsoft")
    # Mesmo limite da tela de login (atlas/login_throttle.py), contagem compartilhada.
    if login_throttle.blocked(username):
        return None, _error(login_throttle.wait_message(), 429)
    user = User.query.filter(db.func.lower(User.username) == username.lower()).first() if username else None
    if user is None or not user.check_password(password):
        login_throttle.register_failure(username)
        return None, _error("Usuário ou senha inválidos.", 401)
    if not user.is_active:
        return None, _error("Usuário desativado. Procure um administrador do ATLAS.", 403)
    login_throttle.clear(username)
    if not allowed(user):
        return None, _error(no_role_message, 403, "sem_papel")
    return user, None


@bp.route("/login", methods=["POST"])
def login():
    user, error = password_login(widget_allowed, NO_ROLE_MESSAGE)
    if error is not None:
        return error
    return jsonify(_issue_token(user, (request.get_json(silent=True) or {}).get("maquina")))


# --- Login com conta Microsoft pelo navegador (atlas/widget_login.py) ---------------------


def _result_page(ok: bool, message: str | None = None, user: User | None = None, status: int = 200,
                 app: str | None = None):
    name = WIDGETS.get(app or M365ApiToken.APP_LICENCAS, WIDGETS[M365ApiToken.APP_LICENCAS])[0]
    return render_template("widget_login_resultado.html", ok=ok, message=message, user=user, widget_name=name), status


@bp.route("/login/microsoft", methods=["POST"])
def microsoft_start():
    return start_microsoft_login(M365ApiToken.APP_LICENCAS)


def start_microsoft_login(app: str):
    """Início do login Microsoft de um widget: {pedido, url} para o widget abrir no navegador."""
    data = request.get_json(silent=True) or {}
    key_hash = str(data.get("chave_hash") or "").strip().lower()
    if len(key_hash) != 64 or any(c not in "0123456789abcdef" for c in key_hash):
        return _error("Pedido de login inválido.", 400)
    reason = microsoft_unavailable()
    if reason:
        return _error(reason, 409, "microsoft_indisponivel")
    pid = widget_login.create(key_hash, str(data.get("maquina") or "")[:120] or None, app)
    if pid is None:
        return _error("Muitos logins em andamento no ATLAS. Tente de novo em alguns minutos.", 429)
    # Endereço público (ATLAS_BASE_URL): é o mesmo do retorno cadastrado no Entra ID, então o
    # cookie da sessão criada aqui volta junto com o usuário.
    url = current_app.config["BASE_URL"].rstrip("/") + url_for("m365_api.microsoft_browser", pid=pid)
    return jsonify({"ok": True, "pedido": pid, "url": url, "intervalo": 2,
                    "validade_minutos": widget_login.PENDING_MINUTES})


@bp.route("/login/microsoft/<pid>")
def microsoft_browser(pid):
    """Aberto pelo widget no navegador: leva à tela de login da Microsoft (qualquer widget)."""
    if not widget_login.waiting(pid):
        return _result_page(False, "Este link de login expirou ou já foi usado. " + RETRY_HINT, status=410)
    app = widget_login.app_of(pid)
    try:
        url = entra_login.start_redirect(session)
    except entra_login.EntraLoginError as exc:
        return _result_page(False, f"Não foi possível iniciar o login com a conta Microsoft: {exc}.", status=503, app=app)
    session["ms_widget"] = pid
    return redirect(url)


def microsoft_callback(pid: str, outcome=None, error: str | None = None):
    """Retorno da Microsoft (atlas/auth.py) de um login iniciado por um widget: grava o resultado
    para o widget buscar e mostra a página final. O navegador não fica logado no ATLAS."""
    user, message = None, error
    if outcome is not None:
        user, message = outcome.user, outcome.message
    app = widget_login.app_of(pid) or M365ApiToken.APP_LICENCAS
    _, allowed, no_role = WIDGETS.get(app, WIDGETS[M365ApiToken.APP_LICENCAS])
    if user is not None and not allowed(user):
        user, message = None, no_role
    if not widget_login.finish(pid, user.id if user else None, message):
        return _result_page(False, f"Este login expirou (mais de {widget_login.PENDING_MINUTES} minutos). " + RETRY_HINT, app=app)
    return _result_page(user is not None, message, user, app=app)


def take_microsoft_login(pid: str, app: str):
    """Resultado do login Microsoft para o widget `app`: (usuário, máquina, None) quando concluído;
    (None, None, resposta) quando ainda pendente ou com erro."""
    data = request.get_json(silent=True) or {}
    pending = widget_login.take(pid, str(data.get("chave") or ""), app)
    if pending is None:
        return None, None, _error("O login expirou. Clique em \"Entrar com conta Microsoft\" de novo.", 410, "expirado")
    if pending.status == widget_login.STATUS_WAITING:
        return None, None, jsonify({"ok": True, "pendente": True})
    if pending.status == widget_login.STATUS_FAILED:
        return None, None, _error(pending.message or "Login recusado.", 403, "recusado")
    user = db.session.get(User, pending.user_id)
    if user is None or not user.is_active:
        return None, None, _error("Usuário desativado. Procure um administrador do ATLAS.", 403, "recusado")
    return user, pending.machine, None


@bp.route("/login/microsoft/<pid>/resultado", methods=["POST"])
def microsoft_result(pid):
    user, machine, response = take_microsoft_login(pid, M365ApiToken.APP_LICENCAS)
    if response is not None:
        return response
    return jsonify(_issue_token(user, machine))


def revoke_token() -> None:
    """Logout de um widget: encerra a sessão do token enviado."""
    token = _bearer()
    row = M365ApiToken.query.filter_by(token_hash=_hash(token)).first() if token else None
    if row is not None and row.revoked_at is None:
        row.revoked_at = datetime.utcnow()
        row.revoked_by = row.user.username
        db.session.commit()


@bp.route("/logout", methods=["POST"])
def logout():
    revoke_token()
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
        "bloqueios": _blocks_payload(user),
    })


def _block_item(req: BlockRequest) -> dict:
    return {
        "id": req.id,
        "patrimonio": req.patrimonio,
        "serie": req.serie,
        "maquina": req.device_name,
        "obra": req.filial,
        "observacao": req.observacao,
        "solicitante": req.submitted_by,
        "solicitadoEm": _iso(req.submitted_at),
    }


def _blocks_payload(user: User) -> dict | None:
    """Solicitações de bloqueio para o aviso do widget (só analistas da sede). Sem
    `desde_bloqueio` (widget acabou de abrir): nenhuma "nova", só o último id para acompanhar."""
    if not approves_blocks(user):
        return None
    try:
        since = int(request.args["desde_bloqueio"]) if "desde_bloqueio" in request.args else None
    except ValueError:
        since = None
    pending = pending_block_requests()
    return {
        "notificar": bool(get_pref(user.id, BLOCK_ALERTS_PREF, True)),
        "pendentes": len(pending),
        "novas": [_block_item(r) for r in pending if since is not None and r.id > since],
        "ultimo": last_block_request_id(),
        "url": url_for("geral.index", _external=True) + "#bloqueios-pendentes",
    }


@bp.route("/bloqueios/notificacoes", methods=["POST"])
@token_required
def notificacoes_bloqueio():
    """Liga/desliga o aviso de novas solicitações de bloqueio (menu do widget). Fica no ATLAS,
    por usuário: vale em qualquer máquina em que o analista use o widget."""
    if not approves_blocks(g.m365_user):
        return _error("Só analistas da sede recebem o aviso de solicitações de bloqueio.", 403)
    data = request.get_json(silent=True) or {}
    ativo = bool(data.get("ativo"))
    set_pref(g.m365_user.id, BLOCK_ALERTS_PREF, ativo)
    return jsonify({"ok": True, "notificar": ativo})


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
