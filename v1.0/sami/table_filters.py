"""Filtros por coluna, reutilizáveis pelas telas de listagem dos módulos.

Cada módulo define suas próprias colunas filtráveis (um dict coluna -> função que
extrai o valor daquela coluna de uma linha) e usa `read_filters_from_args` +
`apply_filters` para aplicar os filtros vindos da querystring (`?f_<coluna>=...`).

Dois tipos de filtro:
- texto (padrão): "contém", sem diferenciar maiúsculas — para colunas de valor livre
  (nome da máquina, série, usuário, patrimônio).
- opções (`choice_columns`): colunas com um conjunto conhecido de valores (módulo,
  ação, status, filial, última ação...). A tela oferece caixas de marcar
  (`templates/_filters.html::choice_filter`) e a querystring repete o parâmetro, um
  por opção marcada (`?f_status=success&f_status=failed`); a linha passa se o valor
  exato estiver entre os marcados. `NONE_CHOICE` representa "sem valor".
"""
from flask import request

NONE_CHOICE = "__none__"


def read_filters_from_args(columns: list[str], choice_columns: tuple[str, ...] = ()) -> dict:
    filters = {}
    for col in columns:
        if col in choice_columns:
            filters[col] = [v for v in request.args.getlist(f"f_{col}") if v]
        else:
            filters[col] = request.args.get(f"f_{col}", "").strip()
    return filters


def apply_filters(rows, filters: dict, getters: dict[str, callable]) -> list:
    active = {col: needle for col, needle in filters.items() if needle}
    if not active:
        return rows

    def matches(row) -> bool:
        for col, needle in active.items():
            getter = getters.get(col)
            if getter is None:
                continue
            value = getter(row)
            if isinstance(needle, list):
                key = str(value) if value not in (None, "") else NONE_CHOICE
                if key not in needle:
                    return False
            elif value is None or needle.lower() not in str(value).lower():
                return False
        return True

    return [row for row in rows if matches(row)]


def choice_options(values, labels: dict[str, str] | None = None, none_label: str | None = None) -> list[tuple]:
    """Lista (valor, rótulo) para `choice_filter`, sem repetição, ordenada pelo rótulo.

    `none_label` acrescenta no fim a opção "sem valor" (NONE_CHOICE), para filtrar linhas
    com a coluna vazia (ex.: máquina sem filial mapeada).
    """
    labels = labels or {}
    distinct = {str(v) for v in values if v not in (None, "")}
    options = sorted(((v, labels.get(v, v)) for v in distinct), key=lambda o: o[1].lower())
    if none_label:
        options.append((NONE_CHOICE, none_label))
    return options
