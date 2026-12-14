"""Registro no Protheus (tabela ZZ4) dos notebooks e desktops entregues com termo aprovado.

Quando a TI aprova o termo de responsabilidade de uma solicitação de desbloqueio feita pelo
formulário do ATLAS (Dispositivos > Geral > "Termo OK" — unlock_requests.approve), o equipamento é
registrado na ZZ4 para o colaborador da matrícula informada, pela API REST do Protheus
(atlas/protheus_api.py; Configurações > Conexões > Protheus > "API REST do Protheus — Patrimônios").
As solicitações do SharePoint ficam de fora: não trazem a matrícula.

JSON de cada equipamento (um por POST, campos da ZZ4 como a API do Protheus espera):
- ZZ4_MAT: a matrícula da solicitação, conferida no cadastro ATIVO da view de colaboradores
  (VIEW_BI_TI_SRA). A mesma matrícula pode existir em mais de uma filial (transferências); com
  mais de um cadastro ativo, o nome da solicitação precisa apontar um deles (senão, erro);
- ZZ4_TPEQPT: N (notebook) ou D (desktop), pela mesma regra da coluna Tipo do Envio à Obra
  (atlas/device_type.py: descrição da EMC; o Absolute quando ela não decide, ex.: "WS MOBILE");
- ZZ4_DESCPT: o modelo do item na EMC (ex.: "NOTEBOOK DELL LATITUDE 3420");
- ZZ4_NUMSER: os 8 últimos dígitos do número de série (regra da EMC em todo o ATLAS);
- ZZ4_NUMPAT: o imobilizado da EMC;
- ZZ4_DTINI: o dia (Brasília) do envio do formulário, AAAA-MM-DD — a entrega com o termo assinado;
- ZZ4_LOCADO: "S" (todo equipamento daqui é locado da EMC);
- ZZ4_OPERAD: "N" — sempre, para notebooks e desktops (a operadora só existe nas linhas telefônicas).
Resposta (testada na base de testes em 11/12/2026): HTTP 201 com {"status": "OK", "mensagem":
"Patrimonio vinculado com sucesso.", "seq": ...}. Um 2xx com "status" diferente de OK é recusa.
O mesmo item de novo para a mesma matrícula não duplica: HTTP 409 com {"errorCode": 409,
"errorMessage": "{\"status\":\"ERRO\",\"mensagem\":\"Patrimonio X ja esta vinculado em aberto na
matricula Y.\"}"} — com Y = a matrícula enviada, o ATLAS dá como registrado; outro 409 é Erro.
Se o item estiver com outro colaborador sem DTFIM, é o Protheus que grava o DTFIM dele e passa o
item ao novo, na mesma chamada.

Fila (`protheus_asset_sends`, uma linha por solicitação): o envio é tentado na hora da aprovação e,
se não der, pela tarefa "ATLAS - Solicitações" (scripts/processar_solicitacoes.py), com espera
crescente (RETRY_MINUTES). A aprovação do termo nunca falha por causa do Protheus. Com o envio
desligado, sem configuração ou em modo de teste nada sai: os registros ficam pendentes e vão
quando o envio for ligado. Recusa do Protheus, ou dado que o ATLAS não conseguiu montar (matrícula
sem cadastro ativo, tipo não identificado), vira "Erro" e só é reenviado pela sede ("Reenviar" na
lista de solicitações da tela Geral). Cada resultado vai para o log das solicitações (Registro >
Solicitações), sem repetir a mesma falha a cada tentativa.
"""
import json
import logging
import re
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timedelta

from atlas import device_type, protheus_api
from atlas.config import is_test_mode
from atlas.emc_lookup import normalize_serial_key
from atlas.extensions import db
from atlas.mapas_movimentacao import normalize_patrimonio
from atlas.models import Device, EmcContractItem, ProtheusAssetSend, UnlockRequest, UnlockRequestLog
from atlas.timezone import format_brasilia

log = logging.getLogger(__name__)

TIPOS = {device_type.NOTEBOOK: "N", device_type.COMPUTADOR: "D"}
TIPO_LABELS = {"N": "notebook", "D": "desktop"}
# Espera (minutos) antes da tentativa seguinte: 1ª falha -> 5 min, 2ª -> 10 min... depois, sempre 4 h.
RETRY_MINUTES = (5, 10, 20, 40, 80, 160, 240)
# Respostas que não dependem do dado enviado (login, rota, servidor ocupado): o ATLAS tenta de novo
# sozinho. Qualquer outro 4xx é recusa do registro (ex.: 400, 409, 422) e vira "Erro". 5xx: de novo.
RETRY_HTTP = {401, 403, 404, 405, 408, 423, 425, 429}
BODY_MAX = 4000
TASK_USER = "ATLAS (tarefa agendada)"

