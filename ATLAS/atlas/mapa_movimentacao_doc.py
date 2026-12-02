"""Mapa de Movimentação de Equipamento (LOG.FP-25 REV.01) gerado pelo ATLAS — PDF e XLSX.

Replica a planilha da logística (A4 retrato, colunas A..G, 16 linhas de itens por página; acima
disso, páginas seguintes com o cabeçalho repetido e "Página x de y"). Diferenças em relação à
planilha manual: a Data de Envio é fixa (a planilha usa =HOJE()), e o PDF leva o rodapé padrão
do ATLAS (atlas/pdf.py). Envio cancelado: marca d'água "CANCELADO" e uma linha com quem, quando
e por quê. Modelos validados com a TI em 02/12/2026 (MAP0297 como referência).
"""
import io
import os
from dataclasses import dataclass, field
from datetime import date, datetime

from openpyxl import Workbook
from openpyxl.cell.rich_text import CellRichText, TextBlock
from openpyxl.cell.text import InlineFont
from openpyxl.drawing.image import Image as XLImage
from openpyxl.drawing.spreadsheet_drawing import AnchorMarker, OneCellAnchor
from openpyxl.drawing.xdr import XDRPositiveSize2D
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils.units import pixels_to_EMU
from openpyxl.worksheet.page import PageMargins
from openpyxl.worksheet.pagebreak import Break
from reportlab.lib.colors import HexColor, black
from reportlab.lib.pagesizes import A4
from reportlab.lib.units import mm
from reportlab.pdfgen import canvas as rl_canvas

from atlas.pdf import draw_footer

LOGO = os.path.join(os.path.dirname(__file__), "static", "adminlte", "img", "milplan_mapa.png")
ROWS_PER_PAGE = 16
TITLE = "MAPA DE MOVIMENTAÇÃO DE EQUIPAMENTO"
CODE = "CÓDIGO DO DOCUMENTO: LOG.FP-25 REV.01"
FAVOR = "FAVOR DEVOLVER UMA DAS VIAS ASSINADAS"
# Larguras (pt) das colunas A..G e alturas das faixas da planilha original.
COLS = [114.75, 219.75, 171, 105, 162, 87.75, 147.75]
H_TITLE, H_HEAD, H_VAL, H_GAP, H_COLHEAD, H_ITEM = 79.5, 28.5, 42.75, 8.25, 33.75, 42
H_FAVOR, H_ASSIN, H_SIGN = 47.25, 43.5, 105.75


@dataclass
class MapaItem:
    descricao: str
    patrimonio: str
    rm: str


@dataclass
class Mapa:
    numero: int
    destinatario: str  # como sai no cabeçalho: "M.449 - Nome do destinatário"
    data_envio: date
    remetente: str
    centro_custo: str
    items: list[MapaItem] = field(default_factory=list)
    titulo_arquivo: str = ""
    cancelado: str | None = None  # "CANCELADO em ... por ... — motivo"


def descricao_mapa(modelo: str | None) -> str:
    """Descrição da EMC ("NOTEBOOK DELL LATITUDE 3420 FHD") no padrão dos mapas
    ("Notebook Dell Latitude 3420 FHD"): palavras com dígito ou de até 3 letras ficam como estão."""
    words = []
    for w in (modelo or "").split():
        words.append(w if any(ch.isdigit() for ch in w) or len(w) <= 3 else w.capitalize())
    return " ".join(words)


def _pages(items: list) -> list[list]:
    return [items[i:i + ROWS_PER_PAGE] for i in range(0, max(len(items), 1), ROWS_PER_PAGE)] or [[]]


# ------------------------------------------------------------------ PDF


class _FooterDoc:  # o draw_footer só precisa do tamanho da página e das margens
    pagesize = A4
    rightMargin = 10 * mm
    bottomMargin = 12 * mm


