import os
import socket

from dotenv import load_dotenv

BASE_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
INSTANCE_DIR = os.path.join(BASE_DIR, "instance")

# Variáveis ATLAS_* do arquivo .env na raiz do projeto (servidor: ver DEPLOY.md). Vale para
# o servidor web, o script agendado e os comandos flask; variável já definida no ambiente
# tem prioridade sobre o .env.
load_dotenv(os.path.join(BASE_DIR, ".env"))

# Mapas de movimentação de equipamento (planilhas .xls da logística), fonte do Módulo 5.
# Biblioteca do SharePoint sincronizada no perfil de quem roda o ATLAS.
DEFAULT_MAPAS_DIR = os.path.join(
    os.path.expanduser("~"),
    "MILPLAN ENGENHARIA S.A",
    "FIN - TI - Documentos",
    "Documentacao",
    "Registros GAT",
    "MAPA EQUIPAMENTOS SUP",
)


class Config:
    SECRET_KEY = os.environ.get("ATLAS_FLASK_SECRET_KEY", "dev-only-change-me")
    SQLALCHEMY_DATABASE_URI = "sqlite:///" + os.path.join(INSTANCE_DIR, "sami.db")
    SQLALCHEMY_TRACK_MODIFICATIONS = False
    # Banco ocupado por outra gravação: espera até 30 s (o SQLite tenta de novo nesse tempo) antes do
    # "database is locked". A leitura das licenças e o snapshot ainda repetem até 5 vezes (atlas/db_retry.py).
    DB_LOCK_WAIT_SECONDS = 30
    SQLALCHEMY_ENGINE_OPTIONS = {"connect_args": {"timeout": DB_LOCK_WAIT_SECONDS}}
    # Cada "database is locked": quem tentou gravar e quais tarefas/telas gravavam (atlas/db_atividade.py).
    DB_LOCK_LOG = os.path.join(BASE_DIR, "logs", "banco_ocupado.log")
    ENCRYPTION_KEY_PATH = os.path.join(INSTANCE_DIR, "secret.key")

    # Regra de negócio (Documentação/Abertura de Projeto - SAMI: seção 7.1): intervalo
    # mínimo entre atualizações do cache local, para não sobrecarregar Absolute/Protheus.
    MIN_SYNC_INTERVAL_MINUTES = 30

    # Login obrigatório: a sessão expira após este tempo sem uso (e também sempre que o
    # servidor é reiniciado — ver atlas/auth.py). Sem isso, o navegador que restaura
    # sessões ao ser reaberto entrava direto no ATLAS com a sessão antiga.
    SESSION_IDLE_MINUTES = int(os.environ.get("ATLAS_SESSION_IDLE_MINUTES", "30"))
    SESSION_COOKIE_HTTPONLY = True
    SESSION_COOKIE_SAMESITE = "Lax"

    # Módulo 5: pasta dos mapas e data mínima de modificação dos mapas considerados.
    MAPAS_DIR = os.environ.get("ATLAS_MAPAS_DIR", DEFAULT_MAPAS_DIR)
    MAPAS_DESDE = os.environ.get("ATLAS_MAPAS_DESDE", "2026-01-01")

    # Endereço do ATLAS usado nos links dos e-mails automáticos (atlas/notifications.py). Sem
    # ATLAS_BASE_URL, usa o nome completo deste servidor e a porta do serviço.
    BASE_URL = os.environ.get("ATLAS_BASE_URL") or f"http://{socket.getfqdn().lower()}:{os.environ.get('ATLAS_PORT', '8080')}"

    # Publicado em HTTPS (IIS na frente — DEPLOY.md, passo 13): cookies só trafegam por HTTPS e
    # os links absolutos saem com https://. ATLAS_COOKIE_SECURE=0 desliga (ex.: diagnóstico
    # direto na porta do Waitress).
    HTTPS = BASE_URL.lower().startswith("https://")
    SESSION_COOKIE_SECURE = os.environ.get("ATLAS_COOKIE_SECURE", "1" if HTTPS else "0").strip().lower() in ("1", "true", "sim")
    REMEMBER_COOKIE_SECURE = SESSION_COOKIE_SECURE
    PREFERRED_URL_SCHEME = "https" if HTTPS else "http"

    # Modo de teste (ATLAS_MODO_TESTE=1 no .env de uma cópia local): nenhuma atualização
    # automática (tarefas agendadas, e-mails agendados, leitura do Graph pelos widgets) e
    # nenhum bloqueio/desbloqueio de máquina no Absolute. Ver is_test_mode().
    TEST_MODE = os.environ.get("ATLAS_MODO_TESTE", "").strip().lower() in ("1", "true", "sim")

    # Novidades (patch notes) DESCONTINUADAS em 2026-11-27: desligadas por padrão. Telas, megafone,
    # aba de Configurações, Registro > Novidades, permissão Editor, agenda e importação do
    # CHANGELOG_PACOTE.json ficam fora; tabelas e dados continuam no banco. ATLAS_NOVIDADES=1 religa.
    NOVIDADES_ATIVAS = os.environ.get("ATLAS_NOVIDADES", "").strip().lower() in ("1", "true", "sim")


TEST_MODE_MESSAGE = "ATLAS em modo de teste: bloqueio e desbloqueio de máquinas desabilitados."


def is_test_mode() -> bool:
    """ATLAS_MODO_TESTE ligado (precisa de app context, como todo o resto do ATLAS)."""
    from flask import current_app

    return bool(current_app.config.get("TEST_MODE"))
