"""Generate every wardex (NVIAI MLX) logo asset from one glyph definition.

The glyph is an "N" whose top-right corner is a detached node: two stems
joined by a diagonal path, the node standing for a neuron / the model.
Geometry lives in a 100x100 box; run this script after changing it:

    .venv/bin/python scripts/brand/make_logo.py
"""

from __future__ import annotations

import math
from pathlib import Path

from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parents[2]
MAC = ROOT / "apps/wardex-mac/Resources"
WEB = ROOT / "apps/wardex-web/wardex_web/static"


def shapes(w: float = 16.0, ring: float | None = None):
    """Return the glyph as primitives: ('rect', x, y, w, h, r), ('poly', pts),
    ('circle', cx, cy, r) or ('ring', cx, cy, r, width)."""
    h = w / 2
    lx, rx = 18 + h, 82 - h  # stem centre lines
    top, bottom = 20 + h, 80 - h
    node_y = top
    out = [
        ("rect", lx - h, top - h, w, bottom - top + w, h),  # left stem
        ("rect", rx - h, 47, w, bottom + h - 47, h),  # right stem (lower)
    ]
    dx, dy = rx - lx, bottom - top
    n = math.hypot(dx, dy)
    nx, ny = -dy / n * h, dx / n * h
    out.append(("poly", [(lx - nx, top - ny), (rx - nx, bottom - ny),
                         (rx + nx, bottom + ny), (lx + nx, top + ny)]))
    if ring is None:
        out.append(("circle", rx, node_y, 9.5))
    else:
        out.append(("ring", rx, node_y, 9.5, ring))
    return out


def svg_elems(prims, fill: str) -> str:
    parts = []
    for p in prims:
        if p[0] == "rect":
            _, x, y, w, h, r = p
            parts.append(f'<rect x="{x:.2f}" y="{y:.2f}" width="{w:.2f}" height="{h:.2f}" rx="{r:.2f}" fill="{fill}"/>')
        elif p[0] == "poly":
            pts = " ".join(f"{x:.2f},{y:.2f}" for x, y in p[1])
            parts.append(f'<polygon points="{pts}" fill="{fill}"/>')
        elif p[0] == "circle":
            _, cx, cy, r = p
            parts.append(f'<circle cx="{cx:.2f}" cy="{cy:.2f}" r="{r:.2f}" fill="{fill}"/>')
        else:
            _, cx, cy, r, sw = p
            parts.append(f'<circle cx="{cx:.2f}" cy="{cy:.2f}" r="{r - sw / 2:.2f}" fill="none" stroke="{fill}" stroke-width="{sw:.2f}"/>')
    return "\n    ".join(parts)


def plain_svg(prims, fill: str, size: int = 1024, extra: str = "") -> str:
    return (f'<svg xmlns="http://www.w3.org/2000/svg" width="{size}" height="{size}" viewBox="10 10 80 80">\n'
            f"  {extra}<g>\n    {svg_elems(prims, fill)}\n  </g>\n</svg>\n")


def rounded_svg(dark: bool) -> str:
    top, bot, fg, op = ("#2d2d2d", "#1a1a1a", "#ffffff", 0.3) if dark else ("#ffffff", "#f0f0f0", "#000000", 0.15)
    return f'''<svg xmlns="http://www.w3.org/2000/svg" width="160" height="160" viewBox="0 0 160 160">
  <defs>
    <filter id="shadow" x="-10%" y="-10%" width="130%" height="130%">
      <feDropShadow dx="0" dy="2" stdDeviation="6" flood-color="#000" flood-opacity="{op}"/>
    </filter>
    <linearGradient id="bg" x1="0" y1="0" x2="0" y2="1">
      <stop offset="0%" stop-color="{top}"/>
      <stop offset="100%" stop-color="{bot}"/>
    </linearGradient>
  </defs>
  <rect x="10" y="10" width="140" height="140" rx="32" fill="url(#bg)" filter="url(#shadow)"/>
  <g transform="translate(30, 30)">
    {svg_elems(shapes(), fg)}
  </g>
</svg>
'''


def favicon_svg() -> str:
    style = "<style>* { fill: #000000; } @media (prefers-color-scheme: dark) { * { fill: #ffffff; } }</style>\n  "
    body = svg_elems(shapes(), "currentColor").replace(' fill="currentColor"', "")
    return (f'<svg xmlns="http://www.w3.org/2000/svg" width="32" height="32" viewBox="10 10 80 80">\n'
            f"  {style}<g>\n    {body}\n  </g>\n</svg>\n")


def glyph_png(path: Path, size: int = 1024, scale: float = 10.24, ss: int = 4) -> None:
    big = size * ss
    k = scale * ss
    im = Image.new("L", (big, big), 0)
    d = ImageDraw.Draw(im)
    for p in shapes():
        if p[0] == "rect":
            _, x, y, w, h, r = p
            d.rounded_rectangle([x * k, y * k, (x + w) * k, (y + h) * k], radius=r * k, fill=255)
        elif p[0] == "poly":
            d.polygon([(x * k, y * k) for x, y in p[1]], fill=255)
        elif p[0] == "circle":
            _, cx, cy, r = p
            d.ellipse([(cx - r) * k, (cy - r) * k, (cx + r) * k, (cy + r) * k], fill=255)
    alpha = im.resize((size, size), Image.LANCZOS)
    out = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    out.putalpha(alpha)
    out.save(path)


def main() -> None:
    filled, outline = shapes(), shapes(w=11.0, ring=4.5)
    files = {
        MAC / "Assets.xcassets/AppLogo.imageset/icon-rounded-light.svg": rounded_svg(False),
        MAC / "Assets.xcassets/AppLogo.imageset/icon-rounded-dark.svg": rounded_svg(True),
        MAC / "Assets.xcassets/MenubarFilled.imageset/menubar-filled.svg": plain_svg(filled, "#000000", 497),
        MAC / "Assets.xcassets/MenubarOutline.imageset/menubar-outline.svg": plain_svg(outline, "#000000", 497),
        ROOT / "docs/images/icon-rounded-light.svg": rounded_svg(False),
        ROOT / "docs/images/icon-rounded-dark.svg": rounded_svg(True),
        WEB / "favicon.svg": favicon_svg(),
        WEB / "logo-light.svg": plain_svg(filled, "#000000"),
        WEB / "logo-dark.svg": plain_svg(filled, "#ffffff"),
        WEB / "navbar-logo-light.svg": plain_svg(filled, "#000000", 497),
        WEB / "navbar-logo-dark.svg": plain_svg(filled, "#ffffff", 497),
        WEB / "menubar-filled.svg": plain_svg(filled, "#000000", 497),
        WEB / "menubar-outline.svg": plain_svg(outline, "#000000", 497),
    }
    for path, text in files.items():
        path.write_text(text)
        print("wrote", path.relative_to(ROOT))
    icon_dir = MAC / "AppIcon.icon/Assets"
    glyph_png(icon_dir / "wardex_glyph_1024.png")
    print("wrote", (icon_dir / "wardex_glyph_1024.png").relative_to(ROOT))


if __name__ == "__main__":
    main()
