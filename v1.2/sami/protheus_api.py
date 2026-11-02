"""API REST do Protheus — envio de dados do SAMI para o Protheus (Configurações > Conexões >
Protheus > "API REST do Protheus").

Primeiro uso previsto: registrar no Protheus (tabela ZZY) as licenças de software cadastradas
no SAMI (Softwares > Contratados). O envio em si ainda não está ligado a nenhuma tela/tarefa:
aqui ficam a configuração, o teste de conexão e o formato da requisição (`license_payload`),
combinado com a equipe do Protheus antes de o endpoint existir.

Leitura continua pelo SQL Server (sami/protheus.py); esta API é só para gravar.
"""
from base64 import b64encode
from datetime import datetime

import requests

from sami.extensions import db
from sami.models import ProtheusApiConfig, SoftwareLicense
from sami.security import decrypt_secret

LAYOUT_VERSION = "1.0"  # versão do formato do JSON combinado com o Protheus


class ProtheusApiError(Exception):
    pass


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
    """Confere se o REST responde e se as credenciais passam. No OAuth2 pede um token; no
    Basic faz um GET autenticado no endpoint de licenças (404/405 = servidor e login ok,
    endpoint ainda não publicado)."""
    cfg = cfg or get_config()
    if not cfg.is_configured():
        raise ProtheusApiError("informe e salve a URL, o usuário e a senha da API")
    if cfg.auth_type == ProtheusApiConfig.AUTH_OAUTH2:
        get_token(cfg)
        return "token OAuth2 obtido com sucesso"
    try:
        response = requests.get(cfg.url(cfg.licenses_path), headers=headers(cfg),
                                timeout=cfg.timeout_seconds or 30, verify=cfg.verify_tls)
    except requests.RequestException as exc:
        raise ProtheusApiError(f"sem resposta de {cfg.base_url}: {exc}") from exc
    if response.status_code in (401, 403):
        raise ProtheusApiError(f"usuário ou senha recusados (HTTP {response.status_code})")
    if response.status_code in (404, 405):
        return f"servidor respondeu e aceitou o login; o endpoint {cfg.licenses_path} ainda não existe (HTTP {response.status_code})"
    if response.status_code >= 500:
        raise ProtheusApiError(f"erro no servidor do Protheus (HTTP {response.status_code}): {response.text[:300]}")
    return f"servidor respondeu (HTTP {response.status_code})"


# --- formato do envio das licenças ----------------------------------------------------


def _date(value) -> str:
    return value.strftime("%Y%m%d") if value else ""  # data no padrão do Protheus (AAAAMMDD)


def license_item(lic: SoftwareLicense, key: str | None) -> dict:
    """Uma licença no formato da tabela ZZY (colunas da VIEW_BI_TI_SOFT).

    Sem IDENT: na view ele é a junção com outra tabela (centro de custo, matrícula e nome do
    colaborador) e não é gravado pelo SAMI — o vínculo com o colaborador será tratado à parte.
    """
    return {
        "ZZY_GRUPO": lic.grupo or "",
        # Licença que veio do Protheus mantém o código de lá (atualiza o mesmo registro da ZZY);
        # o código padronizado do SAMI vai no bloco "sami".
        "ZZY_CODIGO": lic.codigo_legado or lic.codigo,
        "ZZY_DESCRI": lic.descricao or "",
        "ZZY_LICENC": key or "",
        "ZZY_LOCADO": "" if lic.locado is None else ("S" if lic.locado else "N"),
        "ZZY_NF": lic.nota_fiscal or "",
        "ZZY_FORNEC": lic.fornecedor or "",
        "ZZY_DTNF": _date(lic.data_nf),
        "ZZY_DTFIM": _date(lic.data_fim),
        "ZZY_FILCOM": lic.filial_compra or "",
        "ZZY_STATUS": lic.status or "",
        "sami": {
            "id": lic.id,
            "codigo": lic.codigo,
            "perpetua": lic.perpetua,
            "valor": None if lic.valor_centavos is None else round(lic.valor_centavos / 100, 2),
            "atualizadoEm": (lic.updated_at or lic.created_at or datetime.utcnow()).strftime("%Y-%m-%dT%H:%M:%SZ"),
        },
    }


def license_payload(items: list[tuple[SoftwareLicense, str | None]], performed_by: str, operation: str = "upsert") -> dict:
    """Corpo do POST <licenses_path>: lote de licenças (inclusão/alteração por ZZY_CODIGO)."""
    return {
        "origem": "SAMI",
        "versaoLayout": LAYOUT_VERSION,
        "operacao": operation,  # "upsert" (inclui ou altera pelo código) | "delete"
        "enviadoEm": datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ"),
        "enviadoPor": performed_by,
        "itens": [license_item(lic, key) for lic, key in items],
    }
