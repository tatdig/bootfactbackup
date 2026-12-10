"""A support bundle: what we need to diagnose a problem, in one file the user sends.

Two steps: ``vmbackup support-bundle prepare`` writes a
*folder* of plain text files, already redacted, for the user to read, edit or
delete from; ``vmbackup support-bundle package FOLDER`` checks what is left and
packs it into the ``.tar.gz`` they send. It holds the manager's state - versions, the doctor's checks, its
configuration, health, site problems, recent jobs, its services' journal - and,
per agent, its last report and its journal from the copies this manager keeps
(:mod:`vmbackup.journals`). Nothing is sent anywhere: the user looks it over and
sends it themselves.

What it hides:

* **always** - passwords, keys, tokens, webhook URLs and e-mail addresses: every
  secret file the configuration names is read and its value removed wherever it
  appears, private and public SSH keys by their shape, ``key=value`` secrets by
  their name;
* **unless ``keep_names``** - VM, site and host names and IPv4 addresses, replaced
  by stable placeholders (``vmname-1``, ``sitename-1``, ``hostname-1``, ``ipaddr-1``) so the same
  thing reads the same everywhere. The private agent network (10.255.77.0/24)
  and loopback are ours, not the user's, and stay.

The key from placeholders back to names is written **beside** the folder
(``<folder>.names.txt``), never into it: when we ask about vmname-3, the user can
look it up, and we never learn the name. Packaging reads every file left in the
folder - including anything the user added - for a secret value (read again from
the configuration's secret files) or a name from that key, and refuses to pack if
one is there: the same rule as the public export's DENY list.
"""

from __future__ import annotations

import hashlib
import io
import ipaddress
import json
import os
import re
import socket
import subprocess
import tarfile
import time
import urllib.request
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

#: The private agent network and other addresses that say nothing about the user.
_OURS = (ipaddress.ip_network("10.255.77.0/24"), ipaddress.ip_network("127.0.0.0/8"),
         ipaddress.ip_network("0.0.0.0/32"), ipaddress.ip_network("255.255.255.255/32"))
#: An address, not part of a longer dotted number ("1.2.3.4.5"): a dot blocks it only
#: when a digit is on its far side, so one ending a sentence ("host 192.0.2.80.") is
#: still an address (2026-11-06: vCenter's "Cannot synchronize host <ip>." went out).
_IPV4 = re.compile(r"(?<!\d)(?<!\d\.)(?:\d{1,3}\.){3}\d{1,3}(?!\.?\d)")
_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}")
_PEM = re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?-----END [A-Z0-9 ]*PRIVATE KEY-----", re.S)
_SSH_KEY = re.compile(r"\b(?:ssh-ed25519|ssh-rsa|ssh-dss|ecdsa-sha2-nistp\d+|sk-ssh-ed25519@openssh\.com)"
                      r"\s+AAAA[A-Za-z0-9+/=]{20,}")
#: ``name=value`` and ``name: value`` where the name says secret.
_NAMED_SECRET = re.compile(
    r"(?i)\b((?:[a-z0-9_]*(?:password|passwd|secret|token|app_key|key_id|api_key|apikey))"
    r"\s*[:=]\s*)(\"[^\"]*\"|'[^']*'|[^\s,;]+)")
#: ``DOMAIN\\account`` as Windows and vCenter write it, the backslash doubled in JSON.
_DOMAIN_ACCOUNT = re.compile(r"(?<![\w.\\-])([A-Za-z][A-Za-z0-9.-]*)\\{1,2}([A-Za-z0-9][A-Za-z0-9._$-]*)")
_URL_USERINFO = re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://)[^/\s:@]+:[^/\s@]+@")
_AUTH_HEADER = re.compile(r"(?i)\b(x-api-token|authorization)(\s*[:=]\s*)\S+(?:\s+\S+)?")
_BOUND_LEFT = r"(?<![A-Za-z0-9])"
_DATASTORE_PATH = re.compile(r"\[([^\]\[\n]{1,80})\]\s*[^\s\]]+\.vmdk")
# A name stops at anything but a letter or digit: "a1-test_VARS.fd" and
# "appsrv_pgdata" lose their names and keep the rest.
_BOUND_RIGHT = r"(?![A-Za-z0-9])"
#: Text read per file at most; a journal beyond it is cut from the front.
MAX_TEXT_BYTES = 8 * 2**20
JOURNAL_LINES = 20000
#: systemd's own lines about a unit run that went as it should: "Starting X...",
#: "Finished X." and "X: Deactivated successfully.". Where a timer runs a unit every
#: minute they are most of a journal (35,000 of ACME-KVM's 39,700 lines in 3 days,
#: 2026-11-03; support's G7), and they pushed the window's first days past
#: JOURNAL_LINES. They are left out and counted in the manifest; a run that failed
#: keeps its "Failed"/"exited" lines, and "Consumed ... CPU time" stays.
_ROUTINE = re.compile(r" systemd\[1\]: (?:Starting .*\.\.\.|Finished .*\.|\S+: Deactivated successfully\.)$")
#: An agent's journal copies read at a time: a day of them, as they are hourly and
#: ~20 MB each once decompressed, so a 14-day bundle needs a day's room in /tmp
#: rather than 14 days'.
JOURNAL_BATCH = 24
#: journalctl's answer when no file holds a matching unit: no lines, not a failure.
_NO_UNITS = "Failed to add filter for units: No data available"
#: The manager's units in its journal: vmbackup's, and beside them the web tier, PHP,
#: the database and anything else of Bootfact's (support's G3: "the manager log"
#: had none of them). Their own logs are files, :data:`SERVICE_LOGS`.
MANAGER_UNITS = ("vmbackup*", "bootfact-*", "httpd*", "php-fpm*", "mariadb*")
#: The operating system's units an incident's network, name or share questions hang
#: on, in the manager's and every agent's journal (support's G2: no line of the
#: network, the resolver or NFS reached a bundle). The kernel's own lines - a link
#: down, "nfs: server not responding", the OOM killer - are a file of their own,
#: kernel.txt: journalctl cannot match a unit or the kernel in one read.
OS_UNITS = ("NetworkManager*", "systemd-networkd*", "systemd-resolved*", "chronyd*", "systemd-timesyncd*",
            "nfs-*", "rpc-*", "rpcbind*")
#: The web tier's, PHP's and the database's own logs, as (name in the bundle, the
#: files of every rotation, oldest first by name, the live one last). Only their lines
#: of the window go in; of an access log only the requests that failed on the server
#: (5xx): the rest is every page anyone opened.
SERVICE_LOGS = (
    ("httpd/error_log", "/var/log/httpd/error_log*"),
    ("httpd/vmbackup-error.log", "/var/log/httpd/vmbackup-error.log*"),
    ("httpd/ssl_error_log", "/var/log/httpd/ssl_error_log*"),
    ("httpd/vmbackup-access.log", "/var/log/httpd/vmbackup-access.log*"),
    ("httpd/ssl_access_log", "/var/log/httpd/ssl_access_log*"),
    ("php-fpm/error.log", "/var/log/php-fpm/error.log*"),
    ("php-fpm/www-error.log", "/var/log/php-fpm/www-error.log*"),
    ("mariadb/mariadb.log", "/var/log/mariadb/mariadb.log*"),
)
#: How late a journal may start into its window before the manifest says it is short:
#: the copies are taken hourly.
_COVERAGE_SLACK = 3 * 3600


#: Our certificate: ``package`` seals every bundle to it (an OpenSSL CMS envelope,
#: AES-256-GCM, the key wrapped with RSA-OAEP/SHA-256), so a bundle is unreadable
#: to anyone but Bootfact support wherever it travels or sits. Its private key is
#: kept by support (bootfact-support/keys/; on the development manager for now,
#: off it before production: the project's design notes PROD2). A new key means a new
#: certificate here; bundles sealed to the old one still open with the old key.
#: 2026-11-15: the same key, a certificate in the release's name (Bootfact); support
#: keeps both pairs in keys/, so bundles sealed to the 2026-10-23 one still open.
SEAL_NAME = "bootfact-support-seal-20261115"
SEAL_CERT_SHIPPED = SEAL_CERT = """-----BEGIN CERTIFICATE-----
MIIFZzCCA0+gAwIBAgIUKUoBxREoav3n28XzWtZR55V7uUQwDQYJKoZIhvcNAQEL
BQAwQzEYMBYGA1UECgwPQm9vdGZhY3QgQmFja3VwMScwJQYDVQQDDB5ib290ZmFj
dC1zdXBwb3J0LXNlYWwtMjAyNjExMTUwHhcNMjYxMTE1MTQ1ODUyWhcNMzYxMTEy
MTQ1ODUyWjBDMRgwFgYDVQQKDA9Cb290ZmFjdCBCYWNrdXAxJzAlBgNVBAMMHmJv
b3RmYWN0LXN1cHBvcnQtc2VhbC0yMDI2MTExNTCCAiIwDQYJKoZIhvcNAQEBBQAD
ggIPADCCAgoCggIBAK1IoS/c0Wy5UNHcL5BCNh6ZMM9oCTUD7dh0ki0x92mPVa1K
H7nEslpAmzMKeVXz7OySEt61cwBUWezz7hc8tllt+Ihwo9uVjZdNpfgyPVOfIrBQ
94JKQOr5k4LpGn36jmBV4XaxBOJc/QmETng2+t97DggGIkBquLp9IuRazZmWGD0N
HIutxwaKo6ymXj6SizKQwwAaWpmJYNkh5RGNLWHs2AIgD9U4uUM68VXkDR+tgU8c
3t8v8iGGdCN1+6WY0sVZFvkPM0q/Bh8gWltZ8eB+9D46T31kvTrLET/Ctqp0qC2g
D5ZeSc3qjEV61o0IjQ0Le2jp7mbQdHdD6D8316vycpiWw5R8jBEXd34KJwYicj8p
G5egXzKKjjybj9tB+kUAvFZH9j289RxQnsjOp2CxUiKEIgJMp9D27ydzYVz3KSgo
HwnhcKHfI9C5NbTDoZqz8Yg9oXGcoz2xtBw1U6i1mFIPJ2OlNd9EGTOYo+WTxRlV
b4vNbtnSGrb4DriQxOqcixfpQiLy9YoKwGZ8vHvlyvqWjGMDcgLf0VZ4Do+naDCA
Xz+HE55V9l2e/LVn4a1SZ0aJhlSfNkurLIWp0Op6pJwlbckuARLXwxNU3Jd7+e9H
DxXwW6avZ73HCHjXbQqter9/ZYd3zN0kPf/nHb2oNaBnOPN0PGOHOVkroHjpAgMB
AAGjUzBRMB0GA1UdDgQWBBSdlyfpn48lqvurV7qdlWJMBwtNJzAfBgNVHSMEGDAW
gBSdlyfpn48lqvurV7qdlWJMBwtNJzAPBgNVHRMBAf8EBTADAQH/MA0GCSqGSIb3
DQEBCwUAA4ICAQAUprjGQ+YAPrMBUEba6R1H654BCnuGe2GWuPhXSPPh1RstxHLi
5xqKyRYOrOC50UZiRmVSbRLwiojteh8I7tcekcSOikK1/vBcjTqTUCvl7HEVA95d
z9hUGd719RWhWQw5Izza1U+dy/B+JbP/C+NLaZ+2D+/w6kbwJg4q6i62oskpAxKF
ItMrCa3IKcSjEcELHJ8BQS+ZCnFXy2Me946TuzQWqWI93QFvoMUmCAMjQku4Pysq
X/XhnpKwTcn8iuFp547oZ6yuKXcHHv/oDMZy0fbmWi9KI2hi4u/PvIBLeB2ePQcF
xnOh+wBjMATtrsoWobI6ej/sVkGnFUq5/yuWD+YritcIinHYPeFkD1vn1qZ0fqHW
tsK3w7VX1M5HTe60q2e9yoVp+Kgatzohb9Rua1tkYRxwk0jZ3+pzAfLAq6IS9Z45
WUiNyL8Hjo1EaJ6kvK82pCFGRw7Z1VpcxfxojX5KXSEyYGhfLqxkpc6vgULZ/xij
JefsR1os5j7GtDOBysevtmyhUeWLE13603zCPkm23E8YoCCsNd3yKGwrcgDdqT22
MJ7s+2bIwudirVW1pxWOLDzq+SyBs28arBBijBlfHMVh4ZFRzZM58LqOXMvuS2Zc
wNvdrVMqHS8BYZ3es73BAiQVarinu7ftCneQ96XzgG2tpidupnDHJuQR/w==
-----END CERTIFICATE-----
"""


