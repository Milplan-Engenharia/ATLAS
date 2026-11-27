"""Devolução de itens locados da EMC: obra -> sede -> EMC (Dispositivos > Solicitar Devolução).

Fluxo (status de cada item, só avança — ReturnRequest.STATUS_ORDER):
1. Entregue na logística - Obra: a obra registra a solicitação no ATLAS.
2. Nota Emitida para Sede: na view do Protheus (Configurações > Conexões > Protheus,
   "Movimentação de dispositivos", padrão VIEW_BI_TI_MOV_LOCADO) há uma linha com o patrimônio
   no C6_DESCRI, ORIGEM = qualquer filial que não a sede (o código da filial no Protheus nem
   sempre é o da filial da EMC: M.451 já veio com ORIGEM 0440), DESTINO = 0001 e C6_DATFAT a
   partir do dia da solicitação.
3. Nota Devolução EMC Emitida: linha com o patrimônio no C6_DESCRI, ORIGEM = 0001,
   A2_NOME = EMC TECNOLOGIA LTDA e C6_DATFAT a partir da nota da etapa 2. Item que estava na
   própria sede (sem nota obra -> sede) vai direto da etapa 1 para a 3 (etapa 2 pulada); nesse
   caso vale nota de até NOTA_EMC_ANTES_DIAS dias antes da solicitação (devolução registrada
   no ATLAS depois de a nota já ter saído).
4. Devolução Concluída: o patrimônio não consta mais nos itens de contrato da API da EMC.

O status é por dispositivo (item): devoluções parciais são comuns, então cada item anda
sozinho e continua ligado à solicitação de origem. A conferência (`check_status`) roda
pela tarefa agendada da EMC (scripts/sync_fontes.py emc) e pelo botão "Conferir status"
da tela (sede). C6_DATFAT só tem o dia, então "posterior" é "no mesmo dia ou depois".

Também gera o mapa de movimentação da devolução (Excel e PDF) no formato dos mapas da
logística que alimentam o Envio à Obra (LOG.FP-25). A coluna "Descrição" é a descrição do item
na API da EMC (campo `modelo`, ex.: "NOTEBOOK LENOVO E14").

Sininho: qualquer usuário que vê a devolução pode ligar o aviso de um dispositivo
(ReturnItemWatch) e recebe e-mail a cada mudança de status dele (`notify_watchers`, chamado
pela conferência de status e pela exclusão), pela conta de Configurações > Notificações > Avisos.

Exclusão: administradores sempre; usuário de obra só enquanto todos os itens estão na primeira
etapa ("Entregue na logística - Obra") — `can_delete`.
"""
import io
import logging
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

from atlas import device_type
from atlas.emc_lookup import normalize_serial_key
from atlas.extensions import db
from atlas.mapas_movimentacao import normalize_patrimonio
from atlas.models import (
    Device,
    EmcContractBranch,
    EmcContractItem,
    EmcCredential,
    ReturnItemWatch,
    ReturnNotificationConfig,
    ReturnRequest,
    ReturnRequestEvent,
    ReturnRequestItem,
)
from atlas.obras import can_see_filial, filial_code
from atlas.timezone import to_brasilia

log = logging.getLogger(__name__)

PROTHEUS_FEATURE = "devolucao"
SEDE_CODIGO = "0001"
EMC_FORNECEDOR = "EMC TECNOLOGIA LTDA"
SYSTEM_USER = "ATLAS (conferência automática)"
# Item ainda na etapa 1 que já tem nota de devolução à EMC: aceita nota até estes dias antes da
# solicitação (a sede às vezes registra no ATLAS a devolução de um item dela depois da nota).
NOTA_EMC_ANTES_DIAS = 30

DOC_TITLE = "MAPA DE MOVIMENTAÇÃO DE EQUIPAMENTO"
DOC_CODE = "CÓDIGO DO DOCUMENTO: LOG.FP-25 REV.01"
MAP_COLUMNS = ("Filial", "Patrimônio", "N. Série", "Descrição", "Nome da máquina", "Observação")


class DevolucaoError(Exception):
    pass


# --- itens disponíveis para devolver ---------------------------------------------------


