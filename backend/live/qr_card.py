# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Universität Osnabrück (virtUOS)

"""Downloadable room QR "card" (#352): the abstimmBAR wordmark above the QR
code and the short link below it, with the three-word room code highlighted —
the same card the share dialog shows, as PNG or SVG for slides and handouts.

The QR is drawn from the module matrix so PNG and SVG share one layout. The
PNG uses the frontend's UI font (bundled in ``live/fonts``); the SVG keeps
real ``<text>`` with a font stack, so slides tools fall back to a sans serif.
"""

import io
from functools import lru_cache
from pathlib import Path
from xml.sax.saxutils import escape

import qrcode
from PIL import Image, ImageDraw, ImageFont

FONT_PATH = Path(__file__).resolve().parent / "fonts" / "PlusJakartaSans-latin-wght.woff2"
FONT_STACK = "'Plus Jakarta Sans', system-ui, -apple-system, 'Segoe UI', Roboto, Arial, sans-serif"

# Tailwind tokens of the frontend (oklch → sRGB): slate-900, slate-600, brand-700.
INK = "#141b1d"
MUTED = "#485255"
BRAND = "#2f7346"

MODULE = 16  # px per QR module in the PNG; the SVG uses the same units
QUIET = 2  # quiet zone around the QR, in modules
MIN_LINK = 14  # px: smallest link text when a long host must fit the width
EM_PER_CHAR = 0.6  # SVG has no font metrics: conservative width per character


def _matrix(url):
    qr = qrcode.QRCode(border=0)
    qr.add_data(url)
    qr.make(fit=True)
    return qr.get_matrix()


def _link_parts(url, code):
    """("host/p/", code) — no scheme, no trailing slash, as in the dialog."""
    shown = url.split("://", 1)[-1].rstrip("/")
    prefix = shown[: -len(code)] if shown.endswith(code) else shown + "/"
    return prefix, code


def _layout(url, code):
    matrix = _matrix(url)
    qr_px = (len(matrix) + 2 * QUIET) * MODULE
    width = qr_px
    wordmark_size = round(width * 0.12)
    link_size = round(width * 0.055)
    return matrix, width, wordmark_size, link_size


@lru_cache(maxsize=8)
def _font(size, weight):
    try:
        font = ImageFont.truetype(str(FONT_PATH), size)
        font.set_variation_by_axes([weight])
    except OSError:  # font missing / FreeType without WOFF2: still render
        font = ImageFont.load_default(size=size)
    return font


def _link_lines(prefix, code, fits):
    """One line if prefix + code fit the width, else the code on its own line."""
    return [(prefix, code)] if fits(prefix, code) else [(prefix, ""), ("", code)]


def render_png(url, code):
    matrix, width, wm_size, link_size = _layout(url, code)
    wordmark = _font(wm_size, 800)
    prefix, code = _link_parts(url, code)
    margin = MODULE * QUIET
    room = width - 2 * margin

    def measure(size):
        regular, bold = _font(size, 400), _font(size, 800)
        return regular, bold, lambda a, b: regular.getlength(a) + bold.getlength(b)

    regular, bold, line_width = measure(link_size)
    lines = _link_lines(prefix, code, lambda a, b: line_width(a, b) <= room)
    # A long host may not fit even on its own line: shrink the link text.
    widest = max(line_width(a, b) for a, b in lines)
    if widest > room:
        link_size = max(MIN_LINK, int(link_size * room / widest))
        regular, bold, line_width = measure(link_size)
    line_height = round(link_size * 1.35)
    wm_height = round(wm_size * 1.25)
    height = margin + wm_height + width + len(lines) * line_height + margin

    image = Image.new("RGB", (width, height), "white")
    draw = ImageDraw.Draw(image)

    # Wordmark, centered: "abstimm" ink + "BAR" brand.
    wm_width = wordmark.getlength("abstimm") + wordmark.getlength("BAR")
    x = (width - wm_width) / 2
    y = margin
    draw.text((x, y), "abstimm", font=wordmark, fill=INK)
    draw.text((x + wordmark.getlength("abstimm"), y), "BAR", font=wordmark, fill=BRAND)

    # QR code (its own quiet zone sits inside the square).
    top = margin + wm_height
    for row, cells in enumerate(matrix):
        for col, dark in enumerate(cells):
            if dark:
                x0 = (col + QUIET) * MODULE
                y0 = top + (row + QUIET) * MODULE
                draw.rectangle((x0, y0, x0 + MODULE - 1, y0 + MODULE - 1), fill="black")

    # Link: prefix muted, code bold brand.
    y = top + width
    for a, b in lines:
        x = (width - line_width(a, b)) / 2
        if a:
            draw.text((x, y), a, font=regular, fill=MUTED)
        if b:
            draw.text((x + regular.getlength(a), y), b, font=bold, fill=BRAND)
        y += line_height

    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


def render_svg(url, code):
    matrix, width, wm_size, link_size = _layout(url, code)
    prefix, code = _link_parts(url, code)
    margin = MODULE * QUIET
    # No font metrics here: estimate the width to decide on a line break and
    # shrink the text, so long hosts never overflow the card.
    room = width - 2 * margin
    fits = len(prefix + code) * link_size * EM_PER_CHAR <= room
    lines = _link_lines(prefix, code, lambda a, b: fits)
    widest = max(len(a + b) for a, b in lines) * link_size * EM_PER_CHAR
    if widest > room:
        link_size = max(MIN_LINK, int(link_size * room / widest))
    line_height = round(link_size * 1.35)
    wm_height = round(wm_size * 1.25)
    height = margin + wm_height + width + len(lines) * line_height + margin
    top = margin + wm_height

    path = "".join(
        f"M{(col + QUIET) * MODULE} {top + (row + QUIET) * MODULE}h{MODULE}v{MODULE}h-{MODULE}z"
        for row, cells in enumerate(matrix)
        for col, dark in enumerate(cells)
        if dark
    )
    texts = []
    y = top + width + link_size
    for a, b in lines:
        spans = ""
        if a:
            spans += f'<tspan fill="{MUTED}">{escape(a)}</tspan>'
        if b:
            spans += f'<tspan fill="{BRAND}" font-weight="800">{escape(b)}</tspan>'
        texts.append(
            f'<text x="{width / 2}" y="{y}" text-anchor="middle" font-size="{link_size}">{spans}</text>'
        )
        y += line_height

    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
        f'viewBox="0 0 {width} {height}" font-family="{FONT_STACK}">'
        f'<title>abstimmBAR – {escape(prefix + code)}</title>'
        f'<rect width="{width}" height="{height}" fill="#fff"/>'
        f'<text x="{width / 2}" y="{margin + wm_size}" text-anchor="middle" '
        f'font-size="{wm_size}" font-weight="800" letter-spacing="-0.5">'
        f'<tspan fill="{INK}">abstimm</tspan><tspan fill="{BRAND}">BAR</tspan></text>'
        f'<path fill="#000" d="{path}"/>'
        + "".join(texts)
        + "</svg>"
    ).encode()
