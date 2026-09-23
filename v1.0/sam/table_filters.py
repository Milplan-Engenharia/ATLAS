"""Filtro de texto por coluna, reutilizável pelas telas de listagem dos módulos.

Cada módulo define suas próprias colunas filtráveis (um dict coluna -> função
que extrai o valor daquela coluna de uma linha) e usa `read_filters_from_args`
+ `apply_filters` para aplicar os filtros vindos da querystring (`?f_<coluna>=...`).
"""
from flask import request


def read_filters_from_args(columns: list[str]) -> dict[str, str]:
    return {col: request.args.get(f"f_{col}", "").strip() for col in columns}


def apply_filters(rows, filters: dict[str, str], getters: dict[str, callable]) -> list:
    active = {col: needle for col, needle in filters.items() if needle}
    if not active:
        return rows

    def matches(row) -> bool:
        for col, needle in active.items():
            getter = getters.get(col)
            if getter is None:
                continue
            value = getter(row)
            if value is None or needle.lower() not in str(value).lower():
                return False
        return True

    return [row for row in rows if matches(row)]
