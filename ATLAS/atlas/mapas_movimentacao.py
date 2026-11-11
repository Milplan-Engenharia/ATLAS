"""Leitura dos mapas de movimentação de equipamento (.xls da logística) — fonte do Módulo 5.

Só entram arquivos cujo nome contém "Notebook" e cuja data de modificação é a partir
de uma data mínima (Config.MAPAS_DESDE). De cada mapa são lidos os números de patrimônio
da coluna C, nas linhas de itens entre o cabeçalho "Descrição" e o rodapé "FAVOR
DEVOLVER...".

Regras de leitura da coluna C (validadas contra os mapas reais de 2026):
- Célula numérica (ex.: 171733) -> um patrimônio.
- Célula texto: cada sequência só de dígitos é um patrimônio; sequências com letras são
  número de série escrito à mão e são ignoradas (ex.: "195939 / PE0FLW90",
  "154396 (HYG36V3)" -> 195939 / 154396). Vários números na mesma célula
  ("125083 / 125125") viram um patrimônio cada, marcados como múltiplos.
- Célula sem nenhum dígito ("/", "N/A", "DOAÇÃO", vazia) não é patrimônio.
- Célula com dígitos mas sem nenhuma sequência só de dígitos (ex.: "MP001134") sai
  inteira como patrimônio — como não existe na EMC, fica com status "Erro" para revisão.

Sem dependência do Flask: usado tanto pelo sync do ATLAS quanto pelo script agendado.
A data de modificação é sempre em horário de Brasília (independe do fuso da máquina).
"""
import os
import re
from dataclasses import dataclass
from datetime import datetime

import xlrd

from atlas.timezone import file_mtime_brasilia

PATRIMONIO_COL = 2  # coluna C


@dataclass
class MapEntry:
    patrimonio: str
    multiplos: bool
    celula_original: str
    descricao: str
    arquivo: str  # caminho relativo à pasta dos mapas
    linha: int  # 1-based, como no Excel
    data_modificacao: datetime


def normalize_patrimonio(value: str | None) -> str:
    """Chave de comparação com o `imobilizado` da EMC (sem zeros à esquerda)."""
    return (value or "").strip().upper().lstrip("0")


def _cell_text(cell) -> str:
    if cell.ctype == xlrd.XL_CELL_NUMBER and float(cell.value).is_integer():
        return str(int(cell.value))
    return str(cell.value).strip()


def extract_patrimonios(cell) -> list[str]:
    if cell.ctype == xlrd.XL_CELL_NUMBER:
        return [_cell_text(cell)]
    if cell.ctype != xlrd.XL_CELL_TEXT:
        return []

    text = cell.value.strip()
    if not re.search(r"\d", text):
        return []
    tokens = re.findall(r"[A-Za-z0-9]+", text)
    numeric = [t for t in tokens if t.isdigit()]
    return numeric or [text]


def _find_item_rows(sheet) -> range:
    header = None
    for r in range(sheet.nrows):
        if str(sheet.cell_value(r, 0)).strip().lower().startswith("descri"):
            header = r
            break
    if header is None:
        return range(0)

    end = sheet.nrows
    for r in range(header + 1, sheet.nrows):
        if "FAVOR DEVOLVER" in str(sheet.cell_value(r, 0)).upper():
            end = r
            break
    return range(header + 1, end)


def list_map_files(pasta: str, desde: datetime) -> list[tuple[str, datetime]]:
    files = []
    for root, _dirs, names in os.walk(pasta):
        for name in names:
            if name.startswith("~$") or not name.lower().endswith(".xls"):
                continue
            if "notebook" not in name.lower():
                continue
            path = os.path.join(root, name)
            modified = file_mtime_brasilia(os.stat(path).st_mtime)
            if modified >= desde:
                files.append((path, modified))
    files.sort(key=lambda f: f[0].lower())
    return files


def read_map(path: str, modified: datetime, pasta: str) -> list[MapEntry]:
    sheet = xlrd.open_workbook(path).sheet_by_index(0)
    if sheet.ncols <= PATRIMONIO_COL:
        return []

    arquivo = os.path.relpath(path, pasta)
    entries = []
    for r in _find_item_rows(sheet):
        cell = sheet.cell(r, PATRIMONIO_COL)
        patrimonios = extract_patrimonios(cell)
        for patrimonio in patrimonios:
            entries.append(
                MapEntry(
                    patrimonio=patrimonio,
                    multiplos=len(patrimonios) > 1,
                    celula_original=_cell_text(cell),
                    descricao=str(sheet.cell_value(r, 0)).strip(),
                    arquivo=arquivo,
                    linha=r + 1,
                    data_modificacao=modified,
                )
            )
    return entries


def read_all_maps(pasta: str, desde: datetime) -> tuple[list[MapEntry], int, list[tuple[str, Exception]]]:
    """Lê todos os mapas elegíveis. Retorna (entradas, qtd_arquivos, falhas).

    Um mapa ilegível (aberto, sincronizando, corrompido) não interrompe os demais —
    vai para `falhas` com o caminho relativo e a exceção.
    """
    files = list_map_files(pasta, desde)
    entries, falhas = [], []
    for path, modified in files:
        try:
            entries.extend(read_map(path, modified, pasta))
        except Exception as exc:
            falhas.append((os.path.relpath(path, pasta), exc))
    return entries, len(files), falhas
