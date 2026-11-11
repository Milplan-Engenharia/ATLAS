"""Blacklist/whitelist de softwares (Configurações > Absolute > Softwares) — Módulo 6.

Regra de comparação: o nome cadastrado pelo analista é procurado *dentro* do nome do
software instalado (como devolvido pelo Absolute), sem diferenciar maiúsculas e
ignorando espaços repetidos — "utorrent" pega "uTorrent 3.6", "uTorrent Web" etc.
Assim uma regra cobre todas as versões/edições do mesmo software.

Se um software casa com as duas listas, a blacklist prevalece: inconformidade nunca
fica escondida por uma whitelist ampla demais.
"""
from dataclasses import dataclass

from atlas.extensions import db
from atlas.models import SoftwareRule, SoftwareRuleLog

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


LIST_LABELS = {STATUS_BLACKLIST: "blacklist", STATUS_WHITELIST: "whitelist"}


def clean_rule_name(name: str | None) -> str:
    return " ".join((name or "").split())


def rule_conflict(list_type: str, name: str, rules) -> str | None:
    """Motivo para não cadastrar `name` em `list_type`, ou None se pode.

    Mesma comparação das regras (sem diferenciar maiúsculas/espaços): não duplica a
    regra na mesma lista nem coloca o mesmo nome nas duas listas.
    """
    if list_type not in SoftwareRule.LIST_TYPES:
        return "lista inválida"
    if not name:
        return "nome vazio"
    if len(name) > 255:
        return "nome muito longo (máximo de 255 caracteres)"
    for rule in rules:
        if normalize_name(rule.name) == normalize_name(name):
            label = LIST_LABELS[rule.list_type]
            if rule.list_type == list_type:
                return f"já está na {label}"
            return f"já está na {label} — remova de lá antes"
    return None


def add_rule(list_type: str, name: str, performed_by: str, origin: str, reverts_log_id: int | None = None) -> SoftwareRule:
    """Cadastra a regra e grava o log (sem commit). Validar antes com rule_conflict."""
    rule = SoftwareRule(list_type=list_type, name=name, created_by=performed_by)
    db.session.add(rule)
    db.session.add(
        SoftwareRuleLog(
            action=SoftwareRuleLog.ACTION_ADD,
            list_type=list_type,
            name=name,
            origin=origin,
            performed_by=performed_by,
            reverts_log_id=reverts_log_id,
        )
    )
    return rule


def remove_rule(rule: SoftwareRule, performed_by: str, origin: str, reverts_log_id: int | None = None) -> None:
    """Remove a regra e grava o log (sem commit)."""
    db.session.add(
        SoftwareRuleLog(
            action=SoftwareRuleLog.ACTION_REMOVE,
            list_type=rule.list_type,
            name=rule.name,
            origin=origin,
            performed_by=performed_by,
            reverts_log_id=reverts_log_id,
        )
    )
    db.session.delete(rule)