@dataclass
class AvailableItem:
    patrimonio: str
    serie: str
    serial_key: str
    modelo: str | None
    numero_contrato: str | None
    device_name: str | None
    tipo: str | None
    open_item: ReturnRequestItem | None = None  # já está numa devolução em andamento

    @property
    def open_request(self) -> ReturnRequest | None:
        return self.open_item.request if self.open_item else None


def open_items_by_patrimonio() -> dict[str, ReturnRequestItem]:
    """Patrimônios ainda não concluídos em devoluções (não excluídas) -> item da devolução."""
    rows = (
        ReturnRequestItem.query.join(ReturnRequest, ReturnRequest.id == ReturnRequestItem.request_id)
        .filter(ReturnRequestItem.status != ReturnRequest.STATUS_CONCLUIDA, ReturnRequest.deleted_at.is_(None))
        .all()
    )
    return {normalize_patrimonio(i.patrimonio): i for i in rows}


def available_items(filial: str) -> list[AvailableItem]:
    """Itens de contrato da EMC da filial (contrato -> filial em Configurações), com o nome
    da máquina no Absolute quando há. Os que já estão numa devolução aberta vêm marcados."""
    contracts = [b.numero_contrato for b in EmcContractBranch.query.filter_by(filial=filial).all()]
    if not contracts:
        return []
    items = EmcContractItem.query.filter(EmcContractItem.numero_contrato.in_(contracts)).all()
    devices = {}
    for d in Device.query.order_by(Device.last_connected_at.asc()).all():
        key = normalize_serial_key(d.serial_number)
        if key and (d.agent_status == Device.AGENT_STATUS_ACTIVE or key not in devices):
            devices[key] = d
    open_by_pat = open_items_by_patrimonio()
    result = []
    for item in items:
        if not item.imobilizado:
            continue
        device = devices.get(item.serial_key or "")
        tipo = device_type.resolve(item.modelo, device.chassis_type if device else None)
        result.append(AvailableItem(
            patrimonio=item.imobilizado,
            serie=item.serie,
            serial_key=item.serial_key or "",
            modelo=item.modelo,
            numero_contrato=item.numero_contrato,
            device_name=device.device_name if device else None,
            tipo=tipo.tipo or ((item.modelo or "").split(" ", 1)[0].capitalize() or None),
            open_item=open_by_pat.get(normalize_patrimonio(item.imobilizado)),
        ))
    result.sort(key=lambda i: (i.tipo or "~", i.device_name or "~", i.patrimonio))
    return result


def create_request(filial: str, selections: list[tuple[str, str]], observacao: str, user) -> ReturnRequest:
    """Grava a solicitação (status 1). `selections` = [(patrimônio, observação do item)]."""
    if not selections:
        raise DevolucaoError("Selecione ao menos um item para devolver.")
    by_pat = {normalize_patrimonio(i.patrimonio): i for i in available_items(filial)}
    req = ReturnRequest(
        filial=filial,
        filial_codigo=filial_code(filial),
        requested_by=user.username,
        requested_by_name=user.full_name or user.username,
        requested_at=datetime.utcnow(),
        observacao=(observacao or "").strip()[:2000] or None,
        status=ReturnRequest.STATUS_ENTREGUE,
    )
    req.status_changed_at = req.requested_at
    seen = set()
    for patrimonio, obs in selections:
        key = normalize_patrimonio(patrimonio)
        item = by_pat.get(key)
        if item is None:
            raise DevolucaoError(f"Patrimônio {patrimonio} não é um item locado da EMC na filial {filial}.")
        if item.open_request is not None:
            raise DevolucaoError(f"Patrimônio {patrimonio} já está na devolução {item.open_request.numero}.")
        if key in seen:
            continue
        seen.add(key)
        req.items.append(ReturnRequestItem(
            patrimonio=item.patrimonio,
            numero_serie=item.serie,
            serial_key=item.serial_key,
            device_name=item.device_name,
            modelo=item.modelo,
            numero_contrato=item.numero_contrato,
            observacao=(obs or "").strip()[:500] or None,
            status=ReturnRequest.STATUS_ENTREGUE,
            status_changed_at=req.requested_at,
        ))
    req.events.append(ReturnRequestEvent(
        status=ReturnRequest.STATUS_ENTREGUE, at=req.requested_at, performed_by=user.username,
        note=f"Solicitação registrada com {len(req.items)} item(ns).",
    ))
    db.session.add(req)
    return req


# --- conferência de status -------------------------------------------------------------


