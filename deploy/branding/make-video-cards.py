"""The install recording's title and end cards (the project's design notes, shots 1 and 18).

    python3 deploy/branding/make-video-cards.py OUT_DIR [--repo URL] [--article URL]
    python3 deploy/branding/make-video-cards.py OUT_DIR --reinstall [--repo URL]

Draws OUT_DIR/title.png and OUT_DIR/end.png at 1920x1080, on the Operator Desktop's
wallpaper: its background, colours, mark and panel come from
deploy/restore-workstation/vmbackup-wallpaper, loaded from this checkout rather than
copied, so the video looks like the product. The desk's own panel and diagram are
left out. --reinstall draws the reinstall video's cards instead (the project's design notes,
shots 1, 17 and 18): title.png, redo.png and end.png. Needs Pillow (python3-pillow) and DejaVu Sans Mono. To a video:

    ffmpeg -loop 1 -framerate 60 -t 4 -i title.png -vf "fade=in:d=0.5,fade=out:st=3.5:d=0.5,format=yuv420p" title.mp4
    ffmpeg -loop 1 -framerate 60 -t 6 -i end.png -vf "fade=in:d=0.5,format=yuv420p" end.mp4
"""

import argparse
import importlib.machinery
import importlib.util
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

REPO = Path(__file__).resolve().parents[2]
loader = importlib.machinery.SourceFileLoader("wallpaper", str(REPO / "deploy/restore-workstation/vmbackup-wallpaper"))
spec = importlib.util.spec_from_loader("wallpaper", loader)
wp = importlib.util.module_from_spec(spec)
loader.exec_module(wp)

# Rocky's place for DejaVu Sans Mono, then Debian's and Ubuntu's (the wallpaper's own).
FONT_DIR = next((d for d in ("/usr/share/fonts/dejavu-sans-mono-fonts", "/usr/share/fonts/truetype/dejavu")
                 if Path(d, "DejaVuSansMono.ttf").exists()), "/usr/share/fonts/truetype/dejavu")
MONO = f"{FONT_DIR}/DejaVuSansMono.ttf"
MONO_BOLD = f"{FONT_DIR}/DejaVuSansMono-Bold.ttf"
W, H = 1920, 1080


def background():
    """Layer 1 of the wallpaper (the platter and its site's boundary), as it draws it."""
    u = W / 1920
    img = Image.new("RGB", (W, H), wp.BG)
    d = ImageDraw.Draw(img, "RGBA")
    cx, cy = 0.02 * W, 1.0 * H
    for k, r in enumerate(range(int(200 * u), int(880 * u), max(8, int(34 * u)))):
        d.ellipse((cx - r, cy - r, cx + r, cy + r), outline=wp.GREEN + (max(16, 46 - k),), width=max(1, int(2 * u)))
    hub = 90 * u
    d.ellipse((cx - hub, cy - hub, cx + hub, cy + hub), fill=wp.GREEN + (22,))
    boundary = 960 * u
    for i in range(14):
        start = 270 + i * 6.6
        d.arc((cx - boundary, cy - boundary, cx + boundary, cy + boundary), start, start + 3.6,
              fill=wp.GREEN + (70,), width=max(2, int(7 * u)))
    return img, d


def scanlines(d):
    """Layer 4 of the wallpaper."""
    for yy in range(0, H, 3):
        d.line((0, yy, W, yy), fill=(0, 0, 0, 38))


def wordmark(img, d, top, size):
    """The mark and BOOTFACT BACKUP, centred as one line."""
    big = ImageFont.truetype(MONO_BOLD, size)
    logo = wp.mark(int(size * 1.9))
    text_w = d.textlength("BOOTFACT BACKUP", font=big)
    gap = size * 0.6
    total = logo.width + gap + text_w
    x = (W - total) / 2
    img.paste(logo, (int(x), int(top)), logo)
    d.text((x + logo.width + gap, top + logo.height / 2), "BOOTFACT BACKUP", font=big, fill=wp.GREEN, anchor="lm")
    return top + logo.height


def centred(d, y, text, size, colour, bold=False):
    font = ImageFont.truetype(MONO_BOLD if bold else MONO, size)
    d.text((W / 2, y), text, font=font, fill=colour, anchor="mm")


def panel(d, top, bottom, width):
    """The wallpaper's panel: dark, rounded, a faint green edge (what its own text sits on)."""
    d.rounded_rectangle(((W - width) / 2, top, (W + width) / 2, bottom), radius=14,
                        fill=(4, 10, 6, 215), outline=(70, 140, 75, 170), width=2)


def title(out, subtitle="Incremental, boot-verified backups for plain KVM"):
    img, d = background()
    panel(d, 340, 700, 1320)
    bottom = wordmark(img, d, 400, 76)
    centred(d, bottom + 70, subtitle, 40, wp.GREY)
    scanlines(d)
    img.save(out)


REDO = ["Schedules",
        "Users, and the admin password",
        "Alerts: e-mail, webhook",
        "The offsite copy (its key goes on the agent again)",
        "Desk access keys",
        "Your own TLS certificate"]


def redo(out):
    """Shot 17 of the reinstall video: what lived only in the old manager."""
    img, d = background()
    panel(d, 200, 880, 1320)
    centred(d, 290, "What lived only in the old manager", 48, wp.GREEN, bold=True)
    centred(d, 360, "Set these again after a reinstall:", 34, wp.GREY)
    font = ImageFont.truetype(MONO, 36)
    left = (W - 1100) / 2
    for i, item in enumerate(REDO):
        y = 460 + i * 66
        d.text((left, y), "\u2022", font=font, fill=wp.GREEN, anchor="lm")
        d.text((left + 50, y), item, font=font, fill=wp.GREY, anchor="lm")
    scanlines(d)
    img.save(out)


def reinstall_end(out, repo):
    img, d = background()
    panel(d, 240, 870, 1180)
    bottom = wordmark(img, d, 300, 64)
    centred(d, bottom + 60, "Reinstalling, without losing a backup", 34, wp.GREY)
    centred(d, bottom + 190, repo, 46, wp.GREEN, bold=True)
    centred(d, bottom + 260, "How: docs/kvm/INSTALL.md, Installation and Remove it", 32, wp.GREY)
    centred(d, bottom + 380, "AGPL-3.0", 32, wp.DIM)
    scanlines(d)
    img.save(out)


def end(out, repo, article):
    img, d = background()
    panel(d, 240, 870, 1180)
    bottom = wordmark(img, d, 300, 64)
    centred(d, bottom + 60, "Incremental, boot-verified backups for plain KVM", 34, wp.GREY)
    centred(d, bottom + 190, repo, 46, wp.GREEN, bold=True)
    centred(d, bottom + 260, f"The article: {article}", 32, wp.GREY)
    centred(d, bottom + 380, "AGPL-3.0", 32, wp.DIM)
    scanlines(d)
    img.save(out)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("out", type=Path)
    parser.add_argument("--repo", default="codeberg.org/tatdig/bootfactbackup",
                        help="the repository's address on the end card")
    parser.add_argument("--article", default="LINK", help="the article's address on the end card")
    parser.add_argument("--reinstall", action="store_true", help="the reinstall video's cards instead")
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    if args.reinstall:
        title(args.out / "title.png", "Reinstalling, without losing a backup")
        redo(args.out / "redo.png")
        reinstall_end(args.out / "end.png", args.repo)
    else:
        title(args.out / "title.png")
        end(args.out / "end.png", args.repo, args.article)