S = ProtheusAssetSend
EVENTS = {
    S.STATUS_SENT: UnlockRequestLog.EVENT_PROTHEUS_SENT,
    S.STATUS_PENDING: UnlockRequestLog.EVENT_PROTHEUS_PENDING,
    S.STATUS_ERROR: UnlockRequestLog.EVENT_PROTHEUS_ERROR,
}


class RecordError(Exception):
    """O ATLAS não conseguiu montar o registro. `retry`: falha passageira (ex.: Protheus fora do ar
    na consulta da matrícula), tentada de novo sozinha; senão fica "Erro" até a sede reenviar."""

    def __init__(self, message: str, retry: bool = False):
        super().__init__(message)
        self.retry = retry


@dataclass
class Outcome:
    status: str  # situação na fila depois da tentativa (ProtheusAssetSend.STATUS_*)
    message: str
    unreachable: bool = False  # sem resposta do Protheus: a tarefa para de tentar os outros nesta rodada

    @property
    def text(self) -> str:
        """Frase para a mensagem da tela (aprovação do termo e "Reenviar")."""
        if self.status == S.STATUS_SENT:
            return f"Registrado no Protheus (ZZ4): {self.message}."
        if self.status == S.STATUS_PENDING:
            return f"O registro no Protheus ficou pendente: {self.message}."
        return (f"Não foi possível registrar no Protheus: {self.message}. Depois de corrigir, use \"Reenviar\" "
                "na lista de solicitações (Dispositivos > Geral).")

    @property
    def category(self) -> str:
        return {S.STATUS_SENT: "success", S.STATUS_PENDING: "warning"}.get(self.status, "danger")


# --- quem entra no registro ------------------------------------------------------------------


def applies(request: UnlockRequest) -> bool:
    """Só solicitações com matrícula: as do formulário do ATLAS e as do SharePoint que receberam a
    matrícula pela importação retroativa (atlas/protheus_retroativo.py) — a lista não a traz."""
    return bool((request.matricula or "").strip())


def _serial_key(value: str | None) -> str:
    """Mesma normalização da conferência do formulário (unlock_requests._serial_key)."""
    return normalize_serial_key(re.sub(r"[\s\-_.]", "", value or ""))


def _plain(text: str | None) -> str:
    """Maiúsculas, sem acento, sem pontuação e com espaços simples (comparação de nomes: o
    cadastro do Protheus guarda "D ABREU" para "D'Abreu")."""
    decomposed = unicodedata.normalize("NFKD", text or "")
    plain = "".join(c for c in decomposed if not unicodedata.combining(c)).upper()
    return " ".join(re.sub(r"[^A-Z0-9]+", " ", plain).split())


def _emc_item(request: UnlockRequest) -> EmcContractItem:
    serie_key = _serial_key(request.serie)
    pat_key = normalize_patrimonio(request.patrimonio)
    candidates = EmcContractItem.query.filter_by(serial_key=serie_key).all() if serie_key else []
    for item in candidates:
        if normalize_patrimonio(item.imobilizado) == pat_key:
            return item
    raise RecordError(f"o patrimônio {request.patrimonio} com a série {request.serie} não está nos contratos da EMC")


def _tipo(request: UnlockRequest, item: EmcContractItem) -> str:
    device = Device.query.filter_by(device_uid=request.device_uid).first() if request.device_uid else None
    resolved = device_type.resolve(item.modelo, device.chassis_type if device else None)
    tipo = TIPOS.get(resolved.tipo)
    if tipo is None:
        raise RecordError(f"tipo do equipamento não identificado ({resolved.detail})")
    return tipo


