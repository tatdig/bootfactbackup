"""The VMs an agent's hypervisor holds, listed by the agent for its report.

The manager offers this list when a schedule names the agent, instead of its own
vSphere inventory. Each listing goes through the connection that agent already
uses; fakes stand in for vCenter, Proxmox and WinRM here, and the shape they
answer with is the shape the real ones do.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from vmbackup import inventory
from vmbackup.health import site_inventory as parse_inventory


def creds(tmp_path: Path) -> str:
    path = tmp_path / "creds"
    path.write_text("username=u\npassword=p\n")
    return str(path)


def a_vm(name, moid, power="poweredOn", template=False):
    return SimpleNamespace(name=name, _moId=moid,
                           runtime=SimpleNamespace(powerState=power),
                           config=SimpleNamespace(template=template))


class FakeSession:
    def __init__(self, vms):
        self.vms, self.connected, self.closed = vms, False, False

    def connect(self):
        self.connected = True

    def vm_objects(self):
        return self.vms

    def disconnect(self):
        self.closed = True


def test_vmware_lists_its_vcenter_without_templates_or_cluster_service_vms(tmp_path):
    pytest.importorskip("vmbackup.inventoryplugins")  # not in a build without vSphere, Proxmox or Hyper-V
    session = FakeSession([
        a_vm("mail01.lab_", "vm-1"), a_vm("jupyter01.lab_", "vm-2", "poweredOff"),
        a_vm("vCLS-9dd6d0da", "vm-3"), a_vm("RockyLinux_9_VMTMPL", "vm-4", template=True),
    ])
    seen = {}

    def factory(host, port, user, password, thumbprint, datacenter):
        seen.update(host=host, user=user, thumbprint=thumbprint)
        return session

    site = {"vmware": {"api": "198.51.100.77", "creds": creds(tmp_path), "thumbprint": "AA"}}
    result = inventory.site_inventory("vmware", site, session_factory=factory)

    assert result["error"] == ""
    assert [vm["name"] for vm in result["vms"]] == ["jupyter01.lab_", "mail01.lab_"]
    assert result["vms"][0] == {"name": "jupyter01.lab_", "id": "vm-2", "power_state": "poweredOff"}
    assert seen == {"host": "198.51.100.77", "user": "u", "thumbprint": "AA"}
    assert session.closed


def test_kvm_lists_guests_by_vmid_without_templates(tmp_path):
    pytest.importorskip("vmbackup.inventoryplugins")  # not in a build without vSphere, Proxmox or Hyper-V
    class FakeApi:
        def __init__(self, url, user, password, fingerprint=""):
            self.fingerprint = fingerprint

        def authenticate(self):
            pass

        def get(self, path):
            assert path == "/nodes/pve/qemu"
            return [{"vmid": 10000, "name": "rocky-pve", "status": "running"},
                    {"vmid": 9000, "name": "template", "status": "stopped", "template": 1}]

    site = {"pve": {"creds": creds(tmp_path), "node": "pve", "fingerprint": "a7"}}
    result = inventory.site_inventory("kvm", site, api_factory=FakeApi)

    assert result["vms"] == [{"name": "rocky-pve", "id": "10000", "power_state": "running",
                              "snapshots": None}], "the fake answers only the listing: unknown, not none"


def test_hyperv_lists_the_host_over_winrm(tmp_path):
    pytest.importorskip("vmbackup.inventoryplugins")  # not in a build without vSphere, Proxmox or Hyper-V
    class Answer:
        status_code = 0
        std_err = b""
        std_out = json.dumps([{"Name": "linux-hv01", "Id": "6f1e", "State": "Off"}]).encode()

    class FakeWinrm:
        def __init__(self):
            self.script = ""

        def run_ps(self, script):
            self.script = script
            return Answer()

    session = FakeWinrm()
    site = {"hyperv": {"host": "203.0.113.2", "creds": creds(tmp_path)}}
    result = inventory.site_inventory("hyperv", site,
                                      session_factory=lambda *args: session)

    assert result["vms"] == [{"name": "linux-hv01", "id": "6f1e", "power_state": "Off", "snapshots": []}]
    assert "Get-VM" in session.script


def test_a_listing_that_fails_says_why_and_is_not_an_empty_hypervisor(tmp_path):
    pytest.importorskip("vmbackup.inventoryplugins")  # not in a build without vSphere, Proxmox or Hyper-V
    class Refused:
        status_code = 1
        std_out = b""
        std_err = (b"The operation on computer 'ACME-DESK' failed: Illegal operation "
                   b"attempted on a registry key that has been marked for deletion.\r\n")

    site = {"hyperv": {"creds": creds(tmp_path)}}
    result = inventory.site_inventory(
        "hyperv", site, session_factory=lambda *args: SimpleNamespace(run_ps=lambda s: Refused()))

    assert result["vms"] == [] and result["count"] == 0
    assert "registry key that has been marked for deletion" in result["error"]
    assert "no vmware.api" in inventory.site_inventory("vmware", {})["error"]
    assert "no inventory listing" in inventory.site_inventory("xen", {})["error"]


def test_the_manager_reads_the_inventory_and_tells_absent_from_empty():
    report = {"inventory": {"vms": [{"name": "a", "id": "vm-1", "power_state": "on"}, "junk"],
                            "error": "", "listed_utc": "2026-10-03T15:00:00Z"}}
    parsed = parse_inventory(json.dumps(report))
    assert parsed == {"vms": [{"name": "a", "id": "vm-1", "power_state": "on"}],
                      "error": "", "listed_utc": "2026-10-03T15:00:00Z"}
    assert parse_inventory(json.dumps({"vms": 0})) is None      # an older agent
    assert parse_inventory("") is None


def test_the_intake_puts_the_inventory_in_the_report():
    text = (Path(__file__).resolve().parent.parent.parent / "deploy" / "agent"
            / "site-intake.py").read_text(encoding="utf-8")
    assert '"inventory": (site_inventory(hypervisor, declaration)' in text
    assert "--no-inventory" in text


# ---------------------------------------------------------------------------
# docker (container agent, phase 1)
# ---------------------------------------------------------------------------


def a_container(cid, name, *, project=None, service="", image="gitea/gitea:1.22",
                state="running", health="", mounts=(), labels=None):
    all_labels = dict(labels or {})
    if project:
        all_labels.update({
            "com.docker.compose.project": project,
            "com.docker.compose.project.working_dir": f"/srv/{project}",
            "com.docker.compose.project.config_files": f"/srv/{project}/compose.yaml",
            "com.docker.compose.service": service,
        })
    return {
        "Id": cid, "Name": "/" + name, "Image": "sha256:" + cid * 4,
        "Config": {"Image": image, "Labels": all_labels},
        "State": {"Status": state, **({"Health": {"Status": health}} if health else {})},
        "HostConfig": {"RestartPolicy": {"Name": "unless-stopped"}},
        "Mounts": list(mounts),
    }


def fake_docker(containers, volumes, sizes):
    calls = []

    def run(argv, **kwargs):
        calls.append(argv)
        if argv[:2] == ["docker", "ps"]:
            return SimpleNamespace(returncode=0, stdout="\n".join(c["Id"] for c in containers), stderr="")
        if argv[:2] == ["docker", "inspect"]:
            wanted = set(argv[2:])
            return SimpleNamespace(returncode=0, stdout=json.dumps(
                [c for c in containers if c["Id"] in wanted]), stderr="")
        if argv[:3] == ["docker", "volume", "inspect"]:
            return SimpleNamespace(returncode=0, stdout=json.dumps(
                [v for v in volumes if v["Name"] in argv[3:]]), stderr="")
        if argv[0] == "du":
            path = argv[-1]
            return SimpleNamespace(returncode=0 if path in sizes else 1,
                                   stdout=f"{sizes.get(path, 0)}\t{path}\n", stderr="")
        raise AssertionError(argv)

    run.calls = calls
    return run


def test_docker_lists_compose_projects_and_standalone_containers_with_their_data():
    data = {"Type": "volume", "Name": "gitea_data", "Destination": "/data", "RW": True}
    db = {"Type": "bind", "Source": "/srv/gitea/db", "Destination": "/var/lib/mysql", "RW": True}
    sock = {"Type": "bind", "Source": "/var/run/docker.sock", "Destination": "/var/run/docker.sock", "RW": False}
    containers = [
        a_container("a1", "gitea-server-1", project="gitea", service="server", mounts=[data, sock]),
        a_container("a2", "gitea-db-1", project="gitea", service="db", image="mariadb:11",
                    health="healthy", mounts=[db], labels={"vmbackup.dump": "mariadb-dump --all-databases"}),
        a_container("b1", "portainer", image="portainer/portainer-ce", state="exited", mounts=[data]),
    ]
    volumes = [{"Name": "gitea_data", "Mountpoint": "/var/lib/docker/volumes/gitea_data/_data"}]
    sizes = {"/var/lib/docker/volumes/gitea_data/_data": 4096, "/srv/gitea/db": 1048576}
    run = fake_docker(containers, volumes, sizes)

    result = inventory.site_inventory("docker", {}, run=run)

    assert result["error"] == "" and result["count"] == 2
    gitea, portainer = result["vms"]
    assert (gitea["name"], gitea["kind"], gitea["power_state"]) == ("gitea", "compose", "running")
    assert gitea["working_dir"] == "/srv/gitea" and gitea["config_files"] == ["/srv/gitea/compose.yaml"]
    assert [c["service"] for c in gitea["containers"]] == ["server", "db"]
    assert gitea["containers"][1]["health"] == "healthy"
    assert gitea["containers"][1]["labels"] == {"vmbackup.dump": "mariadb-dump --all-databases"}
    mounts = {m["source"]: m for m in gitea["mounts"]}
    assert mounts["gitea_data"]["bytes"] == 4096
    assert mounts["/srv/gitea/db"]["bytes"] == 1048576
    assert mounts["/var/run/docker.sock"]["plumbing"] and mounts["/var/run/docker.sock"]["bytes"] == -1
    assert (portainer["kind"], portainer["power_state"]) == ("container", "stopped")
    # The socket is never sized, and a shared volume is sized once.
    du_paths = [c[-1] for c in run.calls if c[0] == "du"]
    assert "/var/run/docker.sock" not in du_paths
    assert du_paths.count("/var/lib/docker/volumes/gitea_data/_data") == 1


def test_binds_of_the_host_itself_are_plumbing_and_never_sized():
    """A monitoring container binding / and Docker's storage must not archive the host."""
    binds = [{"Type": "bind", "Source": src, "Destination": dst, "RW": False}
             for src, dst in (("/", "/rootfs"), ("/var/lib/docker", "/var/lib/docker"),
                              ("/var/lib/docker/overlay2", "/overlay"), ("/run", "/var/run"),
                              ("/srv/app/data", "/data"), ("/var/lib/docker/volumes/app_data/_data", "/vol"),
                              ("/rootless", "/x"))]
    containers = [a_container("c1", "cadvisor", image="gcr.io/cadvisor/cadvisor", mounts=binds)]
    sizes = {"/srv/app/data": 10, "/var/lib/docker/volumes/app_data/_data": 20, "/rootless": 30}
    run = fake_docker(containers, [], sizes)
    result = inventory.site_inventory("docker", {}, run=run)
    mounts = {m["source"]: m for m in result["vms"][0]["mounts"]}
    for host_itself in ("/", "/var/lib/docker", "/var/lib/docker/overlay2", "/run"):
        assert mounts[host_itself]["plumbing"] and mounts[host_itself]["bytes"] == -1, host_itself
    for data in ("/srv/app/data", "/var/lib/docker/volumes/app_data/_data", "/rootless"):
        assert not mounts[data]["plumbing"], data
    du_paths = [c[-1] for c in run.calls if c[0] == "du"]
    assert "/" not in du_paths and "/var/lib/docker" not in du_paths


