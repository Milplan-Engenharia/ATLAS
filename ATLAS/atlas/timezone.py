"""Fuso horário de exibição do ATLAS: horário de Brasília (America/Sao_Paulo).

Convenção: o banco continua gravando data/hora em **UTC naive** (`datetime.utcnow()`),
como sempre — assim os dados antigos seguem válidos e contas de intervalo (ex.: mínimo de
30 min entre sincronizações) não dependem de fuso. Tudo que é **exibido ou exportado**
passa por `to_brasilia()` (nos templates, pelo filtro `|brt`).

Exceção: `dispatch_items.data_modificacao` (Módulo 5) já é gravado em horário de Brasília,
porque é a data de modificação do arquivo do mapa e é comparado com datas locais do
calendário — ver `file_mtime_brasilia`.

No Windows a base de fusos vem do pacote `tzdata` (requirements.txt).
"""
from datetime import date, datetime, time, timezone
from zoneinfo import ZoneInfo

BRASILIA = ZoneInfo("America/Sao_Paulo")

DISPLAY_FORMAT = "%d/%m/%Y %H:%M"


def to_brasilia(dt_utc: datetime | None) -> datetime | None:
    """UTC naive (padrão do banco) -> horário de Brasília naive, para exibir/exportar."""
    if dt_utc is None:
        return None
    return dt_utc.replace(tzinfo=timezone.utc).astimezone(BRASILIA).replace(tzinfo=None)


def format_brasilia(dt_utc: datetime | None, fmt: str = DISPLAY_FORMAT) -> str:
    """Filtro Jinja `|brt`: `{{ log.created_at|brt }}` ou `{{ x|brt('%d/%m %H:%M') }}`."""
    local = to_brasilia(dt_utc)
    return local.strftime(fmt) if local else ""


def now_brasilia() -> datetime:
    return datetime.now(BRASILIA).replace(tzinfo=None)


def today_brasilia() -> date:
    return datetime.now(BRASILIA).date()


def brasilia_day_start_utc(day: date) -> datetime:
    """00:00 do dia em Brasília, expresso em UTC naive — para filtrar colunas UTC por data local."""
    return datetime.combine(day, time.min, BRASILIA).astimezone(timezone.utc).replace(tzinfo=None)


def file_mtime_brasilia(timestamp: float) -> datetime:
    """Data de modificação de arquivo em horário de Brasília naive, independente do fuso da máquina."""
    return datetime.fromtimestamp(timestamp, BRASILIA).replace(tzinfo=None)
