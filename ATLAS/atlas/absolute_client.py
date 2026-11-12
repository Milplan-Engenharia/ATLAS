"""Cliente da API pública do Absolute (v3).

Referência: https://api.absolute.com/api-doc/doc.html (OpenAPI + guia
"Getting started"). Todas as chamadas usam o mesmo endpoint de ingresso
(`{api_host}/jws/validate`); o método, uri, query-string e payload reais
ficam embutidos e assinados dentro de um JSON Web Signature (JWS) HS256,
gerado por requisição com o token_id/secret_key configurados pelo analista.
"""
import base64
import hashlib
import hmac
import json
import time
from datetime import datetime
from urllib.parse import urlencode

import requests

# Login URL (Secure Endpoint Console) -> host da API, conforme a tabela
# "API access" da documentação do Absolute.
REGIONS = {
    "absolute": {"label": "Global (cc.absolute.com)", "api_host": "api.absolute.com"},
    "us": {"label": "Estados Unidos (cc.us.absolute.com)", "api_host": "api.us.absolute.com"},
    "eu2": {"label": "Europa (cc.eu2.absolute.com)", "api_host": "api.eu2.absolute.com"},
    "in1": {"label": "Índia (cc.in1.absolute.com)", "api_host": "api.in1.absolute.com"},
    "fr1": {"label": "Governo - França (cc.fr1.absolutegov.com)", "api_host": "api.fr1.absolutegov.com"},
}

DEVICE_FIELDS = [
    "deviceUid",
    "esn",
    "deviceName",
    "serialNumber",
    "currentUsername",
    "agentStatus",
    "deviceStatus",
    "operatingSystem",
    "lastConnectedDateTimeUtc",
    # Detalhes da tela Geral (nomes conferidos numa resposta real da API em 2026-10-07).
    "localIp",
    "publicIp",
    "cpu",
    "totalPhysicalRamBytes",
    "geoData",
    # Tipo de gabinete (SMBIOS): 10 = notebook, 3 = desktop — coluna "Tipo" do Envio à Obra.
    "chassisType",
]

# Campos de GET /v3/reporting/applications (softwares instalados por dispositivo — Módulo 6).
APPLICATION_FIELDS = [
    "deviceAppId",
    "deviceUid",
    "appId",
    "appName",
    "appOriginalName",
    "appPublisher",
    "appVersion",
    "installPath",
    "installDateTimeUtc",
    "firstDetectDateTimeUtc",
    "lastScanDateTimeUtc",
]


def parse_absolute_datetime(value: str | None):
    """Converte um datetime ISO 8601 do Absolute (ex.: "2026-09-22T22:58:22.470Z")
    para um datetime naive em UTC, no mesmo padrão usado no resto do ATLAS."""
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).replace(tzinfo=None)
    except ValueError:
        return None


class AbsoluteApiError(Exception):
    def __init__(self, message, status_code=None, details=None):
        super().__init__(message)
        self.status_code = status_code
        self.details = details


def _b64url(raw_bytes: bytes) -> str:
    return base64.urlsafe_b64encode(raw_bytes).rstrip(b"=").decode("ascii")


def _build_jws(token_id: str, secret_key: str, method: str, uri: str, query_string: str, payload: dict) -> str:
    header = {
        "alg": "HS256",
        "kid": token_id,
        "method": method,
        "content-type": "application/json",
        "uri": uri,
        "query-string": query_string,
        "issuedAt": int(time.time() * 1000),
    }
    body = {"data": payload} if payload else {"data": {}}

    header_b64 = _b64url(json.dumps(header, separators=(",", ":")).encode("utf-8"))
    payload_b64 = _b64url(json.dumps(body, separators=(",", ":")).encode("utf-8"))

    signing_input = f"{header_b64}.{payload_b64}".encode("ascii")
    signature = hmac.new(secret_key.encode("utf-8"), signing_input, hashlib.sha256).digest()
    signature_b64 = _b64url(signature)

    return f"{header_b64}.{payload_b64}.{signature_b64}"


