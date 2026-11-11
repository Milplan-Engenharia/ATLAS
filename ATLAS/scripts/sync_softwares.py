"""Atualiza o inventário de softwares instalados (Absolute) usado pela tela Softwares.

É a parte mais pesada das integrações (dezenas de milhares de linhas dispositivo x
software), por isso não roda no botão "Atualizar dados" das telas: o instalador registra
a tarefa agendada "ATLAS - Softwares", que chama este script com `--agendado` a cada poucos
minutos — e ele só atualiza no horário configurado em Configurações > Conexões > Absolute.
Grava o cache `installed_software` e a tabela `software_first_seen` (primeira aparição de
cada software no parque) pelo mesmo `data_sync.sync_softwares` de sempre, no sami.db do ATLAS.

Uso:
    venv\\Scripts\\python.exe scripts\\sync_softwares.py              (atualiza agora)
    venv\\Scripts\\python.exe scripts\\sync_softwares.py --agendado   (só se estiver na hora)

Execução agendada (Agendador de Tarefas): chamar o python.exe/pythonw.exe do venv com o
caminho absoluto deste arquivo — não depende do diretório de trabalho nem de console.
Toda execução é registrada em logs/sync_softwares.log. Falhas passageiras do Absolute
(rede, HTTP 5xx, limite de requisições) são tentadas de novo algumas vezes.

Códigos de saída: 0 ok; 1 credencial/Absolute indisponível ou erro inesperado.
"""
import logging
import os
import sys
import time
from datetime import datetime
from logging.handlers import RotatingFileHandler

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from atlas import create_app  # noqa: E402
from atlas.agendamento import claim, finish  # noqa: E402
from atlas.config import BASE_DIR  # noqa: E402
from atlas.data_sync import sync_softwares  # noqa: E402
from atlas.extensions import db  # noqa: E402
from atlas.timezone import BRASILIA  # noqa: E402

LOG_PATH = os.path.join(BASE_DIR, "logs", "sync_softwares.log")

# Esperas (segundos) antes de cada nova tentativa numa execução sem ninguém olhando.
RETRY_WAITS = (60, 300, 900)
# Erros em que repetir não adianta.
PERMANENT_ERRORS = ("não configuradas", "Unauthorized", "HTTP 401", "HTTP 403")

log = logging.getLogger("sync_softwares")


def setup_logging() -> None:
    os.makedirs(os.path.dirname(LOG_PATH), exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s", "%Y-%m-%d %H:%M:%S")
    # Horário de Brasília no log, independente do fuso da máquina que roda a tarefa.
    fmt.converter = lambda ts: datetime.fromtimestamp(ts, BRASILIA).timetuple()

    file_handler = RotatingFileHandler(LOG_PATH, maxBytes=1_000_000, backupCount=5, encoding="utf-8")
    file_handler.setFormatter(fmt)
    log.addHandler(file_handler)

    # Sem console (pythonw / tarefa oculta) sys.stderr é None.
    if sys.stderr is not None:
        try:
            sys.stderr.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
        console = logging.StreamHandler(sys.stderr)
        console.setFormatter(logging.Formatter("%(message)s"))
        log.addHandler(console)

    log.setLevel(logging.INFO)


def run() -> tuple[int, str]:
    """(código de saída, resumo). Chamado dentro do app_context."""
    performed_by = f"tarefa agendada ({os.environ.get('USERNAME', '?')})"
    for attempt, wait in enumerate((*RETRY_WAITS, None), start=1):
        started = time.monotonic()
        result = sync_softwares(performed_by)
        if not result.error:
            db.session.commit()
            message = (
                f"{result.count} instalação(ões) atualizadas, {result.removed} removida(s) do cache, "
                f"em {time.monotonic() - started:.0f} s."
            )
            log.info(message)
            return 0, message
        db.session.rollback()
        if wait is None or any(p in result.error for p in PERMANENT_ERRORS):
            message = f"Falha ao consultar o Absolute: {result.error}"
            log.error(message)
            return 1, message
        log.warning("Falha ao consultar o Absolute (tentativa %d): %s; nova tentativa em %ds.", attempt, result.error, wait)
        time.sleep(wait)
    return 1, "Falha ao consultar o Absolute."


def main() -> int:
    # --agendado (tarefa "ATLAS - Softwares", a cada poucos minutos): só roda na hora configurada
    # em Configurações > Conexões > Absolute. Sem ele (à mão), roda na hora.
    agendado = "--agendado" in sys.argv[1:]
    setup_logging()
    app = create_app()
    with app.app_context():
        if agendado and not claim("softwares"):
            return 0
        log.info("Início (pid %d, usuário %s).", os.getpid(), os.environ.get("USERNAME", "?"))
        try:
            rc, message = run()
        except Exception as exc:
            log.exception("Erro inesperado.")
            db.session.rollback()
            rc, message = 1, f"Erro inesperado: {exc}"
        if agendado:
            finish("softwares", rc == 0, message)
    log.info("Fim, código de saída %d.", rc)
    return rc


if __name__ == "__main__":
    sys.exit(main())
