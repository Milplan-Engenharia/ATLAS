"""Importação retroativa, para a ZZ4 do Protheus, dos termos aprovados antes da integração (dez/2026).

Entrada: a planilha consolidada dos termos aprovados (CSV com ";", como o Excel salva), uma linha
por termo, com as colunas Data do termo, Origem, Patrimônio, Número de série, Matrícula, Nome no
termo, Registrar (Sim/Não) e Observação. As do SharePoint trazem aqui a matrícula, que a lista do
SharePoint não tinha no ATLAS.

Cada linha "Sim" é ligada à solicitação de desbloqueio APROVADA do mesmo patrimônio e série
(a do mesmo dia do termo; senão, a mais próxima) e segue o caminho normal do registro
(protheus_patrimonios: conferência da matrícula no cadastro ativo, descrição e imobilizado da EMC,
ZZ4_DTINI = dia do termo, fila `protheus_asset_sends`, coluna Protheus da tela Geral, Reenviar).

Uma vez só: a solicitação já registrada (situação Registrado) nunca é enviada de novo, então a
planilha pode ser importada outra vez depois de corrigida — só o que faltou é tentado. O Protheus
também não duplica (409 "já vinculado na mesma matrícula" conta como registrado).

Prévia (padrão): não grava nada e não envia nada — diz o que aconteceria com cada linha.
Envio: grava a matrícula/nome da planilha na solicitação (quando diferente, com registro no log),
põe na fila e registra, do termo mais antigo para o mais novo. Sem resposta do Protheus, para:
as linhas restantes ficam "Não tentado" para a próxima importação.
"""
from __future__ import annotations

import csv
import io
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime

from atlas import protheus_patrimonios as P
from atlas.extensions import db
from atlas.mapas_movimentacao import normalize_patrimonio
from atlas.models import ProtheusAssetSend, UnlockRequest, UnlockRequestLog
from atlas.timezone import to_brasilia

S = ProtheusAssetSend

# Resultado de cada linha no relatório.
R_FIX = "A corrigir"  # linha "Não" da planilha: o motivo está na Observação
R_PREVIEW = "Vai registrar"  # prévia: tudo pronto
R_SENT = "Registrado"
R_ALREADY = "Já registrado"
R_PENDING = "Pendente"  # falha passageira: a tarefa agendada tenta de novo sozinha
R_ERROR = "Erro"
R_SKIPPED = "Não tentado"  # o Protheus parou de responder antes desta linha
RESULT_ORDER = (R_ERROR, R_FIX, R_PENDING, R_SKIPPED, R_PREVIEW, R_SENT, R_ALREADY)

REPORT_FIELDS = ("Resultado", "Detalhe", "Linha", "Data do termo", "Origem", "Patrimônio", "Número de série",
                 "Matrícula", "Nome no termo", "Descrição (EMC)", "Tipo", "Solicitação no ATLAS")


class ImportacaoError(Exception):
    """A planilha não pode ser lida ou o envio não pode acontecer agora."""


def _plain(text) -> str:
    decomposed = unicodedata.normalize("NFKD", str(text or ""))
    plain = "".join(c for c in decomposed if not unicodedata.combining(c)).lower()
    return " ".join(re.sub(r"[^a-z0-9]+", " ", plain).split())


def _digits(value) -> str:
    return re.sub(r"\D", "", str(value or ""))


def _same_matricula(a, b) -> bool:
    return _digits(a).lstrip("0") == _digits(b).lstrip("0") and bool(_digits(a))


# Nome da coluna na planilha (sem acento/caixa) -> chave interna.
COLUMNS = {
    "data do termo": "data",
    "origem": "origem",
    "patrimonio": "patrimonio",
    "numero de serie": "serie",
    "matricula": "matricula",
    "nome no termo": "nome",
    "registrar": "registrar",
    "observacao": "observacao",
}
REQUIRED = ("data", "patrimonio", "serie", "matricula", "registrar")


