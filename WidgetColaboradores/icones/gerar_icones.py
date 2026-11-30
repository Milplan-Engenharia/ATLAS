"""Gera os ícones do widget Consulta de Colaboradores (rodar uma vez; os arquivos ficam no git).

    ..\\..\\ATLAS\\venv\\Scripts\\python.exe gerar_icones.py

- WidgetColaboradores.ico: ícone do .exe (16 a 256 px).
- bandeja_<t>.png: ícone da bandeja (16, 20, 24, 32 px), embutido no .exe pelo build.ps1.
Desenho: crachá azul-marinho (cor do cabeçalho dos widgets) com uma pessoa branca e a faixa
vermelha embaixo, como no card do Widget de Licenças.
"""
from pathlib import Path

from PIL import Image, ImageDraw

NAVY = (22, 38, 77, 255)
RED = (200, 30, 45, 255)
WHITE = (255, 255, 255, 255)
HERE = Path(__file__).parent


def draw(size: int) -> Image.Image:
    scale = 8  # desenha grande e reduz (bordas suaves)
    s = size * scale
    img = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    pad = s * 0.04
    d.rounded_rectangle([pad, pad, s - pad, s - pad], radius=s * 0.18, fill=NAVY)
    # faixa vermelha
    d.rectangle([pad + s * 0.12, s * 0.80, s - pad - s * 0.12, s * 0.86], fill=RED)
    # pessoa: cabeça e ombros
    cx = s / 2
    r = s * 0.15
    d.ellipse([cx - r, s * 0.20, cx + r, s * 0.20 + 2 * r], fill=WHITE)
    d.pieslice([cx - s * 0.28, s * 0.50, cx + s * 0.28, s * 0.98], 180, 360, fill=WHITE)
    return img.resize((size, size), Image.LANCZOS)


def main() -> None:
    big = draw(256)
    big.save(HERE / "WidgetColaboradores.ico", sizes=[(16, 16), (20, 20), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])
    for t in (16, 20, 24, 32):
        draw(t).save(HERE / f"bandeja_{t}.png")
    print("ok")


if __name__ == "__main__":
    main()