class BundleLeak(RuntimeError):
    """A secret or a name survived the redaction: the bundle is not written."""


@dataclass
class Redactor:
    """Removes secrets always and names unless ``keep_names``; remembers its map."""

    keep_names: bool = False
    secrets: List[str] = field(default_factory=list)
    names: Dict[str, str] = field(default_factory=dict)        # real -> placeholder
    domains: set = field(default_factory=set)
    _counts: Dict[str, int] = field(default_factory=dict)
    _pattern: Optional[re.Pattern] = None
    #: The names by their lower case: a name is found in any case, and each spelling
    #: gets its name's placeholder.
    _folded: Dict[str, str] = field(default_factory=dict)

    @classmethod
    def from_key(cls, names: Dict[str, str]) -> "Redactor":
        """A redactor that starts from a support case's key (real -> placeholder), so a
        later bundle of the same case calls every machine what the first one did and
        numbers anything new after it."""
        redactor = cls()
        for real, placeholder in names.items():
            kind, _, number = placeholder.rpartition("-")
            if not number.isdigit():
                continue
            redactor.names[real] = placeholder
            redactor._folded.setdefault(real.lower(), placeholder)
            counter = "ip" if kind == "ipaddr" else kind[:-len("name")] if kind.endswith("name") else kind
            redactor._counts[counter] = max(redactor._counts.get(counter, 0), int(number))
            if kind == "hostname" and "." in real and not _IPV4.fullmatch(real):
                redactor.domains.add(real.split(".", 1)[1].lower())
            elif kind == "domainname":
                redactor.domains.add(real.lower())
        return redactor

    def add_secret(self, value: str) -> None:
        value = (value or "").strip()
        # Short values would match ordinary words; a secret file holds more than 6.
        if len(value) >= 6 and value not in self.secrets:
            self.secrets.append(value)

    def add_name(self, kind: str, name: str) -> None:
        name = (name or "").strip()
        # All digits (a Proxmox VMID) would take every such number in every log.
        if (self.keep_names or len(name) < 2 or name.isdigit() or name in self.names
                or name.lower() in NOT_NAMES or _is_ours(name)):
            return
        if name.lower() in self._folded:
            # Another spelling of a name already here ("Docker-Registry"): the same machine.
            self.names[name] = self._folded[name.lower()]
            return
        self._counts[kind] = self._counts.get(kind, 0) + 1
        self.names[name] = self._folded[name.lower()] = f"{kind}name-{self._counts[kind]}"
        self._pattern = None

    def add_host(self, value: str) -> None:
        """A host as configured or reported - ``user@host:/path``, ``https://host:port``,
        ``host:port`` - and its domain, so any other name in that domain goes too."""
        text = re.sub(r"^[a-z][a-z0-9+.-]*://", "", str(value or "").strip(), flags=re.I)
        text = text.split("/", 1)[0].rsplit("@", 1)[-1]
        text = re.sub(r":(\d+)?$", "", text).split(":", 1)[0].strip("[]").rstrip(".")
        if not text or _IPV4.fullmatch(text) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]*", text):
            return
        self.add_name("host", text)
        labels = text.split(".")
        if len(labels) >= 2:
            self.add_domain(".".join(labels[1:]))

    def add_domain(self, value: str) -> None:
        """A DNS or directory domain: any host in it goes, and so does the domain
        itself - a resolver's search list or ``LAB.LOCAL\\account`` gave it away when
        only hosts inside it were hidden (2026-11-03)."""
        domain = str(value or "").strip().strip(".").lower()
        if self.keep_names or not domain or not re.fullmatch(r"[a-z0-9][a-z0-9.-]*", domain) or domain in _TLDS:
            return
        self.domains.add(domain)
        self.add_name("domain", domain)
        self._pattern = None

    def _names_pattern(self) -> Optional[re.Pattern]:
        if self._pattern is None and (self.names or self.domains):
            ordered = sorted(self.names, key=len, reverse=True)
            alternatives = [re.escape(n) for n in ordered]
            # Any other name in a domain seen here: a host the configuration does
            # not name (the NAS, the syslog server) is still the user's.
            # A name stops at anything but a letter, digit or underscore, so
            # "w11-000001.vmdk" loses its name and keeps its suffix; a domain name
            # takes its whole dotted run.
            # ...and not when a known domain follows: "appsrv.lab" is a host,
            # not the VM "appsrv" with ".lab" left over.
            tail = ""
            if self.domains:
                tail = (r"(?!\.(?:" + "|".join(re.escape(d) for d in sorted(self.domains, key=len, reverse=True))
                        + r")(?![A-Za-z0-9]))")
            alternatives = [a + _BOUND_RIGHT + tail for a in alternatives]
            alternatives += [r"[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\." + re.escape(d) + r"(?![A-Za-z0-9-]|\.[A-Za-z0-9])"
                             for d in sorted(self.domains, key=len, reverse=True)]
            # In any case: a name's spelling varies - the Compose project
            # "docker-registry" lives in /root/Docker-Registry, the VM "tdcoin" makes
            # "Tdcoin-Core.dmg" - and both reached a bundle as written (2026-11-03).
            self._pattern = re.compile(_BOUND_LEFT + "(" + "|".join(alternatives) + ")", re.IGNORECASE)
        return self._pattern

    def learn_from_text(self, text: str) -> None:
        """Names only text gives away: VMware's ``[datastore] folder/disk.vmdk``, and the
        account in a directory's ``DOMAIN\\account`` (vCenter's ``LAB.LOCAL\\helper``)
        when the domain is one of the user's."""
        for match in _DATASTORE_PATH.finditer(text):
            self.add_name("datastore", match.group(1))
        for match in _DOMAIN_ACCOUNT.finditer(text):
            domain, account = match.group(1).lower(), match.group(2)
            if (domain in self.domains or domain.split(".")[0] in self.domains) and (
                    account.lower() not in _GENERIC_USERS):
                self.add_name("user", account)

    def _placeholder(self, found: str) -> str:
        if found in self.names:
            return self.names[found]
        if found.lower() in self._folded:
            return self._folded[found.lower()]
        self._counts["host"] = self._counts.get("host", 0) + 1
        self.names[found] = self._folded[found.lower()] = f"hostname-{self._counts['host']}"
        return self.names[found]

    def text(self, value: str) -> str:
        out = value
        for secret in sorted(self.secrets, key=len, reverse=True):
            out = out.replace(secret, "<secret>")
        out = _PEM.sub("<private key>", out)
        out = _SSH_KEY.sub(lambda m: m.group(0).split()[0] + " <key>", out)
        out = _AUTH_HEADER.sub(lambda m: m.group(1) + m.group(2) + "<secret>", out)
        out = _URL_USERINFO.sub(lambda m: m.group(1) + "<secret>@", out)
        out = _NAMED_SECRET.sub(lambda m: m.group(1) + "<secret>", out)
        out = _EMAIL.sub("<email>", out)
        if not self.keep_names:
            pattern = self._names_pattern()
            if pattern is not None:
                out = pattern.sub(lambda m: self._placeholder(m.group(1)), out)
            out = _IPV4.sub(self._address, out)
        return out

    @staticmethod
    def _hidden_address(text: str) -> bool:
        """Whether ``text`` is an address a bundle hides (not ours, not a mask)."""
        try:
            address = ipaddress.ip_address(text)
        except ValueError:
            return False
        return not (any(address in network for network in _OURS) or text.startswith("255."))

    def _address(self, match: "re.Match[str]") -> str:
        text = match.group(0)
        if not self._hidden_address(text):
            return text
        if text not in self.names:
            self._counts["ip"] = self._counts.get("ip", 0) + 1
            self.names[text] = f"ipaddr-{self._counts['ip']}"
        return self.names[text]

    def leaks(self, value: str) -> List[str]:
        """What must not be in ``value`` after :meth:`text` (names only when hidden)."""
        found = [f"a secret ({len(s)} characters)" for s in self.secrets if s in value]
        if _PEM.search(value):
            found.append("a private key")
        if not self.keep_names:
            pattern = self._names_pattern()
            if pattern is not None:
                found += sorted({f"the name '{m.group(1)}'" for m in pattern.finditer(value)})
            # An address seen nowhere else is not in the names pattern: any left that
            # :meth:`_address` would hide went past it (2026-11-06, one ending a sentence).
            named = {item for item in found if item.startswith("the name ")}
            found += sorted({f"the address '{m.group(0)}'" for m in _IPV4.finditer(value)
                             if f"the name '{m.group(0)}'" not in named and self._hidden_address(m.group(0))})
        return found

    def key_text(self) -> str:
        lines = ["# The names a Bootfact support bundle hides, and what it calls them.",
                 "# Keep it somewhere other than the manager (it is never part of the bundle):",
                 "# support's answers name your machines by these placeholders.", ""]
        for real, placeholder in sorted(self.names.items(), key=lambda item: _natural(item[1])):
            lines.append(f"{placeholder:<12} {real}")
        return "\n".join(lines) + "\n"


def _natural(placeholder: str) -> Tuple[str, int]:
    kind, _, number = placeholder.rpartition("-")
    return kind, int(number) if number.isdigit() else 0


def _is_ours(name: str) -> bool:
    try:
        address = ipaddress.ip_address(name)
    except ValueError:
        return name.lower() in {"localhost", "localhost.localdomain"}
    return any(address in network for network in _OURS)


# --------------------------------------------------------------------------- collect


#: The report keys whose lists hold guests (VMs, computers, projects) by name.
_GUEST_LISTS = {"vms", "vms_detail", "domains", "computers", "projects", "guests", "containers"}


#: Keys whose string values name a machine (``user@host:/path`` and the like).
_HOST_KEYS = {"host", "hostname", "fqdn", "nas", "server", "endpoint", "address", "target", "url", "node",
              "smtp_host", "vcenter", "esxi", "syslog"}
#: Login names that say nothing about the user.
_GENERIC_USERS = {"", "root", "operator", "bootfact", "push", "admin", "administrator", "ubuntu", "rocky"}


def _hosts_in(data: Any) -> Iterable[str]:
    if isinstance(data, list):
        for item in data:
            yield from _hosts_in(item)
    elif isinstance(data, dict):
        for key, value in data.items():
            if isinstance(value, str) and str(key).lower() in _HOST_KEYS:
                yield value
            elif isinstance(value, (dict, list)):
                yield from _hosts_in(value)
            # A map keyed by host (journals.hosts: name -> user@host).
            if str(key).lower() == "hosts" and isinstance(value, dict):
                yield from (v for v in value.values() if isinstance(v, str))


#: Defaults every installation has: not the user's names, and hiding them would
#: hide meaning (a VMware host's first datastore, Bootfact's own bucket name).
#: Public images (postgres, mariadb, registry) never become names at all, so they
#: cannot rename the manager's own fields ("registry" is one of /sites').
NOT_NAMES = {"datastore1", "local", "local-lvm", "default", "bootfact-offsite", "bootfact-archive",
             "bootfact", "bootfact-nvram", "images", "vmbackup"}


#: Keys whose values are the user's own names for things other than guests.
_NAMED_KEYS = {"datastore": "datastore", "datastores": "datastore", "image": "image", "bucket": "bucket",
               "pool": "pool", "share": "share", "export": "share"}


def _search_domains(host: Any) -> Iterable[str]:
    """The resolver's search domains of a machine's host facts (vmbackup.hostfacts)."""
    dns = ((host or {}).get("facts") or {}).get("dns") if isinstance(host, dict) else None
    for domain in (dns or {}).get("search") or [] if isinstance(dns, dict) else []:
        if isinstance(domain, str) and domain.strip(".").strip():
            yield domain