def _pdf_page(c, mapa: Mapa, items: list[MapaItem], page: int, pages: int) -> None:
    W, H = A4
    total_h = H_TITLE + H_HEAD + H_VAL + H_GAP + H_COLHEAD + H_ITEM * ROWS_PER_PAGE + H_FAVOR + H_ASSIN + H_SIGN
    s = min((W - 20 * mm) / sum(COLS), (H - 26 * mm) / total_h)
    top = H - 14 * mm
    xs = [(W - sum(COLS) * s) / 2]
    for w in COLS:
        xs.append(xs[-1] + w * s)
    state = {"y": top}

    def box(c0, c1, h, lines=(), fill=None, color=black):
        x, w, y = xs[c0], xs[c1] - xs[c0], state["y"] - h * s
        if fill:
            c.setFillColor(fill)
            c.rect(x, y, w, h * s, stroke=0, fill=1)
        c.setStrokeColor(black)
        c.setLineWidth(0.8)
        c.rect(x, y, w, h * s, stroke=1, fill=0)
        c.setFillColor(color)
        n = len(lines)
        for i, (text, font, size) in enumerate(lines):
            ty = y + h * s / 2 + (n - 1 - 2 * i) * size * s * 0.65 - size * s * 0.35
            c.setFont(font, size * s)
            c.drawCentredString(x + w / 2, ty, text)

    def row(h, cells):
        for c0, c1, text, font, size in cells:
            box(c0, c1, h, [(text, font, size)])
        state["y"] -= h * s

    box(0, 5, H_TITLE, [(TITLE, "Helvetica-Bold", 20), (CODE, "Helvetica", 9)])
    box(5, 7, H_TITLE)
    lw, lh = 123.75 * s, 72.75 * s
    c.drawImage(LOGO, xs[5] + (xs[7] - xs[5] - lw) / 2, top - H_TITLE * s + (H_TITLE * s - lh) / 2, lw, lh,
                mask="auto", preserveAspectRatio=True)
    state["y"] -= H_TITLE * s
    bold = "Helvetica-Bold"
    row(H_HEAD, [(0, 1, "Nº", bold, 16), (1, 4, "Destinatário: Obra / Fornecedor", bold, 16),
                 (4, 5, "Data de Envio", bold, 16), (5, 7, "Remetente / Setor (Obra)", bold, 16)])
    row(H_VAL, [(0, 1, str(mapa.numero), bold, 14), (1, 4, mapa.destinatario, bold, 14),
                (4, 5, mapa.data_envio.strftime("%d/%m/%Y"), bold, 14), (5, 7, mapa.remetente, bold, 14)])
    state["y"] -= H_GAP * s
    row(H_COLHEAD, [(0, 2, "Descrição", bold, 14), (2, 3, "O.S - N.S - N/A", bold, 14), (3, 4, "Quantidade", bold, 14),
                    (4, 5, "RM - S.A - N/A", bold, 14), (5, 7, "Centro de Custo", bold, 14)])
    for i in range(ROWS_PER_PAGE):
        it = items[i] if i < len(items) else None
        values = (it.descricao, it.patrimonio, "1", it.rm, mapa.centro_custo) if it else ("",) * 5
        row(H_ITEM, [(c0, c1, v, "Helvetica", 12) for (c0, c1), v in zip(((0, 2), (2, 3), (3, 4), (4, 5), (5, 7)), values)])

    box(0, 7, H_FAVOR, [(FAVOR, "Helvetica-BoldOblique", 16)], fill=HexColor("#C0C0C0"), color=HexColor("#FF0000"))
    tw = c.stringWidth(FAVOR, "Helvetica-BoldOblique", 16 * s)
    uy = state["y"] - H_FAVOR * s / 2 - 16 * s * 0.5
    c.setStrokeColor(HexColor("#FF0000"))
    c.line((xs[0] + xs[7] - tw) / 2, uy, (xs[0] + xs[7] + tw) / 2, uy)
    state["y"] -= H_FAVOR * s
    box(0, 7, H_ASSIN, [("Assinatura Logística", "Helvetica", 16)])
    state["y"] -= H_ASSIN * s
    box(0, 3, H_SIGN)
    box(3, 7, H_SIGN)
    bottom = state["y"] - H_SIGN * s
    c.setFillColor(black)
    for c0, c1, line, label in ((0, 3, "_" * 55, "Rubrica / Carimbo"), (3, 7, "_____/_____/______", "Data")):
        cx = (xs[c0] + xs[c1]) / 2
        c.setFont("Helvetica", 11 * s)
        c.drawCentredString(cx, bottom + 16 * s, line)
        c.setFont("Helvetica", 8 * s)
        c.drawCentredString(cx, bottom + 6 * s, label)

    if pages > 1:
        c.setFont("Helvetica", 7)
        c.setFillColor(HexColor("#555555"))
        c.drawRightString(xs[7], H - 9 * mm, f"Página {page} de {pages}")
    if mapa.cancelado:
        c.saveState()
        c.setFillColor(HexColor("#D00000"))
        c.setFillAlpha(0.22)
        c.setFont("Helvetica-Bold", 80)
        c.translate((xs[0] + xs[7]) / 2, (top + bottom) / 2)
        c.rotate(35)
        c.drawCentredString(0, 0, "CANCELADO")
        c.restoreState()
        c.setFillColor(HexColor("#D00000"))
        c.setFont("Helvetica-Bold", 8)
        c.drawString(xs[0], H - 9 * mm, mapa.cancelado[:150])
    draw_footer(c, _FooterDoc)


def pdf_bytes(mapa: Mapa) -> bytes:
    buffer = io.BytesIO()
    c = rl_canvas.Canvas(buffer, pagesize=A4)
    c.setTitle(mapa.titulo_arquivo or f"MAP{mapa.numero:04d}")
    c.setAuthor("ATLAS")
    chunks = _pages(mapa.items)
    for number, chunk in enumerate(chunks, start=1):
        _pdf_page(c, mapa, chunk, number, len(chunks))
        c.showPage()
    c.save()
    return buffer.getvalue()


# ------------------------------------------------------------------ XLSX


