"""Agendamentos do ATLAS (horário de Brasília): e-mails automáticos (atlas/notifications.py) e
atualização automática das fontes de dados (Configurações > Conexões).

Um agendamento é um `ScheduleMixin` (models.py): diário em dias da semana escolhidos,
semanal, mensal ou — só nas fontes de dados — "a cada N minutos". As tarefas agendadas do
Windows rodam a cada poucos minutos e só executam quando está na hora:

- fontes: cada tarefa ("ATLAS - Absolute", "ATLAS - EMC", "ATLAS - Softwares",
  "ATLAS - Solicitacoes", "ATLAS - Comprovantes", "ATLAS - NFs EMC", "ATLAS - Protheus", "ATLAS - Licencas M365",
  "ATLAS - Snapshot Microsoft", "ATLAS - Snapshot EMC", "ATLAS - Sophos") chama seu script com `--agendado`, que pede `claim(fonte)` antes de
  trabalhar. Rodado à mão (sem `--agendado`), o script executa na hora, como sempre;
- e-mails: "ATLAS - E-mails" (scripts/enviar_emails.py -> notifications.run_scheduled).

Horário fixo perdido (servidor desligado) ainda sai se o atraso for de até CATCH_UP; depois
disso, espera a próxima ocorrência.
"""
import calendar
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from atlas.config import is_test_mode
from atlas.extensions import db
from atlas.models import EmcReceiptConfig, EmcSnapshot, M365Snapshot, SharePointConfig, SourceSchedule, SyncState
from atlas.timezone import now_brasilia, to_brasilia

CATCH_UP = timedelta(hours=12)
# As tarefas não rodam exatamente no mesmo segundo (o Python leva alguns segundos para subir):
# intervalo de 60 min com última execução às 10:00:20 ainda deve rodar no tique das 11:00:05.
# Menor que o tique mais curto (1 min, SharePoint), senão um intervalo de 2 min rodaria a cada 1.
INTERVAL_TOLERANCE = timedelta(seconds=20)

WEEKDAY_LABELS = ["Segunda", "Terça", "Quarta", "Quinta", "Sexta", "Sábado", "Domingo"]
WEEKDAY_SHORT = ["Seg", "Ter", "Qua", "Qui", "Sex", "Sáb", "Dom"]
TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
MAX_INTERVAL_MINUTES = 7 * 1440


# --- regras de calendário (qualquer ScheduleMixin) ---------------------------------------


def _parse_time(value: str) -> tuple[int, int]:
    hour, _, minute = (value or "08:00").partition(":")
    return int(hour), int(minute or 0)


def _runs_on(cfg, day) -> bool:
    if cfg.frequency == cfg.FREQ_DAILY:
        return day.weekday() in cfg.weekday_list
    if cfg.frequency == cfg.FREQ_MONTHLY:
        last_day = calendar.monthrange(day.year, day.month)[1]
        return day.day == min(cfg.month_day or 1, last_day)
    return day.weekday() == (cfg.week_day or 0)


def _occurrence(cfg, day) -> datetime:
    hour, minute = _parse_time(cfg.send_time)
    return datetime(day.year, day.month, day.day, hour, minute)


def last_occurrence(cfg, now_local: datetime) -> datetime | None:
    """Ocorrência mais recente (Brasília) até agora."""
    for back in range(0, 63):
        day = (now_local - timedelta(days=back)).date()
        if _runs_on(cfg, day):
            occurrence = _occurrence(cfg, day)
            if occurrence <= now_local:
                return occurrence
    return None


def next_occurrence(cfg, now_local: datetime | None = None) -> datetime | None:
    now_local = now_local or now_brasilia()
    for ahead in range(0, 63):
        day = (now_local + timedelta(days=ahead)).date()
        if _runs_on(cfg, day):
            occurrence = _occurrence(cfg, day)
            if occurrence > now_local:
                return occurrence
    return None


def due_occurrence(cfg, now_local: datetime | None = None) -> datetime | None:
    """Ocorrência que ainda não foi executada (dentro de CATCH_UP), ou None."""
    now_local = now_local or now_brasilia()
    occurrence = last_occurrence(cfg, now_local)
    if occurrence is None or now_local - occurrence > CATCH_UP:
        return None
    last_run = to_brasilia(cfg.last_run_at)
    if last_run and last_run >= occurrence:
        return None
    return occurrence