def _colaborador(request: UnlockRequest) -> dict:
    """Cadastro ativo da matrícula no Protheus ({"matricula", "nome", "filial", ...})."""
    from atlas.colaboradores import ColaboradoresError, find_by_matricula  # lê o Protheus (pymssql)

    matricula = (request.matricula or "").strip()
    try:
        found = find_by_matricula(matricula)
    except ColaboradoresError as exc:
        raise RecordError(f"não foi possível consultar a matrícula {matricula} no Protheus ({exc})", retry=True) from exc
    ativos = [c for c in found if not c.get("demitido")]
    if not ativos:
        if found:
            raise RecordError(f"a matrícula {matricula} não tem cadastro ativo no Protheus (só desligado)")
        raise RecordError(f"a matrícula {matricula} não foi encontrada no cadastro de colaboradores do Protheus")
    if len(ativos) > 1:
        same_name = [c for c in ativos if _plain(c.get("nome")) == _plain(request.colaborador_nome)]
        if len(same_name) != 1:
            filiais = ", ".join(f"{c.get('nome')} na {c.get('filial') or c.get('codigo_filial')}" for c in ativos)
            raise RecordError(f"a matrícula {matricula} está ativa em mais de uma filial ({filiais}) e o nome da "
                              "solicitação não decide qual — confira o cadastro no Protheus")
        ativos = same_name
    colaborador = ativos[0]
    if not colaborador.get("matricula"):
        raise RecordError(f"o cadastro da matrícula {matricula} no Protheus veio sem a matrícula")
    return colaborador


def build_payload(request: UnlockRequest, performed_by: str) -> dict:
    """JSON do POST (um equipamento, campos da ZZ4). RecordError quando algum dado não pode ser montado."""
    item = _emc_item(request)
    descricao = (item.modelo or "").strip()
    if not descricao:
        raise RecordError(f"o item da EMC do patrimônio {request.patrimonio} está sem descrição")
    tipo = _tipo(request, item)
    colaborador = _colaborador(request)  # por último: é o único que consulta o Protheus
    inicio = request.submitted_at or request.unlocked_at or request.decided_at or datetime.utcnow()
    return {
        "ZZ4_MAT": colaborador["matricula"],
        "ZZ4_NUMPAT": (item.imobilizado or "").strip(),
        "ZZ4_DESCPT": descricao,
        "ZZ4_DTINI": format_brasilia(inicio, "%Y-%m-%d"),
        "ZZ4_NUMSER": item.serial_key,
        "ZZ4_TPEQPT": tipo,
        "ZZ4_LOCADO": "S",
        "ZZ4_OPERAD": "N",
    }


def item_summary(item: dict) -> str:
    """"Notebook 137747 (série JXMHVP3) para a matrícula 900100" — log e mensagens."""
    if not item:
        return ""
    tipo = item.get("ZZ4_TPEQPT")
    return (f"{TIPO_LABELS.get(tipo, tipo or 'equipamento').capitalize()} {item.get('ZZ4_NUMPAT') or '—'} "
            f"(série {item.get('ZZ4_NUMSER') or '—'}) para a matrícula {item.get('ZZ4_MAT') or '—'}")


# --- fila --------------------------------------------------------------------------------------


def send_for(request_id: int) -> ProtheusAssetSend | None:
    return ProtheusAssetSend.query.filter_by(unlock_request_id=request_id).first()


def sends_by_request(request_ids) -> dict[int, ProtheusAssetSend]:
    ids = [i for i in request_ids if i is not None]
    if not ids:
        return {}
    rows = ProtheusAssetSend.query.filter(ProtheusAssetSend.unlock_request_id.in_(ids)).all()
    return {row.unlock_request_id: row for row in rows}


def queue_counts() -> dict[str, int]:
    """Quantos registros em cada situação (card da API em Configurações)."""
    counts = dict(db.session.query(ProtheusAssetSend.status, db.func.count()).group_by(ProtheusAssetSend.status).all())
    return {status: counts.get(status, 0) for status in ProtheusAssetSend.STATUS_LABELS}


def enqueue(request: UnlockRequest, performed_by: str) -> ProtheusAssetSend | None:
    """Põe a solicitação na fila (uma vez só). None quando ela não entra no registro. Faz commit."""
    if not applies(request):
        return None
    row = send_for(request.id)
    if row is None:
        # A tentativa imediata é de quem aprovou; a tarefa agendada só pega se ela não terminar.
        row = ProtheusAssetSend(unlock_request_id=request.id, status=S.STATUS_PENDING,
                                created_by=(performed_by or "")[:80], next_attempt_at=_retry_at(1))
        db.session.add(row)
        db.session.commit()
    return row


def _blocked_reason() -> str | None:
    """Por que nada pode ser enviado agora (o registro fica pendente) — ou None."""
    if is_test_mode():
        return "ATLAS em modo de teste, nada é enviado ao Protheus"
    cfg = protheus_api.get_config()
    if not cfg.enabled:
        return "envio ao Protheus desligado em Configurações > Conexões > Protheus; sai quando for ligado"
    if not cfg.is_configured():
        return "API REST do Protheus sem URL, usuário ou senha em Configurações > Conexões > Protheus"
    return None