def test_docker_with_no_containers_is_an_empty_list_not_an_error():
    result = inventory.site_inventory("docker", {}, run=fake_docker([], [], {}))
    assert result == {**result, "vms": [], "count": 0, "error": ""}


def test_docker_not_reachable_is_reported():
    def run(argv, **kwargs):
        if argv[:2] == ["docker", "ps"]:
            return SimpleNamespace(returncode=0, stdout="x1", stderr="")
        return SimpleNamespace(returncode=1, stdout="",
                               stderr="Cannot connect to the Docker daemon at unix:///var/run/docker.sock")
    result = inventory.site_inventory("docker", {}, run=run)
    assert result["vms"] == [] and "Cannot connect to the Docker daemon" in result["error"]


def test_a_docker_daemon_that_cannot_be_asked_is_an_error_not_an_empty_host():
    def run(argv, **kwargs):
        return SimpleNamespace(returncode=1, stdout="",
                               stderr="permission denied while trying to connect to the Docker daemon socket")
    result = inventory.site_inventory("docker", {}, run=run)
    assert result["vms"] == [] and "permission denied" in result["error"]


def test_an_unnamed_volume_has_an_empty_source_not_none():
    anonymous = {"Type": "volume", "Destination": "/cache", "RW": True}
    containers = [a_container("c1", "app", mounts=[anonymous])]
    result = inventory.site_inventory("docker", {}, run=fake_docker(containers, [], {}))
    assert [m["source"] for m in result["vms"][0]["mounts"]] == [""]