def _plain(text) -> str:
    decomposed = unicodedata.normalize("NFKD", str(text or ""))
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch)).upper().strip()


# Números de nota no C6_DESCRI ("NFE: 89036", "-NF98145", "NFEMC 42451", "NF EMC 97589"),
# removidos antes de procurar o patrimônio para uma nota não ser confundida com patrimônio.
_NF_RE = re.compile(r"NF\s*(?:EMC|E)?\s*[:\-]?\s*\d+")


def descri_has_patrimonio(descri: str, patrimonio: str) -> bool:
    """O patrimônio aparece no C6_DESCRI como número inteiro (não pedaço de outro número)."""
    key = normalize_patrimonio(patrimonio)
    if not key:
        return False
    text = _NF_RE.sub(" ", _plain(descri))
    return re.search(rf"(?<![0-9A-Z])0*{re.escape(key)}(?![0-9])", text) is not None


def _to_date(value) -> date | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip()
    for fmt in ("%Y%m%d", "%Y-%m-%d", "%d/%m/%Y"):
        try:
            return datetime.strptime(text[:10], fmt).date()
        except ValueError:
            continue
    return None


@dataclass
class Movement:
    data: date
    nota: str
    descri: str
    fornecedor: str
    origem: str
    destino: str


def movements_from_rows(rows: list[dict]) -> list[Movement]:
    result = []
    for row in rows:
        r = {str(k).upper(): v for k, v in row.items()}
        when = _to_date(r.get("C6_DATFAT"))
        if when is None:
            continue
        nota = str(r.get("C6_NOTA") or "").strip().lstrip("0")
        serie = str(r.get("C6_SERIE") or "").strip()
        result.append(Movement(
            data=when,
            nota=f"{nota}/{serie}" if nota and serie else nota,
            descri=str(r.get("C6_DESCRI") or ""),
            fornecedor=_plain(r.get("A2_NOME")),
            origem=str(r.get("ORIGEM") or "").strip().zfill(4),
            destino=str(r.get("DESTINO") or "").strip().zfill(4),
        ))
    result.sort(key=lambda m: m.data)
    return result


def read_movements(since: date) -> list[Movement]:
    """Linhas da view de movimentação com C6_DATFAT a partir de `since`."""
    from atlas import protheus  # pymssql só é carregado quando o Protheus é usado

    view = protheus.get_views().get(PROTHEUS_FEATURE)
    if view is None or not (view.view_name or view.custom_sql):
        raise DevolucaoError("informe a view em Configurações > Conexões > Protheus (\"Movimentação de dispositivos\")")
    try:
        base = protheus.build_query(view.view_name or "", view.custom_sql)
        conn = protheus.connect()
    except protheus.ProtheusError as exc:
        raise DevolucaoError(f"Protheus: {exc}") from exc
    query = f"SELECT * FROM ({base}) AS mov WHERE mov.C6_DATFAT >= %s"
    try:
        cursor = conn.cursor()
        cursor.execute(query, (since.strftime("%Y%m%d"),))
        columns = [col[0] or "" for col in cursor.description or []]
        rows = [dict(zip(columns, row)) for row in cursor.fetchall()]
    except Exception as exc:
        raise DevolucaoError(f"Protheus: erro na consulta: {protheus._db_message(exc)}") from exc
    finally:
        try:
            conn.rollback()
        finally:
            conn.close()
    return movements_from_rows(rows)


def read_emc_patrimonios() -> set[str]:
    """Patrimônios hoje em contrato, direto da API da EMC (para a etapa "Concluída")."""
    from atlas.emc_client import EmcApiError, EmcClient
    from atlas.security import decrypt_secret

    cred = db.session.get(EmcCredential, 1)
    if not cred or not cred.is_configured():
        raise DevolucaoError("EMC: credenciais não configuradas")
    try:
        items = EmcClient(cred.cnpj, decrypt_secret(cred.api_key_encrypted)).list_contract_items()
    except EmcApiError as exc:
        raise DevolucaoError(f"EMC: {exc}") from exc
    patrimonios = {normalize_patrimonio(str(i.get("imobilizado") or "")) for i in items}
    patrimonios.discard("")
    if not patrimonios:
        # Lista vazia não pode concluir todas as devoluções de uma vez.
        raise DevolucaoError("EMC: a API não devolveu nenhum item de contrato")
    return patrimonios


