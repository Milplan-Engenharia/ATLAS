"""API REST do Protheus — o ATLAS grava no Protheus (Configurações > Conexões > Protheus >
"API REST do Protheus — Patrimônios (ZZ4)").

Uso: registrar na tabela ZZ4 os notebooks e desktops entregues com termo de responsabilidade
aprovado. A montagem do registro, a fila e as novas tentativas ficam em
atlas/protheus_patrimonios.py; aqui ficam a configuração, a autenticação, o teste de conexão e o POST.

Até dez/2026 esta API estava reservada ao envio das licenças de software (tabela ZZY), que foi
descontinuado sem ter sido ligado. A leitura do Protheus continua pelo SQL Server (atlas/protheus.py).
"""
import json
from base64 import b64encode

import requests

from atlas.extensions import db
from atlas.models import ProtheusApiConfig
from atlas.security import decrypt_secret


class ProtheusApiError(Exception):
    """Sem resposta do Protheus (rede, certificado, tempo esgotado) ou credencial que não serve."""


def get_config() -> ProtheusApiConfig:
    cfg = db.session.get(ProtheusApiConfig, 1)
    if cfg is None:
        cfg = ProtheusApiConfig(id=1)
        db.session.add(cfg)
        db.session.commit()
    return cfg


# --- autenticação ------------------------------------------------------------------------


def _password(cfg: ProtheusApiConfig) -> str:
    try:
        return decrypt_secret(cfg.password_encrypted)
    except Exception as exc:
        raise ProtheusApiError("não foi possível ler a senha salva — informe-a de novo") from exc


def get_token(cfg: ProtheusApiConfig) -> str:
    """OAuth2 do REST do Protheus: POST <token_path>?grant_type=password&username=&password=."""
    try:
        response = requests.post(
            cfg.url(cfg.token_path),
            params={"grant_type": "password", "username": cfg.username, "password": _password(cfg)},
            timeout=cfg.timeout_seconds or 30,
            verify=cfg.verify_tls,
        )
    except requests.RequestException as exc:
        raise ProtheusApiError(f"sem resposta de {cfg.url(cfg.token_path)}: {exc}") from exc
    if response.status_code != 200:
        raise ProtheusApiError(f"token recusado (HTTP {response.status_code}): {response.text[:300]}")
    try:
        token = response.json().get("access_token")
    except ValueError:
        token = None
    if not token:
        raise ProtheusApiError("a resposta do token não trouxe access_token")
    return token


def headers(cfg: ProtheusApiConfig) -> dict[str, str]:
    """Cabeçalhos de toda requisição de envio (Authorization + tenantId)."""
    result = {"Content-Type": "application/json; charset=utf-8", "Accept": "application/json"}
    if cfg.tenant_id:
        result["tenantId"] = cfg.tenant_id
    if cfg.auth_type == ProtheusApiConfig.AUTH_OAUTH2:
        result["Authorization"] = f"Bearer {get_token(cfg)}"
    else:
        basic = b64encode(f"{cfg.username}:{_password(cfg)}".encode("utf-8")).decode("ascii")
        result["Authorization"] = f"Basic {basic}"
    return result


def test_connection(cfg: ProtheusApiConfig | None = None) -> str:
    """Confere se o REST responde e se as credenciais passam. No OAuth2 pede um token; no Basic faz
    um GET autenticado no endpoint dos patrimônios: 405 (método não permitido) mostra que a rota
    existe e só aceita o POST do envio; 404 é falha, porque nada garante que a rota exista nesse
    endereço (até dez/2026 o teste dava 404 como "ok", o que escondia URL errada)."""
    cfg = cfg or get_config()
    if not cfg.is_configured():
        raise ProtheusApiError("informe e salve a URL, o usuário e a senha da API")
    if cfg.auth_type == ProtheusApiConfig.AUTH_OAUTH2:
        get_token(cfg)
        return "token OAuth2 obtido com sucesso"
    url = cfg.url(cfg.endpoint_path)
    try:
        response = requests.get(url, headers=headers(cfg), timeout=cfg.timeout_seconds or 30, verify=cfg.verify_tls)
    except requests.RequestException as exc:
        raise ProtheusApiError(f"sem resposta de {cfg.base_url}: {exc}") from exc
    if response.status_code in (401, 403):
        raise ProtheusApiError(f"usuário ou senha recusados (HTTP {response.status_code})")
    if response.status_code == 404:
        raise ProtheusApiError(
            f"o servidor respondeu, mas não encontrou {url} (HTTP 404) — confira a URL e o endpoint com a equipe "
            "do Protheus (se o serviço só aceita POST e devolve 404 no GET, o primeiro envio é que confirma)"
        )
    if response.status_code == 405:
        return "endpoint encontrado; ele não aceita GET (HTTP 405), como esperado para o envio por POST"
    if response.status_code >= 500:
        raise ProtheusApiError(f"erro no servidor do Protheus (HTTP {response.status_code}): {response.text[:300]}")
    return f"servidor respondeu (HTTP {response.status_code})"


# --- envio ---------------------------------------------------------------------------------


def post(payload: dict, cfg: ProtheusApiConfig | None = None) -> requests.Response:
    """POST do JSON (UTF-8) no endpoint dos patrimônios. ProtheusApiError quando não há resposta
    (rede, certificado, tempo esgotado) ou o token OAuth2 é recusado; qualquer resposta HTTP é
    devolvida para quem chamou interpretar (atlas/protheus_patrimonios.py)."""
    cfg = cfg or get_config()
    url = cfg.url(cfg.endpoint_path)
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    try:
        return requests.post(url, data=body, headers=headers(cfg), timeout=cfg.timeout_seconds or 30,
                             verify=cfg.verify_tls)
    except requests.RequestException as exc:
        raise ProtheusApiError(f"sem resposta de {url}: {exc}") from exc
