"""Lê as respostas do formulário de desbloqueio (lista do SharePoint) e processa as novas.

Mesmo processamento do botão "Buscar solicitações agora" da tela Dispositivos > Geral
(`sami/unlock_requests.py::process_requests`): confere patrimônio x número de série,
desbloqueia a máquina e deixa a solicitação "Aguardando aprovação" para um analista
validar o termo. O instalador registra a tarefa agendada "SAMI - Solicitações", que roda
este script a cada poucos minutos.

Uso:
    venv\\Scripts\\python.exe scripts\\processar_solicitacoes.py

Registro em logs/processar_solicitacoes.log (só as execuções em que algo aconteceu ou deu
erro, para o log não crescer a cada poucos minutos sem necessidade).
Códigos de saída: 0 ok (ou função desativada); 1 erro ao ler a lista/inesperado.
"""
import logging
import os
import sys
from datetime import datetime
from logging.handlers import RotatingFileHandler

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from sami import create_app  # noqa: E402
from sami.config import BASE_DIR  # noqa: E402
from sami.timezone import BRASILIA  # noqa: E402
from sami.unlock_requests import get_config, process_requests  # noqa: E402

LOG_PATH = os.path.join(BASE_DIR, "logs", "processar_solicitacoes.log")

log = logging.getLogger("processar_solicitacoes")


def setup_logging() -> None:
    os.makedirs(os.path.dirname(LOG_PATH), exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s", "%Y-%m-%d %H:%M:%S")
    fmt.converter = lambda ts: datetime.fromtimestamp(ts, BRASILIA).timetuple()
    file_handler = RotatingFileHandler(LOG_PATH, maxBytes=1_000_000, backupCount=5, encoding="utf-8")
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
    app = create_app()
    with app.app_context():
        if not get_config().enabled:
            return 0  # função desativada em Configurações: nada a fazer, sem poluir o log
        result = process_requests()
        if result.error:
            log.error("Solicitações: %s", result.error)
            return 1
        if result.unlocked or result.rejected or result.errors:
            log.info(
                "%d resposta(s) na lista: %d desbloqueada(s), %d recusada(s), %d com erro no desbloqueio.",
                result.read,
                result.unlocked,
                result.rejected,
                result.errors,
            )
        for message in result.messages:
            log.warning(message)
    return 0


def main() -> int:
    setup_logging()
    try:
        return run()
    except Exception:
        log.exception("Erro inesperado.")
        return 1


if __name__ == "__main__":
    sys.exit(main())