def test_compose_v2_depends_on_is_recorded_and_v1_has_none():
    from vmbackup.inventory import _depends_on

    assert _depends_on("db:service_healthy:false,cache:service_started:true") == [
        {"service": "db", "condition": "service_healthy"},
        {"service": "cache", "condition": "service_started"}]
    assert _depends_on("") == [] and _depends_on("db") == [{"service": "db", "condition": "service_started"}]



# --- each hypervisor's own snapshots, for the digest (2026-10-21) --------------------


def test_proxmox_snapshots_leave_out_current(tmp_path):
    pytest.importorskip("vmbackup.inventoryplugins")  # not in a build without vSphere, Proxmox or Hyper-V
    class Api:
        def __init__(self, *a, **k):
            pass

        def authenticate(self):
            pass

        def get(self, path):
            if path.endswith("/snapshot"):
                return [{"name": "before-upgrade", "snaptime": 1790000000}, {"name": "current"}]
            return [{"vmid": 10000, "name": "rocky-pve", "status": "running"}]

    site = {"pve": {"creds": creds(tmp_path), "node": "pve"}}
    [vm] = inventory.site_inventory("kvm", site, api_factory=Api)["vms"]
    assert vm["snapshots"] == [{"name": "before-upgrade", "created_utc": "2026-09-21T14:13:20Z", "kind": "snapshot"}]