class AbsoluteClient:
    def __init__(self, token_id: str, secret_key: str, region: str = "absolute", timeout: int = 30):
        if region not in REGIONS:
            raise ValueError(f"Região Absolute desconhecida: {region}")
        self.token_id = token_id
        self.secret_key = secret_key
        self.region = region
        self.timeout = timeout
        self.validate_url = f"https://{REGIONS[region]['api_host']}/jws/validate"

    def _request(self, method: str, uri: str, query_params: dict | None = None, payload: dict | None = None):
        query_params = query_params or {}
        query_string = urlencode(query_params, doseq=True)
        jws = _build_jws(self.token_id, self.secret_key, method, uri, query_string, payload or {})

        try:
            response = requests.post(
                self.validate_url,
                data=jws,
                headers={"content-type": "text/plain"},
                timeout=self.timeout,
            )
        except requests.RequestException as exc:
            raise AbsoluteApiError(f"Falha de conexão com o Absolute: {exc}") from exc

        if response.status_code >= 400:
            details = None
            message = f"Absolute retornou HTTP {response.status_code}"
            try:
                body = response.json()
                message = body.get("message", message)
                details = body.get("details")
            except ValueError:
                pass
            raise AbsoluteApiError(message, status_code=response.status_code, details=details)

        if not response.content:
            return {}
        return response.json()

    def test_connection(self) -> None:
        """Levanta AbsoluteApiError se as credenciais não forem válidas."""
        self._request("GET", "/v3/reporting/devices", query_params={"pageSize": "1", "select": "deviceUid"})

    def list_devices(self, page_size: int = 200, max_pages: int = 100) -> list[dict]:
        """Retorna todos os dispositivos (paginado) com os campos usados pelo ATLAS."""
        devices: list[dict] = []
        next_page = None

        for _ in range(max_pages):
            params = {"pageSize": str(page_size), "select": ",".join(DEVICE_FIELDS)}
            if next_page:
                params["nextPage"] = next_page

            result = self._request("GET", "/v3/reporting/devices", query_params=params)
            devices.extend(result.get("data", []))

            next_page = (result.get("metadata") or {}).get("pagination", {}).get("nextPage")
            if not next_page:
                break

        return devices

    def list_applications(self, page_size: int = 10000, max_pages: int = 500) -> list[dict]:
        """Softwares instalados em todos os dispositivos (uma linha por dispositivo x
        aplicativo), paginado como list_devices. 10000 é o pageSize máximo da API."""
        applications: list[dict] = []
        next_page = None

        for _ in range(max_pages):
            params = {"pageSize": str(page_size), "select": ",".join(APPLICATION_FIELDS)}
            if next_page:
                params["nextPage"] = next_page

            result = self._request("GET", "/v3/reporting/applications", query_params=params)
            applications.extend(result.get("data", []))

            next_page = (result.get("metadata") or {}).get("pagination", {}).get("nextPage")
            if not next_page:
                break

        return applications

    def freeze_devices(self, device_uids: list[str], request_title: str, message: str = "", message_name: str = ""):
        payload = {
            "requestTitle": request_title,
            "deviceUids": device_uids,
            "freezeDefinition": {"deviceFreezeType": "OnDemand"},
            "passcodeDefinition": {"option": "RandomForEach"},
        }
        if message:
            payload["message"] = message
        if message_name:
            payload["messageName"] = message_name

        return self._request("POST", "/v3/actions/requests/freeze", payload=payload)

    def freeze_request_actions(self, request_uid: str, max_pages: int = 20) -> list[dict]:
        """Ações de uma requisição de bloqueio: uma por máquina, com `statuses` (histórico da
        ação: FreezeRequested, RemoveRequested, Removed...) e `configuration.passcodeClear` (o
        código de desbloqueio daquela máquina, em texto — dado sensível).

        Caminho conferido no SRVTIRPA em 12/11/2026 (`/v3/actions/requests/freeze/{uid}` dá 404)."""
        actions: list[dict] = []
        next_page = None
        for _ in range(max_pages):
            params = {"nextPage": next_page} if next_page else {}
            result = self._request("GET", f"/v3/actions/freeze/requests/{request_uid}", query_params=params)
            actions.extend(result.get("data") or [])
            next_page = ((result.get("metadata") or {}).get("pagination") or {}).get("nextPage")
            if not next_page:
                break
        return actions

    def remove_freeze(self, device_uids: list[str]):
        payload = {
            "deviceUids": device_uids,
            "removeScheduled": True,
            "removeOffline": True,
        }
        return self._request("POST", "/v3/actions/freeze/remove-freeze", payload=payload)