def _other_names(data: Any) -> Iterable[Tuple[str, str]]:
    if isinstance(data, list):
        for item in data:
            yield from _other_names(item)
    elif isinstance(data, dict):
        for key, value in data.items():
            kind = _NAMED_KEYS.get(str(key).lower())
            if kind == "image" and isinstance(value, str):
                # Only an image from a private registry ("host:5000/name:tag") is the
                # user's own; a public one (postgres, mariadb, registry) is a word.
                first = value.split("/", 1)[0]
                if "/" in value and (":" in first or "." in first) and not first.startswith("docker.io"):
                    yield kind, value.rsplit("/", 1)[-1].split(":", 1)[0].split("@", 1)[0]
            elif kind and isinstance(value, str):
                yield kind, value
            elif kind and isinstance(value, list):
                yield from ((kind, v) for v in value if isinstance(v, str))
            elif isinstance(value, (dict, list)):
                yield from _other_names(value)


def _vm_names(report: Any, parent: str = "") -> Iterable[str]:
    """Every guest's name in a site report, wherever its lists keep them."""
    if isinstance(report, list):
        for item in report:
            yield from _vm_names(item, parent)
    elif isinstance(report, dict):
        if parent in _GUEST_LISTS:
            for key in ("name", "vm", "folder"):
                if isinstance(report.get(key), str):
                    yield report[key]
        for key, value in report.items():
            yield from _vm_names(value, str(key))



# --------------------------------------------------------------------------- names by position

#: Fields whose values name the user's things, and the kind of name. A value found
#: there is learned as a name unless it is known safe (_safe_name): names are
#: learned from where they sit, not from the sources someone remembered to wire up.
#: On 2026-11-03 a domain, DOMAIN\\account, template VMs, NAS pools and shares and
#: private images all left in bundles because no source had taught them.
#: ``None``: a path, whose segments are names (``/mnt/<share>``, ``host:/<export>``).
POSITION_FIELDS: Dict[str, Optional[str]] = {
    "vm": "vm", "vms": "vm", "guest": "vm", "domain_name": "vm",
    "host": "host", "hostname": "host", "server": "host", "nas": "host", "fqdn": "host",
    "by": "user", "user": "user", "username": "user", "user_name": "user", "owner": "user",
    "account": "user", "actor": "user",
    "site": "site", "agent": "site",
    "dataset": "share", "share": "share", "export": "share", "pool": "pool", "bucket": "bucket",
    "datastore": "datastore", "snapshot": "snapshot", "image": "image",
    "project": "project", "container": "container",
    "source": None, "target": None, "path": None, "mount": None, "working_dir": None, "root": None,
    "found": None, "file": None, "files": None,
}
#: Shapes that carry a name wherever they appear: a journal line's host column,
#: user@host, scheme://host, an NFS ``host:/export``, a UNC ``\\\\server\\share``.
_JOURNAL_HOST = re.compile(r"^\d{4}-\d\d-\d\dT[\d:.]+(?:[+-]\d{2}:?\d{2}|Z) (\S+) \S+?(?:\[\d+\])?: ", re.M)
_SYSLOG_HOST = re.compile(r"^[A-Z][a-z]{2} [ \d]\d \d\d:\d\d:\d\d (\S+) \S+?(?:\[\d+\])?: ", re.M)
_USER_AT_HOST = re.compile(r"(?<![\w.+-])([A-Za-z_][\w.-]{0,31})@([A-Za-z0-9][\w-]*(?:\.[\w-]+)*)(?![\w@-])")
_URL_HOST = re.compile(r"(?i)\b[a-z][a-z0-9+.-]*://(?:[^/\s@]+@)?([A-Za-z0-9][\w.-]*)")
_NFS_EXPORT = re.compile(r"(?<![\w./:-])([A-Za-z0-9][\w-]*(?:\.[\w-]+)+):(/[^\s\"',;)\]]+)")
_UNC = re.compile(r"(?<![\w\\])\\{2,4}([A-Za-z0-9][\w.-]*)\\{1,2}([\w$.-]+)")
#: A home directory is its user's, in any path in any text: a malware finding's
#: "/home/<user>/Maildir/..." in a notification (2026-11-03).
_HOME_DIR = re.compile(r"(?:/home|/Users|[A-Za-z]:\\{1,2}Users)[/\\]{1,2}([A-Za-z0-9][\w.-]*)")
#: The files of a malware finding, from inside a guest: each part of each path is
#: the guest's ("malware found: 5 file(s): /home/<user>/homes/<user>/Maildir/...").
_FINDING_FILES = re.compile(r"malware found: \d+ file\(s\): ([^)\"\n]+)")
_RESOLV_SEARCH = re.compile(r"^(?:search|domain)\s+(.+)$", re.M)
#: Never names, wherever they sit: interfaces and devices, the filesystem's own
#: directories, Bootfact's and the platforms' words, ids and timestamps.
_SAFE_PATTERNS = re.compile(
    r"(?:lo|eth\d+|ens\w+|enp\w+|eno\d+|wl\w+|veth\w+|br-[0-9a-f]+|docker\d+|virbr\d+|vnet\d+|bond\d+|tap\w*"
    r"|tun\d+|sd[a-z]\d*|vd[a-z]\d*|nvme\w+|dm-\d+|loop\d+|md\d+|[0-9a-f]{8,}|[0-9a-f-]{36}|\d[\d.:_TZ-]*"
    r"|[A-Za-z]*\d{8}T\d{6}Z?[\w-]*|auto-\d{4}-\d\d-\d\d[_\w-]*|v?\d+(?:\.\d+)*[\w.-]*"
    r"|(?:vmname|sitename|hostname|username|domainname|datastorename|imagename|poolname|sharename|bucketname"
    r"|snapshotname|projectname|containername|filename|ipaddr)-\d+"
    # the platforms' own identifiers, unexpanded macros, temp files, drives, uids
    r"|(?:vim|com|org|net|io)\.[\w.$]+|\{?\$[\w.]+\}?|#\d+|[A-Za-z]:|user-\d+|system|sha\d+|md5"
    r"|systemd-private-[\w.-]+)", re.I)
SAFE_NAMES = frozenset("""
bin boot dev etc home lib lib64 media mnt opt proc root run sbin srv sys tmp usr var log logs cache spool
local share include src lib32 libexec efi lost+found journal system user data backup backups repository
incoming push push-jail staging scratch restore restored bootcheck export exports volumes containers
overlay2 _data docker libvirt qemu images snippets template iso dump private tls certs pki keys ssh
www html cgi-bin httpd nginx php-fpm mariadb mysql postgresql clamav freshclam audit apt dnf yum rpm
vmbackup vmbackup-agent vmbackup-desk bootfact bootfact-agent bootfact-manager bootfact-cache
bootfact-scratch bootfact-nvram bootfact-offsite bootfact-archive operator-desktop desk deploy
config conf state run runs chains manifest report reports journals agents manager kernel units
latest stable main master default none null true false unset unknown localhost localdomain
root admin administrator operator ubuntu rocky debian centos ec2-user cloud-user nobody daemon apache
www-data systemd systemd-journal sbupdate backupagent push sftp
maildir cur new tmp public_html download downloads desktop documents pictures appdata
roaming programdata windows system32 syswow64 winsxs temp
mapper initgroups qemu-guest-agent integration-services hv-kvp-daemon
datastore1 local-lvm auth data conf config logs db web app apps api cron jobs secrets
compose volume network networks bridge host none tcp udp
ssl sha1 sha256 sha512 certs ca-trust anchors source x86_64 noarch amd64 arm64 lost+found
virtual hard disks hyper-v virtual-machines snapshots checkpoints
vm-template-snapshot vcenter esxi vsphere vpxuser vpxd vsphere.local datacenter datacenters cluster
postgres mariadb mysql redis nginx httpd alpine busybox ubuntu debian rockylinux almalinux centos
fedora registry traefik caddy haproxy memcached rabbitmq mongo elasticsearch grafana prometheus
node python golang openjdk php wordpress nextcloud gitlab gitlab-ce gitlab-runner jenkins portainer
""".split())


_SAFE_PHRASES = frozenset({"virtual hard disks", "virtual machines", "program files", "program data"})
#: A file name, not a host: ``system@<id>.journal``, ``disk.qcow2``.
_FILE_EXTENSION = re.compile(r"\.(?:txt|log|json|ya?ml|conf|qcow2|raw|vmdk|vhdx?|img|tar|gz|zst|xml|fd|iso|sock|pid"
                             r"|lock|key|pem|crt|journal|service|timer|socket|target|mount|db|sqlite|py|sh)$", re.I)


#: Public top-level domains: a host's last label, never the user's domain.
_TLDS = frozenset("com net org io gov edu info biz co us uk de fr nl eu ca au in jp cn ru br it es ch se no".split())
#: A short all-lower-case word is a word ("auth", "data", "logs"): hiding it would hide
#: it in every log message, and the analyser's failure classes are made of such words.
_WORD = re.compile(r"[a-z]{2,5}")
_PLACEHOLDER = re.compile(r"(?:vm|site|host|user|domain|datastore|image|pool|share|bucket|snapshot|project"
                          r"|container|bridge|file)name-\d+|ipaddr-\d+")


#: What stays a word even where a name must be (strict): Bootfact's own folders.
#: A share, dataset or pool, and a network share's export path, are where a short
#: word *is* the user's name - a NAS pool "media", a share "lab" (2026-11-03).
STRICT_SAFE = frozenset(w for w in SAFE_NAMES if w.startswith(("vmbackup", "bootfact"))) | frozenset(
    "repository incoming push push-jail staging scratch restore restored bootcheck export exports".split())


def _why_safe(value: str, keys: Iterable[str] = (), kind: str = "", strict: bool = False) -> str:
    """Why a value in a name position is not a name ("" when it is one): "word" and
    "list" are judgement calls a person may disagree with; the rest are not."""
    text = value.strip().strip("\"'[](){}")
    if _PLACEHOLDER.search(text):
        # Already hidden, joined by words that are not names ("ipaddr-9-mnt-sharename-1").
        rest = [p for p in re.split(r"[-_ ./:@\\]+", _PLACEHOLDER.sub("", text)) if p]
        return "placeholder" if all(_safe_name(p, keys, "share") for p in rest) else ""
    low = text.lower()
    if len(text) < 2 or "<" in text or bool(_IPV4.fullmatch(text)):
        return "short"
    if _is_ours(text) or bool(_SAFE_PATTERNS.fullmatch(text)):
        return "pattern"
    if low in keys:
        return "key"
    if strict:
        return "list" if low in STRICT_SAFE else ""
    if low in SAFE_NAMES or low in _SAFE_PHRASES:
        return "list"
    # Only a path's or an image's part: a domain "lab", a user "admin" or a VM "solr" are short too.
    if kind in ("share", "image") and _WORD.fullmatch(text):
        return "word"
    return ""


def _safe_name(value: str, keys: Iterable[str] = (), kind: str = "", strict: bool = False) -> bool:
    return bool(_why_safe(value, keys, kind, strict))


def _segments(path: str) -> Iterable[str]:
    """The parts of a path that may be names: every segment the filesystem itself
    does not explain (``/var/lib/docker/volumes/<project>_db/_data``)."""
    for part in re.split(r"[/\\]+", path):
        if re.fullmatch(r"<\w+>", part.strip()):
            continue  # the redactor's own placeholder ("<email>"), not a folder
        part = part.split("@", 1)[0].strip()
        part = part.strip("[](){}<>,;")
        if part and not part.startswith("."):
            yield part.rsplit(".", 1)[0] if _FILE_EXTENSION.search(part) else part


