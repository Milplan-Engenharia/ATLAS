"""Cliente da API do Easy Inventory (inventário de computadores e softwares instalados).

Referência: "Documentação Geral/API_Easy_Inventory.pdf" (Easy Inventory - API v.1). Todas as
consultas são GET em https://api.easyinventory.com.br/v1/<recurso>?token=<token>, paginadas:
`page=0` devolve só `totalPages`; as páginas com dados vão de 1 a totalPages, em `records`.

Usadas pelo ATLAS (tela Softwares, blacklist/whitelist):
- API.004 `computer`: computadores — o ATLAS guarda só id, número de série e `lastInventory`;
- API.005 `computer/software`: uma linha por computador x software (`idComputer`, `idSoftware`);
- API.027 `software`: catálogo (nome, fornecedor, versão) para dar nome ao `idSoftware`.

Número de série: a documentação não traz um campo "número de série" no computador. O ATLAS
procura um campo de nome conhecido (serialNumber, serial, serie...) e, sem ele, um campo
personalizado (`fields`) com "série"/"serial" no nome — ou o campo informado em
Configurações > Conexões > Easy Inventory (`EasyInventoryCredential.serial_field`).
"""
import re
import time
import unicodedata

import requests

BASE_URL = "https://api.easyinventory.com.br/v1"

# Nomes de campo (sem diferenciar maiúsculas) aceitos como número de série do computador.
SERIAL_KEYS = ("serialnumber", "serial", "serie", "numeroserie", "numserie", "nserie", "biosserial",
               "serialbios", "servicetag")
SERIAL_FIELD_RE = re.compile(r"s[eé]rie|serial|service ?tag", re.IGNORECASE)


RATE_LIMIT_WAIT = 31  # segundos: intervalo mínimo da API entre consultas iguais


class EasyInventoryApiError(Exception):
    def __init__(self, message, status_code=None):
        super().__init__(message)
        self.status_code = status_code


def _plain(text: str) -> str:
    text = unicodedata.normalize("NFKD", text or "")
    return "".join(c for c in text if c.isalnum() and not unicodedata.combining(c)).casefold()


def serial_from(computer: dict, field_name: str | None = None) -> str | None:
    """Número de série do computador (dict de `records` do API.004), ou None.

    Com `field_name`: esse campo do computador ou o campo personalizado (`fields[].name`) com
    esse nome. Sem ele: o primeiro campo de nome conhecido (SERIAL_KEYS) ou campo personalizado
    com "série"/"serial" no nome."""
    def clean(value):
        value = " ".join(str(value or "").split())
        return value or None

    custom = [f for f in computer.get("fields") or [] if isinstance(f, dict)]
    if field_name:
        wanted = _plain(field_name)
        for key, value in computer.items():
            if _plain(key) == wanted and not isinstance(value, (dict, list)):
                return clean(value)
        return next((clean(f.get("value")) for f in custom if _plain(f.get("name") or "") == wanted), None)
    for key, value in computer.items():
        if _plain(key) in SERIAL_KEYS and not isinstance(value, (dict, list)) and clean(value):
            return clean(value)
    for f in custom:
        if SERIAL_FIELD_RE.search(f.get("name") or "") and clean(f.get("value")):
            return clean(f.get("value"))
    return None


class EasyInventoryClient:
    def __init__(self, token: str, id_company: int | None = None, base_url: str | None = None, timeout: int = 60):
        self.token = token
        self.id_company = id_company
        self.base_url = (base_url or BASE_URL).rstrip("/")
        self.timeout = timeout

    def _get(self, resource: str, **params) -> dict:
        query = {"token": self.token, **{k: v for k, v in params.items() if v is not None}}
        if self.id_company:
            query["idCompany"] = self.id_company
        for attempt in range(3):
            try:
                response = requests.get(f"{self.base_url}/{resource}", params=query, timeout=self.timeout,
                                        headers={"Accept": "application/json"})
            except requests.RequestException as exc:
                if attempt == 2:
                    raise EasyInventoryApiError(f"Falha de conexão com o Easy Inventory: {exc}") from exc
                time.sleep(2 * (attempt + 1))
                continue
            if response.status_code in (429, 502, 503, 504) and attempt < 2:
                time.sleep(5 * (attempt + 1))
                continue
            # A API recusa (HTTP 500) a mesma consulta repetida em menos de 30 s ("Difference (26)
            # between request must be greater than 30 seconds") — ex.: "Atualizar dados" seguido.
            if response.status_code == 500 and "30 seconds" in response.text and attempt < 2:
                time.sleep(RATE_LIMIT_WAIT)
                continue
            break
        if response.status_code == 404:
            return {}  # API.00x: "404: Não Encontrado" = nada nesta consulta/página
        if response.status_code >= 400:
            detail = ""
            try:
                body = response.json()
                detail = body.get("errorDescription") or body.get("message") or ""
            except ValueError:
                pass
            if response.status_code in (401, 403):
                raise EasyInventoryApiError(f"Token recusado pelo Easy Inventory (HTTP {response.status_code}){': ' + detail if detail else ''}",
                                            response.status_code)
            raise EasyInventoryApiError(f"Easy Inventory retornou HTTP {response.status_code}{': ' + detail if detail else ''}",
                                        response.status_code)
        try:
            data = response.json()
        except ValueError as exc:
            raise EasyInventoryApiError("Resposta inesperada do Easy Inventory (não é JSON).") from exc
        if isinstance(data, dict) and data.get("errorCode") and not data.get("records"):
            raise EasyInventoryApiError(f"Easy Inventory: {data.get('errorDescription') or data.get('errorCode')}")
        return data if isinstance(data, dict) else {"records": data}

    def total_pages(self, resource: str, **params) -> int:
        try:
            return int(self._get(resource, page=0, **params).get("totalPages") or 0)
        except (TypeError, ValueError):
            return 0

    def page(self, resource: str, page: int, **params) -> list[dict]:
        records = self._get(resource, page=page, **params).get("records") or []
        return [r for r in records if isinstance(r, dict)]

    def list_all(self, resource: str, max_pages: int = 5000, **params) -> list[dict]:
        pages = self.total_pages(resource, **params)
        records: list[dict] = []
        for number in range(1, min(pages, max_pages) + 1):
            records.extend(self.page(resource, number, **params))
        return records

    def list_computers(self) -> list[dict]:
        return self.list_all("computer")

    def list_computer_software(self) -> list[dict]:
        return self.list_all("computer/software")

    def list_logons(self) -> list[dict]:
        """API.015 logon: {id, name} de todos os logons ("usuário@DOMÍNIO"), numa consulta só
        (sem paginação). O computador aponta para cá em `idLogon` (usuário logado)."""
        return self._get("logon").get("records") or []

    def list_software(self) -> list[dict]:
        return self.list_all("software")
