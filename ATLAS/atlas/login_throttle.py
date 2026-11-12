"""Limite de tentativas de login com senha errada (tela de login e API do Widget de Licenças).

Em memória do processo — o ATLAS roda num único processo (serve.py), e um reinício zera as
contagens, o que é aceitável. Dois limites, ambos por endereço de origem:

- usuário + IP: MAX_PER_USER erros em WINDOW bloqueiam aquele usuário vindo daquele IP;
- só IP: MAX_PER_IP erros em WINDOW bloqueiam o IP para qualquer usuário (tentativa de vários
  logins a partir da mesma origem).

Atrás do IIS o IP vem do X-Forwarded-For, que o Waitress só aceita do proxy confiável
(ATLAS_TRUSTED_PROXY — serve.py); sem isso todo mundo apareceria como 127.0.0.1.
"""
import threading
import time

from flask import request

WINDOW = 15 * 60  # s
MAX_PER_USER = 5
MAX_PER_IP = 20

_failures: dict[str, list[float]] = {}
_lock = threading.Lock()
_last_prune = 0.0


def _keys(username: str) -> tuple[str, str]:
    ip = request.remote_addr or "?"
    return f"{ip}|{username.strip().lower()}", f"{ip}|*"


def _recent(key: str, now: float) -> list[float]:
    recent = [t for t in _failures.get(key, []) if now - t < WINDOW]
    if recent:
        _failures[key] = recent
    else:
        _failures.pop(key, None)
    return recent


def _prune(now: float) -> None:
    global _last_prune
    if now - _last_prune < 60:
        return
    _last_prune = now
    for key in list(_failures):
        _recent(key, now)


def blocked(username: str) -> bool:
    """True se este usuário (ou este IP) já errou demais na janela."""
    now = time.monotonic()
    user_key, ip_key = _keys(username)
    with _lock:
        _prune(now)
        return len(_recent(user_key, now)) >= MAX_PER_USER or len(_recent(ip_key, now)) >= MAX_PER_IP


def register_failure(username: str) -> None:
    now = time.monotonic()
    with _lock:
        for key in _keys(username):
            _failures.setdefault(key, []).append(now)


def clear(username: str) -> None:
    """Login certo zera a contagem do usuário naquele IP (a do IP continua)."""
    with _lock:
        _failures.pop(_keys(username)[0], None)


def wait_message() -> str:
    return f"Muitas tentativas com senha errada. Aguarde {WINDOW // 60} minutos e tente de novo."