class _Positions:
    """What a bundle's name positions hold, before or after redaction."""

    def __init__(self, keys: Iterable[str] = ()):
        self.keys = {k.lower() for k in keys}
        self.found: List[Tuple[str, str]] = []      # (kind, value)
        #: Kept as words though they sit where a name goes: shown to the reviewer.
        self.kept: set = set()

    def add(self, kind: str, value: str, *, strict: bool = False, segment: bool = False, label: str = "") -> None:
        """``label``: what REVIEW.txt calls the position ("path" for a path field's
        folder); ``kind`` still decides the placeholder."""
        value = str(value or "").strip()
        why = _why_safe(value, self.keys, kind, strict) if value else "short"
        if why:
            # A path's own folders ("var", "lib") are the filesystem's; any other
            # judgement call is for the person who reads REVIEW.txt.
            if why == "word" or why == "list" and not segment:
                self.kept.add((label or kind, value))
            return
        if kind == "user" and "\\" in value:
            domain, _, account = value.rpartition("\\")
            self.add("domain", domain.strip("\\"))
            value = account
        if kind == "user" and "@" in value:
            value, _, domain = value.partition("@")
            self.add("domain", domain)
        if kind == "domain" and value.lower() in _TLDS:
            return
        if kind == "host" and (":/" in value or value.startswith(("/", "\\\\"))):
            self.add_path(value)
            return
        if kind == "host" and _FILE_EXTENSION.search(value):
            return
        if kind == "host" and "." in value and not _IPV4.fullmatch(value):
            self.found.append(("host", value))
            return
        if kind and not _safe_name(value, self.keys, kind, strict):
            self.found.append((kind, value))

    def add_path(self, value: str, kind: str = "share", *, strict: bool = False, label: str = "") -> None:
        """A path's folders. ``strict``: a share's own path, where every folder but
        the first ("/mnt", "/srv") is the user's name, short or not. A network
        share's export path always is."""
        text = str(value or "").strip()
        nfs = _NFS_EXPORT.match(text) or re.match(r"^([A-Za-z0-9][\w.-]*):(/\S*)$", text)
        if nfs:
            self.add("host", nfs.group(1))
            text, strict = nfs.group(2), True
        unc = _UNC.match(text)
        if unc:
            self.add("host", unc.group(1))
            text, strict = unc.group(2), True
        if text.startswith("/") or "\\" in text or "/" in text.strip("/"):
            # "/mnt/<share>": the first folder is the filesystem's; "tank/data": a pool's.
            first_ours = text.startswith(("/", "\\"))
            for index, part in enumerate(_segments(text)):
                self.add(kind, part, strict=strict and (index > 0 or not first_ours), segment=True,
                         label="" if strict else label)
        elif text:
            self.add(kind, text, strict=strict, label="" if strict else label)

    def walk(self, data: Any, key: str = "", parent: str = "") -> None:
        if isinstance(data, dict):
            if str(data.get("fstype") or "") in ("nfs", "nfs4", "cifs", "smb3", "fuse.sshfs"):
                # A network share's mount: its folder names the share ("/mnt/msshare").
                for field in ("source", "target"):
                    if isinstance(data.get(field), str):
                        self.add_path(data[field], strict=True)
            for k, v in data.items():
                self.walk(v, str(k), key)
        elif isinstance(data, list):
            for v in data:
                self.walk(v, key, parent)
        elif isinstance(data, str):
            field = key.lower()
            if parent in _GUEST_LISTS and field in ("name", "folder"):
                self.add("vm", data)
            elif field in POSITION_FIELDS:
                kind = POSITION_FIELDS[field]
                if kind == "image":
                    self.add_image(data)
                elif kind is None or "/" in data and kind in ("share", "project"):
                    self.add_path(data, strict=kind == "share", label="path" if kind is None else "")
                else:
                    self.add(kind, data, strict=kind in ("share", "pool", "bucket"))
            elif field == "name" and ("/" in data or "@" in data):
                self.add_path(data, label="path")
            self.text(data)

    def add_image(self, value: str) -> None:
        """``[registry/]repo[/name][:tag]``: the registry is a host, each part of the
        repository a name, unless it is a public image's."""
        ref = value.split("@", 1)[0]
        parts = ref.split("/")
        if len(parts) > 1 and ("." in parts[0] or ":" in parts[0]):
            self.add("host", parts.pop(0).split(":", 1)[0])
        if parts:
            parts[-1] = parts[-1].split(":", 1)[0]
        for part in parts:
            self.add("image", part)

    def text(self, text: str) -> None:
        for pattern in (_JOURNAL_HOST, _SYSLOG_HOST):
            for match in pattern.finditer(text):
                self.add("host", match.group(1))
        for match in _USER_AT_HOST.finditer(text):
            self.add("user", match.group(1))
            self.add("host", match.group(2))
        for match in _URL_HOST.finditer(text):
            self.add("host", match.group(1))
        for match in _NFS_EXPORT.finditer(text):
            self.add("host", match.group(1))
            for index, part in enumerate(_segments(match.group(2))):
                self.add("share", part, strict=index > 0, segment=True)
        for match in _UNC.finditer(text):
            self.add("host", match.group(1))
            self.add("share", match.group(2), strict=True)
        for match in _RESOLV_SEARCH.finditer(text):
            for domain in match.group(1).split():
                self.add("domain", domain)
        for match in _HOME_DIR.finditer(text):
            self.add("user", match.group(1))
        for match in _FINDING_FILES.finditer(text):
            # A guest's own files: no part of them is a mere word ("itpro").
            for path in match.group(1).split(", "):
                self.add_path(path.strip().rstrip("."), kind="file")


def _structure(files: Dict[str, str]) -> Tuple[Dict[str, Any], set]:
    """Each file's parsed JSON or YAML, and every key in them: a word that is a key
    is the bundle's structure, never a name (hiding "registry" renames a field)."""
    import yaml  # noqa: PLC0415

    parsed: Dict[str, Any] = {}
    keys: set = set()

    def collect(data: Any) -> None:
        if isinstance(data, dict):
            for k, v in data.items():
                # A schema word ("registry", "free_bytes"), not a map keyed by the
                # user's names (a project "docker-registry", a site "ACME-KVM").
                if re.fullmatch(r"[a-z][a-z0-9_]*", str(k)):
                    keys.add(str(k))
                collect(v)
        elif isinstance(data, list):
            for v in data:
                collect(v)

    for path, text in files.items():
        try:
            if path.endswith(".json"):
                parsed[path] = json.loads(text)
            elif path.endswith((".yaml", ".yml")):
                parsed[path] = yaml.safe_load(text)
        except (ValueError, yaml.YAMLError):
            continue
        collect(parsed.get(path))
    return parsed, keys


def _product_words() -> set:
    """The words of the bundle's own fixed texts: they are Bootfact's, not names."""
    return {w.lower() for text in (README, REVIEW, HOST_README, HOST_REVIEW)
            for w in re.findall(r"[A-Za-z][\w-]+", text)}


def _sweep(files: Dict[str, str]) -> _Positions:
    parsed, keys = _structure(files)
    keys |= _product_words()
    found = _Positions(keys)
    for path, text in files.items():
        if path in parsed:
            found.walk(parsed[path])
        else:
            found.text(text)
    return found


def positions(files: Dict[str, str]) -> List[Tuple[str, str]]:
    """Every (kind, value) in the files' name positions that is not known safe."""
    return _sweep(files).found


def learn_positions(redactor: "Redactor", files: Dict[str, str]) -> None:
    """Teach the redactor every name its positions hold (see POSITION_FIELDS)."""
    for kind, value in positions(files):
        if kind == "host":
            redactor.add_host(value)
        elif kind == "domain":
            redactor.add_domain(value)
        else:
            redactor.add_name(kind, value)


def position_leftovers(files: Dict[str, str]) -> List[str]:
    """What still sits in a name position after redaction and is neither a
    placeholder nor known safe: the short list a person reads before sending."""
    return sorted({f"{kind}: {value}" for kind, value in positions(files)})


def position_kept(files: Dict[str, str]) -> List[str]:
    """What sits in a name position and was kept as a word (a short lower-case word
    in a path, a value of the safe list): a judgement a person may overrule."""
    sweep = _sweep(files)
    names = {value.lower() for _kind, value in sweep.found}
    return sorted({f"{kind}: {value}" for kind, value in sweep.kept if value.lower() not in names})


def _run(argv: Sequence[str], *, timeout: int = 60, run=subprocess.run) -> str:
    try:
        done = run(list(argv), capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError) as exc:
        return f"$ {' '.join(argv)}\n(could not run: {exc})\n"
    text = (done.stdout or "") + (("\n" + done.stderr) if done.stderr else "")
    return f"$ {' '.join(argv)}  (exit {done.returncode})\n{text}"


def _probes(commands: Sequence[Sequence[str]], *, run=subprocess.run) -> Tuple[str, List[Dict[str, Any]]]:
    """The commands' output, each under its ``$`` line as :func:`_run` writes it, and
    each one's exit (None: it could not run) for the manifest (support's G6)."""
    text, probes = [], []
    for argv in commands:
        try:
            done = run(list(argv), capture_output=True, text=True, timeout=60)
        except (OSError, subprocess.SubprocessError) as exc:
            text.append(f"$ {' '.join(argv)}\n(could not run: {exc})\n")
            probes.append({"command": " ".join(argv), "exit": None, "error": str(exc)[:200]})
            continue
        body = (done.stdout or "") + (("\n" + done.stderr) if done.stderr else "")
        text.append(f"$ {' '.join(argv)}  (exit {done.returncode})\n{body}")
        probe: Dict[str, Any] = {"command": " ".join(argv), "exit": done.returncode}
        if done.returncode:
            probe["error"] = (done.stderr or done.stdout or "").strip()[-200:]
        probes.append(probe)
    return "".join(text), probes


