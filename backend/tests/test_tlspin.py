"""Certificate pinning: the pin is checked on the connection that carries the request.

A real TLS server with a throwaway self-signed certificate, because the property
worth testing is a behaviour of real sockets: a wrong pin must stop the request
*before* a byte of it (credentials included) reaches the server.
"""

from __future__ import annotations

import hashlib
import http.server
import shutil
import ssl
import subprocess
import threading
import urllib.request
from pathlib import Path

import pytest

from vmbackup import tlspin

pytestmark = pytest.mark.skipif(shutil.which("openssl") is None, reason="needs openssl")


def _start_server(directory: Path, name: str, signed_by=None):
    """An HTTPS server on 127.0.0.1 with its own throwaway certificate: self-signed,
    or issued by ``signed_by`` ((ca cert, ca key)) for the name ``localhost``."""
    key, cert = directory / f"{name}-key.pem", directory / f"{name}-cert.pem"
    if signed_by is None:
        subprocess.run(
            ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
             "-subj", f"/CN={name}", "-keyout", str(key), "-out", str(cert)],
            check=True, capture_output=True,
        )
    else:
        csr, ext = directory / f"{name}.csr", directory / f"{name}.ext"
        ext.write_text("subjectAltName=DNS:localhost\n")
        subprocess.run(["openssl", "req", "-new", "-newkey", "rsa:2048", "-nodes", "-subj", "/CN=localhost",
                        "-keyout", str(key), "-out", str(csr)], check=True, capture_output=True)
        subprocess.run(["openssl", "x509", "-req", "-in", str(csr), "-CA", str(signed_by[0]),
                        "-CAkey", str(signed_by[1]), "-CAcreateserial", "-days", "1",
                        "-extfile", str(ext), "-out", str(cert)], check=True, capture_output=True)
    der = ssl.PEM_cert_to_DER_cert(Path(cert).read_text())
    seen = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802 - http.server's naming
            seen.append(self.path)
            body = b"ok"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    class Server(http.server.HTTPServer):
        def handle_error(self, request, client_address):
            pass  # a client that refused the pin hangs up mid-handshake: expected

    httpd = Server(("127.0.0.1", 0), Handler)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(str(cert), str(key))
    httpd.socket = context.wrap_socket(httpd.socket, server_side=True)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd, {
        "port": httpd.server_address[1],
        "sha256": hashlib.sha256(der).hexdigest(),
        "sha1": hashlib.sha1(der).hexdigest(),
        "seen": seen,
    }


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    """An HTTPS server that records whether any request reached it."""
    httpd, info = _start_server(tmp_path_factory.mktemp("tls"), "pin-test")
    yield info
    httpd.shutdown()


@pytest.fixture(scope="module")
def impostor(tmp_path_factory):
    """A second server with a different certificate: the machine in the middle."""
    httpd, info = _start_server(tmp_path_factory.mktemp("tls-impostor"), "impostor")
    yield info
    httpd.shutdown()


WRONG = "ab" * 32


def test_fingerprints_are_normalised_and_validated():
    assert tlspin.normalize("AB:CD" + ":EF" * 18) == "abcd" + "ef" * 18
    assert len(tlspin.normalize("a" * 64)) == 64
    for bad in ("", "abc", "g" * 40, "a" * 63):
        with pytest.raises(ValueError):
            tlspin.normalize(bad)


def test_the_operator_reads_the_same_fingerprint_the_pin_checks(server):
    assert tlspin.peer_fingerprint("127.0.0.1", server["port"]) == server["sha256"]
    assert tlspin.peer_fingerprint("127.0.0.1", server["port"], length=40) == server["sha1"]


def test_a_matching_pin_lets_the_request_through(server):
    for pin in (server["sha256"], server["sha1"], server["sha256"].upper()):
        conn = tlspin.PinnedHTTPSConnection("127.0.0.1", server["port"], fingerprint=pin, timeout=5)
        conn.request("GET", "/matching")
        assert conn.getresponse().read() == b"ok"
        conn.close()