@dataclass
class Row:
    line: int
    data: datetime | None
    origem: str
    patrimonio: str
    serie: str
    matricula: str
    nome: str
    registrar: bool
    observacao: str
    result: str = ""
    detail: str = ""
    request_id: int | None = None
    descricao: str = ""
    tipo: str = ""

    def report(self) -> dict:
        return {
            "Resultado": self.result,
            "Detalhe": self.detail,
            "Linha": self.line,
            "Data do termo": self.data.strftime("%d/%m/%Y") if self.data else "",
            "Origem": self.origem,
            "Patrimônio": self.patrimonio,
            "Número de série": self.serie,
            "Matrícula": self.matricula,
            "Nome no termo": self.nome,
            "Descrição (EMC)": self.descricao,
            "Tipo": self.tipo,
            "Solicitação no ATLAS": self.request_id or "",
        }


@dataclass
class Result:
    rows: list[Row] = field(default_factory=list)
    send: bool = False

    def counts(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for row in self.rows:
            out[row.result] = out.get(row.result, 0) + 1
        return {key: out[key] for key in RESULT_ORDER if key in out}

    def sorted_rows(self) -> list[Row]:
        return sorted(self.rows, key=lambda r: (RESULT_ORDER.index(r.result), r.data or datetime.min, r.line))


def _decode(raw: bytes) -> str:
    for encoding in ("utf-8-sig", "cp1252"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise ImportacaoError("planilha com codificação desconhecida (salve como CSV UTF-8)")


def _parse_date(value: str) -> datetime | None:
    value = (value or "").strip()
    for fmt in ("%d/%m/%Y", "%d/%m/%Y %H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(value, fmt)
        except ValueError:
            continue
    return None


def read_rows(raw: bytes) -> list[Row]:
    text = _decode(raw)
    sample = text[:2000]
    delimiter = ";" if sample.count(";") >= sample.count(",") else ","
    reader = csv.reader(io.StringIO(text), delimiter=delimiter)
    try:
        header = next(reader)
    except StopIteration:
        raise ImportacaoError("planilha vazia") from None
    index = {COLUMNS[_plain(name)]: i for i, name in enumerate(header) if _plain(name) in COLUMNS}
    missing = [name for name, key in COLUMNS.items() if key in REQUIRED and key not in index]
    if missing:
        raise ImportacaoError("faltam colunas na planilha: " + ", ".join(missing))
    rows = []
    for number, values in enumerate(reader, start=2):
        if not any(v.strip() for v in values):
            continue
        get = lambda key: values[index[key]].strip() if key in index and index[key] < len(values) else ""  # noqa: E731
        rows.append(Row(
            line=number,
            data=_parse_date(get("data")),
            origem=get("origem"),
            patrimonio=get("patrimonio"),
            serie=get("serie"),
            matricula=_digits(get("matricula")),
            nome=" ".join(get("nome").split()),
            registrar=_plain(get("registrar")) in ("sim", "s", "x", "1"),
            observacao=get("observacao"),
        ))
    return rows


def _match(row: Row, used: set[int]) -> UnlockRequest | None:
    """Solicitação aprovada do mesmo patrimônio e série: a do dia do termo; senão a mais próxima."""
    pat = normalize_patrimonio(row.patrimonio)
    serie = P._serial_key(row.serie)
    candidates = [
        r for r in UnlockRequest.query.filter_by(status=UnlockRequest.STATUS_APPROVED).all()
        if r.id not in used and normalize_patrimonio(r.patrimonio) == pat and P._serial_key(r.serie) == serie
    ]
    if not candidates:
        return None

    def distance(r: UnlockRequest) -> float:
        local = to_brasilia(r.submitted_at) if r.submitted_at else None
        if local is None or row.data is None:
            return float("inf")
        return abs((local.date() - row.data.date()).days)

    return sorted(candidates, key=lambda r: (distance(r), r.id))[0]


def _apply_person(request: UnlockRequest, row: Row) -> str | None:
    """Põe na solicitação a matrícula (e o nome) da planilha. Texto para o log, ou None se nada mudou."""
    before = request.matricula
    if _same_matricula(before, row.matricula) and (request.colaborador_nome or not row.nome):
        return None
    request.matricula = row.matricula
    if row.nome and (not request.colaborador_nome or not _same_matricula(before, row.matricula)):
        request.colaborador_nome = row.nome[:200]
    return (f"Matrícula {row.matricula} ({row.nome or 'sem nome'}) pela importação retroativa dos termos"
            + (f"; antes: {before}" if before and not _same_matricula(before, row.matricula) else ""))


def run(raw: bytes, send: bool = False, performed_by: str = "importação retroativa") -> Result:
    """Prévia (send=False) ou envio. ImportacaoError se a planilha não serve ou o envio está bloqueado."""
    rows = read_rows(raw)
    if send:
        blocked = P._blocked_reason()
        if blocked:
            raise ImportacaoError(f"envio bloqueado: {blocked}")
    result = Result(rows=rows, send=send)
    used: set[int] = set()
    stopped = False
    # Do termo mais antigo para o mais novo: se o mesmo patrimônio passou por duas pessoas, o
    # Protheus fecha o DTFIM da primeira ao receber a segunda.
    for row in sorted(rows, key=lambda r: (r.data or datetime.min, r.line)):
        if not row.registrar:
            row.result, row.detail = R_FIX, row.observacao or "marcada como Não na planilha"
            continue
        if not row.matricula:
            row.result, row.detail = R_ERROR, "linha marcada Sim sem matrícula"
            continue
        request = _match(row, used)
        if request is None:
            row.result, row.detail = R_ERROR, "nenhuma solicitação aprovada no ATLAS com esse patrimônio e série"
            continue
        used.add(request.id)
        row.request_id = request.id
        current = P.send_for(request.id)
        if current is not None and current.status == S.STATUS_SENT:
            row.result = R_ALREADY
            row.detail = current.message or ""
            item = current.item
            row.descricao, row.tipo = item.get("ZZ4_DESCPT", ""), item.get("ZZ4_TPEQPT", "")
            continue
        if stopped:
            row.result, row.detail = R_SKIPPED, "o Protheus parou de responder antes desta linha; importe de novo"
            continue
        if not send:
            _preview(row, request)
            continue
        stopped = _send(row, request, performed_by)
    return result


def _preview(row: Row, request: UnlockRequest) -> None:
    """Monta o JSON com a matrícula da planilha sem gravar nada."""
    try:
        _apply_person(request, row)
        payload = P.build_payload(request, "prévia")
    except P.RecordError as exc:
        row.result, row.detail = (R_PENDING if exc.retry else R_ERROR), str(exc)
    else:
        row.result = R_PREVIEW
        row.descricao, row.tipo = payload["ZZ4_DESCPT"], payload["ZZ4_TPEQPT"]
        row.detail = P.item_summary(payload)
    finally:
        db.session.rollback()


def _send(row: Row, request: UnlockRequest, performed_by: str) -> bool:
    """Registra a linha. True quando o Protheus não respondeu (a importação para aí)."""
    change = _apply_person(request, row)
    if change:
        db.session.add(UnlockRequestLog(
            request_id=request.id, event=UnlockRequestLog.EVENT_MATRICULA_SET, patrimonio=request.patrimonio,
            serie=request.serie, device_uid=request.device_uid, device_name=request.device_name,
            submitted_by=request.submitted_by, performed_by=performed_by[:255], details=change,
        ))
    db.session.commit()
    send_row = P.enqueue(request, performed_by)
    outcome = P.send(send_row, request, performed_by)
    item = send_row.item
    row.descricao, row.tipo = item.get("ZZ4_DESCPT", ""), item.get("ZZ4_TPEQPT", "")
    row.result = {S.STATUS_SENT: R_SENT, S.STATUS_PENDING: R_PENDING}.get(outcome.status, R_ERROR)
    row.detail = outcome.message
    return outcome.unreachable


def write_report(result: Result) -> bytes:
    """CSV do relatório (";" e UTF-8 com BOM, para abrir direto no Excel): o que corrigir primeiro."""
    out = io.StringIO()
    writer = csv.DictWriter(out, fieldnames=REPORT_FIELDS, delimiter=";")
    writer.writeheader()
    for row in result.sorted_rows():
        writer.writerow(row.report())
    return ("﻿" + out.getvalue()).encode("utf-8")
