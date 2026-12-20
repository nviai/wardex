"""Generate every Wardex logo asset from one glyph definition.

The glyph is a "W" drawn as one rounded stroke, with a detached node above
its middle peak: a guard with raised arms watching over the model (the node).
Geometry lives in a 100x100 box; run this script after changing it:

    .venv/bin/python scripts/brand/make_logo.py
"""

from __future__ import annotations

from pathlib import Path

from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parents[2]
DESKTOP = ROOT / "apps/wardex-desktop"
WEB = ROOT / "apps/wardex-web/wardex_web/static"

# Centre line of the W, left to right, and the node above its middle peak.
W_POINTS = [(22.0, 25.0), (36.0, 74.0), (50.0, 52.0), (64.0, 74.0), (78.0, 25.0)]
NODE = (50.0, 27.0, 8.0)


def shapes(w: float = 12.0, ring: float | None = None):
    """Return the glyph as primitives: ('stroke', pts, width) for a polyline
    with round caps and joins, ('circle', cx, cy, r) or ('ring', cx, cy, r, width)."""
    cx, cy, r = NODE
    out = [("stroke", W_POINTS, w)]
    if ring is None:
        out.append(("circle", cx, cy, r))
    else:
        out.append(("ring", cx, cy, r, ring))
    return out


def svg_elems(prims, fill: str) -> str:
    parts = []
    for p in prims:
        if p[0] == "stroke":
            _, pts, w = p
            d = "M" + " L".join(f"{x:.2f},{y:.2f}" for x, y in pts)
            parts.append(f'<path d="{d}" fill="none" stroke="{fill}" stroke-width="{w:.2f}" '
                         'stroke-linecap="round" stroke-linejoin="round"/>')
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
    # Colour comes from the stylesheet so it can follow the browser theme; the
    # W is a stroke and the node a fill, so each gets its own rule.
    style = ("<style>path { stroke: #000000; } circle { fill: #000000; } @media (prefers-color-scheme: dark) "
             "{ path { stroke: #ffffff; } circle { fill: #ffffff; } }</style>\n  ")
    body = (svg_elems(shapes(), "currentColor")
            .replace(' stroke="currentColor"', "").replace(' fill="currentColor"', ""))
    return (f'<svg xmlns="http://www.w3.org/2000/svg" width="32" height="32" viewBox="10 10 80 80">\n'
            f"  {style}<g>\n    {body}\n  </g>\n</svg>\n")


def glyph_png(
    path: Path,
    size: int = 1024,
    scale: float = 10.24,
    ss: int = 4,
    prims=None,
    origin: float = 0.0,
) -> None:
    """Draw the glyph as black with alpha. `scale` is pixels per unit and
    `origin` the unit that lands on the left and top edge."""
    big = size * ss
    k = scale * ss

    def at(v: float) -> float:
        return (v - origin) * k

    im = Image.new("L", (big, big), 0)
    d = ImageDraw.Draw(im)
    for p in prims if prims is not None else shapes():
        if p[0] == "stroke":
            _, pts, w = p
            h = w / 2
            for (x1, y1), (x2, y2) in zip(pts, pts[1:]):
                d.line([(at(x1), at(y1)), (at(x2), at(y2))], fill=255, width=round(w * k))
            for x, y in pts:  # round caps and joins
                d.ellipse([at(x - h), at(y - h), at(x + h), at(y + h)], fill=255)
        elif p[0] == "circle":
            _, cx, cy, r = p
            d.ellipse([at(cx - r), at(cy - r), at(cx + r), at(cy + r)], fill=255)
        elif p[0] == "ring":
            _, cx, cy, r, w = p
            outer, inner = r + w / 2, r - w / 2
            d.ellipse([at(cx - outer), at(cy - outer), at(cx + outer), at(cy + outer)], fill=255)
            d.ellipse([at(cx - inner), at(cy - inner), at(cx + inner), at(cy + inner)], fill=0)
    alpha = im.resize((size, size), Image.LANCZOS)
    out = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    out.putalpha(alpha)
    out.save(path)


def main() -> None:
    filled, outline = shapes(), shapes(w=9.0, ring=3.5)
    files = {
        DESKTOP / "ui/logo-light.svg": rounded_svg(False),
        DESKTOP / "ui/logo-dark.svg": rounded_svg(True),
        ROOT / "docs/images/icon-rounded-light.svg": rounded_svg(False),
        ROOT / "docs/images/icon-rounded-dark.svg": rounded_svg(True),
        ROOT / "landing/assets/logo.svg": rounded_svg(False),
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
    pngs = {
        # The layer of the macOS app icon, and the icon Tauri gives a window.
        DESKTOP / "macos/AppIcon.icon/Assets/wardex_glyph_1024.png": lambda p: glyph_png(p),
        DESKTOP / "icons/icon.png": lambda p: glyph_png(p),
        # Tray icons: black with alpha only, so macOS can recolour them.
        # 72 px is the 18 pt menu bar height at 4x; the glyph fills the
        # 80-unit box the SVG menu bar icons use.
        DESKTOP / "icons/tray-filled.png": lambda p: glyph_png(p, 72, 0.9, 8, filled, 10.0),
        DESKTOP / "icons/tray-outline.png": lambda p: glyph_png(p, 72, 0.9, 8, outline, 10.0),
    }
    for path, draw in pngs.items():
        draw(path)
        print("wrote", path.relative_to(ROOT))


if __name__ == "__main__":
    main()
