"""Importação retroativa dos termos aprovados para a ZZ4 do Protheus (atlas/protheus_retroativo.py).

Uso (na pasta do ATLAS, no servidor):
    venv\\Scripts\\python.exe scripts\\importar_termos_protheus.py <planilha.csv>             (prévia: não envia nada)
    venv\\Scripts\\python.exe scripts\\importar_termos_protheus.py <planilha.csv> --enviar    (registra no Protheus)

Gera, ao lado da planilha, o relatório <planilha>_relatorio_<AAAAMMDD_HHMM>.csv com o resultado de
cada linha (o que precisa ser corrigido vem primeiro). Pode ser rodado de novo com a planilha
corrigida: o que já foi registrado não é enviado outra vez.
Registro em logs/importar_termos_protheus.log. Códigos de saída: 0 ok; 1 erro.
"""
import getpass
import logging
import os
import sys
from datetime import datetime

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from atlas import create_app  # noqa: E402
from atlas.config import BASE_DIR  # noqa: E402
from atlas.protheus_retroativo import ImportacaoError, run, write_report  # noqa: E402
from atlas.timezone import BRASILIA  # noqa: E402

LOG_PATH = os.path.join(BASE_DIR, "logs", "importar_termos_protheus.log")
log = logging.getLogger("importar_termos_protheus")


def setup_logging() -> None:
    os.makedirs(os.path.dirname(LOG_PATH), exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s", "%Y-%m-%d %H:%M:%S")
    fmt.converter = lambda ts: datetime.fromtimestamp(ts, BRASILIA).timetuple()
    handler = logging.FileHandler(LOG_PATH, encoding="utf-8")
    handler.setFormatter(fmt)
    log.addHandler(handler)
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass
    console = logging.StreamHandler(sys.stdout)
    console.setFormatter(logging.Formatter("%(message)s"))
    log.addHandler(console)
    log.setLevel(logging.INFO)


def main(argv: list[str]) -> int:
    setup_logging()
    paths = [a for a in argv if not a.startswith("--")]
    send = "--enviar" in argv
    if len(paths) != 1 or not os.path.isfile(paths[0]):
        print(__doc__)
        return 1
    path = os.path.abspath(paths[0])
    with open(path, "rb") as fh:
        raw = fh.read()
    user = f"importação retroativa ({getpass.getuser()})"
    app = create_app()
    with app.app_context():
        try:
            result = run(raw, send=send, performed_by=user)
        except ImportacaoError as exc:
            log.error("Importação dos termos (%s): %s", "envio" if send else "prévia", exc)
            return 1
    stamp = datetime.now(BRASILIA).strftime("%Y%m%d_%H%M")
    report = f"{os.path.splitext(path)[0]}_relatorio_{stamp}.csv"
    with open(report, "wb") as fh:
        fh.write(write_report(result))
    counts = ", ".join(f"{n} {k.lower()}" for k, n in result.counts().items())
    log.info("Importação dos termos (%s) de %s: %s. Relatório: %s",
             "ENVIO" if send else "prévia, nada enviado", os.path.basename(path), counts, report)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except Exception:
        log.exception("Erro inesperado.")
        sys.exit(1)
