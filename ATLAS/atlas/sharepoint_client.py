"""Leitura da lista do SharePoint (solicitações de desbloqueio) pelo Microsoft Graph.

Login de aplicativo (OAuth 2.0 client credentials) com um registro de aplicativo do
Microsoft Entra ID. Permissão recomendada: Microsoft Graph > Application > Sites.Selected,
com acesso de leitura concedido só ao site da lista (o ATLAS não grava nada no SharePoint).

Endpoints usados:
- POST https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token
- GET /sites/{host}:/{caminho-do-site}           (resolve o site pela URL)
- GET /sites/{site-id}/lists                      (listas do site)
- GET /sites/{site-id}/lists/{list-id}/columns    (colunas, para apontar os campos)
- GET /sites/{site-id}/lists/{list-id}/items?expand=fields  (respostas, paginado)
"""
import time
from urllib.parse import quote, urlparse

import requests

GRAPH = "https://graph.microsoft.com/v1.0"
LOGIN = "https://login.microsoftonline.com"


class SharePointError(Exception):
    pass


class SharePointClient:
    # Dica acrescentada aos erros 401/403 do Graph (sobrescrita por quem reusa o cliente).
    PERMISSION_HINT = "o aplicativo tem permissão de leitura neste site? Sites.Selected/Sites.Read.All"

    def __init__(self, tenant_id: str, client_id: str, client_secret: str, timeout: int = 30):
        self.tenant_id = tenant_id.strip()
        self.client_id = client_id.strip()
        self.client_secret = client_secret
        self.timeout = timeout
        self._token = None
        self._token_expires = 0.0

    # --- autenticação ---------------------------------------------------------------
    def _get_token(self) -> str:
        if self._token and time.time() < self._token_expires - 60:
            return self._token
        try:
            response = requests.post(
                f"{LOGIN}/{quote(self.tenant_id)}/oauth2/v2.0/token",
                data={
                    "grant_type": "client_credentials",
                    "client_id": self.client_id,
                    "client_secret": self.client_secret,
                    "scope": "https://graph.microsoft.com/.default",
                },
                timeout=self.timeout,
            )
        except requests.RequestException as exc:
            raise SharePointError(f"Falha de conexão com o login da Microsoft: {exc}") from exc
        body = _json(response)
        if response.status_code != 200:
            detail = body.get("error_description") or body.get("error") or f"HTTP {response.status_code}"
            raise SharePointError(f"Login recusado pela Microsoft: {detail.splitlines()[0]}")
        self._token = body["access_token"]
        self._token_expires = time.time() + int(body.get("expires_in", 3600))
        return self._token

    def access_token(self) -> str:
        """Token do Graph para outras chamadas com o mesmo aplicativo (envio de e-mail — atlas/mailer.py)."""
        return self._get_token()

    def _get(self, url: str, params: dict | None = None) -> dict:
        if not url.startswith("http"):
            url = GRAPH + url
        try:
            response = requests.get(
                url, params=params, headers={"Authorization": f"Bearer {self._get_token()}"}, timeout=self.timeout
            )
        except requests.RequestException as exc:
            raise SharePointError(f"Falha de conexão com o Microsoft Graph: {exc}") from exc
        body = _json(response)
        if response.status_code >= 400:
            error = body.get("error") or {}
            message = error.get("message") or f"HTTP {response.status_code}"
            if response.status_code in (401, 403):
                message += f" ({self.PERMISSION_HINT})"
            raise SharePointError(f"Microsoft Graph: {message}")
        return body

    # --- site / lista / colunas -----------------------------------------------------------
    def resolve_site(self, site_url: str) -> dict:
        """{"id", "displayName", "webUrl"} do site a partir da URL
        (ex.: https://milplan.sharepoint.com/sites/TI)."""
        parsed = urlparse(site_url.strip())
        if parsed.scheme != "https" or not parsed.netloc.endswith(".sharepoint.com"):
            raise SharePointError("Informe a URL do site do SharePoint (https://<empresa>.sharepoint.com/sites/<site>).")
        path = parsed.path.rstrip("/")
        # Remove sufixos comuns quando a URL copiada é de uma lista ou página.
        for marker in ("/Lists/", "/SitePages/", "/Shared Documents", "/Documentos Compartilhados", "/_layouts/"):
            if marker.lower() in path.lower():
                path = path[: path.lower().index(marker.lower())]
        site = self._get(f"/sites/{parsed.netloc}:{quote(path) or '/'}", {"$select": "id,displayName,webUrl"})
        return {"id": site["id"], "displayName": site.get("displayName"), "webUrl": site.get("webUrl")}

    def lists(self, site_id: str) -> list[dict]:
        body = self._get(f"/sites/{site_id}/lists", {"$select": "id,displayName,webUrl,list"})
        return [
            {"id": item["id"], "displayName": item.get("displayName"), "webUrl": item.get("webUrl")}
            for item in body.get("value", [])
            if not (item.get("list") or {}).get("hidden")
        ]

    def columns(self, site_id: str, list_id: str) -> list[dict]:
        """Colunas editáveis da lista: [{"name" (interno), "displayName"}]."""
        body = self._get(f"/sites/{site_id}/lists/{list_id}/columns")
        result = []
        for col in body.get("value", []):
            if col.get("readOnly") or col.get("hidden"):
                continue
            result.append({"name": col["name"], "displayName": col.get("displayName") or col["name"]})
        return result

    def items(self, site_id: str, list_id: str, page_size: int = 200, max_pages: int = 100) -> list[dict]:
        """Todos os itens da lista com os campos (paginado)."""
        items: list[dict] = []
        url = f"/sites/{site_id}/lists/{list_id}/items"
        params = {"expand": "fields", "$top": str(page_size)}
        for _ in range(max_pages):
            body = self._get(url, params)
            items.extend(body.get("value", []))
            url = body.get("@odata.nextLink")
            params = None  # o nextLink já traz a querystring
            if not url:
                break
        return items


def _json(response) -> dict:
    try:
        body = response.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}