def read_schedule_form(cfg, form, prefix: str = "", min_interval: int | None = None) -> str | None:
    """Lê periodicidade/dia/horário (e o intervalo, nas fontes) do formulário para `cfg`
    (campos de templates/_agenda.html). Devolve a mensagem de erro, se houver."""
    frequency = form.get(f"{prefix}frequency", cfg.FREQ_WEEKLY)
    send_time = form.get(f"{prefix}send_time", "").strip() or cfg.send_time
    allowed = cfg.FREQ_LABELS if min_interval else (cfg.FREQ_DAILY, cfg.FREQ_WEEKLY, cfg.FREQ_MONTHLY)
    if frequency not in allowed:
        return "Periodicidade inválida."
    if not TIME_RE.match(send_time or ""):
        return "Informe o horário no formato HH:MM."
    weekdays = sorted({int(v) for v in form.getlist(f"{prefix}weekdays") if v.isdigit() and 0 <= int(v) <= 6})
    if frequency == cfg.FREQ_DAILY and not weekdays:
        return "Marque ao menos um dia da semana na periodicidade diária."
    try:
        week_day = min(max(int(form.get(f"{prefix}week_day", 0)), 0), 6)
        month_day = min(max(int(form.get(f"{prefix}month_day", 1)), 1), 31)
    except ValueError:
        return "Dia inválido."
    interval = getattr(cfg, "interval_minutes", None)
    if frequency == SourceSchedule.FREQ_INTERVAL:
        try:
            value = int(form.get(f"{prefix}interval_value", ""))
        except ValueError:
            return "Informe o intervalo em números."
        interval = value * (60 if form.get(f"{prefix}interval_unit") == "h" else 1)
        if interval < min_interval:
            return f"O intervalo mínimo é de {min_interval} min."
        if interval > MAX_INTERVAL_MINUTES:
            return "O intervalo máximo é de 7 dias — para mais que isso, use a periodicidade semanal ou mensal."
    changed = (frequency, send_time, weekdays, week_day, month_day, interval) != (
        cfg.frequency, cfg.send_time, cfg.weekday_list, cfg.week_day, cfg.month_day, getattr(cfg, "interval_minutes", None)
    )
    cfg.frequency = frequency
    cfg.send_time = send_time
    if weekdays:
        cfg.weekdays = ",".join(str(d) for d in weekdays)
    cfg.week_day = week_day
    cfg.month_day = month_day
    if interval is not None:
        cfg.interval_minutes = interval
    if changed or cfg.last_run_at is None:
        # Agenda nova: conta a partir de agora, sem disparar na hora uma ocorrência que já
        # passou hoje (no intervalo, a próxima é daqui a um intervalo).
        cfg.last_run_at = datetime.utcnow()
    return None


def format_interval(minutes: int) -> str:
    if minutes % 1440 == 0:
        days = minutes // 1440
        return "1 dia" if days == 1 else f"{days} dias"
    if minutes % 60 == 0:
        return f"{minutes // 60} h"
    return f"{minutes} min"


def schedule_summary(cfg) -> str:
    if cfg.frequency == SourceSchedule.FREQ_INTERVAL:
        return f"A cada {format_interval(cfg.interval_minutes or 60)}"
    time = cfg.send_time or "08:00"
    if cfg.frequency == cfg.FREQ_DAILY:
        days = cfg.weekday_list
        if days == [0, 1, 2, 3, 4]:
            label = "de segunda a sexta"
        elif len(days) == 7:
            label = "todos os dias"
        else:
            label = ", ".join(WEEKDAY_SHORT[d] for d in days) or "nenhum dia marcado"
        return f"Diária ({label}) às {time}"
    if cfg.frequency == cfg.FREQ_MONTHLY:
        return f"Mensal, dia {cfg.month_day} às {time}"
    return f"Semanal, {WEEKDAY_LABELS[cfg.week_day or 0].lower()} às {time}"


# --- fontes de dados ----------------------------------------------------------------------


@dataclass(frozen=True)
class Source:
    key: str  # SourceSchedule.source (e SyncState.source, quando houver)
    label: str
    task: str  # tarefa agendada do Windows que executa a fonte
    min_interval: int  # minutos: menor intervalo aceito no modo "a cada"
    defaults: dict = field(default_factory=dict)
    implemented: bool = True
    help: str = ""
    check_minutes: int = 5  # de quanto em quanto tempo a tarefa confere a agenda (instalador)


