"""Cliente da API do Sophos Central — só leitura (módulo Endpoint de Segurança).

Referência: developer.sophos.com (Getting started as a tenant, Endpoint API v1).

- Token: POST https://id.sophos.com/api/v2/oauth2/token (client_credentials, scope=token);
  guardado em memória até perto de expirar (`expires_in`, normalmente 3600 s).
- GET https://api.central.sophos.com/whoami/v1: id do tenant (header X-Tenant-ID) e
  `apiHosts.dataRegion`, a base de todas as outras chamadas.
- GET {dataRegion}/endpoint/v1/endpoints?view=full: máquinas, paginadas por
  `pageFromKey` / `pages.nextKey`.
- GET {dataRegion}/endpoint/v1/policies: políticas (nome, tipo, appliesTo), paginadas por
  `page` / `pages.total`.

Limites da API: 100 consultas/min (picos até 300), 200.000/dia. HTTP 429 (e 5xx passageiros)
são repetidos com espera exponencial, respeitando o Retry-After quando vier.

TRAVA DE ESCRITA: nesta fase o ATLAS só LÊ o Sophos (a atribuição de políticas fica para
depois). `_request` só aceita GET; o único POST permitido é o do token, no `id.sophos.com`.
"""
import time
from datetime import datetime, timedelta

import requests

TOKEN_URL = "https://id.sophos.com/api/v2/oauth2/token"
WHOAMI_URL = "https://api.central.sophos.com/whoami/v1"
PAGE_SIZE = 500  # máximo aceito pelo /endpoints
MAX_RETRIES = 5
MAX_PAGES = 1000


class SophosApiError(Exception):
    def __init__(self, message, status_code=None):
        super().__init__(message)
        self.status_code = status_code


