"""Leitura do PDF "Comprovante de Entrega" da EMC (anexo dos e-mails de naoresponda@emc.com.br).

Layout (conferido em 35 comprovantes reais, set/2026): cabeçalho com "O.S.:", "Contrato:"
e "Data:" (às vezes com espaços: "11/ 09/ 2026"), o campo "TICKET:" (chamado, texto livre) e uma tabela "Nº | ITEM | MODELO", em
que ITEM é o número de patrimônio e MODELO a descrição (ex.: "COMPUTADOR DELL OPTIPLEX
7070SFF I5, ..."), que pode quebrar em duas linhas. A tabela pode continuar em outras
páginas, com ou sem o cabeçalho repetido. Mesma lógica do antigo
Extract-ComprovanteEntrega.py (pdfplumber).
"""
import io
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import date, datetime

import pdfplumber

DATA_RE = re.compile(r"Data:\s*(\d{1,2})\s*/\s*(\d{1,2})\s*/\s*(\d{4})")
OS_RE = re.compile(r"O\.S\.:\s*(\d+)")
CONTRATO_RE = re.compile(r"Contrato:\s*(\d+)")
# "TICKET: CHAMADO #56577", "TICKET: CHAMDO: 59772" — texto livre digitado pela EMC; na
# Solicitar Locação é o número da solicitação (LOC-000123), lido em atlas/locacoes.py.
TICKET_RE = re.compile(r"TICKET\s*:\s*([^\n\r]*)", re.I)


class ComprovanteError(Exception):
    pass


@dataclass
class ReceiptItem:
    numero: int  # coluna "Nº"
    patrimonio: str  # coluna "ITEM"
    descricao: str  # coluna "MODELO"


@dataclass
class Receipt:
    os_numero: str | None = None
    contrato: str | None = None
    data: date | None = None
    ticket: str | None = None  # campo TICKET (chamado), como veio
    items: list[ReceiptItem] = field(default_factory=list)


def _clean(value) -> str:
    return re.sub(r"\s+", " ", (value or "").strip())


def normalize_text(value: str) -> str:
    """Maiúsculas e sem acentos — para procurar as palavras-chave na descrição."""
    decomposed = unicodedata.normalize("NFKD", value or "")
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch)).upper()


def _is_header(row) -> bool:
    cells = {_clean(c).lower() for c in row}
    return {"item", "modelo"} <= cells


def parse_receipt(content: bytes) -> Receipt:
    """Lê o PDF (bytes do anexo). Levanta ComprovanteError se não reconhecer o layout."""
    try:
        with pdfplumber.open(io.BytesIO(content)) as pdf:
            text = "\n".join(page.extract_text() or "" for page in pdf.pages)
            tables = [table for page in pdf.pages for table in page.extract_tables()]
    except Exception as exc:  # PDF corrompido/protegido
        raise ComprovanteError(f"PDF ilegível: {exc}") from exc

    receipt = Receipt()
    if m := OS_RE.search(text):
        receipt.os_numero = m.group(1)
    if m := CONTRATO_RE.search(text):
        receipt.contrato = m.group(1)
    if m := TICKET_RE.search(text):
        receipt.ticket = _clean(m.group(1))[:60] or None
    if m := DATA_RE.search(text):
        try:
            receipt.data = datetime(int(m.group(3)), int(m.group(2)), int(m.group(1))).date()
        except ValueError:
            pass

    in_items = False
    for table in tables:
        if not table:
            continue
        if _is_header(table[0]):
            header = [_clean(c).lower() for c in table[0]]
            col_item, col_modelo = header.index("item"), header.index("modelo")
            col_num = 0 if col_item != 0 else None
            rows = table[1:]
            in_items = True
        elif in_items and len(table[0]) >= 3:
            rows = table  # continuação da tabela em outra página, sem o cabeçalho
        else:
            in_items = False
            continue
        for row in rows:
            if len(row) <= max(col_item, col_modelo):
                continue
            patrimonio = _clean(row[col_item])
            descricao = _clean(row[col_modelo])
            if not patrimonio and not descricao:
                continue
            numero = _clean(row[col_num]) if col_num is not None else ""
            receipt.items.append(
                ReceiptItem(int(numero) if numero.isdigit() else len(receipt.items) + 1, patrimonio, descricao)
            )

    if not receipt.items:
        raise ComprovanteError("tabela de itens (Nº / ITEM / MODELO) não encontrada no PDF")
    return receipt