def test_a_wrong_pin_stops_the_request_before_it_is_sent(server):
    before = list(server["seen"])
    conn = tlspin.PinnedHTTPSConnection("127.0.0.1", server["port"], fingerprint=WRONG, timeout=5)
    with pytest.raises(tlspin.PinError):
        conn.request("GET", "/must-not-arrive")
    assert server["seen"] == before, "nothing may reach a server that failed the pin"


def test_urllib_through_the_pinned_handler(server):
    opener = urllib.request.build_opener(tlspin.PinnedHTTPSHandler(server["sha256"]))
    with opener.open(f"https://127.0.0.1:{server['port']}/urllib", timeout=5) as response:
        assert response.read() == b"ok"

    wrong = urllib.request.build_opener(tlspin.PinnedHTTPSHandler(WRONG))
    with pytest.raises((tlspin.PinError, urllib.error.URLError)):
        wrong.open(f"https://127.0.0.1:{server['port']}/urllib-wrong", timeout=5)
    assert "/urllib-wrong" not in server["seen"]


def test_requests_sessions_are_pinned(server):
    requests = pytest.importorskip("requests")
    good = requests.Session()
    good.verify = False  # what pywinrm sets for a self-signed host; the pin still applies
    tlspin.pin_requests_session(good, server["sha256"])
    assert good.get(f"https://127.0.0.1:{server['port']}/requests", timeout=5).text == "ok"

    bad = requests.Session()
    bad.verify = False
    tlspin.pin_requests_session(bad, WRONG)
    with pytest.raises(requests.exceptions.SSLError):
        bad.get(f"https://127.0.0.1:{server['port']}/requests-wrong", timeout=5)
    assert "/requests-wrong" not in server["seen"]


@pytest.fixture()
def connect_proxy():
    """A plain HTTP CONNECT proxy on 127.0.0.1 that counts the tunnels it opened."""
    import select
    import socket
    import socketserver

    tunnels = []

    class Handler(socketserver.StreamRequestHandler):
        def handle(self):
            line = self.rfile.readline().decode("latin-1")
            while self.rfile.readline() not in (b"\r\n", b"\n", b""):
                pass
            host, port = line.split()[1].rsplit(":", 1)
            upstream = socket.create_connection((host, int(port)), timeout=5)
            tunnels.append(line.split()[1])
            self.wfile.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
            self.wfile.flush()
            ends = [self.connection, upstream]
            while True:
                ready, _, _ = select.select(ends, [], [], 5)
                if not ready:
                    break
                for end in ready:
                    data = end.recv(65536)
                    if not data:
                        upstream.close()
                        return
                    (upstream if end is self.connection else self.connection).sendall(data)

    class Server(socketserver.ThreadingTCPServer):
        daemon_threads = True
        allow_reuse_address = True

        def handle_error(self, request, client_address):
            pass

    proxy = Server(("127.0.0.1", 0), Handler)
    threading.Thread(target=proxy.serve_forever, daemon=True).start()
    yield {"url": f"http://127.0.0.1:{proxy.server_address[1]}", "tunnels": tunnels}
    proxy.shutdown()


def test_requests_sessions_are_pinned_through_a_proxy(server, connect_proxy, monkeypatch):
    """Review 2026-12-03: only the direct pool carried the pin. With HTTPS_PROXY set
    (which pywinrm honours), the proxied connection was checked against nothing,
    and with verify=False the credentials went to whatever answered."""
    requests = pytest.importorskip("requests")
    monkeypatch.setenv("HTTPS_PROXY", connect_proxy["url"])
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.delenv("no_proxy", raising=False)

    bad = requests.Session()
    bad.verify = False
    tlspin.pin_requests_session(bad, WRONG)
    with pytest.raises(requests.exceptions.SSLError):
        bad.get(f"https://127.0.0.1:{server['port']}/proxied-wrong", timeout=5)
    assert connect_proxy["tunnels"], "the request did not go through the proxy at all"
    assert "/proxied-wrong" not in server["seen"]

    good = requests.Session()
    good.verify = False
    tlspin.pin_requests_session(good, server["sha256"])
    assert good.get(f"https://127.0.0.1:{server['port']}/proxied", timeout=5).text == "ok"
    assert "/proxied" in server["seen"]

