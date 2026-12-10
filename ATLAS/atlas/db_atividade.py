"""Quem está gravando no banco: para o log do "database is locked".

O SQLite não informa quem segura o banco. Então cada processo do ATLAS (o serviço web e cada tarefa
agendada, que são processos separados) anota numa pasta ao lado do banco (`instance/db_atividade/`)
as gravações em andamento: processo, tarefa ou tela (método, endereço e usuário), tabelas gravadas e
desde quando. A anotação nasce no primeiro INSERT/UPDATE/DELETE da transação — é quando o SQLite trava
a gravação — e some no commit ou rollback.

Quando uma gravação encontra o banco ocupado, `logs/banco_ocupado.log` recebe uma linha com quem
tentou gravar, o que tentou gravar e as gravações de outras tarefas/telas em andamento naquele momento.
Sem nenhuma anotada, quem segurava o banco não era uma gravação do ATLAS: uma leitura longa, o backup
(scripts/backup.ps1) ou um programa externo com o banco aberto.

Nada aqui pode derrubar a gravação: qualquer falha ao anotar é ignorada.
"""
import json
import logging
import os
import re
import sys
import threading
import time
from logging.handlers import RotatingFileHandler

from sqlalchemy import event

from atlas.timezone import now_brasilia

STALE_SECONDS = 2 * 3600  # anotação mais velha que isso: o processo provavelmente caiu
_WRITE = re.compile(r'^\s*(?:INSERT(?:\s+OR\s+\w+)?\s+INTO|REPLACE\s+INTO|UPDATE(?:\s+OR\s+\w+)?|DELETE\s+FROM)\s+["`\[]?(\w+)',
                    re.I)

_dir: str | None = None
_local = threading.local()
_process_label = " ".join([os.path.basename(sys.argv[0] or "python")] + sys.argv[1:])[:200]
_installed = False
log = logging.getLogger("atlas.banco_ocupado")


def set_process_label(label: str) -> None:
    """Nome do processo nas anotações (padrão: script e argumentos, ex.: "sync_fontes.py snapshot --agendado")."""
    global _process_label
    _process_label = label[:200]


def set_thread_label(label: str | None) -> None:
    """Atividade da thread (tela do ATLAS: "POST /microsoft/faturamento/snapshots/graph (luis)")."""
    _local.label = label[:300] if label else None


def current_label() -> str:
    label = getattr(_local, "label", None)
    return f"{_process_label} — {label}" if label else _process_label


def _key() -> str:
    return f"{os.getpid()}-{threading.get_ident()}"


def _path(key: str) -> str:
    return os.path.join(_dir, f"{key}.json")


def _note(table: str) -> None:
    tables = getattr(_local, "tables", None)
    if tables is None:
        _local.tables = tables = []
        _local.since = now_brasilia().strftime("%d/%m/%Y %H:%M:%S")
    if table in tables:
        return
    tables.append(table)
    data = {"pid": os.getpid(), "atividade": current_label(), "tabelas": tables, "desde": _local.since,
            "ts": time.time()}
    tmp = _path(_key()) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
    os.replace(tmp, _path(_key()))


def _clear() -> None:
    if getattr(_local, "tables", None) is None:
        return
    _local.tables = None
    try:
        os.remove(_path(_key()))
    except OSError:
        pass


def holders() -> list[dict]:
    """Gravações em andamento de outras threads/processos do ATLAS."""
    if not _dir or not os.path.isdir(_dir):
        return []
    mine, found = _key(), []
    for name in os.listdir(_dir):
        if not name.endswith(".json") or name[:-5] == mine:
            continue
        try:
            with open(os.path.join(_dir, name), encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            continue  # terminou enquanto líamos
        data["antiga"] = time.time() - data.get("ts", 0) > STALE_SECONDS
        found.append(data)
    return sorted(found, key=lambda d: d.get("ts", 0))


def holders_text() -> str:
    rows = holders()
    if not rows:
        return ("nenhuma gravação do ATLAS em andamento (leitura longa, backup ou programa externo com o banco "
                "aberto)")
    return "; ".join(f"{d['atividade']} gravando {', '.join(d['tabelas'])} desde {d['desde']} (processo {d['pid']})"
                     + (" — anotação antiga, o processo pode ter caído" if d["antiga"] else "") for d in rows)


def log_locked(statement: str | None) -> str:
    """Registra no logs/banco_ocupado.log quem tentou gravar e quem estava gravando. Devolve quem segurava."""
    who = holders_text()
    what = " ".join((statement or "").split())[:160]
    log.warning("Banco ocupado. Tentou gravar: %s [%s]. Em andamento: %s", current_label(), what, who)
    _local.last_holders = who
    return who


def last_holders() -> str | None:
    """Quem segurava o banco no último "database is locked" desta thread."""
    return getattr(_local, "last_holders", None)


def install(app, engine) -> None:
    """Liga as anotações no engine do banco (create_app)."""
    global _dir, _installed
    db_path = engine.url.database
    if not db_path or db_path == ":memory:":
        return
    _dir = os.path.join(os.path.dirname(os.path.abspath(db_path)), "db_atividade")
    os.makedirs(_dir, exist_ok=True)
    log_path = app.config.get("DB_LOCK_LOG")
    if log_path and not any(getattr(h, "baseFilename", None) == os.path.abspath(log_path) for h in log.handlers):
        os.makedirs(os.path.dirname(log_path), exist_ok=True)
        handler = RotatingFileHandler(log_path, maxBytes=1_000_000, backupCount=5, encoding="utf-8")
        handler.setFormatter(logging.Formatter("%(asctime)s %(message)s", "%Y-%m-%d %H:%M:%S"))
        log.addHandler(handler)
        log.setLevel(logging.INFO)
    if getattr(engine, "_atlas_atividade", False):
        return
    engine._atlas_atividade = True

    @event.listens_for(engine, "before_cursor_execute")
    def _before(conn, cursor, statement, parameters, context, executemany):
        try:
            m = _WRITE.match(statement)
            if m:
                _note(m.group(1).lower())
        except Exception:
            pass

    @event.listens_for(engine, "commit")
    def _commit(conn):
        _clear()

    @event.listens_for(engine, "rollback")
    def _rollback(conn):
        _clear()

    @event.listens_for(engine, "handle_error")
    def _error(context):
        try:
            if "database is locked" in str(context.original_exception).lower():
                log_locked(context.statement)
        except Exception:
            pass

    @app.before_request
    def _label_request():
        from flask import request
        from flask_login import current_user

        try:
            user = current_user.username if current_user.is_authenticated else "anônimo"
        except Exception:
            user = "?"
        set_thread_label(f"{request.method} {request.path} ({user})")

    @app.teardown_request
    def _unlabel_request(_exc):
        set_thread_label(None)
