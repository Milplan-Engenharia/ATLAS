"""Provedores de IA das Novidades (atlas/patch_notes.py). Só `requests` (o servidor instala offline).

Hoje: Google Gemini (generateContent com resposta JSON estruturada). Para outro provedor (ex.:
Claude), basta uma classe com `generate` e `test` registrada em PROVIDERS e o rótulo em
PatchNoteConfig.PROVIDER_LABELS.

A chave vai só no cabeçalho `x-goog-api-key`, nunca na URL, e nunca aparece nas mensagens de erro.
"""
import json
import re

import requests

TIMEOUT = 90


class ProviderError(Exception):
    """Falha da IA com mensagem pronta para o editor (sem a chave nem detalhes internos)."""


class GeminiProvider:
    BASE = "https://generativelanguage.googleapis.com/v1beta/models/"

    def __init__(self, api_key: str, model: str):
        self.api_key = api_key
        self.model = re.sub(r"^models/", "", (model or "").strip())
        if not re.fullmatch(r"[\w.\-]+", self.model):
            raise ProviderError("Nome de modelo inválido (Configurações > Patch notes).")

    def _headers(self) -> dict:
        return {"x-goog-api-key": self.api_key, "Content-Type": "application/json"}

    @staticmethod
    def _error(response) -> ProviderError:
        status = response.status_code
        try:
            detail = (response.json().get("error") or {}).get("message", "")
        except ValueError:
            detail = ""
        detail = re.sub(r"AIza[\w\-]+", "(chave)", detail)[:300]
        if status == 429:
            return ProviderError("Cota da API do Gemini esgotada no momento (HTTP 429). Tente mais tarde.")
        if status in (401, 403):
            return ProviderError(f"Chave de API recusada pelo Gemini (HTTP {status}). {detail}".strip())
        if status == 404:
            return ProviderError(f"Modelo não encontrado no Gemini (HTTP 404). Confira o nome do modelo. {detail}".strip())
        return ProviderError(f"O Gemini respondeu HTTP {status}. {detail}".strip())

    def test(self) -> str:
        try:
            response = requests.get(self.BASE + self.model, headers=self._headers(), timeout=20)
        except requests.RequestException as exc:
            raise ProviderError(f"Sem resposta do Gemini ({exc.__class__.__name__}). Confira a liberação de saída "
                                "para generativelanguage.googleapis.com.") from None
        if response.status_code != 200:
            raise self._error(response)
        data = response.json()
        return f"Conexão OK: {data.get('displayName') or self.model}."

    def generate(self, system: str, user: str, schema: dict) -> dict:
        body = {
            "systemInstruction": {"parts": [{"text": system}]},
            "contents": [{"role": "user", "parts": [{"text": user}]}],
            "generationConfig": {"responseMimeType": "application/json", "responseSchema": schema, "temperature": 0.7},
        }
        try:
            response = requests.post(self.BASE + self.model + ":generateContent", headers=self._headers(),
                                     json=body, timeout=TIMEOUT)
        except requests.Timeout:
            raise ProviderError(f"O Gemini não respondeu em {TIMEOUT} s.") from None
        except requests.RequestException as exc:
            raise ProviderError(f"Sem resposta do Gemini ({exc.__class__.__name__}).") from None
        if response.status_code != 200:
            raise self._error(response)
        try:
            data = response.json()
            candidate = data["candidates"][0]
            text = "".join(p.get("text", "") for p in candidate["content"]["parts"])
            return json.loads(text)
        except (ValueError, KeyError, IndexError, TypeError):
            reason = ""
            try:
                reason = data.get("promptFeedback", {}).get("blockReason") or data["candidates"][0].get("finishReason", "")
            except Exception:
                pass
            raise ProviderError(f"Resposta do Gemini fora do formato esperado{f' ({reason})' if reason else ''}.") from None


PROVIDERS = {"gemini": GeminiProvider}


def _provider(cfg):
    from atlas.patch_notes import api_key

    key = api_key(cfg)
    if not key:
        raise ProviderError("Sem chave de API configurada.")
    cls = PROVIDERS.get(cfg.provider)
    if cls is None:
        raise ProviderError("Provedor de IA ainda não implementado.")
    return cls(key, cfg.model)


def generate(cfg, system: str, user: str, schema: dict) -> dict:
    return _provider(cfg).generate(system, user, schema)


def test_connection(cfg) -> str:
    return _provider(cfg).test()
