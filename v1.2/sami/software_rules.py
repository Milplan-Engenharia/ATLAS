"""Blacklist/whitelist de softwares (Configurações > Absolute > Softwares) — Módulo 6.

Regra de comparação: o nome cadastrado pelo analista é procurado *dentro* do nome do
software instalado (como devolvido pelo Absolute), sem diferenciar maiúsculas e
ignorando espaços repetidos — "utorrent" pega "uTorrent 3.6", "uTorrent Web" etc.
Assim uma regra cobre todas as versões/edições do mesmo software.

Se um software casa com as duas listas, a blacklist prevalece: inconformidade nunca
fica escondida por uma whitelist ampla demais.
"""
from dataclasses import dataclass

from sami.models import SoftwareRule

STATUS_BLACKLIST = SoftwareRule.BLACKLIST
STATUS_WHITELIST = SoftwareRule.WHITELIST


def normalize_name(name: str | None) -> str:
    return " ".join((name or "").split()).casefold()


@dataclass(frozen=True)
class Classification:
    status: str | None  # STATUS_BLACKLIST | STATUS_WHITELIST | None (sem regra)
    rule: str | None  # nome da regra que casou (como cadastrado)


class SoftwareClassifier:
    """Classifica nomes de software pelas regras atuais (com cache por nome, já que o
    mesmo software aparece em centenas de máquinas)."""

    def __init__(self, rules=None):
        rules = SoftwareRule.query.all() if rules is None else rules
        self.blacklist = [(normalize_name(r.name), r.name) for r in rules if r.list_type == STATUS_BLACKLIST]
        self.whitelist = [(normalize_name(r.name), r.name) for r in rules if r.list_type == STATUS_WHITELIST]
        self._cache: dict[str, Classification] = {}

    @staticmethod
    def _match(name: str, rules) -> str | None:
        for needle, label in rules:
            if needle and needle in name:
                return label
        return None

    def classify(self, app_name: str | None) -> Classification:
        key = app_name or ""
        cached = self._cache.get(key)
        if cached is None:
            name = normalize_name(key)
            rule = self._match(name, self.blacklist)
            if rule:
                cached = Classification(STATUS_BLACKLIST, rule)
            else:
                rule = self._match(name, self.whitelist)
                cached = Classification(STATUS_WHITELIST if rule else None, rule)
            self._cache[key] = cached
        return cached
