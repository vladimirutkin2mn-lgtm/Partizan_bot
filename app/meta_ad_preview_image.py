"""A local, square creative when this Meta brief has no reusable image."""

import hashlib
import io

from PIL import Image, ImageDraw, ImageFont


def _font(size: int, *, serif: bool = False) -> ImageFont.FreeTypeFont:
    try:
        return ImageFont.truetype("DejaVuSerif.ttf" if serif else "DejaVuSans.ttf", size)
    except OSError:
        return ImageFont.load_default(size=size)


def _lines(text: str, font: ImageFont.FreeTypeFont, width: int, limit: int) -> list[str]:
    """Wrap by actual glyph widths, including words/scripts without spaces."""
    result = []
    remaining = " ".join(text.split())
    while remaining and len(result) < limit:
        if font.getlength(remaining) <= width:
            result.append(remaining)
            break
        lo, hi = 1, len(remaining)
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if font.getlength(remaining[:mid]) <= width:
                lo = mid
            else:
                hi = mid - 1
        split = remaining.rfind(" ", 0, lo + 1)
        cut = split if split > 0 else lo
        line, remaining = remaining[:cut].strip(), remaining[cut:].lstrip()
        if len(result) == limit - 1 and remaining:
            while line and font.getlength(line + "…") > width:
                line = line[:-1].rstrip()
            line += "…"
        result.append(line)
    return result


def render_meta_preview_image(headline: str, primary_text: str) -> bytes:
    palettes = (
        ("#412130", "#784456", "#f9dfd5"),
        ("#193b38", "#3e6661", "#e2f1dc"),
        ("#222e49", "#465777", "#ebe4d6"),
    )
    seed = hashlib.sha256(headline.encode()).digest()
    background, ink, paper = palettes[seed[0] % len(palettes)]
    canvas = Image.new("RGB", (1080, 1080), background)
    draw = ImageDraw.Draw(canvas)
    for radius in range(275, 635, 21):
        draw.ellipse((1100 - radius, -100 - radius, 1100 + radius, -100 + radius), outline=ink, width=2)
    margin = 78
    draw.line((margin, 162, 1002, 162), fill=ink, width=2)
    heading = _font(89, serif=True)
    for index, line in enumerate(_lines(headline, heading, 924, 3)):
        draw.text((margin, 248 + index * 119), line, font=heading, fill=paper)
    draw.line((margin, 748, margin + 80, 748), fill=paper, width=3)
    body = _font(39)
    for index, line in enumerate(_lines(primary_text, body, 924, 3)):
        draw.text((margin, 790 + index * 54), line, font=body, fill=paper)
    output = io.BytesIO()
    canvas.save(output, format="PNG")
    return output.getvalue()
