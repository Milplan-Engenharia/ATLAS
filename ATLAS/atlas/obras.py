"""Perfil Obra: o que um usuário de obra pode ver e fazer no ATLAS.

Cadastro de usuários (atlas/blueprints/usuarios.py) define o perfil (Sede ou Obra) e, para
Obra, as obras (filiais do de-para de contratos da EMC, ex.: "M.450") que o usuário acessa.

Usuário de obra (`User.is_obra`; administrador nunca é):
- tem uma tela Início própria (atlas/inicio_obra.py): acesso rápido configurável e os
  números de cada obra;
- só vê a seção Dispositivos — Geral, Nome do Dispositivo, Windows 10, Endpoint de Segurança, Solicitar Devolução,
  Solicitar Locação e Bloqueio/Desbloqueio — e Acompanhamentos > EMC, sem Registro e sem nada
  administrativo;
- nunca bloqueia/desbloqueia máquinas direto nem dispara "Atualizar dados" (o desbloqueio é
  pelo formulário, que confere os dados e só aceita máquinas das obras dele);
- só enxerga as máquinas das obras marcadas (filial pela EMC) e as devoluções delas.

A regra de acesso é aplicada em todas as requisições (`enforce_obra_access`, registrado em
atlas/auth.py): rotas fora de OBRA_ENDPOINTS redirecionam, mesmo digitando a URL.
"""
import re

from flask import flash, redirect, request, url_for
from flask_login import current_user

# Telas que o usuário de obra acessa (endpoint exato ou blueprint inteiro com ".*").
OBRA_ENDPOINTS = {
    "static",
    "auth.login",
    "auth.logout",
    "auth.change_password",
    "dashboard.index",
    "dashboard.acesso_rapido",
    "geral.index",
    "geral.exportar_csv",
    "modulo1.index",
    "modulo1.exportar_csv",
    "modulo4.index",
    "modulo4.exportar_csv",
    "sophos.index",
    "sophos.exportar_csv",
    "devolucao.*",
    "locacao.*",
    "desbloqueio.*",
    # Novidades: só a leitura (edição/publicação ficam no blueprint novidades_editor).
    "novidades.*",
    # Sininho do topo (cada usuário vê só as dele) e nome do colaborador pela matrícula.
    "avisos.*",
    "colaborador.*",
    # Acompanhamentos > EMC (só com os dados das obras do usuário).
    "acompanhamento_emc.*",
}
# Módulos de atlas/catalog.py visíveis no menu para o perfil Obra.
OBRA_MODULES = {"geral", "modulo1", "modulo4", "sophos", "devolucao", "locacao", "desbloqueio", "acompanhamento_emc"}
OBRA_CATEGORIES = {"pc_lock", "acompanhamentos"}
# Rotas de devolução que só a sede faz (conferência manual dos status). A exclusão
# (devolucao.excluir) é liberada para a obra só na primeira etapa — regra em devolucoes.can_delete.
SEDE_ONLY_ENDPOINTS = {
    "devolucao.atualizar_status",
    # Solicitar Locação: aprovação, envio à EMC e recebimentos são da sede (atlas/locacoes.py).
    "locacao.aprovar",
    "locacao.rejeitar",
    "locacao.justificativas",
    "locacao.patrimonios_substituir",
    "locacao.enviar_emc",
    "locacao.email_preview",
    "locacao.encerrar_saldo",
    "locacao.recebidos",
    "locacao.item_vincular",
    "locacao.item_desvincular",
    "locacao.item_fora",
    "locacao.item_restaurar",
    "locacao.remover_pendencias",
    "locacao.item_tipo",
    "locacao.ler_nfs",
    "locacao.conferir",
    "locacao.vaga_sede",
    "locacao.vaga_envio_obra",
    "locacao.reorganizar",
    "locacao.importar_xml",
    # Acompanhamentos > EMC: o "Atualizar dados" é só da sede.
    "acompanhamento_emc.atualizar",
}


def obra_home_url() -> str:
    return url_for("dashboard.index")


def enforce_obra_access():
    """`before_app_request`: usuário de obra fora das telas permitidas volta para a dele."""
    if not current_user.is_authenticated or not current_user.is_obra:
        return None
    endpoint = request.endpoint or ""
    blueprint = endpoint.split(".", 1)[0]
    allowed = endpoint in OBRA_ENDPOINTS or f"{blueprint}.*" in OBRA_ENDPOINTS
    if allowed and endpoint not in SEDE_ONLY_ENDPOINTS:
        return None
    flash("Acesso restrito: o seu perfil (Obra) acessa só a seção Dispositivos das suas obras.", "danger")
    return redirect(obra_home_url())


def user_filiais(user=None) -> list[str] | None:
    """Filiais que o usuário enxerga; None = todas (sede/administrador)."""
    user = user or current_user
    if user and user.is_authenticated and user.is_obra:
        return list(user.obra_filiais)
    return None


def can_see_filial(filial: str | None, user=None) -> bool:
    allowed = user_filiais(user)
    return allowed is None or (filial in allowed)


def restrict_devices(devices, filial_by_device: dict, user=None) -> list:
    """Máquinas da listagem limitadas às obras do usuário (sede/administrador: todas)."""
    allowed = user_filiais(user)
    if allowed is None:
        return devices
    allowed = set(allowed)
    return [d for d in devices if filial_by_device.get(d.device_uid) in allowed]


def devices_for_user(devices, user=None) -> list:
    """Mesma restrição de `restrict_devices`, calculando a filial pela EMC (número de série).
    Usado na base das listagens (Geral, Nome do Dispositivo, Windows 10) e nos CSVs."""
    if user_filiais(user) is None:
        return devices
    from atlas.emc_lookup import build_emc_columns_by_device

    filial_by_device, _ = build_emc_columns_by_device(devices)
    return restrict_devices(devices, filial_by_device, user)


def filial_choices(all_names: list[str], user=None) -> list[str]:
    """Opções do filtro "Filial": só as obras do usuário de obra."""
    allowed = user_filiais(user)
    return all_names if allowed is None else [f for f in all_names if f in set(allowed)]


def filial_code(filial: str | None) -> str:
    """Código da filial no Protheus (ORIGEM/DESTINO da view de movimentação):
    "M.450" -> "0450", "M.002" -> "0002". Sem dígitos, devolve "" (sem código)."""
    digits = "".join(re.findall(r"\d", filial or ""))
    return digits[-4:].zfill(4) if digits else ""