SOURCES: dict[str, Source] = {
    s.key: s
    for s in (
        Source(
            "absolute",
            "Dispositivos do Absolute",
            "ATLAS - Absolute",
            30,
            {"enabled": False, "frequency": SourceSchedule.FREQ_INTERVAL, "interval_minutes": 60},
            help="Mesma atualização do botão \"Atualizar dados\" (sem a EMC), que segue liberado no mínimo a cada 30 min.",
        ),
        Source(
            "softwares",
            "Inventário de softwares do Easy Inventory",
            "ATLAS - Softwares",
            60,
            {"enabled": True, "frequency": SourceSchedule.FREQ_DAILY, "weekdays": "0,1,2,3,4,5,6", "send_time": "03:00"},
            help="Pesado (dezenas de milhares de linhas): prefira um horário fora do expediente.",
        ),
        Source(
            "sophos",
            "Máquinas do Sophos Central (Endpoint de Segurança)",
            "ATLAS - Sophos",
            60,
            {"enabled": True, "frequency": SourceSchedule.FREQ_DAILY, "weekdays": "0,1,2,3,4,5,6", "send_time": "04:00"},
            help="Só leitura: máquinas, saúde e políticas do Sophos, ligadas às do Absolute pelo MAC do Easy Inventory "
            "(e pelo nome). Depois da atualização dos softwares, que também lê os MACs.",
        ),
        Source(
            "emc",
            "Itens de contrato da EMC",
            "ATLAS - EMC",
            30,
            {"enabled": False, "frequency": SourceSchedule.FREQ_INTERVAL, "interval_minutes": 60},
            help="A tarefa dos mapas do Envio à Obra também atualiza a EMC a cada execução.",
        ),
        Source(
            "protheus",
            "View do Protheus",
            "",
            30,
            {"enabled": False, "frequency": SourceSchedule.FREQ_INTERVAL, "interval_minutes": 60},
            implemented=False,
            help="Sem uso no momento: as licenças de software passaram a ser geridas no ATLAS (a view foi copiada uma "
            "única vez) e o Faturamento lê a view de colaboradores no snapshot diário. User Login e Registros Ativo "
            "usarão esta atualização quando forem implementados.",
        ),
        Source(
            "sharepoint",
            "Solicitações de desbloqueio (lista do SharePoint)",
            "ATLAS - Solicitacoes",
            1,
            {"enabled": True, "frequency": SourceSchedule.FREQ_INTERVAL, "interval_minutes": 5},
            help="Só lê a lista se o desbloqueio automático estiver ativado acima. Pode ser a cada 1 minuto: "
            "a leitura é leve e só registra no log quando chega solicitação nova ou dá erro.",
            check_minutes=1,
        ),
        Source(
            "comprovantes",
            "Comprovantes de entrega da EMC (e-mail)",
            "ATLAS - Comprovantes",
            5,
            {"enabled": False, "frequency": SourceSchedule.FREQ_INTERVAL, "interval_minutes": 30},
            help="Lê a caixa de e-mail e registra no Envio à Obra os desktops (\"COMPUTADOR\") dos comprovantes novos. "
            "Leve: só baixa os anexos dos e-mails que ainda não foram lidos.",
        ),
        Source(
            "nfs",
            "NF-e de remessa de locação da EMC (e-mail)",
            "ATLAS - NFs EMC",
            5,
            {"enabled": False, "frequency": SourceSchedule.FREQ_INTERVAL, "interval_minutes": 30},
            help="Lê os XML das NF-e \"Remessa de Locação\" da EMC na caixa de e-mail e liga os patrimônios às "
            "solicitações de Dispositivos > Solicitar Locação. Também confere o envio à obra das vagas.",
        ),
        Source(
            "m365",
            "Licenças do Microsoft 365",
            "ATLAS - Licencas M365",
            15,
            {"enabled": True, "frequency": SourceSchedule.FREQ_INTERVAL, "interval_minutes": 60},
            help="Grava as quantidades contratadas/em uso para a linha do tempo de Microsoft > Movimentações de "
            "Licenças. Os widgets abertos também leem (no máximo uma vez por minuto), então isto garante o histórico "
            "mesmo com todos fechados. Também lê as contas de e-mail e registra o histórico de Acompanhamentos > Microsoft "
            "(inclusões, exclusões, licenças e transferências).",
        ),
        Source(
            "snapshot",
            "Snapshot do ambiente Microsoft (Faturamento)",
            "ATLAS - Snapshot Microsoft",
            60,
            {"enabled": True, "frequency": SourceSchedule.FREQ_DAILY, "weekdays": "0,1,2,3,4,5,6", "send_time": "18:00"},
            help="Guarda contas, licenças, armazenamento dos sites e colaboradores do Protheus para o fechamento do "
            "Microsoft > Faturamento. Nenhum snapshot é apagado automaticamente.",
        ),
        Source(
            "emc_snapshot",
            "Snapshot da API da EMC",
            "ATLAS - Snapshot EMC",
            60,
            {"enabled": True, "frequency": SourceSchedule.FREQ_DAILY, "weekdays": "0,1,2,3,4,5,6", "send_time": "18:00"},
            help="Guarda tudo o que a API de Itens de Contrato devolveu no dia (histórico mensal do Acompanhamento EMC). "
            "Nenhum snapshot é apagado automaticamente.",
        ),
        Source(
            "colaboradores",
            "Novos colaboradores (Protheus)",
            "ATLAS - E-mails",
            15,
            {"enabled": False, "frequency": SourceSchedule.FREQ_INTERVAL, "interval_minutes": 60},
            help="De quanto em quanto tempo o ATLAS procura admissões novas na view de colaboradores do Protheus. "
            "A primeira leitura só guarda quem já existe, sem enviar e-mail.",
        ),
        Source(
            "despachos",
            "Mapas de movimentação (Envio à Obra)",
            "ATLAS - Despachos notebooks",
            15,
            {"enabled": True, "frequency": SourceSchedule.FREQ_INTERVAL, "interval_minutes": 60},
            help="Atualiza a EMC (a lista de pendentes de envio depende dela) e regera o CSV do Power BI com os "
            "notebooks despachados. Os mapas .xls não são mais lidos: os envios são registrados no ATLAS.",
        ),
    )
}


