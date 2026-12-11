"""Lê as respostas do formulário de desbloqueio (lista do SharePoint) e processa as novas.

Mesmo processamento do botão "Buscar solicitações agora" da tela Dispositivos
(`atlas/unlock_requests.py::process_requests`): confere patrimônio x número de série,
desbloqueia a máquina e deixa a solicitação "Aguardando aprovação" para um analista
validar o termo. O instalador registra a tarefa agendada "ATLAS - Solicitações", que roda
este script com `--agendado` a cada poucos minutos — e ele só lê a lista no intervalo
configurado em Configurações > Conexões > SharePoint.

A cada execução também tenta de novo o registro no Protheus (tabela ZZ4) dos equipamentos com
termo aprovado que ficaram pendentes (atlas/protheus_patrimonios.py::retry_pending), com ou sem
o SharePoint ligado.

Uso:
    venv\\Scripts\\python.exe scripts\\processar_solicitacoes.py              (lê agora)
    venv\\Scripts\\python.exe scripts\\processar_solicitacoes.py --agendado   (só se estiver na hora)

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

from atlas import create_app  # noqa: E402
from atlas.agendamento import claim, finish  # noqa: E402
from atlas.config import BASE_DIR  # noqa: E402
from atlas.extensions import db  # noqa: E402
from atlas.protheus_patrimonios import retry_pending  # noqa: E402
from atlas.timezone import BRASILIA  # noqa: E402
from atlas.unlock_requests import get_config, process_requests, retry_form_errors  # noqa: E402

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


def run(agendado: bool) -> int:
    app = create_app()
    with app.app_context():
        # Formulário do ATLAS: repete os desbloqueios que falharam no Absolute (independe do SharePoint).
        retry = retry_form_errors()
        if retry.read:
            log.info("Formulário do ATLAS: %s nova(s) tentativa(s): %s desbloqueada(s), %s com erro.",
                     retry.read, retry.unlocked, retry.errors)
        for message in retry.messages:
            log.warning(message)
        # Registro no Protheus (ZZ4) dos equipamentos com termo aprovado que ficaram pendentes.
        try:
            protheus = retry_pending()
        except Exception:
            db.session.rollback()
            log.exception("Protheus (ZZ4): erro inesperado ao reenviar os registros pendentes.")
        else:
            if protheus["tentados"]:
                log.info("Protheus (ZZ4): %s tentativa(s): %s registrado(s), %s ainda pendente(s), %s com erro.",
                         protheus["tentados"], protheus["enviado"], protheus["pendente"], protheus["erro"])
        if not get_config().enabled:
            return 0  # função desativada em Configurações: nada a fazer, sem poluir o log
        if agendado and not claim("sharepoint"):
            return 0  # fora do intervalo configurado em Configurações > Conexões > SharePoint
        try:
            result = process_requests()
        except Exception as exc:
            db.session.rollback()
            if agendado:
                finish("sharepoint", False, f"Erro inesperado: {exc}")
            raise
        if result.error:
            log.error("Solicitações: %s", result.error)
            if agendado:
                finish("sharepoint", False, result.error)
            return 1
        summary = (
            f"{result.read} resposta(s) na lista: {result.unlocked} desbloqueada(s), "
            f"{result.rejected} recusada(s), {result.errors} com erro no desbloqueio."
        )
        if result.unlocked or result.rejected or result.errors:
            log.info(summary)
        for message in result.messages:
            log.warning(message)
        if agendado:
            finish("sharepoint", True, summary)
    return 0


def main() -> int:
    setup_logging()
    try:
        return run("--agendado" in sys.argv[1:])
    except Exception:
        log.exception("Erro inesperado.")
        return 1


if __name__ == "__main__":
    sys.exit(main())
