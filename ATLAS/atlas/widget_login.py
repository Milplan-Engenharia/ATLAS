"""Login com conta Microsoft nos widgets do ATLAS (pelo navegador do usuário): Widget de
Licenças e Consulta de Colaboradores. Cada pedido guarda qual widget o abriu (`app`) e só
pode ser buscado por ele.

O widget não fala com a Microsoft: ele abre o navegador no ATLAS, que usa o mesmo fluxo de
redirecionamento da tela de login (atlas/entra_login.py), e depois busca o resultado no ATLAS.

1. Widget: POST /api/m365/login/microsoft {chave_hash, maquina} -> {pedido, url}
   `chave` é um segredo aleatório que só o widget conhece; o ATLAS guarda só o hash.
2. Navegador: GET <url> (/api/m365/login/microsoft/<pedido>) -> tela da Microsoft ->
   /login/microsoft/retorno (atlas/auth.py) -> complete() marca o pedido como concluído ou recusado
   e mostra "pode voltar ao widget". O navegador não fica logado no ATLAS.
3. Widget, a cada 2 s: POST /api/m365/login/microsoft/<pedido>/resultado {chave}
   -> pendente | erro | token (o mesmo da senha). O pedido é apagado ao ser entregue.

Sem a `chave`, quem vir a URL do pedido não consegue o token. Os pedidos ficam na memória do
processo (o ATLAS roda num único processo — serve.py) e valem PENDING_MINUTES; um reinício os perde.
"""
import hashlib
import hmac
import secrets
import threading
import time
from dataclasses import dataclass

PENDING_MINUTES = 10
MAX_PENDING = 500

STATUS_WAITING = "aguardando"   # criado pelo widget, navegador ainda não voltou da Microsoft
STATUS_DONE = "concluido"       # usuário identificado e com papel no widget
STATUS_FAILED = "recusado"      # conta sem acesso, sem papel, erro na Microsoft...


@dataclass
class Pending:
    key_hash: str
    machine: str | None
    created: float
    status: str = STATUS_WAITING
    user_id: int | None = None
    message: str | None = None
    app: str = "licencas"


_pending: dict[str, Pending] = {}
_lock = threading.Lock()


def hash_key(key: str) -> str:
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def _expired(p: Pending, now: float) -> bool:
    return now - p.created > PENDING_MINUTES * 60


def _prune(now: float) -> None:
    for pid in [pid for pid, p in _pending.items() if _expired(p, now)]:
        _pending.pop(pid, None)


def create(key_hash: str, machine: str | None, app: str = "licencas") -> str | None:
    """Novo pedido; None se houver pedidos demais em aberto (abuso)."""
    now = time.time()
    with _lock:
        _prune(now)
        if len(_pending) >= MAX_PENDING:
            return None
        pid = secrets.token_urlsafe(18)
        _pending[pid] = Pending(key_hash=key_hash, machine=machine, created=now, app=app)
        return pid


def waiting(pid: str) -> bool:
    """O pedido existe, está no prazo e ainda não foi concluído (pode abrir a tela da Microsoft)."""
    now = time.time()
    with _lock:
        p = _pending.get(pid)
        return p is not None and not _expired(p, now) and p.status == STATUS_WAITING


def app_of(pid: str) -> str | None:
    """Widget que abriu o pedido (None se não existe mais)."""
    with _lock:
        p = _pending.get(pid)
        return p.app if p is not None else None


def finish(pid: str, user_id: int | None, message: str | None) -> bool:
    """Resultado vindo do retorno da Microsoft. False se o pedido não existe mais."""
    now = time.time()
    with _lock:
        p = _pending.get(pid)
        if p is None or _expired(p, now) or p.status != STATUS_WAITING:
            return False
        p.status = STATUS_DONE if user_id else STATUS_FAILED
        p.user_id, p.message = user_id, message
        return True


def take(pid: str, key: str, app: str = "licencas") -> Pending | None:
    """Consulta do widget. Devolve o pedido se a chave confere (e o apaga quando já há resultado);
    None se não existe, expirou, a chave não confere ou foi aberto por outro widget."""
    now = time.time()
    with _lock:
        p = _pending.get(pid)
        if p is None or p.app != app or not hmac.compare_digest(p.key_hash, hash_key(key or "")):
            return None
        if _expired(p, now):
            _pending.pop(pid, None)
            return None
        if p.status != STATUS_WAITING:
            _pending.pop(pid, None)
        return p