def get_schedule(key: str) -> SourceSchedule:
    schedule = SourceSchedule.query.filter_by(source=key).first()
    if schedule is None:
        schedule = SourceSchedule(source=key, **SOURCES[key].defaults)
        db.session.add(schedule)
        db.session.commit()
    return schedule


def last_sync_at(key: str) -> datetime | None:
    """Última atualização bem-sucedida da fonte (UTC), feita pela tarefa ou pelas telas."""
    if key == "sharepoint":
        config = db.session.get(SharePointConfig, 1)
        return config.last_checked_at if config else None
    if key == "comprovantes":
        config = db.session.get(EmcReceiptConfig, 1)
        return config.last_checked_at if config and not config.last_error else None
    if key == "nfs":
        config = db.session.get(EmcReceiptConfig, 1)
        return config.nf_last_checked_at if config and not config.nf_last_error else None
    if key == "snapshot":
        return db.session.query(db.func.max(M365Snapshot.taken_at)).filter(
            M365Snapshot.source == M365Snapshot.SOURCE_SCHEDULED).scalar()
    if key == "emc_snapshot":
        return db.session.query(db.func.max(EmcSnapshot.taken_at)).filter(
            EmcSnapshot.source == EmcSnapshot.SOURCE_SCHEDULED).scalar()
    state = SyncState.query.filter_by(source=key).first()
    return state.last_synced_at if state else None


def _interval_base(schedule: SourceSchedule, key: str) -> datetime | None:
    # Atualização feita à mão (ex.: "Atualizar dados") também conta: não repete logo depois.
    return max(filter(None, (schedule.last_run_at, last_sync_at(key))), default=None)


def is_due(schedule: SourceSchedule, now_utc: datetime | None = None) -> bool:
    if schedule.run_requested_at:
        return True
    if not schedule.enabled:
        return False
    if schedule.frequency == SourceSchedule.FREQ_INTERVAL:
        base = _interval_base(schedule, schedule.source)
        now_utc = now_utc or datetime.utcnow()
        return base is None or now_utc - base >= timedelta(minutes=schedule.interval_minutes or 60) - INTERVAL_TOLERANCE
    now_local = to_brasilia(now_utc) if now_utc else None
    return due_occurrence(schedule, now_local) is not None


def next_run(schedule: SourceSchedule) -> datetime | None:
    """Próxima execução prevista (Brasília), para a tela."""
    if schedule.run_requested_at:
        return now_brasilia()
    if not schedule.enabled:
        return None
    if schedule.frequency == SourceSchedule.FREQ_INTERVAL:
        base = _interval_base(schedule, schedule.source)
        if base is None:
            return now_brasilia()
        return max(to_brasilia(base + timedelta(minutes=schedule.interval_minutes or 60)), now_brasilia())
    return next_occurrence(schedule)


def claim(key: str) -> bool:
    """Chamado pela tarefa (`--agendado`): True se está na hora — e já marca a execução, para
    outra chamada ao mesmo tempo não repetir."""
    if is_test_mode():
        return False
    schedule = get_schedule(key)
    if not SOURCES[key].implemented or not is_due(schedule):
        return False
    schedule.last_run_at = datetime.utcnow()
    schedule.run_requested_at = None
    db.session.commit()
    return True


def finish(key: str, ok: bool, message: str) -> None:
    """Resultado da última execução agendada (exibido em Configurações > Conexões)."""
    schedule = get_schedule(key)
    schedule.last_status = "ok" if ok else "erro"
    schedule.last_message = (message or "")[:1000]
    schedule.last_finished_at = datetime.utcnow()
    db.session.commit()
