"""Envia os e-mails automáticos que estiverem na hora (Configurações > Notificações).

- relatório de inconformidades por filial/obra (periodicidade e horário configurados);
- relatório de solicitações de desbloqueio aguardando aprovação;
- avisos de nova aprovação pendente que ainda não saíram (ex.: falha no envio na hora).

Tudo em `atlas/notifications.py::run_scheduled`. O instalador registra a tarefa agendada
"ATLAS - E-mails", que roda este script a cada 5 minutos; sem nada ligado, ele só sai.

Uso:
    venv\\Scripts\\python.exe scripts\\enviar_emails.py

Registro em logs/enviar_emails.log (só as execuções em que algo foi enviado ou deu erro).
Códigos de saída: 0 ok (ou nada a fazer); 1 erro inesperado.
"""
import logging
import os
import sys
from datetime import datetime
from logging.handlers import RotatingFileHandler

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from atlas import create_app  # noqa: E402
from atlas.config import BASE_DIR  # noqa: E402
from atlas.notifications import run_scheduled  # noqa: E402
from atlas.timezone import BRASILIA  # noqa: E402

LOG_PATH = os.path.join(BASE_DIR, "logs", "enviar_emails.log")

log = logging.getLogger("enviar_emails")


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
        for line in run_scheduled():
            (log.error if " erro - " in line else log.info)(line)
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