def xlsx_bytes(mapa: Mapa) -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.title = "Plan1"
    thin = Side(style="thin", color="000000")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    center = Alignment(horizontal="center", vertical="center", wrap_text=True)
    for i, width in enumerate(COLS):
        ws.column_dimensions["ABCDEFG"[i]].width = round(width / 5.6, 2)  # pt -> largura de caractere (Arial)

    def put(rng, value=None, size=12, bold=False, **font):
        if ":" in rng:
            ws.merge_cells(rng)
        cell = ws[rng.split(":")[0]]
        cell.value = value
        cell.font = Font(name="Arial", size=size, bold=bold, **font)
        cell.alignment = center
        for line in (ws[rng] if ":" in rng else [[cell]]):
            for each in line:
                each.border = border
        return cell

    r = 1
    breaks = []
    for chunk in _pages(mapa.items):
        ws.row_dimensions[r].height = H_TITLE
        put(f"A{r}:E{r}").value = CellRichText(TextBlock(InlineFont(rFont="Arial", sz=20, b=True), TITLE + "\n"),
                                               TextBlock(InlineFont(rFont="Arial", sz=9), CODE))
        put(f"F{r}:G{r}")
        img = XLImage(LOGO)
        img.anchor = OneCellAnchor(_from=AnchorMarker(col=5, colOff=pixels_to_EMU(60), row=r - 1, rowOff=pixels_to_EMU(7)),
                                   ext=XDRPositiveSize2D(pixels_to_EMU(150), pixels_to_EMU(88)))
        ws.add_image(img)
        r += 1
        ws.row_dimensions[r].height = H_HEAD
        put(f"A{r}", "Nº", 16, True)
        put(f"B{r}:D{r}", "Destinatário: Obra / Fornecedor", 16, True)
        put(f"E{r}", "Data de Envio", 16, True)
        put(f"F{r}:G{r}", "Remetente / Setor (Obra)", 16, True)
        r += 1
        ws.row_dimensions[r].height = H_VAL
        put(f"A{r}", mapa.numero, 14, True)
        put(f"B{r}:D{r}", mapa.destinatario, 14, True)
        put(f"E{r}", mapa.data_envio, 14, True).number_format = "DD/MM/YYYY"  # data fixa (o original usa =HOJE())
        put(f"F{r}:G{r}", mapa.remetente, 14, True)
        r += 1
        ws.row_dimensions[r].height = H_GAP
        r += 1
        ws.row_dimensions[r].height = H_COLHEAD
        put(f"A{r}:B{r}", "Descrição", 14, True)
        put(f"C{r}", "O.S - N.S - N/A", 14, True)
        put(f"D{r}", "Quantidade", 14, True)
        put(f"E{r}", "RM - S.A - N/A", 14, True)
        put(f"F{r}:G{r}", "Centro de Custo", 14, True)
        r += 1
        for i in range(ROWS_PER_PAGE):
            it = chunk[i] if i < len(chunk) else None
            ws.row_dimensions[r].height = H_ITEM
            put(f"A{r}:B{r}", it.descricao if it else None, 12)
            patrimonio = (int(it.patrimonio) if it.patrimonio.isdigit() else it.patrimonio) if it else None
            put(f"C{r}", patrimonio, 11).number_format = "0"
            put(f"D{r}", 1 if it else None, 12)
            put(f"E{r}", it.rm if it else None, 12)
            put(f"F{r}:G{r}", mapa.centro_custo if it else None, 12)
            r += 1
        ws.row_dimensions[r].height = H_FAVOR
        put(f"A{r}:G{r}", FAVOR, 16, True, italic=True, underline="single", color="FF0000").fill = PatternFill(
            "solid", fgColor="C0C0C0")
        r += 1
        ws.row_dimensions[r].height = H_ASSIN
        put(f"A{r}:G{r}", "Assinatura Logística", 16)
        r += 1
        ws.row_dimensions[r].height = H_SIGN
        for rng, text in ((f"A{r}:C{r}", "_" * 55 + "\nRubrica / Carimbo"), (f"D{r}:G{r}", "_____/_____/______\nData")):
            put(rng, text, 11).alignment = Alignment(horizontal="center", vertical="bottom", wrap_text=True)
        breaks.append(r)
        r += 1
    if mapa.cancelado:
        ws.cell(row=r + 1, column=1, value=mapa.cancelado).font = Font(name="Arial", size=11, bold=True, color="D00000")

    for b in breaks[:-1]:
        ws.row_breaks.append(Break(id=b))
    ws.page_setup.paperSize = ws.PAPERSIZE_A4
    ws.page_setup.orientation = "portrait"
    ws.page_setup.fitToWidth = 1
    ws.page_setup.fitToHeight = 0
    ws.sheet_properties.pageSetUpPr.fitToPage = True
    ws.print_options.horizontalCentered = True
    ws.page_margins = PageMargins(left=0.39, right=0.39, top=0.6, bottom=0.6)
    ws.print_area = f"A1:G{r - 1}"
    wb.properties.title = mapa.titulo_arquivo or f"MAP{mapa.numero:04d}"
    wb.properties.creator = "ATLAS"
    wb.properties.created = datetime.utcnow()
    buffer = io.BytesIO()
    wb.save(buffer)
    return buffer.getvalue()
