"""deploy/trust-ca.sh: an organisation's own CAs trusted system-wide, by hand or as the
fleet's (the manager's /etc/vmbackup/trusted-ca/, carried in the signed updates)."""

import os
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
TRUST = REPO / "deploy/trust-ca.sh"


def openssl(*args, cwd):
    subprocess.run(["openssl", *args], cwd=cwd, check=True, capture_output=True)


@pytest.fixture(scope="module")
def chain(tmp_path_factory):
    """A root CA, an intermediate under it and a server certificate under that."""
    d = tmp_path_factory.mktemp("pki")
    (d / "ca.ext").write_text("basicConstraints=critical,CA:TRUE\nkeyUsage=critical,keyCertSign,cRLSign\n")
    (d / "leaf.ext").write_text("basicConstraints=critical,CA:FALSE\nsubjectAltName=DNS:zabbix.example\n")
    openssl("req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes", "-keyout", "root.key",
            "-out", "root.pem", "-days", "30", "-subj", "/O=Example/CN=Example Root CA",
            "-addext", "basicConstraints=critical,CA:TRUE", cwd=d)
    for name, issuer, ext, cn in (("inter", "root", "ca.ext", "Example Intermediate CA"),
                                  ("leaf", "inter", "leaf.ext", "zabbix.example")):
        openssl("req", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes", "-keyout", f"{name}.key",
                "-out", f"{name}.csr", "-subj", f"/O=Example/CN={cn}", cwd=d)
        openssl("x509", "-req", "-in", f"{name}.csr", "-CA", f"{issuer}.pem", "-CAkey", f"{issuer}.key",
                "-CAcreateserial", "-out", f"{name}.pem", "-days", "30", "-extfile", ext, cwd=d)
    full = d / "full_chain.pem"
    full.write_text((d / "leaf.pem").read_text() + (d / "inter.pem").read_text() + (d / "root.pem").read_text())
    return d


def trust(tmp_path, *args):
    anchors = tmp_path / "anchors"
    anchors.mkdir(exist_ok=True)
    env = dict(os.environ, TRUST_ANCHORS=str(anchors), TRUST_REFRESH=f"touch {tmp_path}/refreshed")
    return subprocess.run(["bash", str(TRUST), *args], capture_output=True, text=True, env=env), anchors


def test_a_chain_file_gives_its_cas_and_leaves_the_server_certificate_out(chain, tmp_path):
    done, anchors = trust(tmp_path, str(chain / "full_chain.pem"))
    assert done.returncode == 0, done.stderr
    names = sorted(p.name for p in anchors.iterdir())
    assert len(names) == 2 and names[0].startswith("bootfact-example-intermediate-ca-")
    assert names[1].startswith("bootfact-example-root-ca-")
    assert "left out (not a CA): CN=zabbix.example" in done.stdout and "SHA256 " in done.stdout
    assert (tmp_path / "refreshed").exists()
    # What is trusted verifies the server's certificate, as the system would.
    bundle = tmp_path / "bundle.pem"
    bundle.write_text("".join((anchors / n).read_text() for n in names))
    assert subprocess.run(["openssl", "verify", "-CAfile", str(bundle), str(chain / "leaf.pem")],
                          capture_output=True).returncode == 0


def test_plan_changes_nothing_and_a_private_key_is_refused(chain, tmp_path):
    done, anchors = trust(tmp_path, "--plan", str(chain / "root.pem"))
    assert done.returncode == 0 and "plan: 1 CA certificate(s)" in done.stdout and not list(anchors.iterdir())
    with_key = tmp_path / "with-key.pem"
    with_key.write_text((chain / "root.pem").read_text() + (chain / "root.key").read_text())
    done, anchors = trust(tmp_path, str(with_key))
    assert done.returncode != 0 and "private key: refused" in done.stderr and not list(anchors.iterdir())
    done, _ = trust(tmp_path, str(chain / "leaf.pem"))
    assert done.returncode != 0 and "no CA certificate to add" in done.stderr


