"""Bootfact's mark: the SVG files are what deploy/branding/make-marks.py writes, and the
web interface uses them (the restore desks draw the same mark in vmbackup-wallpaper)."""

import importlib.util
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]


def generator():
    spec = importlib.util.spec_from_file_location("make_marks", REPO / "deploy" / "branding" / "make-marks.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_svg_files_are_the_generators_output():
    marks = generator()
    for path, options in marks.OUTPUTS.items():
        assert path.read_text() == marks.mark_svg(**options), f"{path} was edited by hand: run make-marks.py"


def test_the_small_form_survives_a_favicon():
    marks = generator()
    small, full = marks.mark_svg(small=True, adaptive=True), marks.mark_svg(colour="#78E678")
    assert small.count('stroke="black"') == 1 and full.count('stroke="black"') == 2, "one groove when small"
    assert 'stroke-width="7.0"' in small, "thicker dashes when small"
    assert "prefers-color-scheme: dark" in small and "prefers-color-scheme" not in full


def test_the_web_interface_shows_the_mark_and_its_favicon():
    layout = (REPO / "frontend" / "src" / "Views" / "layout.php").read_text()
    assert "assets/favicon.svg" in layout and 'class="brand-mark"' in layout
    assert "bootfact-mark.svg" in layout