@dataclass
class CheckResult:
    checked: int = 0  # itens (dispositivos) conferidos
    advanced: int = 0  # itens que mudaram de status
    errors: list[str] = field(default_factory=list)

    @property
    def summary(self) -> str:
        text = f"{self.checked} dispositivo(s) conferido(s), {self.advanced} com status atualizado"
        return text + (f" — {'; '.join(self.errors)}" if self.errors else ".")


def _rank(status: str) -> int:
    return ReturnRequest.STATUS_ORDER.index(status)


def _advance_item(req: ReturnRequest, item: ReturnRequestItem, movements, emc_patrimonios, now) -> bool:
    changed = False
    requested_day = to_brasilia(req.requested_at).date()
    if _rank(item.status) < _rank(ReturnRequest.STATUS_NF_SEDE) and movements is not None:
        for m in movements:
            if (m.data >= requested_day and m.origem != SEDE_CODIGO and m.destino == SEDE_CODIGO
                    and descri_has_patrimonio(m.descri, item.patrimonio)):
                item.status, item.nf_sede_data, item.nf_sede_numero = ReturnRequest.STATUS_NF_SEDE, m.data, m.nota
                req.events.append(ReturnRequestEvent(
                    item_id=item.id, status=item.status, at=now, performed_by=SYSTEM_USER,
                    note=f"Patrimônio {item.patrimonio}: nota {m.nota or 's/n'} de {m.data:%d/%m/%Y} ({m.origem} → {m.destino})."))
                changed = True
                break
    if _rank(item.status) < _rank(ReturnRequest.STATUS_NF_EMC) and movements is not None:
        # Depois da nota para a sede; sem ela (item da própria sede), direto da etapa 1.
        skipped = item.status == ReturnRequest.STATUS_ENTREGUE
        since = item.nf_sede_data if not skipped else requested_day - timedelta(days=NOTA_EMC_ANTES_DIAS)
        for m in movements:
            if (m.data >= since and m.origem == SEDE_CODIGO and m.fornecedor == EMC_FORNECEDOR
                    and descri_has_patrimonio(m.descri, item.patrimonio)):
                item.status, item.nf_emc_data, item.nf_emc_numero = ReturnRequest.STATUS_NF_EMC, m.data, m.nota
                req.events.append(ReturnRequestEvent(
                    item_id=item.id, status=item.status, at=now, performed_by=SYSTEM_USER,
                    note=f"Patrimônio {item.patrimonio}: nota de devolução {m.nota or 's/n'} de {m.data:%d/%m/%Y} para a EMC"
                         + (" (sem nota da obra para a sede: etapa 2 pulada)." if skipped else ".")))
                changed = True
                break
    if (item.status != ReturnRequest.STATUS_CONCLUIDA and emc_patrimonios is not None
            and normalize_patrimonio(item.patrimonio) not in emc_patrimonios):
        item.status, item.concluded_at = ReturnRequest.STATUS_CONCLUIDA, now
        req.events.append(ReturnRequestEvent(
            item_id=item.id, status=item.status, at=now, performed_by=SYSTEM_USER,
            note=f"Patrimônio {item.patrimonio} não consta mais em contrato na EMC."))
        changed = True
    if changed:
        item.status_changed_at = now
    return changed


def check_status(requests: list[ReturnRequest] | None = None) -> CheckResult:
    """Confere o andamento das devoluções em aberto (ou das informadas) e grava as mudanças.
    Uma fonte indisponível (Protheus ou EMC) não impede a outra; o erro vai no resultado."""
    result = CheckResult()
    if requests is None:
        requests = ReturnRequest.query.filter(
            ReturnRequest.status != ReturnRequest.STATUS_CONCLUIDA, ReturnRequest.deleted_at.is_(None)
        ).all()
    requests = [r for r in requests if r.status != ReturnRequest.STATUS_CONCLUIDA and r.deleted_at is None]
    if not requests:
        return result
    movements = emc_patrimonios = None
    since = min(to_brasilia(r.requested_at).date() for r in requests) - timedelta(days=NOTA_EMC_ANTES_DIAS)
    try:
        movements = read_movements(since)
    except DevolucaoError as exc:
        result.errors.append(str(exc))
    try:
        emc_patrimonios = read_emc_patrimonios()
    except DevolucaoError as exc:
        result.errors.append(str(exc))

    now = datetime.utcnow()
    changed_items = []
    for req in requests:
        for item in req.items:
            if item.status == ReturnRequest.STATUS_CONCLUIDA:
                continue
            result.checked += 1
            old_status = item.status
            if _advance_item(req, item, movements, emc_patrimonios, now):
                result.advanced += 1
                changed_items.append((item, old_status))
        # Resumo interno (item menos adiantado): só diz se a solicitação ainda tem item a conferir.
        new_status = min((i.status for i in req.items), key=_rank) if req.items else req.status
        if new_status != req.status:
            req.status, req.status_changed_at = new_status, now
        req.checked_at = now
    db.session.commit()
    if changed_items:
        notify_watchers(changed_items)
    return result


