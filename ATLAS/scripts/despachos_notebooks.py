"""Tabela de notebooks despachados pela sede x EMC — CSV do Power BI.

Desde dez/2026 os notebooks enviados às obras são registrados no ATLAS (Envio à Obra > Novo
registro, atlas/envio_obra.py), que gera os mapas; o histórico dos mapas .xls foi importado uma
única vez para o banco e a pasta não é mais lida. Este script:
1. atualiza o cache da EMC no sami.db (`data_sync.sync_emc`, mesmas credenciais de Configurações)
   — a lista de pendentes de envio depende dele (item fora da API da EMC sai da lista);
2. exporta os notebooks despachados (`dispatch_items`: mapas históricos + registros do ATLAS)
   para o CSV usado pelo Power BI.

Colunas do CSV: Patrimonio, Numero_Serie (últimos 8 dígitos do `serie` da EMC),
Numero_Contrato, Data_Modificacao (data do envio), Status (OK/Erro), mais colunas de
conferência (Arquivo = mapa .xls histórico ou o PDF gerado pelo ATLAS). Patrimônio que não existe
na EMC sai com "Erro" em série, contrato e status.

Uso:
    venv\\Scripts\\python.exe scripts\\despachos_notebooks.py [--saida ...]
    venv\\Scripts\\python.exe scripts\\despachos_notebooks.py --agendado   (só se estiver na hora)

Execução agendada (Agendador de Tarefas): a tarefa "ATLAS - Despachos notebooks" chama o
pythonw.exe do venv com o caminho absoluto deste arquivo e `--agendado` a cada poucos minutos;
ele só trabalha na periodicidade configurada em Configurações > Conexões > Mapas de
movimentação. Não depende do diretório de trabalho nem de console. Toda
execução é registrada em logs/despachos_notebooks.log (é por ali que se acompanha uma
execução agendada). Falhas temporárias da EMC e o CSV de saída aberto no Excel/Power BI
são tentados de novo algumas vezes antes de desistir.

Códigos de saída: 0 ok; 1 credencial/EMC indisponível; 3 não foi possível gravar o CSV.
"""
import argparse
import csv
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
from atlas.data_sync import _get_or_create_sync_state, sync_emc  # noqa: E402
from atlas.extensions import db  # noqa: E402
from atlas.models import DispatchItem  # noqa: E402
from atlas.timezone import BRASILIA  # noqa: E402

DEFAULT_SAIDA = os.path.join(BASE_DIR, "exports", "despachos_notebooks.csv")
LOG_PATH = os.path.join(BASE_DIR, "logs", "despachos_notebooks.log")

# Novas tentativas (segundos de espera antes de cada uma) para falhas passageiras numa
# execução sem ninguém olhando: EMC fora do ar e CSV travado por Excel/Power BI.
EMC_RETRY_WAITS = (30, 120, 300)
WRITE_RETRY_WAITS = (15, 30, 60, 120)
# Erros da EMC em que repetir não adianta.
EMC_PERMANENT_ERRORS = ("não configuradas", "Credenciais inválidas")

ERRO = DispatchItem.STATUS_ERRO

COLUNAS = [
    "Patrimonio",
    "Numero_Serie",
    "Numero_Contrato",
    "Data_Modificacao",
    "Status",
    "Multiplos_Patrimonios",
    "Celula_Original",
    "Descricao",
    "Arquivo",
    "Linha",
]

log = logging.getLogger("despachos_notebooks")


def csv_row(item: DispatchItem) -> dict:
    found = item.status == DispatchItem.STATUS_OK
    return {
        "Patrimonio": item.patrimonio,
        "Numero_Serie": (item.numero_serie or "") if found else ERRO,
        "Numero_Contrato": (item.numero_contrato or "") if found else ERRO,
        "Data_Modificacao": item.data_modificacao.strftime("%Y-%m-%d %H:%M:%S"),
        "Status": item.status,
        "Multiplos_Patrimonios": "Sim" if item.multiplos_patrimonios else "Não",
        "Celula_Original": item.celula_original,
        "Descricao": item.descricao,
        "Arquivo": item.arquivo,
        "Linha": item.linha,
    }


