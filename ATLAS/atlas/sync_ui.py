"""Botão "Atualizar dados" do lado da tela: intervalo mínimo + mensagens (flash).

A sincronização em si fica em `atlas/data_sync.py`; aqui só o que é comum às telas que
oferecem o botão (tela Início e módulos): checar o intervalo mínimo entre atualizações
(Config.MIN_SYNC_INTERVAL_MINUTES, controlado pelo SyncState do Absolute), rodar os syncs
e transformar o resultado em mensagens para o analista.
"""
from datetime import datetime, timedelta

from flask import current_app, flash
from flask_login import current_user

from atlas.data_sync import sync_all, sync_despachos
from atlas.extensions import db
from atlas.models import SyncState


def sync_blocked_until() -> datetime | None:
    """Data/hora (UTC) em que o próximo "Atualizar dados" fica liberado, ou None se já pode."""
    sync_state = SyncState.query.filter_by(source="absolute").first()
    if sync_state and sync_state.last_synced_at:
        # Liberação forçada (scripts/liberar_atualizacao.py) depois da última atualização.
        if sync_state.unblocked_at and sync_state.unblocked_at >= sync_state.last_synced_at:
            return None
        min_interval = timedelta(minutes=current_app.config["MIN_SYNC_INTERVAL_MINUTES"])
        if datetime.utcnow() - sync_state.last_synced_at < min_interval:
            return sync_state.last_synced_at + min_interval
    return None


def flash_sync_wait(blocked_until: datetime, extra: str = "") -> None:
    minutes_left = int((blocked_until - datetime.utcnow()).total_seconds() // 60) + 1
    flash(
        f"Aguarde mais {minutes_left} min antes de atualizar novamente "
        f"(intervalo mínimo de {current_app.config['MIN_SYNC_INTERVAL_MINUTES']} min).{extra}",
        "warning",
    )


def run_sync_all() -> None:
    """Absolute + EMC (sync_all) com as mensagens de resultado."""
    result = sync_all(current_user.username)
    if result.absolute_error:
        flash(f"Absolute: {result.absolute_error}", "danger")
    else:
        # Só agentes ativos, como o painel do Absolute (os desativados não são exibidos).
        suffix = f" ({result.absolute_removed} removido(s) do cache)" if result.absolute_removed else ""
        flash(f"Absolute: {result.absolute_count} dispositivo(s) com agente ativo atualizados.{suffix}", "success")
    if result.ei_error:
        flash(f"Easy Inventory (nomes e usuários das máquinas): {result.ei_error} Ficaram como estavam.", "warning")
    elif result.ei_computers is not None:
        changes = [f"{result.ei_renamed} com nome novo"] if result.ei_renamed else []
        changes += [f"{result.ei_users} com usuário novo"] if result.ei_users else []
        detail = f" ({', '.join(changes)})" if changes else ""
        flash(f"Easy Inventory: nomes e usuários conferidos em {result.ei_computers} computador(es){detail}.", "success")
    if result.emc_error:
        category = "warning" if "não configuradas" in result.emc_error else "danger"
        flash(f"EMC: {result.emc_error}", category)
    else:
        suffix = f" ({result.emc_removed} removido(s) do cache)" if result.emc_removed else ""
        flash(f"EMC: {result.emc_count} item(ns) de contrato atualizados.{suffix}", "success")


def run_sync_despachos() -> None:
    """Mapas de movimentação (Módulo 5) com as mensagens de resultado."""
    desde = datetime.strptime(current_app.config["MAPAS_DESDE"], "%Y-%m-%d")
    result = sync_despachos(current_user.username, current_app.config["MAPAS_DIR"], desde)
    db.session.commit()

    if result.error:
        flash(f"Mapas de movimentação: {result.error}", "danger")
        return
    flash(
        f"Mapas de movimentação: {result.count} patrimônio(s) de {result.map_count} mapa(s) importados"
        f" ({result.not_in_emc} não encontrado(s) na EMC).",
        "success",
    )
    if result.falhas:
        nomes = ", ".join(arquivo for arquivo, _exc in result.falhas[:5])
        mais = f" e mais {len(result.falhas) - 5}" if len(result.falhas) > 5 else ""
        flash(f"Mapas não lidos (abertos ou sincronizando?): {nomes}{mais}.", "warning")