def test_winrm_sessions_pin_every_http_session_they_build(monkeypatch):
    """pywinrm builds its HTTP session lazily, and again after a close."""
    pinned = []
    monkeypatch.setattr(tlspin, "pin_requests_session", lambda s, fp: pinned.append((s, fp)))

    class Transport:
        session = None

        def build_session(self):
            self.session = object()
            return self.session

    class Session:
        class protocol:  # noqa: N801 - mirrors winrm.Session.protocol
            transport = Transport()

    tlspin.pin_winrm(Session, "AA" * 32)
    first = Session.protocol.transport.build_session()
    second = Session.protocol.transport.build_session()
    assert pinned == [(first, "aa" * 32), (second, "aa" * 32)]


def test_a_pinned_context_trusts_only_the_pinned_certificate(server, impostor):
    """What pyVmomi gets: the handshake itself refuses any other certificate."""
    import http.client

    context = tlspin.pinned_context("127.0.0.1", server["port"], server["sha1"])
    good = http.client.HTTPSConnection("127.0.0.1", server["port"], context=context, timeout=5)
    good.request("GET", "/pinned-context")
    assert good.getresponse().read() == b"ok"

    # The same context, answered by a different certificate: refused by TLS
    # before the request, which here would carry the vCenter password.
    bad = http.client.HTTPSConnection("127.0.0.1", impostor["port"], context=context, timeout=5)
    with pytest.raises(ssl.SSLError):
        bad.request("GET", "/must-not-arrive")
    assert "/must-not-arrive" not in impostor["seen"]

    with pytest.raises(tlspin.PinError):
        tlspin.pinned_context("127.0.0.1", impostor["port"], server["sha256"])


def _make_ca(directory: Path, name: str):
    key, cert = directory / f"{name}-key.pem", directory / f"{name}-cert.pem"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                    "-subj", f"/CN={name}", "-addext", "basicConstraints=critical,CA:TRUE",
                    "-addext", "keyUsage=critical,keyCertSign,cRLSign",
                    "-keyout", str(key), "-out", str(cert)], check=True, capture_output=True)
    return cert, key


def test_a_ca_context_follows_renewals_and_trusts_only_its_ca_for_the_name(tmp_path, impostor):
    """A NAS whose certificate ACME renews: every certificate the CA issues for its
    name is accepted, anything else refused before a byte is sent."""
    import http.client

    ca = _make_ca(tmp_path, "test-ca")
    other_ca = _make_ca(tmp_path, "other-ca")
    first, first_info = _start_server(tmp_path, "first", signed_by=ca)
    renewed, renewed_info = _start_server(tmp_path, "renewed", signed_by=ca)
    foreign, foreign_info = _start_server(tmp_path, "foreign", signed_by=other_ca)
    try:
        assert first_info["sha256"] != renewed_info["sha256"]
        context = tlspin.ca_context(str(ca[0]))
        for info in (first_info, renewed_info):
            good = http.client.HTTPSConnection("localhost", info["port"], context=context, timeout=5)
            good.request("GET", "/ca-context")
            assert good.getresponse().read() == b"ok"

        refused = [(foreign_info, "localhost"), (impostor, "localhost"), (first_info, "127.0.0.1")]
        for info, name in refused:  # another CA, self-signed, the right CA for another name
            conn = http.client.HTTPSConnection(name, info["port"], context=context, timeout=5)
            with pytest.raises(ssl.SSLCertVerificationError):
                conn.request("GET", "/must-not-arrive")
            assert "/must-not-arrive" not in info["seen"]
    finally:
        for httpd in (first, renewed, foreign):
            httpd.shutdown()


