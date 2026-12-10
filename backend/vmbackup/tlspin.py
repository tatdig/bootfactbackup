"""Certificate pinning for endpoints that present self-signed certificates.

vCenter, a Hyper-V host's WinRM listener and a Proxmox node all present
certificates no CA vouches for, so "verify the certificate" here means *pin*
it: compare the certificate the server presents, on the very connection that
then carries the credentials, with a fingerprint the operator recorded.

Checking on a separate connection first is not the same thing. A machine in the
middle can let the check through to the real server and answer the second
connection itself, which is why every helper here checks the socket that is
about to be used.

A fingerprint is hex, with or without colons: 40 characters is SHA-1 (what
vSphere shows), 64 is SHA-256.
"""

from __future__ import annotations

import hashlib
import hmac
import http.client
import socket
import ssl
import urllib.request
from typing import Any, Optional

_ALGORITHMS = {40: "sha1", 64: "sha256"}


class PinError(ssl.SSLError):
    """The server presented a certificate other than the pinned one."""


def normalize(fingerprint: str) -> str:
    """Lower-case hex without separators; raises ValueError for anything else."""
    compact = str(fingerprint or "").replace(":", "").replace(" ", "").strip().lower()
    if len(compact) not in _ALGORITHMS:
        raise ValueError(
            "a certificate fingerprint is 40 (SHA-1) or 64 (SHA-256) hex characters, "
            f"got {len(compact)}"
        )
    try:
        int(compact, 16)
    except ValueError:
        raise ValueError("a certificate fingerprint must be hexadecimal") from None
    return compact


def fingerprint_of(der: bytes, length: int = 64) -> str:
    """The fingerprint of a DER certificate, in the algorithm ``length`` implies."""
    return hashlib.new(_ALGORITHMS[length], der).hexdigest()


def check(der: Optional[bytes], expected: str) -> None:
    """Raise :class:`PinError` unless ``der`` is the pinned certificate."""
    want = normalize(expected)
    if not der:
        raise PinError("the server presented no certificate to check against the pin")
    got = fingerprint_of(der, len(want))
    if not hmac.compare_digest(got, want):
        raise PinError(
            f"certificate fingerprint mismatch: expected {want}, got {got}. "
            "Refusing to send credentials."
        )


def unverified_context() -> ssl.SSLContext:
    """A context that completes the handshake so the pin can be checked after it.

    Only ever used together with :func:`check` on the resulting socket.
    """
    context = ssl.create_default_context()
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    return context


def peer_fingerprint(host: str, port: int, length: int = 64, timeout: float = 10.0) -> str:
    """Read a server's fingerprint, for an operator to record as the pin."""
    with socket.create_connection((host, int(port)), timeout=timeout) as raw:
        with unverified_context().wrap_socket(raw, server_hostname=host) as tls:
            return fingerprint_of(tls.getpeercert(binary_form=True), length)


def pinned_context(host: str, port: int, fingerprint: str, timeout: float = 10.0) -> ssl.SSLContext:
    """A context that trusts exactly the pinned certificate, and nothing else.

    For clients that take an ``ssl.SSLContext`` but no hook on the socket
    (pyVmomi's ``SmartConnect``, measured 2026-10-02: its own ``thumbprint=``
    argument let a wrong pin connect when given an ``sslContext``). The server's
    certificate is fetched and checked against the pin, then loaded as the only
    trust anchor, so the connection that logs in completes its handshake only
    against that same certificate; a different one is refused by TLS itself,
    before a byte of the request is sent.
    """
    want = normalize(fingerprint)
    with socket.create_connection((host, int(port)), timeout=timeout) as raw:
        with unverified_context().wrap_socket(raw, server_hostname=host) as tls:
            der = tls.getpeercert(binary_form=True)
    check(der, want)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname = False  # the pin, not the name, is what identifies the server
    context.verify_mode = ssl.CERT_REQUIRED
    # The pinned leaf is accepted as an anchor on its own, CA chain or not.
    context.verify_flags |= ssl.VERIFY_X509_PARTIAL_CHAIN
    context.load_verify_locations(cadata=der)
    return context


def ca_context(ca_file: str) -> ssl.SSLContext:
    """A context that trusts only the CA in ``ca_file``, the server's name checked.

    For a server whose certificate is renewed automatically (ACME): a pin breaks
    at every renewal, while the CA that issues it stays. The system's own trust
    store is not loaded, so no public CA can stand in for it.
    """
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)  # CERT_REQUIRED, check_hostname
    context.load_verify_locations(cafile=ca_file)
    return context


class PinnedHTTPSConnection(http.client.HTTPSConnection):
    """An ``http.client`` HTTPS connection that checks the pin once connected."""

    def __init__(self, host: str, *args: Any, fingerprint: str, **kwargs: Any) -> None:
        kwargs["context"] = unverified_context()
        super().__init__(host, *args, **kwargs)
        self._pin = normalize(fingerprint)

    def connect(self) -> None:
        super().connect()
        try:
            check(self.sock.getpeercert(binary_form=True), self._pin)
        except PinError:
            self.close()
            raise


class PinnedHTTPSHandler(urllib.request.HTTPSHandler):
    """A ``urllib`` handler whose every HTTPS connection is pinned."""

    def __init__(self, fingerprint: str) -> None:
        super().__init__(context=unverified_context())
        self._pin = normalize(fingerprint)

    def https_open(self, req):
        def connection(host: str, **kwargs: Any) -> PinnedHTTPSConnection:
            kwargs.pop("context", None)
            return PinnedHTTPSConnection(host, fingerprint=self._pin, **kwargs)

        return self.do_open(connection, req)


def pin_requests_session(session, fingerprint: str) -> None:
    """Pin every HTTPS connection a ``requests`` session makes.

    urllib3 checks ``assert_fingerprint`` on the connection itself, whatever
    ``verify`` says, and it replaces the hostname check — which is what a
    self-signed certificate on an address needs.

    Both pools carry it: the direct one, and the one ``requests`` builds per proxy
    when HTTPS_PROXY (or a proxy pywinrm is given) applies. That second pool is
    made without the direct pool's settings, so pinning only the first left a
    proxied connection checked against nothing.
    """
    from requests.adapters import HTTPAdapter  # noqa: PLC0415 - only where requests is installed

    pin = normalize(fingerprint)

    class _PinnedAdapter(HTTPAdapter):
        def init_poolmanager(self, *args: Any, **kwargs: Any) -> None:
            kwargs["assert_fingerprint"] = pin
            super().init_poolmanager(*args, **kwargs)

        def proxy_manager_for(self, proxy: str, **proxy_kwargs: Any):
            proxy_kwargs["assert_fingerprint"] = pin
            return super().proxy_manager_for(proxy, **proxy_kwargs)

    session.mount("https://", _PinnedAdapter())


def pin_winrm(session, fingerprint: str) -> None:
    """Pin a ``winrm.Session``: every HTTP session its transport builds is pinned.

    pywinrm builds its ``requests`` session lazily (and again after a close), so
    the pin is attached by wrapping ``build_session`` rather than the session of
    the moment.
    """
    pin = normalize(fingerprint)
    transport = session.protocol.transport
    original = transport.build_session

    def build_session():
        built = original()
        pin_requests_session(built, pin)
        return built

    transport.build_session = build_session
    if getattr(transport, "session", None) is not None:
        pin_requests_session(transport.session, pin)