def _mtime_utc(*paths: Any) -> Optional[str]:
    """The newest modification time of these files, or None when none can be read."""
    times = []
    for path in paths:
        try:
            times.append(os.stat(path).st_mtime)
        except (OSError, TypeError, ValueError):
            continue
    return datetime.fromtimestamp(max(times), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if times else None


def file_details(texts: Dict[str, str], sources: Dict[str, Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Each file as it goes out: size, lines, digest, whether it was cut, where it
    came from and when that last changed (support's G6: "config files carry no
    reliable modification time", and files[] was a list of names)."""
    found = []
    for path in sorted(texts):
        if path == "manifest.json":
            continue
        text = texts[path]
        found.append({"path": path, "bytes": len(text.encode("utf-8")), "lines": text.count("\n"),
                      "sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
                      **(sources.get(path) or {"source": "added during review"})})
    return found


def _tail(text: str, *, lines: int = JOURNAL_LINES) -> str:
    parts = text.splitlines()
    if len(parts) > lines:
        parts = [f"(the first {len(parts) - lines} lines cut)"] + parts[-lines:]
    joined = "\n".join(parts) + "\n"
    return joined[-MAX_TEXT_BYTES:]


def _secret_files(raw: Any) -> Iterable[str]:
    """Every path the configuration names under a key ending in ``_file`` or ``key``."""
    if isinstance(raw, dict):
        for key, value in raw.items():
            if isinstance(value, str) and (str(key).endswith("_file") or str(key) in ("key", "key_file")):
                yield value
            else:
                yield from _secret_files(value)
    elif isinstance(raw, list):
        for item in raw:
            yield from _secret_files(item)


def _read_secret_values(path: str) -> List[str]:
    try:
        file = Path(path)
        if not file.is_file() or file.stat().st_size > 16384:
            return []
        text = file.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    if "PRIVATE KEY" in text:
        return []     # caught by its shape, wherever it appears
    values = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        # KEY=VALUE files (offsite keys): the value; a one-line secret: the line.
        values.append(line.split("=", 1)[1].strip().strip("'\"") if re.match(r"^[A-Z0-9_]+=", line) else line)
    return values


def _api(config, path: str, *, opener=urllib.request.urlopen) -> str:
    from .config import read_secret  # noqa: PLC0415

    try:
        token = read_secret(config.api.token_file, what="API token")
        request = urllib.request.Request(f"http://{config.api.host}:{config.api.port}/api/v1/{path}",
                                         headers={"X-API-Token": token})
        with opener(request, timeout=60) as response:
            return json.dumps(json.loads(response.read().decode("utf-8")), indent=2, sort_keys=True) + "\n"
    except Exception as exc:  # noqa: BLE001 - the bundle says what it could not read
        return json.dumps({"could_not_read": f"/api/v1/{path}: {type(exc).__name__}: {exc}"}) + "\n"


def _doctor(config_path: str, *, run=subprocess.run) -> str:
    """``vmbackup doctor``, in a child process: inside the API a swapped stdout
    would catch other requests' output too."""
    import sys  # noqa: PLC0415

    return _run([sys.executable, "-c", "import sys; from vmbackup.cli import main; "
                 "sys.exit(main(['--config', sys.argv[1], 'doctor']))", config_path],
                timeout=120, run=run).replace(sys.executable, "python")


class _Journal:
    """A journal for the bundle, read in parts, oldest first: routine lines left out
    (:data:`_ROUTINE`), the newest :data:`JOURNAL_LINES` kept, and the window it
    really covers, for the manifest (support's G1: 3 days asked, 1 day shipped, and
    nothing said)."""

    def __init__(self, command: str, *, sparse: bool = False) -> None:
        self.command = command
        # The kernel's lines come when something happens: a quiet stretch is no gap.
        self.sparse = sparse
        self.kept: deque = deque(maxlen=JOURNAL_LINES)
        self.lines = self.routine = self.cut = 0
        self.first: Optional[datetime] = None
        self.last: Optional[datetime] = None
        self.errors: List[str] = []
        #: The oldest entry the journal holds at all, when known: a window shorter
        #: than asked then says whether that is all there is (the RCA agent's A6).
        self.holds_from: Optional[datetime] = None
        #: How journald keeps it (_journal_limits), to say why it holds nothing older.
        self.limits: Dict[str, Any] = {}

    def add(self, done) -> None:
        stderr = (done.stderr or "").strip()
        if done.returncode and _NO_UNITS not in stderr:
            self.errors.append(f"exit {done.returncode}: {stderr[:300]}")
        for line in (done.stdout or "").splitlines():
            if not line.strip() or line.startswith("-- No entries --"):
                continue
            moment = _journal_time(line)
            if moment:
                self.first = self.first or moment
                self.last = moment
            if _ROUTINE.search(line):
                self.routine += 1
                continue
            if len(self.kept) == JOURNAL_LINES:
                self.cut += 1
            self.kept.append(line)
            self.lines += 1

    def text(self) -> str:
        said = "; ".join(self.errors) or "exit 0"
        if self.routine:
            said += f"; {self.routine} routine systemd lines left out"
        head = [f"$ {self.command}  ({said})"]
        if self.cut:
            head.append(f"(the first {self.cut} lines cut)")
        return ("\n".join(head + list(self.kept)) + "\n")[-MAX_TEXT_BYTES:]

    def coverage(self, path: str, days: int, moment: datetime) -> Tuple[Dict[str, Any], List[str]]:
        """The manifest's entry for this journal, and what to add to ``not_collected``."""
        start = self.first
        if self.cut:
            start = next(filter(None, map(_journal_time, self.kept)), start)
        entry: Dict[str, Any] = {"from_utc": _utc(start), "to_utc": _utc(self.last), "lines": self.lines - self.cut,
                                 "routine_left_out": self.routine, "cut": self.cut}
        if self.holds_from is not None:
            entry["journal_holds_from_utc"] = _utc(self.holds_from)
        if self.limits:
            entry["journal_limits"] = self.limits
        short: List[str] = [f"{path}: journalctl {e}" for e in self.errors]
        window = moment.timestamp() - days * 86400
        if self.sparse and not self.cut:
            return entry, short
        if start is None:
            short.append(f"{path}: no dated lines in the last {days} days")
        elif start.timestamp() > window + _COVERAGE_SLACK:
            hours = (moment.timestamp() - start.timestamp()) / 3600
            why = f", the first {self.cut} lines cut at {JOURNAL_LINES}" if self.cut else ""
            if not self.cut and self.holds_from is not None and (
                    start.timestamp() - self.holds_from.timestamp() <= _COVERAGE_SLACK):
                why = ": the journal holds nothing older" + _limits_said(self.limits)
            short.append(f"{path}: {days} days asked, it covers {hours:.0f} h (from {_utc(start)}{why})")
        return entry, short


def _journal_time(line: str) -> Optional[datetime]:
    """The time of a ``-o short-iso`` line (``2026-11-03T06:21:20-0500 host ...``)."""
    try:
        return datetime.strptime(line[:24], "%Y-%m-%dT%H:%M:%S%z")
    except ValueError:
        return None


def _utc(moment: Optional[datetime]) -> Optional[str]:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if moment else None


def _unit_commands() -> List[List[str]]:
    return [["systemctl", "list-units", "--all", "--no-pager", "vmbackup*", "bootfact*", "httpd*", "php-fpm*",
             "mariadb*"],
            ["systemctl", "list-timers", "--all", "--no-pager", "vmbackup*"],
            ["systemctl", "--failed", "--no-pager"]]


def _system_commands(net: Path = Path("/sys/class/net")) -> List[List[str]]:
    """The manager's own state, as support asked for it on both sides; an agent
    reports the same as facts (vmbackup.hostfacts)."""
    links = sorted(p.name for p in net.iterdir() if p.name != "lo") if net.is_dir() else []
    return [
        ["cat", "/etc/os-release"], ["uname", "-a"], ["uptime"], ["uptime", "-s"], ["free", "-m"],
        ["df", "-h", "-x", "tmpfs", "-x", "devtmpfs"], ["df", "-i", "-x", "tmpfs", "-x", "devtmpfs"],
        ["timedatectl"], ["chronyc", "tracking"], ["journalctl", "--list-boots", "--no-pager"],
        # How much journal there is and how long it is kept: a short window explains itself.
        ["journalctl", "--disk-usage"], ["systemd-analyze", "cat-config", "systemd/journald.conf"],
        ["cat", "/etc/resolv.conf"], ["resolvectl", "status", "--no-pager"],
        ["ip", "-br", "link"], ["ip", "addr"], ["ip", "route"], ["ip", "-6", "route"],
        *([argv for link in links for argv in (["ethtool", link], ["ethtool", "-S", link])]),
        ["findmnt", "-o", "TARGET,SOURCE,FSTYPE,OPTIONS"], ["ss", "-s"], ["nft", "list", "ruleset"],
    ]


def _snapshots(config, database, moment: datetime) -> Dict[str, Any]:
    """Every VM snapshot the manager knows of, any age (vmbackup.snapaudit.inventory),
    and every NAS snapshot of the watched datasets with what it holds, as the hourly
    check last saw them (vmbackup.nassnaps; support's G4)."""
    from . import nassnaps, snapaudit  # noqa: PLC0415

    found = snapaudit.inventory(config, database, now_epoch=moment.timestamp())
    hosts = nassnaps.load(database).get("hosts") or {}
    found["nas"] = {"configured": bool(getattr(getattr(config, "nas_snapshots", None), "hosts", None)),
                    "hosts": {label: {k: answer.get(k) for k in ("ok", "checked_utc", "error", "error_utc",
                                                                 "datasets")}
                              for label, answer in hosts.items()}}
    return found


#: Notification attempts and runs of the manager's own backup a bundle carries.
RECENT_NOTIFICATIONS = 200
RECENT_APPLIANCE_BACKUPS = 30


def _notifications(database) -> Dict[str, Any]:
    """What the manager tried to tell, how and how it went, newest first (support's
    Outside the journal's window "was it sent?" had no answer). Not the text:
    the subject says what it was."""
    keep = ("id", "event", "subject_id", "vm", "transport", "subject", "created_utc", "status", "attempts",
            "next_attempt_utc", "last_error", "sent_utc")
    return {"totals": database.notification_stats(),
            "recent": [{k: row.get(k) for k in keep}
                       for row in database.recent_notifications(limit=RECENT_NOTIFICATIONS)]}


def _appliance_backup(config, database) -> Dict[str, Any]:
    """The manager's backup of itself: its settings and problems, the bundles kept,
    and its recent runs with their result (support's G5)."""
    from . import appliance  # noqa: PLC0415

    return {"status": appliance.status(config, database),
            "runs": database.recent_appliance_backups(limit=RECENT_APPLIANCE_BACKUPS)}


def _vcenter_history(config, since: datetime) -> Dict[str, Any]:
    """vCenter's tasks and events since ``since`` (vmbackup.vcenterhistory, G5)."""
    from . import vcenter, vcenterhistory  # noqa: PLC0415

    # Through vcenter: a build without the vSphere session says so instead of failing to import.
    with vcenter.session(config, None) as session:
        return vcenterhistory.collect(session.content, since)


#: The layout of manifest.json. 2: file_details, product, clocks, journals,
#: service_logs (2026-11-03).
MANIFEST_FORMAT = 2


def _product() -> Dict[str, str]:
    from . import __version__  # noqa: PLC0415
    from .build import code_version  # noqa: PLC0415

    return {"version": __version__, **code_version()}


def _clocks(facts: Any, sites: List[Dict[str, Any]], redactor: Redactor) -> Dict[str, Any]:
    """The manager's and each agent's timezone, clock offset and boot time, from
    their host facts (vmbackup.hostfacts.clock)."""
    found: Dict[str, Any] = {}
    if isinstance(facts, dict) and isinstance(facts.get("clock"), dict):
        found["manager"] = facts["clock"]
    for site in sites:
        try:
            report = json.loads(str(site.get("payload") or "{}"))
        except ValueError:
            continue
        clock = ((report.get("host") or {}).get("facts") or {}).get("clock") if isinstance(report, dict) else None
        if isinstance(clock, dict):
            found[redactor.text(f"agents/{site.get('name')}")] = clock
    return found


def _journal_holds_from(*, run=subprocess.run) -> Optional[datetime]:
    """The oldest entry this machine's journal holds, from its boots' first entries."""
    try:
        done = run(["journalctl", "--list-boots", "--no-pager", "-o", "json"], capture_output=True, text=True,
                   timeout=60)
        firsts = [int(boot["first_entry"]) for boot in json.loads(done.stdout or "[]")
                  if isinstance(boot, dict) and boot.get("first_entry")]
    except (OSError, subprocess.SubprocessError, ValueError, TypeError):
        return None
    return datetime.fromtimestamp(min(firsts) / 1e6, timezone.utc) if firsts else None


_SIZE = re.compile(r"(\d+(?:\.\d+)?)\s*([KMGTP]?)", re.I)


def _bytes(text: str) -> Optional[int]:
    """journald's sizes ("2.3G", "8G", "512M") in bytes; 1024-based, as journald's."""
    found = _SIZE.search(text or "")
    if not found:
        return None
    return int(float(found[1]) * 1024 ** "BKMGTP".index((found[2] or "B").upper()))


def _journal_limits(*, run=subprocess.run) -> Dict[str, Any]:
    """How journald keeps this machine's journal: where (Storage), up to what size
    (SystemMaxUse) and age (MaxRetentionSec), and what it uses now. A window shorter
    than asked then says whether lines were removed or never kept (the RCA agent's A6:
    the manager's 12 h was declared, its cause was not)."""
    limits: Dict[str, Any] = {}
    try:
        used = run(["journalctl", "--disk-usage"], capture_output=True, text=True, timeout=60).stdout or ""
        found = re.search(r"take up (\S+)", used)
        if found and _bytes(found[1]) is not None:
            limits["used_bytes"] = _bytes(found[1])
        config = run(["systemd-analyze", "cat-config", "systemd/journald.conf"], capture_output=True, text=True,
                     timeout=60).stdout or ""
    except (OSError, subprocess.SubprocessError):
        return limits
    for line in config.splitlines():
        key, _, value = line.strip().partition("=")
        if key == "Storage" and value:
            limits["storage"] = value          # the last one read wins, as in journald
        elif key == "SystemMaxUse" and _bytes(value) is not None:
            limits["max_use_bytes"] = _bytes(value)
        elif key == "MaxRetentionSec" and value and value != "0":
            limits["max_retention"] = value
    return limits


def _limits_said(limits: Dict[str, Any]) -> str:
    """Why a journal holds nothing older, from _journal_limits; "" when not known."""
    gib = lambda n: f"{n / 2**30:.1f} GiB"  # noqa: E731
    if limits.get("storage") == "volatile":
        return " (Storage=volatile: it is kept in memory and lost at each reboot)"
    if limits.get("max_retention"):
        return f" (MaxRetentionSec={limits['max_retention']}: older lines are removed by age)"
    used, most = limits.get("used_bytes"), limits.get("max_use_bytes")
    if used is not None and most:
        if used >= 0.9 * most:
            return f" (it uses {gib(used)} of its {gib(most)} limit: older lines were removed for space)"
        return f" (it uses {gib(used)} of its {gib(most)} limit, so none were removed for space: it was not kept before)"
    if used is not None:
        return f" (it uses {gib(used)}; its size limit is journald's default)"
    return ""


def _manager_journal(days: int, *, run=subprocess.run) -> _Journal:
    return _local_journal([a for unit in MANAGER_UNITS + OS_UNITS for a in ("-u", unit)], days, run=run)


def _local_journal(match: List[str], days: int, *, run=subprocess.run, sparse: bool = False) -> _Journal:
    argv = ["journalctl", *match, f"--since=-{days}d", "-o", "short-iso", "--no-pager"]
    journal = _Journal(" ".join(argv), sparse=sparse)
    try:
        journal.add(run(argv, capture_output=True, text=True, timeout=120))
    except (OSError, subprocess.SubprocessError) as exc:
        journal.errors.append(f"could not run: {exc}")
    return journal


#: The time at the start of a service log's line, as each writes it: (pattern, format).
#: Local time unless the line says otherwise. A line without one (a continuation)
#: goes with the line before it.
_LOG_TIMES = (
    (re.compile(r"^\[\w{3} (\w{3} \d\d \d\d:\d\d:\d\d)\.\d+ (\d{4})\]"), "%b %d %H:%M:%S %Y"),  # httpd error
    (re.compile(r"^\S+ \S+ \S+ \[(\d\d/\w{3}/\d{4}:\d\d:\d\d:\d\d [+-]\d{4})\]"), "%d/%b/%Y:%H:%M:%S %z"),  # access
    (re.compile(r"^\[(\d\d-\w{3}-\d{4} \d\d:\d\d:\d\d(?: UTC)?)\]"), "%d-%b-%Y %H:%M:%S"),  # php-fpm
    (re.compile(r"^(\d{4}-\d\d-\d\d +\d{1,2}:\d\d:\d\d) "), "%Y-%m-%d %H:%M:%S"),  # mariadb
)
_SERVER_FAILED = re.compile(r'^\S+ \S+ \S+ \[[^\]]+\] "[^"]*" 5\d\d ')


def _log_time(line: str) -> Optional[float]:
    for pattern, form in _LOG_TIMES:
        found = pattern.match(line)
        if not found:
            continue
        stamp = " ".join(found.groups(""))
        utc = stamp.endswith(" UTC")
        try:
            moment = datetime.strptime(" ".join(stamp.removesuffix(" UTC").split()), form)
        except ValueError:
            return None
        if utc:
            moment = moment.replace(tzinfo=timezone.utc)
        return moment.timestamp()
    return None


def _service_log(pattern: str, since: float) -> Tuple[List[Path], List[str]]:
    """A service log's files of the window and their lines since ``since``. A rotated
    file last written before it holds none."""
    import glob  # noqa: PLC0415
    import gzip  # noqa: PLC0415

    base = Path(pattern.rstrip("*")).name
    paths = sorted((Path(p) for p in glob.glob(pattern)), key=lambda p: (p.name == base, p.name))
    paths = [p for p in paths if p.name == base or p.stat().st_mtime >= since]
    access = "access" in base
    lines: List[str] = []
    for path in paths:
        opener = gzip.open if path.suffix == ".gz" else open
        with opener(path, "rt", encoding="utf-8", errors="replace") as handle:
            keep = False
            for line in handle:
                moment = _log_time(line)
                if moment is not None:
                    keep = moment >= since and (not access or bool(_SERVER_FAILED.match(line)))
                if keep:
                    lines.append(line.rstrip("\n"))
    return paths, lines


def _agent_journal(directory: Path, days: int, *, run=subprocess.run) -> Optional[Dict[str, _Journal]]:
    """The agent's services' lines (``journal.txt``) and its kernel's (``kernel.txt``)
    for the last ``days``, from the copied journal files, a day of copies at a time
    (:data:`JOURNAL_BATCH`). None: no copies."""
    import tempfile  # noqa: PLC0415

    cutoff = time.time() - days * 86400 - 3600
    # The user journals hold no system unit's lines: -u never matches in them.
    files = sorted((p for p in directory.rglob("*.journal.zst")
                    if not p.name.startswith("user-") and p.stat().st_mtime >= cutoff),
                   key=lambda p: p.stat().st_mtime)
    if not files:
        return None
    common = [f"--since=-{days}d", "-o", "short-iso", "--no-pager"]
    matches = {"journal.txt": [a for unit in ("vmbackup-*", "bootfact-*") + OS_UNITS for a in ("-u", unit)],
               "kernel.txt": ["_TRANSPORT=kernel"]}
    journals = {name: _Journal(f"journalctl --file=<the {len(files)} journal copies of the last {days} days> "
                               + " ".join(common + match), sparse=name == "kernel.txt")
                for name, match in matches.items()}
    for start in range(0, len(files), JOURNAL_BATCH):
        with tempfile.TemporaryDirectory(prefix="bootfact-support-") as work:
            plain = []
            for path in files[start:start + JOURNAL_BATCH]:
                target = Path(work) / path.name[: -len(".zst")]
                done = run(["zstd", "-q", "-d", "-f", str(path), "-o", str(target)], capture_output=True, text=True)
                if done.returncode == 0:
                    plain.append(f"--file={target}")
            if not plain:
                for journal in journals.values():
                    journal.errors.append("the journal copies could not be decompressed: is zstd installed?")
                break
            for name, journal in journals.items():
                try:
                    journal.add(run(["journalctl", *plain, *common, *matches[name]], capture_output=True,
                                    text=True, timeout=120))
                except (OSError, subprocess.SubprocessError) as exc:
                    journal.errors.append(f"could not run: {exc}")
    return journals


def collect(config, database, *, days: int = 3, keep_names: bool = False, run=subprocess.run,
            api: Callable[[Any, str], str] = _api, doctor: Callable[[str], str] = _doctor,
            now: Optional[datetime] = None, seed: Optional[Dict[str, str]] = None,
            service_logs: Optional[Sequence[Tuple[str, str]]] = None,
            vcenter_history: Optional[Callable[[Any, datetime], Any]] = None,
            problem: str = "", learning: bool = False,
            ) -> Tuple[Dict[str, str], Redactor, List[str]]:
    """The bundle's files as {path: text}, already redacted, its redactor, and what
    could not be collected. ``seed`` is a support case's key: the bundle then uses
    its placeholders. ``problem`` is what the user says went wrong, carried
    in the manifest as ``reported_problem``. ``learning`` is the user's leave to keep
    the bundle as learning material, ``learning_material``: only with names hidden."""
    import yaml  # noqa: PLC0415

    if learning and keep_names:
        raise ValueError("a bundle is learning material only with its names hidden: "
                         "do not keep names, or do not offer it")
    moment = now or datetime.now(timezone.utc)
    redactor = Redactor.from_key(seed) if seed and not keep_names else Redactor(keep_names=keep_names)
    problems: List[str] = []
    raw_config = Path(config.path).read_text(encoding="utf-8")
    try:
        parsed = yaml.safe_load(raw_config) or {}
    except yaml.YAMLError:
        parsed = {}
    for path in list(_secret_files(parsed)) + [str(p) for p in Path("/etc/vmbackup/offsite").glob("*.env")]:
        for value in _read_secret_values(path):
            redactor.add_secret(value)

    sites = database.list_sites()
    for name in sorted(set(config.sites) | {str(s.get("name") or "") for s in sites}):
        redactor.add_name("site", name)
    for name, site in sorted(config.sites.items()):
        redactor.add_host(str(getattr(site, "host", "") or ""))
        user = str(getattr(site, "user", "") or "")
        if user not in _GENERIC_USERS:
            redactor.add_name("user", user)
    if getattr(config.vsphere, "configured", False):
        redactor.add_host(config.vsphere.host)
    for name in (socket.gethostname(), socket.getfqdn()):
        redactor.add_host(name)
    for host in _hosts_in(parsed):
        redactor.add_host(host)
    for site in sites:
        try:
            report = json.loads(str(site.get("payload") or "{}"))
        except ValueError:
            report = {}
        for vm in _vm_names(report):
            redactor.add_name("vm", vm)
        for host in _hosts_in(report):
            redactor.add_host(host)
        for domain in _search_domains(report.get("host") if isinstance(report, dict) else None):
            redactor.add_domain(domain)
        for kind, name in _other_names(report):
            redactor.add_name(kind, name)
    for row in database.list_dispatches(limit=500):
        redactor.add_name("vm", str(row.get("vm") or ""))

    files: Dict[str, str] = {}
    # Where each file came from, for the manifest's file_details (support's G6).
    sources: Dict[str, Dict[str, Any]] = {}
    files["manager/config.yaml"] = raw_config
    sources["manager/config.yaml"] = {"source": str(config.path), "source_mtime_utc": _mtime_utc(config.path)}
    files["manager/doctor.txt"] = doctor(str(config.path))
    sources["manager/doctor.txt"] = {"source": "vmbackup doctor"}
    for path, commands in (("manager/system.txt", _system_commands()), ("manager/units.txt", _unit_commands())):
        files[path], probes = _probes(commands, run=run)
        sources[path] = {"source": "commands", "probes": probes}
        problems.extend(f"{path}: {p['command']} " + (f"exited {p['exit']}" if p["exit"] is not None
                                                      else "could not run") + (f": {p['error']}" if p.get("error")
                                                                               else "")
                        for p in probes if p["exit"] != 0)
    facts: Any = None
    try:
        from . import hostfacts  # noqa: PLC0415

        facts = hostfacts.collect()
        for domain in _search_domains({"facts": facts}):
            redactor.add_domain(domain)
        files["manager/host-facts.json"] = json.dumps(facts, indent=2) + "\n"
        sources["manager/host-facts.json"] = {"source": "vmbackup.hostfacts"}
    except Exception as exc:  # noqa: BLE001 - the rest of the bundle still goes
        problems.append(f"manager/host-facts.json: {exc}")
    journals: Dict[str, _Journal] = {"manager/journal.txt": _manager_journal(days, run=run),
                                     "manager/kernel.txt": _local_journal(["_TRANSPORT=kernel"], days, run=run,
                                                                          sparse=True)}
    holds_from, limits = _journal_holds_from(run=run), _journal_limits(run=run)
    for journal in journals.values():
        journal.holds_from, journal.limits = holds_from, limits
    checked: Dict[str, Any] = {}
    for name, pattern in SERVICE_LOGS if service_logs is None else service_logs:
        try:
            paths, lines = _service_log(pattern, moment.timestamp() - days * 86400)
        except OSError as exc:
            problems.append(f"manager/logs/{name}.txt: {exc}")
            continue
        if not paths:
            continue
        checked[f"manager/logs/{name}.txt"] = {"files": [str(p) for p in paths], "lines": len(lines)}
        if lines:
            sources[f"manager/logs/{name}.txt"] = {"source": " ".join(map(str, paths)),
                                                   "source_mtime_utc": _mtime_utc(*paths),
                                                   "truncated": len(lines) > JOURNAL_LINES}
            files[f"manager/logs/{name}.txt"] = (f"$ the lines of the last {days} days from "
                                                 f"{' '.join(map(str, paths))}\n" + _tail("\n".join(lines)))
    sections = [("manager/snapshots.json", lambda: _snapshots(config, database, moment)),
                ("manager/notifications.json", lambda: _notifications(database)),
                ("manager/appliance-backup.json", lambda: _appliance_backup(config, database))]
    if getattr(config.vsphere, "configured", False):
        sections.append(("manager/vcenter-history.json",
                         lambda: (vcenter_history or _vcenter_history)(config, moment - timedelta(days=days))))
    for path, make in sections:
        try:
            found = make()
            files[path] = json.dumps(found, indent=2, default=str) + "\n"
            sources[path] = {"source": "the manager's database" if "vcenter" not in path else "vCenter"}
        except Exception as exc:  # noqa: BLE001 - the rest of the bundle still goes
            problems.append(f"{path}: {exc}")
            continue
        # A vCenter event this tool could not read: left out, and nothing readable around it.
        for gap in (found.get("unreadable") or []) if isinstance(found, dict) else []:
            problems.append(f"{path}: an event between {gap.get('after_utc')} and {gap.get('until_utc')} could "
                            f"not be read and is left out ({gap.get('error')})")
    for name, path in (("health", "health"), ("protection", "protection"), ("sites", "sites"),
                       ("jobs", "dispatches?limit=300")):
        files[f"manager/api-{name}.json"] = api(config, path)
        sources[f"manager/api-{name}.json"] = {"source": f"GET /api/v1/{path}"}

    journals_dir = Path(getattr(config.journals, "dir", "") or "/nonexistent")
    for site in sites:
        name = str(site.get("name") or "")
        if not name:
            continue
        try:
            report = json.loads(str(site.get("payload") or "{}"))
        except ValueError:
            report = {"unreadable": True}
        summary = {k: v for k, v in site.items() if k != "payload"}
        sources[f"agents/{name}/report.json"] = {"source": "the agent's last report",
                                                 "source_mtime_utc": site.get("last_report_utc")}
        files[f"agents/{name}/report.json"] = json.dumps({"site": summary, "report": report}, indent=2,
                                                          sort_keys=True, default=str) + "\n"
        directory = journals_dir / name
        if directory.is_dir():
            try:
                read = _agent_journal(directory, days, run=run)
            except OSError as exc:
                problems.append(f"{name}'s journal: {exc}")
                continue
            if read is None:
                problems.append(f"agents/{name}/journal.txt: no journal copies from the last {days} days")
            for file, journal in (read or {}).items():
                journals[f"agents/{name}/{file}"] = journal
    coverage: Dict[str, Any] = {}
    for path, journal in journals.items():
        files[path] = journal.text()
        coverage[path], short = journal.coverage(path, days, moment)
        sources[path] = {"source": journal.command, "truncated": bool(journal.cut),
                         "exit": 0 if not journal.errors else None}
        problems.extend(short)

    # Names by where they sit, then the text-only ones (vmbackup.supportbundle.POSITION_FIELDS).
    learn_positions(redactor, files)
    for text in files.values():
        redactor.learn_from_text(text)
    redacted: Dict[str, str] = {}
    for path, text in files.items():
        # The path too: a site's folder is named after the site.
        redacted[redactor.text(path)] = redactor.text(text)
    manifest = {
        "what": "a Bootfact Backup support bundle",
        # The manifest's own layout; the product is under "product" (support's G6:
        # "version" said 0.1.1 and nothing said of what).
        "format": MANIFEST_FORMAT,
        "product": _product(),
        "created_utc": moment.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "days": days,
        # In the user's words, redacted as the rest (support's 2026-11-06 ask: a
        # bundle said what was collected, never what it was collected for).
        "reported_problem": redactor.text(problem.strip()),
        # The user's leave to keep it, names hidden, to test and improve the analysis
        # beyond the issue (otherwise it is used for the issue alone, docs/SUPPORT-BUNDLE.md).
        "learning_material": bool(learning),
        "names": "kept" if keep_names else "replaced by placeholders (the key stays with the user)",
        "secrets": "removed",
        "files": sorted(redacted),
        "journals": {redactor.text(path): entry for path, entry in sorted(coverage.items())},
        # Every service log looked at, those with no line in the window too (no file then).
        "service_logs": json.loads(redactor.text(json.dumps(checked))),
        "not_collected": [redactor.text(p) for p in problems],
        # Each machine's clock, to place its lines on another's timeline.
        "clocks": _clocks(facts, sites, redactor),
    }
    manifest["version"] = manifest["product"]["version"]  # what bundles before format 2 said
    redacted["README.txt"] = README
    manifest["file_details"] = file_details(
        redacted, {redactor.text(path): json.loads(redactor.text(json.dumps(source)))
                   for path, source in {**sources, "README.txt": {"source": "this bundle"}}.items()})
    redacted["manifest.json"] = json.dumps(manifest, indent=2) + "\n"
    return redacted, redactor, problems


README = """This is a Bootfact Backup support bundle.

It holds the manager's configuration, checks, health, recent jobs and logs, and
each agent's last report and logs, for the number of days in manifest.json.
Passwords, keys, tokens and e-mail addresses were removed. Unless the bundle was
made with "keep names", VM, site and host names and IP addresses were replaced by
placeholders (vmname-1, sitename-1, hostname-1, ipaddr-1); the key to them is a separate file
that stayed with whoever made the bundle.

Look through it before you send it: it is plain text, in plain folders.
"""


REVIEW = """Before you package this folder, look through it.

Every file is plain text. Passwords, keys, tokens and e-mail addresses are
already removed; unless you chose to keep them, names and addresses are replaced
by placeholders, and the key to those is beside this folder (not in it).

You may delete any file or edit any line you would rather not send. When you are
done:

    vmbackup support-bundle package <this folder>

It checks the folder once more and writes the .tar.gz to send. Send that file,
never the .names.txt key.
"""


# Terminal escapes (a VM's console is full of colour codes) and every other control
# character but tab and newline: support's analyzer refuses a bundle that has them,
# since quoted they could drive the reader's terminal.
_ESCAPES = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-_])")
_CONTROLS = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")


def plain_text(text: str) -> str:
    """``text`` without terminal escapes or control characters (tab, newline kept)."""
    return _CONTROLS.sub("", _ESCAPES.sub("", text.replace("\r\n", "\n")))


def _digest(text: str) -> str:
    import hashlib  # noqa: PLC0415

    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def prepare(files: Dict[str, str], redactor: Redactor, folder: Path,
            review: str = REVIEW) -> Tuple[Path, Optional[Path]]:
    """Step 1: write the redacted files as a folder for the user to review, and (when
    names are hidden) the key beside it. Refuses when something already leaks."""
    files = {path: plain_text(text) for path, text in files.items()}
    found = [f"{path}: {leak}" for path, text in files.items() for leak in redactor.leaks(path + "\n" + text)]
    if found:
        raise BundleLeak("the redaction missed something, so nothing was written: "
                         + "; ".join(sorted(set(found))[:10]))
    if folder.exists() and any(folder.iterdir()):
        raise FileExistsError(f"{folder} exists and is not empty")
    folder.mkdir(parents=True, exist_ok=True)
    folder.chmod(0o700)
    manifest = json.loads(files.get("manifest.json") or "{}")
    # What was prepared, so the packaged manifest can say what the user changed.
    manifest["prepared"] = {path: _digest(text) for path, text in files.items()
                            if path not in ("manifest.json", "REVIEW.txt")}
    if not redactor.keep_names:
        left = position_leftovers({p: t for p, t in files.items() if p != "manifest.json"})
        kept = position_kept({p: t for p, t in files.items() if p != "manifest.json"})
        review += ("\nWhat sits where a name goes and is not a placeholder - read these before you send:\n"
                   + ("".join(f"  {item}\n" for item in left[:300]) if left else "  (nothing)\n")
                   + "\nKept as words, though they sit where a name goes - edit them out if one is yours:\n"
                   + ("".join(f"  {item}\n" for item in kept[:300]) if kept else "  (nothing)\n"))
    for path, text in {**files, "manifest.json": json.dumps(manifest, indent=2) + "\n",
                       "REVIEW.txt": review}.items():
        target = folder / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
        target.chmod(0o600)
    key_path = None
    if not redactor.keep_names:
        key_path = key_file(folder)
        key_path.write_text(redactor.key_text(), encoding="utf-8")
        key_path.chmod(0o600)
    return folder, key_path


def key_file(folder: Path) -> Path:
    return folder.with_name(folder.name + ".names.txt")


def read_key(path: Path) -> Dict[str, str]:
    """The key beside a prepared folder: real name -> placeholder."""
    names: Dict[str, str] = {}
    if path.is_file():
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.strip() and not line.startswith("#"):
                parts = line.split(None, 1)
                if len(parts) == 2:
                    names[parts[1]] = parts[0]
    return names


def seal(plain: Path, *, cert_pem: Optional[str] = None, run=subprocess.run) -> Path:
    """Seal ``plain`` to our certificate as ``<plain>.p7m``, then remove ``plain``."""
    import tempfile  # noqa: PLC0415

    cert_pem = cert_pem or SEAL_CERT

    sealed = plain.with_name(plain.name + ".p7m")
    with tempfile.NamedTemporaryFile("w", suffix=".pem", delete=False) as handle:
        handle.write(cert_pem)
        cert = handle.name
    try:
        done = run(["openssl", "cms", "-encrypt", "-binary", "-aes-256-gcm", "-recip", cert,
                    "-keyopt", "rsa_padding_mode:oaep", "-keyopt", "rsa_oaep_md:sha256",
                    "-in", str(plain), "-outform", "DER", "-out", str(sealed)], capture_output=True, text=True)
    finally:
        Path(cert).unlink(missing_ok=True)
    if done.returncode != 0 or not sealed.is_file() or sealed.stat().st_size == 0:
        sealed.unlink(missing_ok=True)
        raise BundleLeak(f"the bundle could not be sealed (openssl: {(done.stderr or '').strip()[-300:]}); "
                         "nothing was left unsealed: package again, or with --no-seal to send it in the clear")
    sealed.chmod(0o600)
    plain.unlink()
    return sealed


def add_config_secrets(redactor: Redactor, config) -> None:
    """Every secret the configuration's files hold, read again, for ``redactor`` to remove."""
    import yaml  # noqa: PLC0415

    try:
        parsed = yaml.safe_load(Path(config.path).read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError):
        parsed = {}
    for path in list(_secret_files(parsed)) + [str(p) for p in Path("/etc/vmbackup/offsite").glob("*.env")]:
        for value in _read_secret_values(path):
            redactor.add_secret(value)


def package(folder: Path, config, *, out: Optional[Path] = None,
            sealed: bool = True) -> Tuple[Path, Dict[str, List[str]]]:
    """Step 2: check what the user left in ``folder`` and pack it, sealed to our
    certificate unless ``sealed`` is false. Returns the bundle and what changed
    since step 1 (removed, edited, added)."""
    manifest_path = folder / "manifest.json"
    if not manifest_path.is_file():
        raise FileNotFoundError(f"{folder} is not a prepared support folder (no manifest.json)")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    redactor = Redactor(keep_names=manifest.get("names") == "kept")
    if config is not None:
        # A KVM host's bundle has no configuration, and no secret files to read again.
        add_config_secrets(redactor, config)
    if not redactor.keep_names:
        key = read_key(key_file(folder))
        if not key:
            raise FileNotFoundError(f"{key_file(folder)} is missing: it is what proves no name is left, "
                                    "so the folder is not packed without it")
        redactor.names.update(key)

    present: Dict[str, str] = {}
    for file in sorted(p for p in folder.rglob("*") if p.is_file()):
        relative = file.relative_to(folder).as_posix()
        if relative == "REVIEW.txt":
            continue
        present[relative] = plain_text(file.read_text(encoding="utf-8", errors="replace"))
    found = [f"{path}: {leak}" for path, text in present.items() for leak in redactor.leaks(path + "\n" + text)]
    if found:
        raise BundleLeak("not packed - still in the folder: " + "; ".join(sorted(set(found))[:10])
                         + ". Remove or edit those lines, then package again.")
    prepared = manifest.get("prepared") or {}
    changes = {
        "removed": sorted(p for p in prepared if p not in present),
        "edited": sorted(p for p in prepared if p in present and _digest(present[p]) != prepared[p]),
        "added": sorted(p for p in present if p not in prepared and p != "manifest.json"),
    }
    manifest.pop("prepared", None)
    manifest["reviewed"] = changes
    manifest["files"] = sorted(p for p in present if p != "manifest.json")
    # Measured again on what is sent: a file edited in review is another size.
    sources = {d["path"]: {k: v for k, v in d.items() if k not in ("path", "bytes", "lines", "sha256")}
               for d in manifest.get("file_details") or [] if isinstance(d, dict) and d.get("path")}
    for path in changes["edited"]:
        sources.setdefault(path, {})["edited_in_review"] = True
    manifest["file_details"] = file_details(present, sources)
    present["manifest.json"] = json.dumps(manifest, indent=2) + "\n"
    bundle = out or folder.with_name(folder.name + ".tar.gz")
    for older in (bundle, bundle.with_name(bundle.name + ".p7m")):
        older.unlink(missing_ok=True)      # packed before: this one replaces it
    stamp = time.time()
    with tarfile.open(bundle, "w:gz") as tar:
        for path in sorted(present):
            data = present[path].encode("utf-8")
            info = tarfile.TarInfo(f"{folder.name}/{path}")
            info.size, info.mtime, info.mode = len(data), stamp, 0o644
            tar.addfile(info, io.BytesIO(data))
    bundle.chmod(0o600)
    if sealed:
        bundle = seal(bundle)
    return bundle, changes


# --------------------------------------------------------------------------- a KVM host

#: What the KVM installer makes on the host: words, not the user's names.
HOST_OURS = {"bootfact-manager", "bootfact-agent", "bootfact", "sb-agent0", "bootfact-nvram",
             "bootfact-scratch", "bootfact-cache"}

HOST_README = """This is a Bootfact Backup support bundle from a KVM host.

It holds the host's facts (system, libvirt, its guests' disks and checkpoints, the
firewall), the host checks Bootfact's install runs, libvirt's journal and the two
Bootfact VMs' install consoles, for the number of days in manifest.json. It
holds nothing from inside the VMs: the manager's own bundle (Support page) does.
Keys and e-mail addresses were removed. Unless the bundle was made with
--keep-names, VM and host names and IP addresses were replaced by placeholders
(vmname-1, hostname-1, ipaddr-1); the key to them is a separate file that stayed
on the host.

Look through it before you send it: it is plain text, in plain folders.
"""

HOST_REVIEW = """Before you package this folder, look through it.

Every file is plain text. Keys and e-mail addresses are already removed; unless
you chose to keep them, names and addresses are replaced by placeholders, and the
key to those is beside this folder (not in it).

You may delete any file or edit any line you would rather not send. When you are
done:

    ./bootfact-kvm-install.sh --support-package <this folder>

It checks the folder once more and writes the file to send. Send that file,
never the .names.txt key.
"""


def collect_host(raw: Path, *, days: int = 3, keep_names: bool = False,
                 now: Optional[datetime] = None) -> Tuple[Dict[str, str], Redactor]:
    """A KVM host's bundle from what ``bootfact-kvm-install.sh --support`` gathered
    into ``raw``: text files under ``raw/host/``, and ``raw/names.txt`` with one
    ``kind name`` per line (the host's names, its guests). Returns the files,
    redacted, and the redactor, for :func:`prepare` with :data:`HOST_REVIEW`."""
    moment = now or datetime.now(timezone.utc)
    redactor = Redactor(keep_names=keep_names)
    names_file = Path(raw) / "names.txt"
    if names_file.is_file():
        for line in names_file.read_text(encoding="utf-8", errors="replace").splitlines():
            kind, _, name = line.strip().partition(" ")
            name = name.strip()
            if not name or name in HOST_OURS:
                continue
            if kind == "host":
                redactor.add_host(name)
            elif kind in ("vm", "site", "user", "pool", "bridge"):
                redactor.add_name(kind, name)
    files: Dict[str, str] = {}
    folder = Path(raw) / "host"
    sources: Dict[str, Dict[str, Any]] = {}
    for file in sorted(p for p in folder.rglob("*") if p.is_file()) if folder.is_dir() else []:
        text = file.read_text(encoding="utf-8", errors="replace")
        cut = len(text.encode("utf-8")) > MAX_TEXT_BYTES
        if cut:
            text = _tail(text)
        files["host/" + file.relative_to(folder).as_posix()] = text
        sources["host/" + file.relative_to(folder).as_posix()] = {
            "source": "bootfact-kvm-install.sh --support", "source_mtime_utc": _mtime_utc(file), "truncated": cut}
    learn_positions(redactor, files)
    for text in files.values():
        redactor.learn_from_text(text)
    redacted = {redactor.text(path): redactor.text(text) for path, text in files.items()}
    manifest = {
        "what": "a Bootfact Backup support bundle (KVM host)",
        "format": MANIFEST_FORMAT,
        "product": _product(),
        "created_utc": moment.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "days": days,
        "names": "kept" if keep_names else "replaced by placeholders (the key stays with the user)",
        "secrets": "removed",
        "files": sorted(redacted),
        "not_collected": [],
    }
    manifest["version"] = manifest["product"]["version"]
    redacted["README.txt"] = HOST_README
    manifest["file_details"] = file_details(
        redacted, {redactor.text(path): json.loads(redactor.text(json.dumps(source)))
                   for path, source in {**sources, "README.txt": {"source": "this bundle"}}.items()})
    redacted["manifest.json"] = json.dumps(manifest, indent=2) + "\n"
    return redacted, redactor


def default_name(now: Optional[datetime] = None) -> str:
    moment = now or datetime.now(timezone.utc)
    return f"bootfact-support-{moment.strftime('%Y%m%dT%H%M%SZ')}"


# --------------------------------------------------------------------------- the web page's store

#: Where the Support page keeps prepared folders, their keys and bundles.
STORE = "/var/lib/vmbackup/support"
#: Prepared bundles kept; the oldest beyond it go when a new one is prepared.
STORE_KEEP = 5
#: How much of a file the page shows at once.
VIEW_BYTES = 512 * 1024
_ID = re.compile(r"^bootfact-support-\d{8}T\d{6}Z$")


class StoreError(ValueError):
    """A bundle or file the store does not have, or a name it will not accept."""


def _folder(store: Path, bundle_id: str) -> Path:
    if not _ID.match(bundle_id or ""):
        raise StoreError(f"'{bundle_id}' is not a support bundle's name")
    folder = store / bundle_id
    if not (folder / "manifest.json").is_file():
        raise StoreError(f"no prepared support bundle '{bundle_id}'")
    return folder


def _inside(folder: Path, relative: str) -> Path:
    target = (folder / (relative or "")).resolve()
    if folder.resolve() not in target.parents or not target.is_file():
        raise StoreError(f"'{relative}' is not a file of this bundle")
    return target


def _packed(folder: Path) -> Optional[Path]:
    for name in (folder.name + ".tar.gz.p7m", folder.name + ".tar.gz"):
        if (folder.parent / name).is_file():
            return folder.parent / name
    return None


def store_list(store: Path) -> List[Dict[str, Any]]:
    out = []
    held = _case_bundles(store) if store.is_dir() else {}
    if store.is_dir():
        for folder in sorted((p for p in store.iterdir() if p.is_dir() and _ID.match(p.name)), reverse=True):
            try:
                manifest = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            bundle = _packed(folder)
            out.append({
                "id": folder.name, "created_utc": manifest.get("created_utc", ""), "days": manifest.get("days"),
                "keep_names": manifest.get("names") == "kept",
                "files": sum(1 for p in folder.rglob("*") if p.is_file() and p.name != "REVIEW.txt"),
                "packaged": bundle is not None, "bundle_bytes": bundle.stat().st_size if bundle else 0,
                "sealed": bool(bundle and bundle.name.endswith(".p7m")),
                "has_key": key_file(folder).is_file(),
                "case": held.get(folder.name, ""),
            })
    return out


def store_prepare(store: Path, files: Dict[str, str], redactor: Redactor,
                  now: Optional[datetime] = None) -> str:
    store.mkdir(parents=True, exist_ok=True)
    store.chmod(0o700)
    bundle_id = default_name(now)
    prepare(files, redactor, store / bundle_id)
    held = _case_bundles(store)
    for old in [b["id"] for b in store_list(store) if b["id"] not in held][STORE_KEEP:]:
        store_delete(store, old)
    return bundle_id


def store_files(store: Path, bundle_id: str) -> List[Dict[str, Any]]:
    folder = _folder(store, bundle_id)
    manifest = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
    prepared = manifest.get("prepared") or {}
    rows = []
    for file in sorted(p for p in folder.rglob("*") if p.is_file()):
        relative = file.relative_to(folder).as_posix()
        if relative in ("REVIEW.txt",):
            continue
        rows.append({"path": relative, "bytes": file.stat().st_size,
                     "edited": relative in prepared and _digest(file.read_text(encoding="utf-8", errors="replace"))
                     != prepared[relative]})
    removed = sorted(p for p in prepared if not (folder / p).is_file())
    return rows + [{"path": p, "bytes": 0, "removed": True} for p in removed]


def store_read(store: Path, bundle_id: str, relative: str) -> Dict[str, Any]:
    target = _inside(_folder(store, bundle_id), relative)
    data = target.read_bytes()
    return {"path": relative, "bytes": len(data), "truncated": len(data) > VIEW_BYTES,
            "text": data[:VIEW_BYTES].decode("utf-8", errors="replace")}


def store_remove_file(store: Path, bundle_id: str, relative: str) -> None:
    if relative == "manifest.json":
        raise StoreError("the manifest says what the bundle is: it stays")
    _inside(_folder(store, bundle_id), relative).unlink()
    for stale in (store / (bundle_id + ".tar.gz"), store / (bundle_id + ".tar.gz.p7m")):
        stale.unlink(missing_ok=True)      # packed before this change: it must be packed again


def store_package(store: Path, bundle_id: str, config, *, sealed: bool = True) -> Dict[str, Any]:
    bundle, changes = package(_folder(store, bundle_id), config, sealed=sealed)
    return {"bytes": bundle.stat().st_size, "changes": changes, "sealed": bundle.name.endswith(".p7m")}


def store_download(store: Path, bundle_id: str, part: str) -> Tuple[str, bytes]:
    folder = _folder(store, bundle_id)
    if part not in ("bundle", "key"):
        raise StoreError("part must be 'bundle' or 'key'")
    path = _packed(folder) if part == "bundle" else key_file(folder)
    if path is None or not path.is_file():
        raise StoreError("not packaged yet" if part == "bundle" else "this bundle kept its names: there is no key")
    return path.name, path.read_bytes()


def key_listing(path: Path) -> Dict[str, Any]:
    """The substitutions a key holds, to show the person who prepared the bundle so
    they can keep them off the manager: placeholder first, as support writes it."""
    rows = sorted(({"placeholder": placeholder, "name": real} for real, placeholder in read_key(path).items()),
                  key=lambda row: _natural(row["placeholder"]))
    text = path.read_text(encoding="utf-8") if path.is_file() else ""
    return {"rows": rows, "text": text, "filename": path.name}


def key_handover(path: Path) -> List[str]:
    """What a terminal prints once a bundle is packed: where its names key stays, and
    what it is for. Empty when the bundle kept its names."""
    if not read_key(path):
        return []
    return ["", f"The names key stays at {path} (never send it): support answers in the bundle's",
            "placeholders (vmname-3), and the key reads them back - on a manager, a support case keeps it",
            "and shows each reply in your names (vmbackup support-case). Deleting the case deletes it."]


def store_key(store: Path, bundle_id: str) -> Dict[str, Any]:
    path = key_file(_folder(store, bundle_id))
    if not path.is_file():
        raise StoreError("this bundle has no names key on the manager (kept its names, or the key was removed)")
    return key_listing(path)


def _case_bundles(store: Path) -> Dict[str, str]:
    from . import supportcases  # noqa: PLC0415

    return supportcases.case_bundles(store)


def store_delete(store: Path, bundle_id: str, *, case_ok: bool = False) -> None:
    import shutil  # noqa: PLC0415

    held = {} if case_ok else _case_bundles(store)
    if bundle_id in held:
        raise StoreError(f"{bundle_id} belongs to support case {held[bundle_id]}: delete the case, "
                         "which deletes its bundles, key and replies")

    if not _ID.match(bundle_id or ""):
        raise StoreError(f"'{bundle_id}' is not a support bundle's name")
    folder = store / bundle_id
    if folder.is_dir():
        shutil.rmtree(folder)
    for extra in (key_file(folder), folder.with_name(folder.name + ".tar.gz"),
                  folder.with_name(folder.name + ".tar.gz.p7m")):
        if extra.is_file():
            extra.unlink()
