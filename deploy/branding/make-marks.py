#!/usr/bin/env python3
"""Bootfact's mark as SVG, from the same geometry the restore desks' wallpaper draws.

    python3 deploy/branding/make-marks.py       # writes the files listed in OUTPUTS

The mark: a disk platter (two grooves and a hub, cut out - transparent, so it
works on any background) inside the dashed boundary of its site. The small form
(favicon) has fewer, thicker dashes and one groove, so it survives 16 px.
Geometry mirrors vmbackup-wallpaper's mark(): change both together.
"""

import math
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent.parent
GREEN_ON_DARK = "#78E678"
GREEN_ON_LIGHT = "#2E9E44"


def mark_svg(*, small: bool = False, colour: str = "", adaptive: bool = False, size: int = 100,
             name: str = "Bootfact Backup", background: str = "") -> str:
    s = 100.0
    width = 7.0 if small else 6.0
    margin = 6.0
    radius = (s / 2 - margin) - width / 2                 # the dashes' centre line
    dashes = 6 if small else 8
    step = 360 / dashes
    circumference = 2 * math.pi * radius
    dash = step * 0.62 / 360 * circumference
    gap = step * 0.38 / 360 * circumference
    offset = step * 0.18 / 360 * circumference
    platter = s * (0.27 if small else 0.29)
    grooves = [0.6] if small else [0.74, 0.5]
    groove_width = 3.0
    hub = platter * 0.2
    fill = "currentColor" if adaptive else colour
    style = ""
    if adaptive:
        style = (f"<style>.mark{{color:{GREEN_ON_LIGHT}}}"
                 f"@media (prefers-color-scheme: dark){{.mark{{color:{GREEN_ON_DARK}}}}}</style>")
    # A raster icon cannot follow the theme, so it carries its own ground: a rounded
    # square in the front page picture's dark, the mark drawn smaller inside it.
    ground = (f'<rect x="0" y="0" width="100" height="100" rx="22" fill="{background}"/>' if background else "")
    inner = ' transform="translate(50 50) scale(0.84) translate(-50 -50)"' if background else ""
    cuts = "".join(f'<circle cx="50" cy="50" r="{platter * k - groove_width / 2:.2f}" fill="none" '
                   f'stroke="black" stroke-width="{groove_width:.1f}"/>' for k in grooves)
    return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 100" width="{size}" height="{size}" '
            f'role="img" aria-label="{name}">'
            f"<title>{name}</title>{style}{ground}"
            f'<defs><mask id="platter" maskUnits="userSpaceOnUse" x="0" y="0" width="100" height="100">'
            f'<circle cx="50" cy="50" r="{platter:.2f}" fill="white"/>{cuts}'
            f'<circle cx="50" cy="50" r="{hub:.2f}" fill="black"/></mask></defs>'
            f'<g class="mark"{inner}>'
            f'<circle cx="50" cy="50" r="{radius:.2f}" fill="none" stroke="{fill}" stroke-width="{width:.1f}" '
            f'stroke-dasharray="{dash:.2f} {gap:.2f}" stroke-dashoffset="{-offset:.2f}"/>'
            f'<rect x="0" y="0" width="100" height="100" fill="{fill}" mask="url(#platter)"/>'
            f"</g></svg>\n")


OUTPUTS = {
    # The web interface: its header is always dark.
    REPO / "frontend/public/assets/bootfact-mark.svg": dict(colour=GREEN_ON_DARK, size=24),
    REPO / "frontend/public/assets/favicon.svg": dict(small=True, adaptive=True, size=32),
    # Documents on either background (the README on GitHub, light or dark).
    HERE / "bootfact-mark-adaptive.svg": dict(adaptive=True, size=96),
    HERE / "bootfact-mark.svg": dict(colour=GREEN_ON_DARK, size=96),
    # The public website (www.bootfact.org): the small form, following the browser's theme.
    REPO / "deploy/publish/site/www/favicon.svg": dict(small=True, adaptive=True, size=32, name="Bootfact Backup"),
}

#: The website's raster icons, drawn from the mark on its own dark ground:
#: favicon.ico (16, 32 and 48 px, each a PNG inside - every browser since 2009
#: reads them) and apple-touch-icon.png (180 px). Needs rsvg-convert.
WEBSITE = REPO / "deploy/publish/site/www"
RASTER_GROUND = "#12151a"


def website_rasters(rsvg: str = "rsvg-convert") -> None:
    import struct
    import subprocess
    import tempfile

    svg = mark_svg(small=True, colour=GREEN_ON_DARK, size=100, name="Bootfact Backup", background=RASTER_GROUND)
    with tempfile.TemporaryDirectory() as work:
        source = Path(work) / "icon.svg"
        source.write_text(svg)

        def png(px: int) -> bytes:
            return subprocess.run([rsvg, "-w", str(px), "-h", str(px), str(source)], check=True,
                                  capture_output=True).stdout

        (WEBSITE / "apple-touch-icon.png").write_bytes(png(180))
        images = [(px, png(px)) for px in (16, 32, 48)]
    header = struct.pack("<HHH", 0, 1, len(images))
    offset = len(header) + 16 * len(images)
    entries, data = b"", b""
    for px, blob in images:
        entries += struct.pack("<BBBBHHII", px, px, 0, 0, 1, 32, len(blob), offset + len(data))
        data += blob
    (WEBSITE / "favicon.ico").write_bytes(header + entries + data)
    print("wrote deploy/publish/site/www/favicon.ico (16, 32, 48) and apple-touch-icon.png (180)")

if __name__ == "__main__":
    for path, options in OUTPUTS.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(mark_svg(**options))
        print(f"wrote {path.relative_to(REPO)}")
    website_rasters()