def _retry_at(attempts: int) -> datetime:
    minutes = RETRY_MINUTES[min(max(attempts, 1), len(RETRY_MINUTES)) - 1]
    return datetime.utcnow() + timedelta(minutes=minutes)


def _response_data(response) -> dict:
    """JSON da resposta. Na recusa, o REST da TOTVS embrulha o JSON da API como texto em
    "errorMessage" ({"errorCode": 409, "errorMessage": "{\\"status\\":\\"ERRO\\",\\"mensagem\\":...}"}):
    ele é aberto e os campos de dentro valem."""
    try:
        data = response.json()
    except ValueError:
        return {}
    if not isinstance(data, dict):
        return {}
    inner = data.get("errorMessage")
    if isinstance(inner, str) and inner.strip().startswith("{"):
        try:
            parsed = json.loads(inner)
        except ValueError:
            parsed = None
        if isinstance(parsed, dict):
            data = {key: value for key, value in data.items() if key != "errorMessage"}
            data.update(parsed)
    return data


def _response_message(response) -> str:
    """Mensagem da resposta do Protheus (JSON do REST da TOTVS ou texto), em uma linha."""
    data = _response_data(response)
    for key in ("mensagem", "message", "errorMessage", "detailedMessage", "erro", "error"):
        value = data.get(key)
        if isinstance(value, str) and value.strip():
            return " ".join(value.split())[:300]
    text = " ".join((response.text or "").split())
    return "" if text.startswith("<") else text[:300]  # página HTML de erro não ajuda


def _response_status(response) -> str:
    """O campo "status" do JSON de resposta da API da ZZ4 ("OK" no sucesso), em maiúsculas; "" sem ele."""
    value = _response_data(response).get("status")
    return value.strip().upper() if isinstance(value, str) else ""


def _already_linked(detail: str, matricula: str) -> bool:
    """409 "Patrimonio X ja esta vinculado em aberto na matricula Y." com Y = a matrícula enviada:
    o item já está com esse colaborador (reenvio, ou registro feito antes à mão) — vale como registrado."""
    plain = _plain(detail)
    match = re.search(r"JA ESTA VINCULADO EM ABERTO NA MATRICULA (\w+)", plain)
    return bool(match and matricula and match.group(1).lstrip("0") == str(matricula).strip().lstrip("0"))


def _finish(row: ProtheusAssetSend, request: UnlockRequest, performed_by: str, status: str, message: str,
            retry_at: datetime | None = None, unreachable: bool = False) -> Outcome:
    """Grava o resultado, registra no log das solicitações (só o que mudou) e faz commit."""
    changed = (row.status, row.message) != (status, message)
    row.status = status
    row.message = message
    if status == S.STATUS_SENT:
        row.sent_at = datetime.utcnow()
        row.next_attempt_at = None
    elif status == S.STATUS_PENDING:
        row.next_attempt_at = retry_at or _retry_at(row.attempts)
    else:
        row.next_attempt_at = None
    if changed or status == S.STATUS_SENT:
        details = item_summary(row.item) if status == S.STATUS_SENT else message
        db.session.add(UnlockRequestLog(
            request_id=request.id,
            event=EVENTS[status],
            patrimonio=request.patrimonio,
            serie=request.serie,
            device_uid=request.device_uid,
            device_name=request.device_name,
            submitted_by=request.submitted_by,
            performed_by=(performed_by or "ATLAS")[:255],
            details=details,
        ))
    db.session.commit()
    return Outcome(status, message, unreachable)


