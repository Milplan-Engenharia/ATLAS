"""API do widget Consulta de Colaboradores (cliente Windows em WidgetColaboradores/).

O widget confere se um colaborador está registrado e ativo na empresa, pelo nome ou pelo CPF,
direto na view de colaboradores do Protheus (colaboradores.search_people): filial, nome, CPF,
cargo, admissão e a situação (ativo, férias, afastado). Por pessoa vêm só os registros ativos
(DEMISSA em branco); se todos estiverem desligados, o de demissão mais recente.

Login igual ao do Widget de Licenças (usuário e senha do ATLAS ou conta Microsoft pelo navegador,
atlas/widget_login.py) e mesma tabela de sessões (M365ApiToken, app = "colaboradores"): o token
de um widget não vale no outro. Entram usuários ativos de perfil Sede (e administradores) e os de
perfil Widget — que não acessam nenhuma tela do ATLAS, só os widgets (atlas/auth.py). Cada
consulta fica registrada em EmployeeLookupLog (quem, o que, quantos resultados), com o CPF
pesquisado mascarado.

Rotas (JSON):
    GET  /api/colaboradores/login/opcoes
    POST /api/colaboradores/login                         {usuario, senha, maquina}
    POST /api/colaboradores/login/microsoft               {chave_hash, maquina} -> {pedido, url}
    POST /api/colaboradores/login/microsoft/<pedido>/resultado  {chave}
    POST /api/colaboradores/logout
    GET  /api/colaboradores/sessao                        usuário da sessão (o widget confere ao abrir)
    GET  /api/colaboradores/consulta?q=<nome ou CPF>
Datas em ISO 8601 (AAAA-MM-DD).
"""
from functools import wraps

from flask import Blueprint, g, jsonify, request

from atlas.blueprints import m365_api
from atlas.colaboradores import ColaboradoresError, format_cpf, parse_search, search_people
from atlas.extensions import db
from atlas.models import EmployeeLookupLog, M365ApiToken, User

bp = Blueprint("colaboradores_api", __name__, url_prefix="/api/colaboradores")

APP = M365ApiToken.APP_COLABORADORES
NO_ACCESS_MESSAGE = ("Seu usuário não tem acesso à Consulta de Colaboradores. Peça a um administrador do ATLAS "
                     "o perfil Widget (ou Sede) no cadastro de usuários.")


def allowed(user: User) -> bool:
    """Perfil Sede (inclui administradores) ou Widget. Perfil Obra não."""
    return bool(user.is_active and (user.is_sede or user.is_widget_only))


m365_api.WIDGETS[APP] = ("Consulta de Colaboradores", allowed, NO_ACCESS_MESSAGE)


def _user_payload(user: User) -> dict:
    return {"login": user.username, "nome": user.full_name or user.username}


def _token_payload(user: User, machine) -> dict:
    return {"ok": True, "token": m365_api.issue_token(user, machine, APP), "usuario": _user_payload(user)}


def token_required(view):
    @wraps(view)
    def wrapper(*args, **kwargs):
        user, error = m365_api.check_token(APP, allowed, NO_ACCESS_MESSAGE)
        if error is not None:
            return error
        g.widget_user = user
        return view(*args, **kwargs)

    return wrapper


@bp.route("/login/opcoes")
def login_options():
    return jsonify(m365_api.login_options_payload())


@bp.route("/login", methods=["POST"])
def login():
    user, error = m365_api.password_login(allowed, NO_ACCESS_MESSAGE)
    if error is not None:
        return error
    return jsonify(_token_payload(user, (request.get_json(silent=True) or {}).get("maquina")))


@bp.route("/login/microsoft", methods=["POST"])
def microsoft_start():
    return m365_api.start_microsoft_login(APP)


@bp.route("/login/microsoft/<pid>/resultado", methods=["POST"])
def microsoft_result(pid):
    user, machine, response = m365_api.take_microsoft_login(pid, APP)
    if response is not None:
        return response
    return jsonify(_token_payload(user, machine))


@bp.route("/logout", methods=["POST"])
def logout():
    m365_api.revoke_token()
    return jsonify({"ok": True})


@bp.route("/sessao")
@token_required
def sessao():
    return jsonify({"ok": True, "usuario": _user_payload(g.widget_user)})


def _iso(d) -> str | None:
    return d.isoformat() if d else None


def _masked(kind: str, value) -> str:
    """O que fica no registro da consulta: o nome como digitado; o CPF só com o início e o fim."""
    if kind == "cpf":
        cpf = format_cpf(value)
        return f"{cpf[:3]}.***.***-{cpf[-2:]}"
    return " ".join(value)[:120]


@bp.route("/consulta")
@token_required
def consulta():
    text = request.args.get("q", "")
    try:
        kind, value = parse_search(text)
    except ColaboradoresError as exc:
        return m365_api._error(str(exc), 400, "busca")
    log = EmployeeLookupLog(username=g.widget_user.username, kind=kind, term=_masked(kind, value))
    try:
        people, more = search_people(text)
    except ColaboradoresError as exc:
        log.error = str(exc)[:500]
        db.session.add(log)
        db.session.commit()
        return m365_api._error(f"Não foi possível consultar o cadastro de colaboradores agora. {exc}", 503, "protheus")
    log.results = len(people)
    db.session.add(log)
    db.session.commit()
    return jsonify({
        "ok": True,
        "tipo": kind,
        "mais": more,
        "colaboradores": [
            {
                "nome": p["nome"],
                "cpf": p["cpf"],
                "filial": p["filial"],
                "matricula": p["matricula"],
                "cargo": p["cargo"],
                "admissao": _iso(p["admissao"]),
                "demissao": _iso(p["demissao"]),
                "desligado": p["desligado"],
                "situacao": p["situacao"],
            }
            for p in people
        ],
    })
