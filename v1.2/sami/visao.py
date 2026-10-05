"""Chave "Exibir apenas inconformidades" das listagens (Módulos 1, 4 e 6).

Duas visões, escolhidas pela querystring `?visao=`:
- "inconformidades" (padrão, sem parâmetro): só as máquinas fora da regra do módulo;
- "todos": todas as máquinas com agente ativo, com a coluna/filtro "Situação".
"""
from flask import request, url_for

VISAO_INCONFORMIDADES = "inconformidades"
VISAO_TODOS = "todos"


def visao_from(values) -> str:
    """Visão escolhida em `request.args` ou `request.form`."""
    return VISAO_TODOS if values.get("visao") == VISAO_TODOS else VISAO_INCONFORMIDADES


def visao_args(visao: str) -> dict:
    """Parâmetro de URL da visão (vazio na padrão, para as URLs ficarem limpas)."""
    return {"visao": VISAO_TODOS} if visao == VISAO_TODOS else {}


def switch_url(endpoint: str, visao: str) -> str:
    """Mesma tela na visão pedida, mantendo os filtros comuns às duas ("Situação" só
    existe na visão "todos")."""
    args = {k: request.args.getlist(k) for k in request.args if k not in ("visao", "f_situacao")}
    args.update(visao_args(visao))
    return url_for(endpoint, **args)
