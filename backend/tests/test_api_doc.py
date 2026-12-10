"""docs/API.md lists every endpoint the API serves (2026-11-01).

The document details the endpoints the web interface was first built on, and
covered 18 of 71 routes when it was checked: the rest had been added without it.
Its *Every endpoint* index is generated from the routes in vmbackup.api and their
docstrings, and this test fails when the two differ. To bring it up to date:

    .venv/bin/python backend/tests/test_api_doc.py
"""

from __future__ import annotations

import ast
import re
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
API = REPO / "backend/vmbackup/api.py"
DOC = REPO / "docs/API.md"
START, END = "<!-- endpoints:start -->", "<!-- endpoints:end -->"


def routes():
    """(path, method, summary) for every route in vmbackup.api, sorted by path."""
    found = []
    for node in ast.walk(ast.parse(API.read_text())):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for decorator in node.decorator_list:
            if (isinstance(decorator, ast.Call) and isinstance(decorator.func, ast.Attribute)
                    and decorator.func.attr in ("get", "post", "put", "delete", "patch")
                    and getattr(decorator.func.value, "id", "") == "router"):
                doc = " ".join((ast.get_docstring(node) or "").split("\n\n")[0].split())
                summary = re.split(r"(?<=\.)\s", doc, maxsplit=1)[0]
                found.append((decorator.args[0].value, decorator.func.attr.upper(), summary))
    return sorted(found)


def index() -> str:
    rows = ["| Method | Path | What it does |", "|---|---|---|"]
    rows += [f"| `{method}` | `/api/v1{path}` | {summary.replace('|', '/')} |"
             for path, method, summary in routes()]
    return "\n".join([START] + rows + [END])


def current() -> str:
    text = DOC.read_text()
    return text[text.index(START):text.index(END) + len(END)]


def test_the_index_lists_every_route_with_its_summary():
    assert current() == index(), "docs/API.md is out of date: run backend/tests/test_api_doc.py"


def test_every_route_says_what_it_does():
    assert all(summary for _path, _method, summary in routes())


if __name__ == "__main__":
    text = DOC.read_text()
    DOC.write_text(text.replace(current(), index()))
    sys.exit(0)