def can_delete(req: ReturnRequest, user) -> bool:
    """Administrador sempre; usuário de obra (das obras dele) enquanto todos os itens estão na
    primeira etapa."""
    if user.is_admin:
        return True
    return (user.is_obra and can_see_filial(req.filial) and bool(req.items)
            and all(i.status == ReturnRequest.STATUS_ENTREGUE for i in req.items))


def delete_request(req: ReturnRequest, user) -> None:
    """Exclusão (rota devolucao.excluir, permissão em `can_delete`): some das telas e da
    conferência, e os itens ficam livres para outra devolução. O registro e o histórico ficam no
    banco. Quem tem o sininho ligado recebe o aviso."""
    now = datetime.utcnow()
    req.deleted_at, req.deleted_by = now, user.username
    who = "um administrador" if user.is_admin else f"{user.full_name or user.username} (obra)"
    req.events.append(ReturnRequestEvent(
        status=req.status, at=now, performed_by=user.username, note=f"Solicitação excluída por {who}."))
    db.session.commit()
    notify_watchers([(i, i.status) for i in req.items], deleted_by=who)


# --- sininho: avisos por e-mail ----------------------------------------------------------


def watched_item_ids(user) -> set[int]:
    return {w.item_id for w in ReturnItemWatch.query.filter_by(user_id=user.id).all()}


def toggle_watch(item: ReturnRequestItem, user) -> bool:
    """Liga/desliga o sininho do dispositivo para o usuário. Devolve se ficou ligado. Faz commit."""
    watch = ReturnItemWatch.query.filter_by(item_id=item.id, user_id=user.id).first()
    if watch:
        db.session.delete(watch)
    else:
        db.session.add(ReturnItemWatch(item_id=item.id, user_id=user.id))
    db.session.commit()
    return watch is None


def get_notification_config() -> ReturnNotificationConfig:
    cfg = db.session.get(ReturnNotificationConfig, 1)
    if cfg is None:
        cfg = ReturnNotificationConfig(id=1)
        db.session.add(cfg)
        db.session.commit()
    return cfg


def notify_watchers(changes: list[tuple[ReturnRequestItem, str]], deleted_by: str | None = None) -> list[str]:
    """Um e-mail por usuário com sininho ligado nos itens que mudaram (`changes` = [(item, status
    anterior)]). Erros vão para o email_log e não interrompem quem chamou. Devolve linhas de log."""
    from flask import current_app, render_template

    from atlas.config import is_test_mode
    from atlas.notifications import _send_logged, _wrap
    from atlas.models import EmailLog

    lines = []
    try:
        item_ids = [i.id for i, _ in changes]
        if not item_ids:
            return lines
        watches = ReturnItemWatch.query.filter(ReturnItemWatch.item_id.in_(item_ids)).all()
        by_user = {}
        for w in watches:
            if w.user and w.user.active and w.user.email:
                by_user.setdefault(w.user, set()).add(w.item_id)
        if not by_user:
            return lines
        from atlas import avisos

        test_mode = is_test_mode()
        account = get_notification_config().account
        base_url = current_app.config["BASE_URL"].rstrip("/")
        for user, ids in by_user.items():
            rows = [(i, old) for i, old in changes if i.id in ids]
            first = rows[0][0]
            if deleted_by:
                subject = f"ATLAS | Devolução {first.request.numero} excluída"
            elif len(rows) == 1:
                subject = f"ATLAS | Devolução {first.request.numero}: patrimônio {first.patrimonio} - {first.status_label}"
            else:
                subject = f"ATLAS | {len(rows)} dispositivos em devolução com status atualizado"
            html = render_template("email/devolucao_status.html", rows=rows, user=user, deleted_by=deleted_by,
                                   labels=ReturnRequest.STATUS_LABELS, base_url=base_url)
            link = f"/devolucao/?abrir={first.request.id}"
            if test_mode:  # sem e-mail, mas o aviso aparece no sininho do topo
                avisos.record_now(EmailLog.KIND_DEVOLUCAO, [user.email], subject, _wrap(html), link=link,
                                  email_status="teste")
                lines.append(f"Sininho {user.username}: modo de teste, só no sininho do ATLAS")
                continue
            result = _send_logged(EmailLog.KIND_DEVOLUCAO, account, [user.email], subject, _wrap(html),
                                  "ATLAS (devoluções)", filial=first.request.filial, link=link)
            lines.append(f"Sininho {user.username}: {result.status} - {result.message}")
    except Exception:
        db.session.rollback()
        log.exception("Erro ao enviar os avisos do sininho das devoluções")
    return lines


