"""Libera na hora o botão "Atualizar dados" do ATLAS, ignorando o intervalo mínimo.

O botão fica bloqueado por `MIN_SYNC_INTERVAL_MINUTES` (30 min) depois de cada
atualização do Absolute (`sync_ui.sync_blocked_until`). Este script grava uma liberação
em `sync_state.unblocked_at` (fonte "absolute"): o botão volta a ficar disponível em todas
as telas, sem reiniciar o serviço e sem alterar a data de "última atualização" exibida.
A liberação vale até a próxima atualização; depois dela o intervalo normal volta a valer.

Uso (no servidor, na pasta do ATLAS):
    venv\\Scripts\\python.exe scripts\\liberar_atualizacao.py
    (ou dois cliques em scripts\\liberar_atualizacao.bat)

Cada execução é registrada em logs/liberar_atualizacao.log (quem e quando).
Códigos de saída: 0 liberado (ou já estava); 1 erro.
"""
import logging
import os
import sys
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from atlas import create_app  # noqa: E402
from atlas.config import BASE_DIR  # noqa: E402
from atlas.extensions import db  # noqa: E402
from atlas.models import SyncState  # noqa: E402
from atlas.sync_ui import sync_blocked_until  # noqa: E402
from atlas.timezone import BRASILIA, format_brasilia  # noqa: E402

LOG_PATH = os.path.join(BASE_DIR, "logs", "liberar_atualizacao.log")

log = logging.getLogger("liberar_atualizacao")


def setup_logging() -> None:
    os.makedirs(os.path.dirname(LOG_PATH), exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s", "%Y-%m-%d %H:%M:%S")
    fmt.converter = lambda ts: datetime.fromtimestamp(ts, BRASILIA).timetuple()
    file_handler = RotatingFileHandler(LOG_PATH, maxBytes=200_000, backupCount=3, encoding="utf-8")
    file_handler.setFormatter(fmt)
    log.addHandler(file_handler)
    if sys.stderr is not None:
        try:
            sys.stderr.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
        console = logging.StreamHandler(sys.stderr)
        console.setFormatter(logging.Formatter("%(message)s"))
        log.addHandler(console)
    log.setLevel(logging.INFO)


def run() -> int:
    user = f"{os.environ.get('USERDOMAIN', '')}\\{os.environ.get('USERNAME', '?')}".lstrip("\\")
    app = create_app()
    with app.app_context():
        blocked_until = sync_blocked_until()
        if blocked_until is None:
            log.info("O botão \"Atualizar dados\" já está liberado; nada a fazer.")
            return 0

        state = SyncState.query.filter_by(source="absolute").first()
        # UTC sem fuso, como o resto do banco do ATLAS.
        state.unblocked_at = datetime.now(timezone.utc).replace(tzinfo=None)
        state.unblocked_by = user[:80]
        db.session.commit()

        log.info(
            "Botão \"Atualizar dados\" liberado por %s (estava bloqueado até %s; última atualização em %s por %s).",
            user,
            format_brasilia(blocked_until, "%d/%m/%Y %H:%M"),
            format_brasilia(state.last_synced_at, "%d/%m/%Y %H:%M"),
            state.last_synced_by,
        )
        log.info("Recarregue a página do ATLAS (F5). O intervalo mínimo volta a valer depois da próxima atualização.")
    return 0


def main() -> int:
    setup_logging()
    try:
        return run()
    except Exception:
        log.exception("Erro ao liberar a atualização.")
        return 1


if __name__ == "__main__":
    sys.exit(main())
