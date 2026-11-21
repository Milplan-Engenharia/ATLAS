"""Nome do colaborador pela matrícula — JSON para todas as telas com campo de matrícula
(static/.../atlas-matricula.js: Solicitar Locação, Desbloqueio, Contratados).

Consulta a view de colaboradores do Protheus (colaboradores.find_by_matricula). Sem Protheus
(view não configurada, servidor fora do ar), procura no último snapshot do Faturamento Microsoft,
que guarda o cadastro de colaboradores (licencas.employees). Liberado para todo usuário logado,
inclusive o perfil Obra (as telas de obra também pedem matrícula).
"""
from flask import Blueprint, jsonify, request
from flask_login import login_required

from atlas.colaboradores import ColaboradoresError, find_by_matricula

bp = Blueprint("colaborador", __name__, url_prefix="/colaborador")


def _from_snapshot(matricula: str) -> list[dict]:
    from atlas.licencas import employees

    people = employees().get(matricula) or []
    found = [{"nome": e.nome, "filial": e.filial or "", "demitido": e.demitido, "centro_custo": e.centro_custo or ""}
             for e in people if e.nome]
    found.sort(key=lambda e: (e["demitido"], e["nome"]))
    return found


@bp.route("/matricula")
@login_required
def matricula():
    value = (request.args.get("matricula") or "").strip()[:20]
    if not value:
        return jsonify({"ok": False, "message": "Informe a matrícula."})
    source = "protheus"
    try:
        found = find_by_matricula(value)
    except ColaboradoresError:
        source = "snapshot"
        try:
            found = _from_snapshot(value)
        except Exception:  # noqa: BLE001 — sem cadastro nenhum: a pessoa digita o nome
            return jsonify({"ok": False, "message": "Não foi possível consultar o cadastro de colaboradores agora. Digite o nome."})
    if not found:
        return jsonify({"ok": False, "message": "Matrícula não encontrada no cadastro de colaboradores."})
    return jsonify({"ok": True, "colaboradores": found, "fonte": source})