def item_timeline(item: ReturnRequestItem) -> list[dict]:
    """Etapas de um dispositivo, com a data em que ele chegou a cada uma (None = ainda não)."""
    req = item.request
    reached = {ReturnRequest.STATUS_ENTREGUE: req.requested_at}
    for e in req.events:
        if e.item_id == item.id and e.item_id is not None:
            reached.setdefault(e.status, e.at)
    current = _rank(item.status)
    days = item.stage_days()
    return [
        {"status": s, "label": ReturnRequest.STATUS_LABELS[s], "at": reached.get(s),
         "done": _rank(s) <= current, "current": _rank(s) == current, "days": days.get(s)}
        for s in ReturnRequest.STATUS_ORDER
    ]


# --- mapa de movimentação (Excel e PDF) ------------------------------------------------


def _descricoes(req: ReturnRequest) -> dict[str, str]:
    """Descrição do item na API da EMC (`modelo`): a gravada na solicitação ou, se faltar, a do
    cache de itens de contrato."""
    missing = [i.numero_serie for i in req.items if not i.modelo and i.numero_serie]
    cache = {c.serie: c.modelo for c in EmcContractItem.query.filter(EmcContractItem.serie.in_(missing)).all()} if missing else {}
    return {i.patrimonio: i.modelo or cache.get(i.numero_serie or "") or "" for i in req.items}


def _map_rows(req: ReturnRequest) -> list[list[str]]:
    desc = _descricoes(req)
    return [[req.filial, i.patrimonio, normalize_serial_key(i.numero_serie), desc.get(i.patrimonio, ""), i.device_name or "",
             i.observacao or ""] for i in req.items]


def _header_values(req: ReturnRequest) -> dict:
    local = to_brasilia(req.requested_at)
    return {
        "numero": req.numero,
        "destinatario": f"Sede ({SEDE_CODIGO}) - Logística",
        "data": local.strftime("%d/%m/%Y %H:%M"),
        "remetente": f"{req.requested_by_name or req.requested_by} ({req.filial})",
    }


def map_filename(req: ReturnRequest, ext: str) -> str:
    return f"Mapa_Devolucao_{req.numero}_{req.filial.replace('.', '')}.{ext}"