def test_vcenter_login_uses_the_pinned_context(monkeypatch):
    """With a thumbprint configured, SmartConnect gets the pinned context."""
    from types import SimpleNamespace

    vsphere = pytest.importorskip("vmbackup.vsphere")
    from vmbackup.errors import EsxiError

    calls, pinned_for = [], []

    class Stop(Exception):
        pass

    def fake_connect(**kwargs):
        calls.append(kwargs)
        return SimpleNamespace(RetrieveContent=lambda: (_ for _ in ()).throw(Stop()))

    sentinel = object()
    monkeypatch.setattr(vsphere, "SmartConnect", fake_connect)
    monkeypatch.setattr(vsphere, "Disconnect", lambda si: None)
    monkeypatch.setattr(vsphere, "verify_thumbprint", lambda *a: None)
    monkeypatch.setattr(vsphere.tlspin, "pinned_context",
                        lambda host, port, fp: pinned_for.append((host, port, fp)) or sentinel)

    def session(thumbprint):
        target = SimpleNamespace(host="vc", port=443, user="u", thumbprint=thumbprint)
        config = SimpleNamespace(vsphere=target, vsphere_password=lambda: "pw")
        with pytest.raises(EsxiError):
            vsphere.VmwareSession(config).connect()
        return calls[-1]

    assert session("A9:0F")["sslContext"] is sentinel
    assert pinned_for == [("vc", 443, "A9:0F")]
    assert session("")["sslContext"] is not sentinel, "no pin configured is a warning, not a pin"


# --- Hyper-V WinRM: the pin comes from the site, and is attached when set ----

HYPERV_SCRIPTS = Path(__file__).resolve().parents[2] / "deploy" / "hyperv"
AGENT_SCRIPTS = HYPERV_SCRIPTS.parent / "agent"


def _load(name):
    import importlib.util

    spec = importlib.util.spec_from_file_location(f"pin_{name.replace('-', '_')}",
                                                  next(d / f"{name}.py" for d in (AGENT_SCRIPTS, HYPERV_SCRIPTS)
                                                       if (d / f"{name}.py").exists()))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("script,config_attr", [("site-bootcheck", "site_config"),
                                                ("site-schedule", "config")])
def test_winrm_sessions_are_pinned_when_the_site_names_a_fingerprint(
        script, config_attr, tmp_path, monkeypatch, capsys):
    import sys
    from types import SimpleNamespace

    module = _load(script)
    creds = tmp_path / "hvcreds"
    creds.write_text("username=adm\npassword=secret\n", encoding="utf-8")
    config = tmp_path / "site.yaml"

    class FakeSession:
        def __init__(self, url, **kwargs):
            self.url, self.kwargs = url, kwargs

    monkeypatch.setitem(sys.modules, "winrm", SimpleNamespace(Session=FakeSession))
    pinned = []
    monkeypatch.setattr(tlspin, "pin_winrm", lambda session, fp: pinned.append(fp))

    def connect(**extra):
        args = SimpleNamespace(host="203.0.113.2", host_creds=str(creds),
                               call_timeout_seconds=60, host_fingerprint="", **extra)
        setattr(args, config_attr, str(config))
        return module.connect(args)

    # From the site config.
    config.write_text("hyperv:\n  host_fingerprint: " + "AB" * 32 + "\n", encoding="utf-8")
    connect()
    assert pinned == ["AB" * 32]

    # The command line wins over the config.
    pinned.clear()
    args_override = {"host_fingerprint": "cd" * 32}
    session = module.connect(SimpleNamespace(
        host="203.0.113.2", host_creds=str(creds), call_timeout_seconds=60,
        **args_override, **{config_attr: str(config)}))
    assert pinned == ["cd" * 32] and session.url == "https://203.0.113.2:5986/wsman"

    # None configured: unpinned, and it says so.
    pinned.clear()
    config.write_text("site: ACME-DESK\n", encoding="utf-8")
    connect()
    assert pinned == []
    assert "NOT verified" in capsys.readouterr().out