class SophosClient:
    def __init__(self, client_id: str, client_secret: str, timeout: int = 60, sleep=time.sleep):
        self.client_id = client_id
        self.client_secret = client_secret
        self.timeout = timeout
        self._sleep = sleep
        self._token: str | None = None
        self._token_expires: datetime | None = None
        self.tenant_id: str | None = None
        self.data_region: str | None = None
        self.id_type: str | None = None

    # --- autenticação -------------------------------------------------------------------

    def token(self) -> str:
        """Token de acesso, renovado 5 min antes de expirar."""
        if self._token and self._token_expires and datetime.utcnow() < self._token_expires:
            return self._token
        try:
            response = requests.post(
                TOKEN_URL,
                data={"grant_type": "client_credentials", "client_id": self.client_id,
                      "client_secret": self.client_secret, "scope": "token"},
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                timeout=self.timeout,
            )
        except requests.RequestException as exc:
            raise SophosApiError(f"Falha de conexão com o Sophos (id.sophos.com): {exc}") from exc
        if response.status_code in (400, 401, 403):
            raise SophosApiError(f"Client ID ou Client Secret recusados pelo Sophos (HTTP {response.status_code}).",
                                 response.status_code)
        if response.status_code >= 400:
            raise SophosApiError(f"Sophos (token) retornou HTTP {response.status_code}.", response.status_code)
        try:
            body = response.json()
        except ValueError as exc:
            raise SophosApiError("Resposta inesperada do Sophos ao pedir o token (não é JSON).") from exc
        token = body.get("access_token")
        if not token:
            raise SophosApiError("O Sophos não devolveu o token de acesso.")
        expires_in = int(body.get("expires_in") or 3600)
        self._token = token
        self._token_expires = datetime.utcnow() + timedelta(seconds=max(expires_in - 300, 60))
        return token

    def whoami(self) -> dict:
        """Tenant (id, idType) e a região de dados — base das outras chamadas."""
        body = self._request(WHOAMI_URL, tenant=False)
        self.tenant_id = body.get("id")
        self.id_type = body.get("idType")
        self.data_region = ((body.get("apiHosts") or {}).get("dataRegion") or "").rstrip("/") or None
        if not self.tenant_id or not self.data_region:
            raise SophosApiError("O whoami do Sophos não devolveu o tenant e a região de dados.")
        if self.id_type and self.id_type != "tenant":
            raise SophosApiError(f"A credencial é de um {self.id_type}, não de um tenant: crie a credencial "
                                 "dentro do Sophos Central da Milplan (tenant).")
        return body

    # --- chamadas ------------------------------------------------------------------------

    def _request(self, url: str, params: dict | None = None, tenant: bool = True, method: str = "GET") -> dict:
        if method != "GET":  # trava: nada de escrita no Sophos nesta fase
            raise SophosApiError("O ATLAS só lê o Sophos: chamadas de escrita estão bloqueadas.")
        headers = {"Authorization": f"Bearer {self.token()}", "Accept": "application/json"}
        if tenant:
            if not self.tenant_id:
                self.whoami()
            headers["X-Tenant-ID"] = self.tenant_id
        wait = 2.0
        for attempt in range(MAX_RETRIES + 1):
            try:
                response = requests.get(url, params=params, headers=headers, timeout=self.timeout)
            except requests.RequestException as exc:
                if attempt == MAX_RETRIES:
                    raise SophosApiError(f"Falha de conexão com o Sophos: {exc}") from exc
                self._sleep(wait)
                wait *= 2
                continue
            if response.status_code in (429, 500, 502, 503, 504) and attempt < MAX_RETRIES:
                retry_after = response.headers.get("Retry-After")
                try:
                    delay = float(retry_after) if retry_after else wait
                except ValueError:
                    delay = wait
                self._sleep(min(delay, 120))
                wait *= 2
                continue
            if response.status_code == 401 and attempt == 0:
                self._token = None  # token expirou no meio: pede outro e repete
                headers["Authorization"] = f"Bearer {self.token()}"
                continue
            break
        if response.status_code in (401, 403):
            raise SophosApiError(f"Acesso negado pelo Sophos (HTTP {response.status_code}): confira a função "
                                 "(role) da credencial.", response.status_code)
        if response.status_code == 429:
            raise SophosApiError("Limite de consultas do Sophos atingido (HTTP 429); tente mais tarde.", 429)
        if response.status_code >= 400:
            raise SophosApiError(f"Sophos retornou HTTP {response.status_code}.", response.status_code)
        try:
            body = response.json()
        except ValueError as exc:
            raise SophosApiError("Resposta inesperada do Sophos (não é JSON).") from exc
        return body if isinstance(body, dict) else {"items": body}

    def list_endpoints(self, view: str = "full") -> list[dict]:
        """Todas as máquinas do tenant (paginação por chave)."""
        if not self.data_region:
            self.whoami()
        url = f"{self.data_region}/endpoint/v1/endpoints"
        params = {"pageSize": PAGE_SIZE, "view": view, "pageTotal": "true"}
        items: list[dict] = []
        for _ in range(MAX_PAGES):
            body = self._request(url, params)
            items.extend(i for i in body.get("items") or [] if isinstance(i, dict))
            next_key = (body.get("pages") or {}).get("nextKey")
            if not next_key:
                break
            params = {"pageSize": PAGE_SIZE, "view": view, "pageFromKey": next_key}
        return items

    def list_policies(self) -> list[dict]:
        """Políticas de endpoint (paginação por número de página)."""
        if not self.data_region:
            self.whoami()
        url = f"{self.data_region}/endpoint/v1/policies"
        items: list[dict] = []
        page = 1
        for _ in range(MAX_PAGES):
            body = self._request(url, {"page": page, "pageSize": 200, "pageTotal": "true"})
            items.extend(i for i in body.get("items") or [] if isinstance(i, dict))
            total = (body.get("pages") or {}).get("total") or 1
            if page >= int(total):
                break
            page += 1
        return items