def map_xlsx(req: ReturnRequest) -> bytes:
    from openpyxl import Workbook
    from openpyxl.drawing.image import Image as XlImage
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side

    from atlas.faturamento import LOGO_PATH

    wb = Workbook()
    ws = wb.active
    ws.title = "Mapa"
    thin = Side(style="thin", color="000000")
    box = Border(left=thin, right=thin, top=thin, bottom=thin)
    center = Alignment(horizontal="center", vertical="center", wrap_text=True)
    left = Alignment(horizontal="left", vertical="center", wrap_text=True)
    bold = Font(name="Arial", bold=True, size=10)
    normal = Font(name="Arial", size=10)
    fill = PatternFill("solid", fgColor="D9D9D9")
    for col, width in zip("ABCDEF", (13, 14, 22, 30, 26, 36)):
        ws.column_dimensions[col].width = width

    def cell(ref, value, font=normal, align=center, border=True, fill_=None):
        c = ws[ref]
        c.value, c.font, c.alignment = value, font, align
        if fill_:
            c.fill = fill_
        return c

    def frame(rng):
        for row in ws[rng]:
            for c in row:
                c.border = box

    h = _header_values(req)
    ws.merge_cells("A1:E1")
    cell("A1", f"{DOC_TITLE}\n{DOC_CODE}", Font(name="Arial", bold=True, size=12))
    ws.row_dimensions[1].height = 48
    frame("A1:F1")
    try:
        logo = XlImage(LOGO_PATH)
        logo.height, logo.width = 40, int(40 * logo.width / logo.height)
        ws.add_image(logo, "F1")
    except Exception:
        pass
    labels = [("A2", "Nº"), ("B2", "Destinatário: Obra / Fornecedor"), ("D2", "Data da solicitação"),
              ("E2", "Remetente / Solicitante (Obra)")]
    for rng in ("B2:C2", "B3:C3", "E2:F2", "E3:F3"):
        ws.merge_cells(rng)
    for ref, text in labels:
        cell(ref, text, bold, fill_=fill)
    cell("A3", h["numero"])
    cell("B3", h["destinatario"])
    cell("D3", h["data"])
    cell("E3", h["remetente"])
    ws.row_dimensions[2].height = 28
    ws.row_dimensions[3].height = 28
    frame("A2:F3")

    first = 5
    for col, text in zip("ABCDEF", MAP_COLUMNS):
        cell(f"{col}{first}", text, bold, fill_=fill)
    rows = _map_rows(req)
    for offset, values in enumerate(rows, start=1):
        for col, value in zip("ABCDEF", values):
            cell(f"{col}{first + offset}", value, align=left if col in "DEF" else center)
    last = first + len(rows)
    frame(f"A{first}:F{last}")
    ws.cell(row=last + 1, column=1, value=f"Total de itens: {len(rows)}").font = bold
    if req.observacao:
        ws.merge_cells(f"A{last + 2}:F{last + 2}")
        cell(f"A{last + 2}", f"Observação: {req.observacao}", normal, left)
        ws.row_dimensions[last + 2].height = 30

    sign = last + 4
    ws.merge_cells(f"A{sign}:F{sign}")
    cell(f"A{sign}", "FAVOR DEVOLVER UMA DAS VIAS ASSINADAS", bold)
    ws.merge_cells(f"A{sign + 1}:F{sign + 1}")
    cell(f"A{sign + 1}", "Assinatura Logística", bold)
    ws.merge_cells(f"A{sign + 2}:C{sign + 2}")
    ws.merge_cells(f"D{sign + 2}:F{sign + 2}")
    cell(f"A{sign + 2}", "_______________________________________________\nRubrica / Carimbo")
    cell(f"D{sign + 2}", "_____/_____/______\nData")
    ws.row_dimensions[sign + 2].height = 48
    frame(f"A{sign}:F{sign + 2}")

    ws.page_setup.orientation = "portrait"
    ws.page_setup.paperSize = ws.PAPERSIZE_A4
    ws.page_setup.fitToWidth = 1
    ws.page_setup.fitToHeight = 0
    ws.sheet_properties.pageSetUpPr.fitToPage = True
    ws.print_options.horizontalCentered = True
    buffer = io.BytesIO()
    wb.save(buffer)
    return buffer.getvalue()


