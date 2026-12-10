"""A machine's network, name resolution, mounts and firewall (vmbackup.hostfacts,
support's G2, 2026-11-03): the facts a bundle had to infer, as each agent reports them."""

from __future__ import annotations

import json
from pathlib import Path

from vmbackup import hostfacts, hosthealth


def a_link(net: Path, name: str, **values) -> None:
    (net / name / "statistics").mkdir(parents=True)
    for key, value in values.items():
        (net / name / key).write_text(f"{value}\n")
    for counter in hostfacts.LINK_COUNTERS:
        (net / name / "statistics" / counter).write_text("7\n" if counter == "rx_crc_errors" else "0\n")


def test_links_carry_mtu_speed_and_the_error_counters_and_never_the_loopback(tmp_path):
    net = tmp_path / "net"
    a_link(net, "eth0", operstate="up", mtu=9000, speed=10000, duplex="full", carrier_changes=4)
    a_link(net, "eth1", operstate="down", mtu=1500, speed=-1)
    a_link(net, "lo", operstate="unknown", mtu=65536)
    found = hostfacts.links(net)
    assert [link["name"] for link in found] == ["eth0", "eth1"]
    assert found[0]["mtu"] == 9000 and found[0]["speed_mbps"] == 10000 and found[0]["carrier_changes"] == 4
    assert found[0]["counters"]["rx_crc_errors"] == 7
    assert found[1]["speed_mbps"] is None and found[1]["duplex"] is None, "a link that is down has no speed"


def test_dns_reads_resolv_conf_and_behind_the_stub_what_resolved_forwards_to(tmp_path, monkeypatch):
    resolv = tmp_path / "resolv.conf"
    resolv.write_text("# generated\nnameserver 198.51.100.58\nnameserver 192.0.2.1\nsearch lab lab.local\n"
                      "options timeout:2\n")
    assert hostfacts.dns(resolv) == {"nameservers": ["198.51.100.58", "192.0.2.1"],
                                     "search": ["lab", "lab.local"], "options": ["timeout:2"]}
    resolv.write_text("nameserver 127.0.0.53\nsearch lab\n")
    monkeypatch.setattr(hostfacts, "_run", lambda argv, timeout=10: "Global:\nLink 2 (eth0): 198.51.100.58\n")
    assert hostfacts.dns(resolv)["resolved"] == ["Global:", "Link 2 (eth0): 198.51.100.58"]
    assert "problem" in hostfacts.dns(tmp_path / "none")


def test_mounts_and_the_names_of_their_servers(tmp_path, monkeypatch):
    listing = {"filesystems": [
        {"target": str(tmp_path), "source": "/dev/sda1", "fstype": "xfs", "options": "rw"},
        {"target": "/mnt/repo", "source": "nas.example.invalid:/export/repo", "fstype": "nfs4",
         "options": "rw,soft,timeo=100"},
        {"target": "/mnt/byip", "source": "10.0.0.5:/export", "fstype": "nfs4", "options": "rw"},
        {"target": "/mnt/smb", "source": "//filer.example.invalid/share", "fstype": "cifs", "options": "rw"}]}
    monkeypatch.setattr(hostfacts, "_run", lambda argv, timeout=10: json.dumps(listing))
    found = hostfacts.mounts()
    assert found[0]["inodes"] > 0 and "inodes_free" in found[0]
    assert "inodes" not in found[1], "a share that is not mounted here has no inodes to read"
    assert found[1]["options"] == "rw,soft,timeo=100"

    def resolve(name, port):
        if name == "nas.example.invalid":
            return [(2, 1, 6, "", ("10.0.0.9", 0))]
        raise OSError("[Errno -2] Name or service not known")

    monkeypatch.setattr(hostfacts.socket, "getaddrinfo", resolve)
    assert hostfacts.peers(found) == {"filer.example.invalid": "unresolved: [Errno -2] Name or service not known",
                                      "nas.example.invalid": ["10.0.0.9"]}, "an address needs no resolving"


