"""Banco ocupado ("database is locked"): novas tentativas antes de desistir.

O ATLAS usa SQLite: só uma gravação por vez. Quem chega enquanto outra rotina grava espera até
`config.DB_LOCK_WAIT_SECONDS` (30 s, `timeout` da conexão: o SQLite tenta de novo sozinho nesse
tempo). Cada "database is locked" vai para logs/banco_ocupado.log com quem tentou gravar e quem
estava gravando (atlas/db_atividade.py). Nas rotinas que podem ser refeitas do zero sem efeito colateral (leitura das licenças do
Microsoft 365, gravação do snapshot do faturamento), `with_lock_retry` desfaz a tentativa e repete
até `ATTEMPTS` vezes — 5 tentativas de até 30 s cada, cerca de 2,5 minutos — antes de desistir.
"""
import logging

from sqlalchemy.exc import OperationalError

from atlas.extensions import db

ATTEMPTS = 5

log = logging.getLogger(__name__)


def is_locked(exc: BaseException) -> bool:
    return isinstance(exc, OperationalError) and "database is locked" in str(exc).lower()


def with_lock_retry(fn, what: str):
    """Roda `fn()`; se o banco estiver ocupado, desfaz (rollback) e tenta de novo, até ATTEMPTS vezes.
    `fn` precisa refazer tudo o que grava (o rollback descarta o que estava pendente na sessão)."""
    for attempt in range(1, ATTEMPTS + 1):
        try:
            return fn()
        except OperationalError as exc:
            if not is_locked(exc):
                raise
            db.session.rollback()
            if attempt == ATTEMPTS:
                _log("%s: banco ocupado em %d tentativas; desistindo." % (what, ATTEMPTS))
                raise
            _log("%s: banco ocupado (tentativa %d de %d); tentando de novo." % (what, attempt, ATTEMPTS))


def _log(message: str) -> None:
    """No log do serviço e no logs/banco_ocupado.log (logo depois da linha de quem segurava o banco)."""
    from atlas.db_atividade import log as busy_log

    log.warning(message)
    busy_log.warning(message)