def map_pdf(req: ReturnRequest) -> bytes:
    from reportlab.lib import colors
    from reportlab.lib.enums import TA_CENTER, TA_LEFT
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import mm
    from reportlab.platypus import Image, KeepTogether, Paragraph, Spacer, Table, TableStyle

    from atlas.faturamento import LOGO_PATH
    from atlas.pdf import AtlasDocTemplate

    margin = 15 * mm
    width = A4[0] - 2 * margin - 12
    grey = colors.HexColor("#D9D9D9")
    title = ParagraphStyle("title", fontName="Helvetica-Bold", fontSize=13, leading=17, alignment=TA_CENTER)
    label = ParagraphStyle("label", fontName="Helvetica-Bold", fontSize=8.5, leading=10.5, alignment=TA_CENTER)
    value = ParagraphStyle("value", fontName="Helvetica", fontSize=9, leading=11, alignment=TA_CENTER)
    cell_l = ParagraphStyle("cell_l", fontName="Helvetica", fontSize=8.5, leading=10.5, alignment=TA_LEFT)
    cell_c = ParagraphStyle("cell_c", fontName="Helvetica", fontSize=8.5, leading=10.5, alignment=TA_CENTER)

    def esc(text) -> str:
        return (str(text or "")).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

    logo = Image(LOGO_PATH, width=26 * mm, height=26 * mm * 96 / 123, mask="auto")
    top = Table([[Paragraph(f"{DOC_TITLE}<br/><font size='9'>{DOC_CODE}</font>", title), logo]],
                colWidths=[width - 36 * mm, 36 * mm])
    top.setStyle(TableStyle([("BOX", (0, 0), (-1, -1), 0.8, colors.black), ("LINEBEFORE", (1, 0), (1, 0), 0.8, colors.black),
                             ("VALIGN", (0, 0), (-1, -1), "MIDDLE"), ("ALIGN", (1, 0), (1, 0), "CENTER")]))

    h = _header_values(req)
    header = Table(
        [[Paragraph("Nº", label), Paragraph("Destinatário: Obra / Fornecedor", label), Paragraph("Data da solicitação", label),
          Paragraph("Remetente / Solicitante (Obra)", label)],
         [Paragraph(esc(h["numero"]), value), Paragraph(esc(h["destinatario"]), value), Paragraph(esc(h["data"]), value),
          Paragraph(esc(h["remetente"]), value)]],
        colWidths=[w * width for w in (0.14, 0.32, 0.20, 0.34)])
    header.setStyle(TableStyle([("GRID", (0, 0), (-1, -1), 0.8, colors.black), ("BACKGROUND", (0, 0), (-1, 0), grey),
                                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"), ("TOPPADDING", (0, 0), (-1, -1), 4),
                                ("BOTTOMPADDING", (0, 0), (-1, -1), 4)]))

    data = [[Paragraph(c, label) for c in MAP_COLUMNS]]
    for row in _map_rows(req):
        data.append([Paragraph(esc(row[0]), cell_c), Paragraph(esc(row[1]), cell_c), Paragraph(esc(row[2]), cell_c),
                     Paragraph(esc(row[3]), cell_l), Paragraph(esc(row[4]), cell_l), Paragraph(esc(row[5]), cell_l)])
    items = Table(data, colWidths=[w * width for w in (0.09, 0.13, 0.16, 0.22, 0.17, 0.23)], repeatRows=1)
    items.setStyle(TableStyle([("GRID", (0, 0), (-1, -1), 0.6, colors.black), ("BACKGROUND", (0, 0), (-1, 0), grey),
                               ("VALIGN", (0, 0), (-1, -1), "MIDDLE"), ("TOPPADDING", (0, 0), (-1, -1), 3),
                               ("BOTTOMPADDING", (0, 0), (-1, -1), 3)]))

    flow = [top, Spacer(1, 3 * mm), header, Spacer(1, 5 * mm), items, Spacer(1, 2 * mm),
            Paragraph(f"<b>Total de itens:</b> {len(req.items)}", cell_l)]
    if req.observacao:
        flow += [Spacer(1, 2 * mm), Paragraph(f"<b>Observação:</b> {esc(req.observacao)}", cell_l)]
    sign = Table(
        [[Paragraph("<b>FAVOR DEVOLVER UMA DAS VIAS ASSINADAS</b>", value), ""],
         [Paragraph("<b>Assinatura Logística</b>", value), ""],
         [Paragraph("<br/><br/>_______________________________________________<br/>Rubrica / Carimbo", value),
          Paragraph("<br/><br/>_____/_____/______<br/>Data", value)]],
        colWidths=[width * 0.6, width * 0.4])
    sign.setStyle(TableStyle([("SPAN", (0, 0), (1, 0)), ("SPAN", (0, 1), (1, 1)), ("BOX", (0, 0), (-1, -1), 0.8, colors.black),
                              ("LINEBELOW", (0, 0), (-1, 1), 0.6, colors.black), ("VALIGN", (0, 0), (-1, -1), "MIDDLE")]))
    flow += [Spacer(1, 10 * mm), KeepTogether(sign)]

    buffer = io.BytesIO()
    doc = AtlasDocTemplate(buffer, pagesize=A4, leftMargin=margin, rightMargin=margin, topMargin=margin,
                           bottomMargin=margin, title=f"Mapa de devolução {req.numero}", author="ATLAS")
    doc.build(flow)
    return buffer.getvalue()
