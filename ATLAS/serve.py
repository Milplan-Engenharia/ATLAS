"""Servidor de produção do ATLAS (Waitress) — uso no servidor dedicado, ver DEPLOY.md.

O `run.py` é só para desenvolvimento (servidor do Flask, debug e auto-reload). Aqui o ATLAS
roda num único processo com várias threads, o que é necessário para o login: o BOOT_ID
(atlas/auth.py) é gerado por processo, então vários processos derrubariam sessões entre si.

Configuração pelo .env (ou variáveis de ambiente): ATLAS_HOST (padrão 0.0.0.0),
ATLAS_PORT (padrão 8080), ATLAS_THREADS (padrão 8).
"""
import os
import sys

from waitress import serve

from atlas import create_app
from atlas.config import BASE_DIR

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
    host = os.environ.get("ATLAS_HOST", "0.0.0.0")
    port = int(os.environ.get("ATLAS_PORT", "8080"))
    threads = int(os.environ.get("ATLAS_THREADS", "8"))
    # Proxy reverso (IIS com o certificado — DEPLOY.md, passo 13): o Waitress só aceita os
    # cabeçalhos X-Forwarded-* vindos deste endereço. Com eles o Flask enxerga o https do IIS
    # (cookie seguro, HSTS, links) e o IP real do usuário (limite de tentativas de login).
    # Padrão: 127.0.0.1 quando o ATLAS só escuta localmente (= tem IIS na frente).
    # ATLAS_TRUSTED_PROXY=0 desliga.
    proxy = os.environ.get("ATLAS_TRUSTED_PROXY", "127.0.0.1" if host == "127.0.0.1" else "").strip()
    options = {}
    if proxy and proxy != "0":
        options = {
            "trusted_proxy": proxy,
            "trusted_proxy_count": 1,
            "trusted_proxy_headers": {"x-forwarded-for", "x-forwarded-proto"},
            "clear_untrusted_proxy_headers": True,
        }
        print(f"Proxy confiável: {proxy} (X-Forwarded-For, X-Forwarded-Proto)", flush=True)
    print(f"ATLAS em http://{host}:{port} ({threads} threads)", flush=True)
    serve(app, host=host, port=port, threads=threads, **options)
