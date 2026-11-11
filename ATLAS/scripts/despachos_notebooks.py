"""Tabela de notebooks despachados pela sede (mapas de movimentação) x EMC.

Execução avulsa/agendada do mesmo sincronismo do Módulo 5 do ATLAS:
1. Atualiza o cache da EMC no sami.db (`data_sync.sync_emc`, mesmas credenciais de
   Configurações).
2. Relê os mapas de movimentação e regrava a tabela `dispatch_items`
   (`data_sync.sync_despachos` — regras de leitura da coluna C em
   `atlas/mapas_movimentacao.py`).
3. Exporta essa tabela para o CSV usado pelo Power BI.

Colunas do CSV: Patrimonio, Numero_Serie (últimos 8 dígitos do `serie` da EMC),
Numero_Contrato, Data_Modificacao (do arquivo do mapa), Status (OK/Erro), mais colunas de
conferência. Patrimônio que não existe na EMC sai com "Erro" em série, contrato e status.

Uso:
    venv\\Scripts\\python.exe scripts\\despachos_notebooks.py [--pasta ...] [--saida ...] [--desde 2026-01-01]
    venv\\Scripts\\python.exe scripts\\despachos_notebooks.py --agendado   (só se estiver na hora)

Execução agendada (Agendador de Tarefas): a tarefa "ATLAS - Despachos notebooks" chama o
pythonw.exe do venv com o caminho absoluto deste arquivo e `--agendado` a cada poucos minutos;
ele só trabalha na periodicidade configurada em Configurações > Conexões > Mapas de
movimentação. Não depende do diretório de trabalho nem de console. Toda
execução é registrada em logs/despachos_notebooks.log (é por ali que se acompanha uma
execução agendada). Falhas temporárias da EMC e o CSV de saída aberto no Excel/Power BI
são tentados de novo algumas vezes antes de desistir. Deve rodar com o usuário que
sincroniza a biblioteca do SharePoint (a pasta dos mapas fica no perfil dele).

Códigos de saída: 0 ok; 1 pasta/credencial/EMC indisponível; 2 algum mapa não pôde ser
lido (os demais foram gravados); 3 não foi possível gravar o CSV.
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
from atlas.config import BASE_DIR, Config  # noqa: E402
from atlas.data_sync import sync_despachos, sync_emc  # noqa: E402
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
    desde = datetime.strptime(args.desde, "%Y-%m-%d")

    error = refresh_emc(performed_by)
    if error:
        message = f"Falha ao consultar a EMC: {error}"
        log.error(message)
        return 1, message

    result = sync_despachos(performed_by, args.pasta, desde)
    for arquivo, exc in result.falhas:
        log.warning("Não foi possível ler %s: %s", arquivo, exc)
    if result.error:
        db.session.commit()  # mantém o cache da EMC já atualizado
        message = f"Mapas de movimentação: {result.error}"
        log.error(message)
        return (1 if result.count is None and not result.falhas else 2), message
    db.session.commit()
    log.info("%d mapa(s) de Notebook modificados desde %s.", result.map_count, f"{desde:%d/%m/%Y}")

    # Só os notebooks dos mapas: os desktops dos comprovantes EMC não entram neste CSV.
    items = (
        DispatchItem.query.filter(DispatchItem.origem == DispatchItem.ORIGEM_MAPA)
        .order_by(DispatchItem.arquivo, DispatchItem.linha, DispatchItem.id)
        .all()
    )
    rows = [csv_row(item) for item in items]

    try:
        write_csv(rows, args.saida)
    except OSError as exc:
        message = f"Não foi possível gravar {args.saida}: {exc}"
        log.error(message)
        return 3, message

    multiplos = sum(1 for r in rows if r["Multiplos_Patrimonios"] == "Sim")
    log.info("%d patrimônio(s) gravados em %s (e na tabela dispatch_items do ATLAS)", len(rows), args.saida)
    log.info(
        "  %d não encontrado(s) na EMC (Erro), %d vindo(s) de células com vários patrimônios.",
        result.not_in_emc,
        multiplos,
    )
    message = f"{len(rows)} patrimônio(s) de {result.map_count} mapa(s), {result.not_in_emc} não encontrado(s) na EMC."
    if result.falhas:
        message += f" {len(result.falhas)} mapa(s) não lido(s) (abertos ou sincronizando?)."
    return (2 if result.falhas else 0), message


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--pasta", default=Config.MAPAS_DIR, help="Pasta raiz dos mapas (MAPA EQUIPAMENTOS SUP)")
    parser.add_argument("--saida", default=DEFAULT_SAIDA, help="Arquivo CSV gerado")
    parser.add_argument("--desde", default=Config.MAPAS_DESDE, help="Data mínima de modificação (AAAA-MM-DD)")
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
            # Mapas não lidos (rc 2) não impedem a gravação dos demais: conta como ok, com aviso na mensagem.
            finish("despachos", rc in (0, 2), message)
    log.info("Fim, código de saída %d.", rc)
    return rc


if __name__ == "__main__":
    sys.exit(main())
