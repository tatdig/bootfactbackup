"""What the static analysis of 2026-11-19 changed (the project's design notes, OpenSSF).

ruff's security rules found URLs that urllib would open whatever their scheme
(file: included) and fixed names in /tmp on a desk several people use. Each fix is
held here, and so is the tree's own lint: the release refuses any finding
(deploy/publish/export-codeberg.py, analyse), and this says so before a release.
"""

from __future__ import annotations

import importlib.machinery
import importlib.util
import io
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from vmbackup import notify

REPO = Path(__file__).resolve().parents[2]


def load(path: Path, name: str):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def test_a_webhook_is_only_ever_http(monkeypatch):
    opened = []
    monkeypatch.setattr(notify.urllib.request, "urlopen", lambda *a, **kw: opened.append(a))
    config = SimpleNamespace(notify=SimpleNamespace(webhook=SimpleNamespace(), webhook_url=lambda: "file:///etc/shadow"))
    with pytest.raises(notify.NotificationError, match="https:// or http://"):
        notify.send_webhook(config, event="x", subject="s", body="b")
    assert opened == []


def test_an_agent_reports_only_over_http(monkeypatch):
    intake = load(REPO / "deploy/agent/site-intake.py", "intake_for_schemes")
    opened = []
    monkeypatch.setattr(intake.urllib.request, "urlopen", lambda *a, **kw: opened.append(a))
    stream = io.StringIO()
    assert intake.send_report("file:///etc/shadow", "token", {"site": "S"}, stream) is False
    assert opened == [] and "must be http(s)" in stream.getvalue()


def test_the_desk_menu_shows_text_from_a_private_file_it_removes(monkeypatch):
    menu = load(REPO / "deploy/restore-workstation/vmbackup-browse-menu", "menu_for_tempfiles")
    seen = []

    def whiptail(argv, **kwargs):
        path = Path(argv[argv.index("--textbox") + 1])
        seen.append((path, path.read_text(), path.stat().st_mode & 0o777))
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(menu.subprocess, "run", whiptail)
    menu.textbox("Malware scans (ClamAV)", "all clean\n")
    (path, text, mode), = seen
    assert text == "all clean\n" and mode == 0o600
    assert not path.name.startswith(("vmbackup-scan-results-", "vmbackup-check-"))
    assert not path.exists()


@pytest.mark.skipif(not shutil.which("ruff", path=f"{Path(__import__('sys').executable).parent}:/usr/bin:/bin"),
                    reason="ruff is not installed (pip install -e '.[dev]')")
def test_the_python_passes_the_linter_and_the_security_rules():
    ruff = shutil.which("ruff", path=f"{Path(__import__('sys').executable).parent}:/usr/bin:/bin")
    done = subprocess.run([ruff, "check", "--no-cache", "backend", "deploy"], cwd=REPO,
                          capture_output=True, text=True)
    assert done.returncode == 0, done.stdout + done.stderr


def test_the_release_proof_runs_the_checks():
    export = (REPO / "deploy/publish/export-codeberg.py").read_text()
    assert "if analyse(out) != 0:" in export
    assert '"shellcheck", "-S", "warning"' in export
    assert (REPO / "ruff.toml").read_text().count('select = ["F", "S"]') == 1


def test_tls_1_2_is_forward_secret_and_aead_only():
    """Measured on the soak manager 2026-11-19: the OS default let TLS 1.2 use plain
    RSA key exchange and CBC suites (some with SHA-1)."""
    vhost = (REPO / "deploy/httpd/vmbackup.conf").read_text()
    assert "SSLProtocol -all +TLSv1.2 +TLSv1.3" in vhost
    suites = next(line.split()[1] for line in vhost.splitlines() if line.strip().startswith("SSLCipherSuite "))
    for suite in suites.split(":"):
        assert suite.startswith(("ECDHE-", "DHE-")), suite
        assert "GCM" in suite or "CHACHA20-POLY1305" in suite, suite


def test_an_upgrade_adds_the_cipher_list_to_an_older_vhost(tmp_path):
    upgrade = (REPO / "deploy/upgrade-manager.sh").read_text()
    line = next(x.strip() for x in upgrade.splitlines() if x.strip().startswith('sed -i "/^ *SSLProtocol /a'))
    assert "apachectl -t" in upgrade and "systemctl reload httpd" in upgrade
    vhost = (REPO / "deploy/httpd/vmbackup.conf").read_text()
    old = tmp_path / "vmbackup.conf"
    old.write_text("\n".join(x for x in vhost.splitlines() if "SSLCipherSuite " not in x) + "\n")
    want = next(x for x in vhost.splitlines() if x.strip().startswith("SSLCipherSuite "))
    subprocess.run(["bash", "-c", f'WANT="$1"; VHOST="$2"; {line}', "x", want, str(old)], check=True)
    def settings(text):
        return [x for x in text.splitlines() if not x.strip().startswith("#")]
    assert settings(old.read_text()) == settings(vhost)
