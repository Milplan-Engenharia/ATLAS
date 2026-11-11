"""Preferências de tela por usuário (tabela `user_preferences`, valor em JSON).

Uso: `get_pref(user_id, "modulo6.query", {})` / `set_pref(user_id, "modulo6.query", {...})`.
`set_pref` faz commit — preferência é gravada na hora, independente do resto da requisição.
"""
import json

from atlas.extensions import db
from atlas.models import UserPreference


def get_pref(user_id: int, key: str, default=None):
    pref = UserPreference.query.filter_by(user_id=user_id, key=key).first()
    if pref is None:
        return default
    try:
        return json.loads(pref.value)
    except ValueError:
        return default


def set_pref(user_id: int, key: str, value) -> None:
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True)
    pref = UserPreference.query.filter_by(user_id=user_id, key=key).first()
    if pref is None:
        db.session.add(UserPreference(user_id=user_id, key=key, value=encoded))
    elif pref.value == encoded:
        return  # nada mudou: evita escrita no banco a cada abertura da tela
    else:
        pref.value = encoded
    db.session.commit()