def test_libvirt_snapshots_carry_their_creation_time():
    class Virsh:
        def run(self, *args, check=True):
            return {"--all": "a1-test\n", "--state-running": "", "--state-paused": ""}[args[-1]]

        def try_run(self, *args):
            if args[0] == "snapshot-list":
                return True, "pre-patch\n"
            return True, "<domainsnapshot><creationTime>1790000000</creationTime></domainsnapshot>"

    [vm] = inventory.libvirt_vms({"libvirt": {}}, virsh=Virsh())
    assert vm["snapshots"] == [{"name": "pre-patch", "created_utc": "2026-09-21T14:13:20Z", "kind": "snapshot"}]


def test_hyperv_checkpoints_are_matched_to_their_vm(tmp_path):
    pytest.importorskip("vmbackup.inventoryplugins")  # not in a build without vSphere, Proxmox or Hyper-V
    class Answer:
        def __init__(self, data):
            self.status_code, self.std_err, self.std_out = 0, b"", json.dumps(data).encode()

    class Session:
        def run_ps(self, script):
            if "Get-VMSnapshot" in script:
                return Answer({"VMName": "linux-hv01", "Name": "linux-hv01 - (10/01/2026)",
                               "Created": "2026-10-01T12:00:00Z", "Type": "Recovery"})
            return Answer([{"Name": "linux-hv01", "Id": "6f1e", "State": "Off"},
                           {"Name": "Win10", "Id": "77aa", "State": "Running"}])

    site = {"hyperv": {"host": "h", "creds": creds(tmp_path)}}
    vms = {vm["name"]: vm for vm in inventory.site_inventory("hyperv", site, session_factory=lambda *a: Session())["vms"]}
    assert vms["linux-hv01"]["snapshots"] == [{"name": "linux-hv01 - (10/01/2026)",
                                               "created_utc": "2026-10-01T12:00:00Z", "kind": "recovery"}]
    assert vms["Win10"]["snapshots"] == []


def test_a_libvirt_domain_is_listed_by_its_uuid_which_survives_a_rename():
    """The id is what a capture records as vm_id, so a rename can be told
    from a new domain; one that cannot say its UUID keeps its name."""
    class Virsh:
        def run(self, *args, check=True):
            if args[0] == "domuuid":
                if args[1] == "broken":
                    raise RuntimeError("virsh failed")
                return "cf2b0c3a-35d7-47af-93ae-1e9259ea9702\n"
            return {"--all": "a1-test\nbroken\n", "--state-running": "", "--state-paused": ""}[args[-1]]

        def try_run(self, *args):
            return True, ""

    vms = {vm["name"]: vm["id"] for vm in inventory.libvirt_vms({"libvirt": {}}, virsh=Virsh())}
    assert vms == {"a1-test": "cf2b0c3a-35d7-47af-93ae-1e9259ea9702", "broken": "broken"}
