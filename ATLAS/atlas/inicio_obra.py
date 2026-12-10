"""Tela Início do perfil Obra (atlas/blueprints/dashboard.py, templates/inicio_obra.html).

- Acesso rápido: botões para as telas que a obra mais usa. Cada usuário escolhe quais aparecem
  (preferência "inicio_obra.atalhos" em user_preferences); sem escolha, valem os DEFAULT_LINKS.
- Uma linha de indicadores por obra do usuário (`obra_stats`):
  dispositivos com agente ativo no Absolute, itens ativos da EMC, devoluções pendentes de
  conclusão, termos de desbloqueio enviados nos últimos 30 dias e itens pendentes de envio à
  obra. Este último ainda não existe: `pending_dispatch_by_filial` devolve None e o card mostra
  "Em breve" — quando a função for implementada, basta devolver {filial: quantidade} ali.
"""
from dataclasses import dataclass
from datetime import datetime, timedelta

from flask import url_for

from atlas.emc_lookup import build_emc_columns_by_device
from atlas.extensions import db
from atlas.models import Device, EmcContractBranch, EmcContractItem, ReturnRequest, UnlockRequest
from atlas.preferencias import get_pref, set_pref

PREF_KEY = "inicio_obra.atalhos"
TERMOS_DAYS = 30


@dataclass(frozen=True)
class QuickLink:
    id: str
    label: str
    icon: str
    endpoint: str
    description: str
    color: str = "primary"


QUICK_LINKS: tuple[QuickLink, ...] = (
    QuickLink("desbloqueio", "Bloqueio/Desbloqueio", "bi-unlock", "desbloqueio.index",
              "Pedir o desbloqueio ou o bloqueio de uma máquina.", "warning"),
    QuickLink("devolucao_nova", "Nova devolução", "bi-box-arrow-in-left", "devolucao.nova",
              "Devolver à sede itens locados da EMC.", "success"),
    QuickLink("devolucao", "Acompanhar devoluções", "bi-truck", "devolucao.index",
              "Andamento das devoluções da obra até a EMC.", "info"),
    QuickLink("locacao_nova", "Nova locação", "bi-box-arrow-in-right", "locacao.nova",
              "Pedir à EMC desktop, monitor, notebook ou tablet.", "success"),
    QuickLink("locacao", "Acompanhar locações", "bi-box-seam", "locacao.index",
              "Andamento das solicitações de locação e confirmação do recebimento.", "info"),
    QuickLink("geral", "Dispositivos", "bi-pc-display", "geral.index",
              "Máquinas da obra com agente ativo no Absolute.", "primary"),
    QuickLink("modulo1", "Nome do Dispositivo", "bi-tag", "modulo1.index",
              "Máquinas com nome fora do padrão EMC + patrimônio.", "primary"),
    QuickLink("modulo4", "Windows 10", "bi-windows", "modulo4.index",
              "Máquinas que ainda estão no Windows 10.", "primary"),
    QuickLink("sophos", "Endpoint de Segurança", "bi-shield-check", "sophos.index",
              "Máquinas sem o Sophos ou com o Sophos com problema.", "danger"),
)
QUICK_LINKS_BY_ID = {link.id: link for link in QUICK_LINKS}
DEFAULT_LINKS = ("desbloqueio", "devolucao_nova", "devolucao", "geral")


def selected_links(user) -> list[QuickLink]:
    chosen = get_pref(user.id, PREF_KEY, None)
    ids = DEFAULT_LINKS if not isinstance(chosen, list) else chosen
    return [QUICK_LINKS_BY_ID[i] for i in ids if i in QUICK_LINKS_BY_ID]


def save_links(user, ids: list[str]) -> None:
    """Guarda na ordem do catálogo (lista vazia = nenhum botão)."""
    wanted = set(ids)
    set_pref(user.id, PREF_KEY, [link.id for link in QUICK_LINKS if link.id in wanted])


@dataclass
class ObraStats:
    filial: str
    absolute: int
    emc: int
    devolucoes: int
    termos: int
    envio_pendente: int | None  # None = função ainda não implementada
    links: dict


def pending_dispatch_by_filial(filiais: list[str]) -> dict[str, int] | None:
    """Notebooks na sede pendentes de envio à obra, por obra (atlas/envio_obra.py)."""
    from atlas.envio_obra import pending_by_filial

    return pending_by_filial(filiais)


def obra_stats(filiais: list[str]) -> list[ObraStats]:
    filiais = sorted(filiais)
    if not filiais:
        return []

    devices = Device.active_query().all()
    filial_by_device, _ = build_emc_columns_by_device(devices)
    absolute = {f: 0 for f in filiais}
    for filial in filial_by_device.values():
        if filial in absolute:
            absolute[filial] += 1

    contracts = {b.numero_contrato: b.filial for b in EmcContractBranch.query.all()}
    emc = {f: 0 for f in filiais}
    for numero_contrato, total in (
        db.session.query(EmcContractItem.numero_contrato, db.func.count())
        .group_by(EmcContractItem.numero_contrato)
        .all()
    ):
        filial = contracts.get(numero_contrato)
        if filial in emc:
            emc[filial] += total

    devolucoes = dict(
        db.session.query(ReturnRequest.filial, db.func.count())
        .filter(
            ReturnRequest.filial.in_(filiais),
            ReturnRequest.deleted_at.is_(None),
            ReturnRequest.status != ReturnRequest.STATUS_CONCLUIDA,
        )
        .group_by(ReturnRequest.filial)
        .all()
    )

    since = datetime.utcnow() - timedelta(days=TERMOS_DAYS)
    termos = dict(
        db.session.query(UnlockRequest.filial, db.func.count())
        .filter(
            UnlockRequest.filial.in_(filiais),
            UnlockRequest.submitted_at >= since,
            UnlockRequest.has_attachment.is_(True),
        )
        .group_by(UnlockRequest.filial)
        .all()
    )

    envio = pending_dispatch_by_filial(filiais)

    return [
        ObraStats(
            filial=f,
            absolute=absolute.get(f, 0),
            emc=emc.get(f, 0),
            devolucoes=devolucoes.get(f, 0),
            termos=termos.get(f, 0),
            envio_pendente=None if envio is None else envio.get(f, 0),
            links={
                "absolute": url_for("geral.index", f_filial=f),
                "emc": url_for("devolucao.nova", filial=f),
                "devolucoes": url_for("devolucao.index", f_filial=f),
                "termos": url_for("desbloqueio.index"),
            },
        )
        for f in filiais
    ]