def send(row: ProtheusAssetSend, request: UnlockRequest, performed_by: str) -> Outcome:
    """Tenta registrar no Protheus agora (aprovação, tarefa agendada ou "Reenviar"). Faz commit.

    Nenhuma transação do SQLite fica aberta durante a consulta da matrícula e o POST (que podem
    demorar): as leituras vêm antes de mexer no registro e ele é gravado antes do POST."""
    blocked = _blocked_reason()
    if blocked:
        # Sai assim que o envio puder: na próxima rodada da tarefa depois de ligado.
        return _finish(row, request, performed_by, S.STATUS_PENDING, blocked, retry_at=datetime.utcnow())

    attempts = (row.attempts or 0) + 1
    try:
        payload = build_payload(request, performed_by)
    except RecordError as exc:
        row.attempts, row.last_attempt_at = attempts, datetime.utcnow()
        if exc.retry:
            return _finish(row, request, performed_by, S.STATUS_PENDING, f"{exc}; o ATLAS tenta de novo sozinho",
                           unreachable=True)
        return _finish(row, request, performed_by, S.STATUS_ERROR, str(exc))
    row.attempts, row.last_attempt_at = attempts, datetime.utcnow()
    row.payload_json = json.dumps(payload, ensure_ascii=False)
    db.session.commit()

    try:
        response = protheus_api.post(payload)
    except protheus_api.ProtheusApiError as exc:
        return _finish(row, request, performed_by, S.STATUS_PENDING, f"{str(exc)[:400]}; o ATLAS tenta de novo sozinho",
                       unreachable=True)
    code = response.status_code
    row.response_status = code
    row.response_body = (response.text or "")[:BODY_MAX]
    detail = _response_message(response)
    suffix = f": {detail}" if detail else ""
    if 200 <= code < 300:
        status = _response_status(response)
        if status and status != "OK":
            return _finish(row, request, performed_by, S.STATUS_ERROR,
                           f"o Protheus recusou o registro (status {status}){suffix}")
        return _finish(row, request, performed_by, S.STATUS_SENT, item_summary(payload))
    if code == 409 and _already_linked(detail, payload.get("ZZ4_MAT")):
        return _finish(row, request, performed_by, S.STATUS_SENT,
                       f"{item_summary(payload)} (já estava vinculado em aberto no Protheus)")
    if code in RETRY_HTTP or code >= 500:
        return _finish(row, request, performed_by, S.STATUS_PENDING,
                       f"o Protheus respondeu HTTP {code}{suffix}; o ATLAS tenta de novo sozinho")
    return _finish(row, request, performed_by, S.STATUS_ERROR, f"o Protheus recusou o registro (HTTP {code}){suffix}")


def on_approved(request: UnlockRequest, performed_by: str) -> Outcome | None:
    """Termo aprovado (unlock_requests.approve): entra na fila e tenta registrar na hora. None
    quando a solicitação não entra no registro (SharePoint). Nunca levanta exceção: a aprovação
    já está gravada e o que falhar aqui fica para a tarefa agendada."""
    try:
        row = enqueue(request, performed_by)
        if row is None:
            return None
        return send(row, request, performed_by)
    except Exception as exc:  # noqa: BLE001
        db.session.rollback()
        log.exception("Protheus: falha ao registrar o equipamento da solicitação %s", request.id)
        return Outcome(S.STATUS_PENDING, f"erro inesperado ({exc}); o ATLAS tenta de novo sozinho")


def resend(row: ProtheusAssetSend, performed_by: str) -> Outcome:
    """"Reenviar" da sede: tenta agora, com erro ou antes da hora da próxima tentativa."""
    request = db.session.get(UnlockRequest, row.unlock_request_id)
    if request is None:
        return Outcome(S.STATUS_ERROR, "solicitação de desbloqueio não encontrada")
    return send(row, request, performed_by)


def retry_pending(performed_by: str = TASK_USER) -> dict[str, int]:
    """Tarefa agendada: tenta os pendentes cuja hora chegou. Com o envio desligado, sem configuração
    ou em modo de teste não faz nada (nem mexe nos registros). Sem resposta do Protheus, para na
    primeira falha: os outros ficam para a próxima rodada."""
    counts = {"tentados": 0, S.STATUS_SENT: 0, S.STATUS_PENDING: 0, S.STATUS_ERROR: 0}
    if _blocked_reason():
        return counts
    now = datetime.utcnow()
    due = (
        ProtheusAssetSend.query.filter(
            ProtheusAssetSend.status == S.STATUS_PENDING,
            db.or_(ProtheusAssetSend.next_attempt_at.is_(None), ProtheusAssetSend.next_attempt_at <= now),
        )
        .order_by(ProtheusAssetSend.id)
        .all()
    )
    for row in due:
        request = db.session.get(UnlockRequest, row.unlock_request_id)
        if request is None:
            row.status, row.message, row.next_attempt_at = S.STATUS_ERROR, "solicitação de desbloqueio não encontrada", None
            db.session.commit()
            counts[S.STATUS_ERROR] += 1
            continue
        outcome = send(row, request, performed_by)
        counts["tentados"] += 1
        counts[outcome.status] += 1
        if outcome.unreachable:
            break
    return counts