def test_list_and_remove_touch_only_bootfacts_own(chain, tmp_path):
    trust(tmp_path, str(chain / "root.pem"))
    done, anchors = trust(tmp_path, "--list")
    (anchors / "someone-elses.crt").write_text("x")
    name = done.stdout.split()[0]
    assert name.startswith("bootfact-example-root-ca-") and "Example Root CA" in done.stdout
    assert trust(tmp_path, "--remove", "someone-elses.crt")[0].returncode == 2
    assert trust(tmp_path, "--remove", "../etc/passwd")[0].returncode == 2
    assert trust(tmp_path, "--remove", name)[0].returncode == 0
    assert sorted(p.name for p in anchors.iterdir()) == ["someone-elses.crt"]


def test_sync_makes_the_fleets_cas_exactly_the_given_ones_and_leaves_hand_added_ones(chain, tmp_path):
    fleet = tmp_path / "trusted-ca"
    fleet.mkdir()
    (fleet / "org.pem").write_text((chain / "inter.pem").read_text() + (chain / "root.pem").read_text())
    trust(tmp_path, str(chain / "root.pem"))                      # by hand: bootfact-example-root-ca-*
    done, anchors = trust(tmp_path, "--sync", str(fleet))
    assert done.returncode == 0, done.stderr
    fleet_names = sorted(p.name for p in anchors.iterdir() if p.name.startswith("bootfact-fleet-"))
    assert len(fleet_names) == 2 and "fleet CAs: 2 trusted" in done.stdout
    (tmp_path / "refreshed").unlink()
    again, _ = trust(tmp_path, "--sync", str(fleet))
    assert "trusted:" not in again.stdout and not (tmp_path / "refreshed").exists(), "unchanged: no refresh"
    (fleet / "org.pem").write_text((chain / "root.pem").read_text())
    trust(tmp_path, "--sync", str(fleet))
    assert len([p for p in anchors.iterdir() if p.name.startswith("bootfact-fleet-")]) == 1
    (fleet / "org.pem").unlink()
    trust(tmp_path, "--sync", str(fleet))
    left = sorted(p.name for p in anchors.iterdir())
    assert len(left) == 1 and left[0].startswith("bootfact-example-root-ca-"), "the hand-added CA stays"


def test_a_hand_added_ca_called_fleet_is_not_taken_for_the_fleets(tmp_path):
    """2026-12-04 review: CN=Fleet Root CA was named bootfact-fleet-root-ca-*, and the next
    --sync removed it as a fleet CA no longer distributed."""
    openssl("req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes", "-keyout", "f.key",
            "-out", "fleet.pem", "-days", "30", "-subj", "/CN=Fleet Root CA",
            "-addext", "basicConstraints=critical,CA:TRUE", cwd=tmp_path)
    done, anchors = trust(tmp_path, str(tmp_path / "fleet.pem"))
    assert done.returncode == 0, done.stderr
    [name] = [p.name for p in anchors.iterdir()]
    assert name.startswith("bootfact-ca-fleet-root-ca-"), name
    fleet = tmp_path / "trusted-ca"
    fleet.mkdir()
    trust(tmp_path, "--sync", str(fleet))
    assert [p.name for p in anchors.iterdir()] == [name], "the hand-added CA stays"


# -- wired into every install and update ------------------------------------------

CHANGED = ["deploy/trust-ca.sh", "deploy/source.sh", "deploy/install.sh", "deploy/agent/vmbackup-agent-init",
           "deploy/agent/agent-update-install.sh", "deploy/agent/build-agent-update.sh",
           "deploy/restore-workstation/install-desk.sh", "deploy/restore-workstation/desk-update-install.sh",
           "deploy/restore-workstation/build-desk-update.sh", "deploy/kvm/bootfact-kvm-install.sh",
           "deploy/kvm/manager-firstboot.sh", "deploy/kvm/agent-firstboot.sh", "deploy/kvm/desk-firstboot.sh",
           "deploy/container/manager-start.sh", "deploy/container/desk-setup.sh",
           "deploy/docker/desk-remote-install.sh", "deploy/docker/build-desk-remote-bundle.sh"]


