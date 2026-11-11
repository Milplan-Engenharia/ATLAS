"""Base dos relatórios em PDF do ATLAS.

Todo PDF do sistema deve usar `AtlasDocTemplate` no lugar do `SimpleDocTemplate` do reportlab:
ele acrescenta em todas as páginas o rodapé padrão, discreto, no canto direito (logo do
sistema + nome). A margem inferior do documento precisa ter ao menos 12 mm.
"""
import os

from reportlab.lib.colors import HexColor
from reportlab.lib.units import mm
from reportlab.platypus import SimpleDocTemplate

FOOTER_TEXT = "ATLAS - Auditoria de TI, Licenças, Ativos e Segurança"
LOGO_PATH = os.path.join(os.path.dirname(__file__), "static", "adminlte", "img", "apple-touch-icon.png")
FOOTER_Y = 6 * mm
LOGO_SIZE = 4 * mm
FONT, FONT_SIZE = "Helvetica", 6.5


def draw_footer(canvas, doc) -> None:
    canvas.saveState()
    right = doc.pagesize[0] - doc.rightMargin
    text_width = canvas.stringWidth(FOOTER_TEXT, FONT, FONT_SIZE)
    canvas.setFont(FONT, FONT_SIZE)
    canvas.setFillColor(HexColor("#8a8f98"))
    canvas.drawRightString(right, FOOTER_Y + 1.2 * mm, FOOTER_TEXT)
    canvas.drawImage(LOGO_PATH, right - text_width - LOGO_SIZE - 1.5 * mm, FOOTER_Y, LOGO_SIZE, LOGO_SIZE,
                     preserveAspectRatio=True, mask="auto")
    canvas.restoreState()


class AtlasDocTemplate(SimpleDocTemplate):
    def build(self, flowables, onFirstPage=None, onLaterPages=None, **kwargs):
        def with_footer(callback):
            def on_page(canvas, doc):
                if callback:
                    callback(canvas, doc)
                draw_footer(canvas, doc)
            return on_page

        super().build(flowables, onFirstPage=with_footer(onFirstPage), onLaterPages=with_footer(onLaterPages), **kwargs)
