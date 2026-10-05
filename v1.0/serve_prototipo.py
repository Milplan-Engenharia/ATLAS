"""Protótipo do novo visual do SAMI (template AdminLTE 4) — só para teste.

Roda uma segunda instância do SAMI, separada da oficial:

- porta 8081 (SAMI_PROTO_PORT), sem mexer no SAMI publicado na 8080;
- banco: CÓPIA de instance/sami.db em instance/prototipo/ (feita na primeira execução;
  `--recopiar` refaz a cópia a partir do banco oficial atual);
- templates de sami/templates_adminlte/ (o que não existir lá cai no template atual) e
  arquivos estáticos em sami/static/adminlte/;
- cookie de sessão próprio, para não derrubar o login do SAMI oficial no mesmo navegador;
- bloqueio/desbloqueio DESATIVADOS: as chamadas de freeze/remove-freeze do Absolute falham
  de propósito (ficam registradas como falha só no banco de cópia).

Uso (na pasta v1.0, com o venv):  venv\\Scripts\\python serve_prototipo.py [--recopiar]
"""
import os
import sqlite3
import sys

from jinja2 import ChoiceLoader, FileSystemLoader
from waitress import serve

from sami import create_app
from sami.absolute_client import AbsoluteApiError, AbsoluteClient
from sami.config import BASE_DIR, INSTANCE_DIR, Config

PROTO_DIR = os.path.join(INSTANCE_DIR, "prototipo")
PROTO_DB = os.path.join(PROTO_DIR, "sami.db")
PROTO_KEY = os.path.join(PROTO_DIR, "secret.key")
TEMPLATES_DIR = os.path.join(BASE_DIR, "sami", "templates_adminlte")


class PrototipoConfig(Config):
    SQLALCHEMY_DATABASE_URI = "sqlite:///" + PROTO_DB
    ENCRYPTION_KEY_PATH = PROTO_KEY
    SESSION_COOKIE_NAME = "sami_prototipo_session"
    REMEMBER_COOKIE_NAME = "sami_prototipo_remember"


def copiar_banco(force: bool = False) -> None:
    """Copia o banco oficial (API de backup do SQLite: consistente mesmo com o SAMI rodando)."""
    os.makedirs(PROTO_DIR, exist_ok=True)
    if force or not os.path.exists(PROTO_KEY):
        with open(os.path.join(INSTANCE_DIR, "secret.key"), "rb") as src, open(PROTO_KEY, "wb") as dst:
            dst.write(src.read())
    if os.path.exists(PROTO_DB) and not force:
        return
    src = sqlite3.connect(f"file:{os.path.join(INSTANCE_DIR, 'sami.db')}?mode=ro", uri=True)
    dst = sqlite3.connect(PROTO_DB)
    with dst:
        src.backup(dst)
    src.close()
    dst.close()
    print(f"Banco copiado para {PROTO_DB}", flush=True)


def _acao_desativada(self, *args, **kwargs):
    raise AbsoluteApiError("Protótipo de layout: bloqueio/desbloqueio desativados (nada foi enviado ao Absolute)")


# Nenhuma ação real sai do protótipo, mesmo com as credenciais copiadas.
AbsoluteClient.freeze_devices = _acao_desativada
AbsoluteClient.remove_freeze = _acao_desativada

copiar_banco(force="--recopiar" in sys.argv)

app = create_app(PrototipoConfig)
app.jinja_env.loader = ChoiceLoader([FileSystemLoader(TEMPLATES_DIR), app.jinja_env.loader])
app.add_template_global(True, "prototipo")


def operacoes_ultimos_dias(dias: int = 30) -> int:
    """Registros do log de auditoria (uma linha por máquina por ação) nos últimos `dias` dias."""
    from datetime import datetime, timedelta

    from sami.models import AuditLog

    # created_at é gravado em UTC (datetime.utcnow), então o corte também é em UTC.
    return AuditLog.query.filter(AuditLog.created_at >= datetime.utcnow() - timedelta(days=dias)).count()


app.add_template_global(operacoes_ultimos_dias)

if __name__ == "__main__":
    host = os.environ.get("SAMI_PROTO_HOST", "127.0.0.1")
    port = int(os.environ.get("SAMI_PROTO_PORT", "8081"))
    print(f"SAMI (protótipo AdminLTE) em http://{host}:{port}", flush=True)
    serve(app, host=host, port=port, threads=4)