def write_csv(rows: list[dict], saida: str) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(saida)), exist_ok=True)
    # Nome temporário por processo: uma execução manual e uma agendada ao mesmo tempo
    # não se atropelam; o os.replace final é atômico para quem lê (Power BI).
    tmp = f"{saida}.{os.getpid()}.tmp"
    # utf-8-sig + ";" para abrir direto no Excel pt-BR; o Power BI detecta os dois.
    with open(tmp, "w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=COLUNAS, delimiter=";")
        writer.writeheader()
        writer.writerows(rows)

    try:
        for attempt, wait in enumerate((*WRITE_RETRY_WAITS, None), start=1):
            try:
                os.replace(tmp, saida)
                return
            except PermissionError:
                if wait is None:
                    raise
                log.warning("CSV de saída em uso (Excel/Power BI?), tentativa %d; nova tentativa em %ds.", attempt, wait)
                time.sleep(wait)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


def refresh_emc(performed_by: str) -> str | None:
    """sync_emc com novas tentativas. Retorna a mensagem de erro final, ou None."""
    for attempt, wait in enumerate((*EMC_RETRY_WAITS, None), start=1):
        count, removed, error = sync_emc(performed_by)
        if not error:
            log.info("%d itens de contrato recebidos da EMC (%d removido(s) do cache).", count, removed)
            return None
        db.session.rollback()
        if wait is None or any(p in error for p in EMC_PERMANENT_ERRORS):
            return error
        log.warning("Falha ao consultar a EMC (tentativa %d): %s; nova tentativa em %ds.", attempt, error, wait)
        time.sleep(wait)
    return None


def setup_logging() -> None:
    os.makedirs(os.path.dirname(LOG_PATH), exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s", "%Y-%m-%d %H:%M:%S")
    # Horário de Brasília no log, independente do fuso da máquina que roda a tarefa.
    fmt.converter = lambda ts: datetime.fromtimestamp(ts, BRASILIA).timetuple()

    file_handler = RotatingFileHandler(LOG_PATH, maxBytes=1_000_000, backupCount=5, encoding="utf-8")
    file_handler.setFormatter(fmt)
    log.addHandler(file_handler)

    # Sem console (pythonw / tarefa oculta) sys.stderr é None; com console, força UTF-8
    # para acentos não quebrarem em code pages antigas.
    if sys.stderr is not None:
        try:
            sys.stderr.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
        console = logging.StreamHandler(sys.stderr)
        console.setFormatter(logging.Formatter("%(message)s"))
        log.addHandler(console)

    log.setLevel(logging.INFO)


def run(args) -> tuple[int, str]:
    """(código de saída, resumo). Chamado dentro do app_context."""
    performed_by = f"script ({os.environ.get('USERNAME', '?')})"

    error = refresh_emc(performed_by)
    if error:
        message = f"Falha ao consultar a EMC: {error}"
        log.error(message)
        return 1, message
    db.session.commit()

    # Só os notebooks (mapas históricos e registros do ATLAS): os desktops dos comprovantes EMC não entram.
    items = (
        DispatchItem.query.filter(DispatchItem.origem.in_((DispatchItem.ORIGEM_MAPA, DispatchItem.ORIGEM_REGISTRO)))
        .order_by(DispatchItem.data_modificacao, DispatchItem.arquivo, DispatchItem.linha, DispatchItem.id)
        .all()
    )
    rows = [csv_row(item) for item in items]
    not_in_emc = sum(1 for item in items if item.status == ERRO)

    try:
        write_csv(rows, args.saida)
    except OSError as exc:
        message = f"Não foi possível gravar {args.saida}: {exc}"
        log.error(message)
        return 3, message

    state = _get_or_create_sync_state("despachos")
    state.last_synced_at = datetime.utcnow()
    state.last_synced_by = performed_by
    state.device_count = len(rows)
    db.session.commit()
    log.info("%d patrimônio(s) gravados em %s (%d não encontrado(s) na EMC).", len(rows), args.saida, not_in_emc)
    return 0, f"CSV do Power BI: {len(rows)} notebook(s) despachado(s), {not_in_emc} não encontrado(s) na EMC."


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--saida", default=DEFAULT_SAIDA, help="Arquivo CSV gerado")
    parser.add_argument(
        "--agendado",
        action="store_true",
        help="Só roda se estiver na hora configurada em Configurações > Conexões > Mapas de movimentação",
    )
    args = parser.parse_args()

    setup_logging()
    app = create_app()
    with app.app_context():
        if args.agendado and not claim("despachos"):
            return 0  # fora da periodicidade configurada: sai sem poluir o log
        log.info("Início (pid %d, usuário %s).", os.getpid(), os.environ.get("USERNAME", "?"))
        try:
            rc, message = run(args)
        except Exception as exc:
            log.exception("Erro inesperado.")
            db.session.rollback()
            rc, message = 1, f"Erro inesperado: {exc}"
        if args.agendado:
            finish("despachos", rc == 0, message)
    log.info("Fim, código de saída %d.", rc)
    return rc


if __name__ == "__main__":
    sys.exit(main())
