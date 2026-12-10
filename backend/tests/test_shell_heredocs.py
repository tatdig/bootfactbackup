"""No apostrophe inside a ${...} in an unquoted here-document, in any deploy script.

Bash refuses it at run time ("bad substitution: no closing `}'") and `bash -n`
does not notice. It failed the KVM installer's walk-through twice on 2026-10-22:
vmbackup-agent-init's closing summary ("this agent's own disk"), then the
installer's own last message ("the manager's address"), which took the first
administrator's password with it.
"""

from __future__ import annotations

import re
from pathlib import Path

DEPLOY = Path(__file__).resolve().parents[2] / "deploy"
OPENS = re.compile(r"<<-?\s*([A-Za-z_][A-Za-z_0-9]*)")
QUOTED = re.compile(r"<<-?\s*['\"]")
BAD = re.compile(r"\$\{[^}]*'[^}]*\}")


def shell_scripts():
    for path in sorted(DEPLOY.rglob("*")):
        if not path.is_file():
            continue
        try:
            text = path.read_text()
        except (UnicodeDecodeError, OSError):
            continue
        first = text.split("\n", 1)[0]
        if path.suffix == ".sh" or (first.startswith("#!") and "sh" in first):
            yield path, text.splitlines()


def test_no_apostrophe_inside_a_parameter_expansion_in_a_here_document():
    found = []
    for path, lines in shell_scripts():
        i = 0
        while i < len(lines):
            opened = OPENS.search(lines[i])
            if opened and not QUOTED.search(lines[i]):
                word, i = opened.group(1), i + 1
                while i < len(lines) and lines[i].strip() != word:
                    found += [f"{path.relative_to(DEPLOY)}:{i + 1}: {m.group(0)}" for m in BAD.finditer(lines[i])]
                    i += 1
            i += 1
    assert not found, "\n".join(found)


def test_the_check_finds_the_case_it_is_for(tmp_path):
    lines = ["cat <<EOF", "  on ${NAS:-this agent's own disk}", "EOF"]
    assert BAD.search(lines[1]) and not QUOTED.search(lines[0])