def test_the_firewall_is_summed_up_by_chain_with_a_digest_of_the_whole(monkeypatch):
    ruleset = {"nftables": [
        {"metainfo": {"version": "1.0.9"}},
        {"chain": {"family": "inet", "table": "firewalld", "name": "filter_INPUT", "hook": "input",
                   "policy": "accept"}},
        {"chain": {"family": "inet", "table": "firewalld", "name": "filter_IN_public"}},
        {"rule": {"family": "inet", "table": "firewalld", "chain": "filter_INPUT"}},
        {"rule": {"family": "inet", "table": "firewalld", "chain": "filter_INPUT"}},
        {"rule": {"family": "inet", "table": "firewalld", "chain": "filter_IN_public"}}]}
    monkeypatch.setattr(hostfacts, "_run", lambda argv, timeout=10: json.dumps(ruleset))
    found = hostfacts.firewall()
    assert found["chains"] == 2 and found["rules"] == 3 and len(found["digest"]) == 16
    assert found["hooked"] == [{"chain": "inet firewalld filter_INPUT", "hook": "input", "policy": "accept",
                                "rules": 2}]
    monkeypatch.setattr(hostfacts, "_run", lambda argv, timeout=10: None)
    assert "problem" in hostfacts.firewall()


def test_sockets_and_the_clock(tmp_path, monkeypatch):
    (tmp_path / "net").mkdir()
    (tmp_path / "net" / "sockstat").write_text("sockets: used 797\nTCP: inuse 20 orphan 0 tw 1 alloc 29 mem 0\n")
    assert hostfacts.sockets(tmp_path) == {"sockets": {"used": 797},
                                           "TCP": {"inuse": 20, "orphan": 0, "tw": 1, "alloc": 29, "mem": 0}}
    (tmp_path / "stat").write_text("cpu 1 2 3\nbtime 1793700000\n")
    answers = {"timedatectl": "America/New_York\n",
               "chronyc": "C0A86501,198.51.100.1,3,1793792000.1,-0.000012345,0.0,0.0,1.0\n"}
    monkeypatch.setattr(hostfacts, "_run", lambda argv, timeout=10: answers.get(argv[0]))
    found = hostfacts.clock(tmp_path)
    assert found["timezone"] == "America/New_York" and found["chrony_offset_seconds"] == -0.000012345
    assert found["clock_offset_seconds"] == -0.000012345
    assert found["boot_utc"] == "2026-11-03T10:00:00Z"


def test_collect_never_raises_and_says_what_it_could_not_read(monkeypatch):
    def broken():
        raise RuntimeError("ip: boom")

    monkeypatch.setattr(hostfacts, "routes", broken)
    found = hostfacts.collect()
    assert found["routes"] == {"problem": "could not be read: ip: boom"}
    assert {"links", "addresses", "dns", "mounts", "sockets", "firewall", "clock", "peers"} <= set(found)
    assert len(json.dumps(found)) < 64 * 1024, "a report stays small"


def test_the_report_carries_the_facts_in_its_host_section():
    assert set(hosthealth.collect()["facts"]) >= {"version", "links", "dns", "mounts", "firewall"}


def test_a_deleted_file_still_held_open_is_listed_once_with_its_size(tmp_path):
    """lsof +L1: deleted, and df did not move (support's G4)."""
    path = tmp_path / "held.raw"
    path.write_bytes(b"x" * 12345)

    def mine():
        return [f for f in hostfacts.deleted_open(largest=10**6)["largest"] if f["path"] == str(path)]

    with open(path, "rb"), open(path, "rb"):  # held twice: one file
        path.unlink()
        held = mine()
    assert len(held) == 1 and held[0]["bytes"] == 12345 and held[0]["process"]
    assert mine() == [], "closed: its space is back"


def test_without_chrony_the_offset_is_systemd_timesyncds():
    """Ubuntu's agents run systemd-timesyncd: chrony's offset was None on four of six (2026-11-03)."""
    status = ("       Server: 192.0.2.1 (192.0.2.1)\n Poll interval: 34min 8s (min: 32s; max 34min 8s)\n"
              "         Leap: normal\n       Offset: -1.234ms\n        Delay: 512us\n")
    assert hostfacts._timesyncd_offset(status) == -0.001234
    assert hostfacts._timesyncd_offset("  Offset: +87us\n") == 8.7e-05
    assert hostfacts._timesyncd_offset(None) is None and hostfacts._timesyncd_offset("no offset yet") is None
