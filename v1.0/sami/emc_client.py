"""Cliente da API "Itens Contrato" da EMC (fornecedor do Absolute).

Referência: Documentação/API_Itens_Contrato.pdf fornecido pela EMC. Fluxo:
1. POST /v1/token?cnpj_cpf=...&chave_api=... -> {"token", "validade"}
2. GET /v1/itenscontrato com "Authorization: Bearer <token>" -> lista de itens
   de contrato (imobilizado, numeroContrato, serie, modelo, valor, dataInicio, cnpj).

A "serie" é a chave de conciliação com o número de série do Absolute/Protheus.

O domínio da EMC fica atrás de um WAF (Sucuri) que bloqueia com HTTP 403 requisições
cujo User-Agent identifica uma biblioteca HTTP automatizada (ex.: "python-requests"),
mesmo antes de qualquer validação de credenciais. Por isso todo request envia um
User-Agent/Accept de navegador comum — sem isso, mesmo credenciais válidas recebem 403.
"""
import requests

BASE_URL = "https://integracao.api.emc.com.br/v1"

# Necessário para não ser bloqueado pelo WAF da EMC antes de chegar na API (ver acima).
BROWSER_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36",
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "pt-BR,pt;q=0.9,en;q=0.8",
}


class EmcApiError(Exception):
    def __init__(self, message, status_code=None):
        super().__init__(message)
        self.status_code = status_code


def _error_message(response) -> str:
    if response.status_code == 401:
        return "Credenciais inválidas"

    content_type = response.headers.get("Content-Type", "")
    if "json" in content_type:
        try:
            body = response.json()
            detail = body.get("message") or body.get("erro") or body.get("error")
            if detail:
                return f"EMC retornou HTTP {response.status_code}: {detail}"
        except ValueError:
            pass

    return f"EMC retornou HTTP {response.status_code}"


class EmcClient:
    def __init__(self, cnpj: str, api_key: str, timeout: int = 30):
        self.cnpj = cnpj
        self.api_key = api_key
        self.timeout = timeout

    def _get_token(self) -> str:
        try:
            response = requests.post(
                f"{BASE_URL}/token",
                params={"cnpj_cpf": self.cnpj, "chave_api": self.api_key},
                headers=BROWSER_HEADERS,
                timeout=self.timeout,
            )
        except requests.RequestException as exc:
            raise EmcApiError(f"Falha de conexão com a EMC: {exc}") from exc

        if response.status_code >= 400:
            raise EmcApiError(_error_message(response), status_code=response.status_code)

        try:
            return response.json()["token"]
        except (ValueError, KeyError) as exc:
            raise EmcApiError("Resposta inesperada da EMC ao gerar token.") from exc

    def test_connection(self) -> None:
        """Levanta EmcApiError se CNPJ/chave da API não forem válidos."""
        self._get_token()

    def list_contract_items(self) -> list[dict]:
        token = self._get_token()

        try:
            response = requests.get(
                f"{BASE_URL}/itenscontrato",
                headers={**BROWSER_HEADERS, "Authorization": f"Bearer {token}"},
                timeout=self.timeout,
            )
        except requests.RequestException as exc:
            raise EmcApiError(f"Falha de conexão com a EMC: {exc}") from exc

        if response.status_code >= 400:
            raise EmcApiError(_error_message(response), status_code=response.status_code)

        return response.json()
