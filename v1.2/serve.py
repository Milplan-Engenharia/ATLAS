"""Servidor de produção do SAMI (Waitress) — uso no servidor dedicado, ver DEPLOY.md.

O `run.py` é só para desenvolvimento (servidor do Flask, debug e auto-reload). Aqui o SAMI
roda num único processo com várias threads, o que é necessário para o login: o BOOT_ID
(sami/auth.py) é gerado por processo, então vários processos derrubariam sessões entre si.

Configuração pelo .env (ou variáveis de ambiente): SAMI_HOST (padrão 0.0.0.0),
SAMI_PORT (padrão 8080), SAMI_THREADS (padrão 8).
"""
import os
import sys

from waitress import serve

from sami import create_app
from sami.config import BASE_DIR

app = create_app()

if __name__ == "__main__":
    if sys.stdout is None:
        # pythonw.exe (tarefa agendada/sem janela) não tem console: saída e erros vão para
        # logs/servico.log, senão falhas do servidor se perdem.
        os.makedirs(os.path.join(BASE_DIR, "logs"), exist_ok=True)
        sys.stdout = sys.stderr = open(
            os.path.join(BASE_DIR, "logs", "servico.log"), "a", encoding="utf-8", buffering=1
        )
    import logging

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    host = os.environ.get("SAMI_HOST", "0.0.0.0")
    port = int(os.environ.get("SAMI_PORT", "8080"))
    threads = int(os.environ.get("SAMI_THREADS", "8"))
    print(f"SAMI em http://{host}:{port} ({threads} threads)", flush=True)
    serve(app, host=host, port=port, threads=threads)