@pytest.mark.parametrize("script", CHANGED)
def test_each_script_parses(script):
    done = subprocess.run(["bash", "-n", str(REPO / script)], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr


def test_a_bundle_carries_the_fleets_cas_and_never_a_private_key(chain, tmp_path):
    fleet = tmp_path / "manager-trusted-ca"
    fleet.mkdir()
    (fleet / "org.pem").write_text((chain / "root.pem").read_text())
    (fleet / "oops.pem").write_text((chain / "root.pem").read_text() + (chain / "root.key").read_text())
    (fleet / "notes.txt").write_text("not a certificate file")
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    done = subprocess.run(["bash", "-c", f'. "{REPO}/deploy/source.sh"; fleet_ca_into "{bundle}"'],
                          env=dict(os.environ, FLEET_CA_DIR=str(fleet)), capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    assert sorted(p.name for p in (bundle / "trusted-ca").iterdir()) == ["org.pem"]
    assert "oops.pem holds a private key: not sent" in done.stderr
    # None given: the folder is still there, so the fleet's are taken off.
    empty = tmp_path / "empty"
    empty.mkdir()
    subprocess.run(["bash", "-c", f'. "{REPO}/deploy/source.sh"; fleet_ca_into "{empty}"'],
                   env=dict(os.environ, FLEET_CA_DIR=str(tmp_path / "none")), check=True)
    assert (empty / "trusted-ca").is_dir() and not list((empty / "trusted-ca").iterdir())


def read(path):
    return (REPO / path).read_text()


def test_every_update_bundle_carries_the_fleets_cas_and_its_install_syncs_them():
    for builder in ("deploy/agent/build-agent-update.sh", "deploy/restore-workstation/build-desk-update.sh",
                    "deploy/docker/build-desk-remote-bundle.sh"):
        text = read(builder)
        assert text.index('fleet_ca_into "$B"') < text.index("SHA256SUMS)"), f"{builder}: signed with the rest"
    assert "deploy/trust-ca.sh)" in read("deploy/agent/build-agent-update.sh")
    assert "deploy/trust-ca.sh" in read("deploy/restore-workstation/build-desk-update.sh")
    assert "bootfact-trust-ca --sync trusted-ca" in read("deploy/agent/agent-update-install.sh")
    desk = read("deploy/restore-workstation/desk-update-install.sh")
    assert desk.index('trust-ca.sh" --sync "$HERE/trusted-ca"') < desk.index('bash "$HERE/deploy/restore-workstation/install-desk.sh"')
    assert '"$DIR/desk/trusted-ca"' in read("deploy/docker/desk-remote-install.sh")


def test_the_installers_take_ca_files_and_the_containers_trust_theirs_at_every_start():
    assert '--ca-file) CA_FILES+=' in read("deploy/install.sh")
    assert 'trust-ca.sh" --sync "${CONFIG_DIR}/trusted-ca"' in read("deploy/install.sh")
    assert '--ca-file) CA_FILES+=' in read("deploy/agent/vmbackup-agent-init")
    install_desk = read("deploy/restore-workstation/install-desk.sh")
    assert '--ca-file) CA_FILES+=' in install_desk
    # Not kept with the desk's saved options: the file is gone by the next update.
    assert '${!i} == --source || ${!i} == --ca-file' in install_desk
    assert 'trust-ca.sh" --sync "$CONF/trusted-ca"' in read("deploy/container/manager-start.sh")
    assert 'trust-ca.sh --sync "$CONF/trusted-ca"' in read("deploy/container/desk-setup.sh")
    kvm = read("deploy/kvm/bootfact-kvm-install.sh")
    assert "--ca-file) CA_FILE=" in kvm and 'holds a private key: pass the CA certificates alone' in kvm
    assert '"$seed/trusted-ca.pem"' in kvm
    assert "/etc/vmbackup/trusted-ca/organisation.pem" in read("deploy/kvm/manager-firstboot.sh")
    assert 'trust-ca.sh" "$SEED/trusted-ca.pem"' in read("deploy/kvm/agent-firstboot.sh")
    assert '(--ca-file "$SEED/trusted-ca.pem")' in read("deploy/kvm/desk-firstboot.sh")


def test_the_rocky_agent_template_installs_the_openssl_command():
    # A minimal Rocky has only openssl-libs: ACME-WINPC's first CA sync failed for it (2026-11-03).
    template = read("deploy/agent/build-agent-template.sh")
    assert "python3.12 rsync dnf-utils openssl" in template
    assert "dnf install openssl, or apt-get install openssl" in read("deploy/trust-ca.sh")
