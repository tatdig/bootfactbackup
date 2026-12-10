"""What the code says about NFS versions, and why it says it.

The version on a repository mount is not a preference, but it is also not the
fault this estate first thought it was: `vers=4.1` failed every `qemu-img convert`
on 2026-09-24 while `vers=4.2` succeeded cold, and that was read as 4.1 being
broken — until the NAS showed **two agents presenting one NFSv4 identity** and the
server evicting one for the other, a fault 4.2 saw once too. What 4.1 and 3 really
cost is deterministic: no SEEK_DATA/SEEK_HOLE before 4.2, so a digest walks the
apparent size instead of the data. These tests pin the corrected table, the note
that keeps the wrong conclusion from being drawn again, and the check that would
have prevented the fault.
"""

from __future__ import annotations

from pathlib import Path

from vmbackup import nfs

AGENT_DIR = Path(__file__).resolve().parent.parent.parent / "deploy" / "agent"


def test_the_version_is_read_out_of_the_option_string():
    """One parser serves both `mount -o` and the options field of /proc/mounts."""
    assert nfs.version_in_options("rw,nolock,vers=4.1") == "4.1"
    assert nfs.version_in_options("vers=4.2,hard,timeo=600") == "4.2"
    assert nfs.version_in_options("vers=3") == "3"
    assert nfs.version_in_options("rw,nolock") == ""
    assert nfs.version_in_options("") == ""


def test_the_recommended_version_carries_no_caution():
    """The point of the check is to be silent on the version measured working."""
    assert nfs.caution_for(nfs.RECOMMENDED_VERSION) == ""
    assert nfs.caution_for_options("rw,nolock,vers=4.2") == ""
    assert nfs.caution_for("") == ""
    assert nfs.caution_for("9.9") == "", "an unmeasured version is not a fault"


def test_the_versions_below_42_are_cautioned_for_sparse_reads_not_for_failing():
    """4.1 and 3 pay the apparent size; neither is called a read fault.

    The distinction is the whole correction: blaming the version is what left the
    identity collision in place, because 4.1 was "avoided" instead of fixed.
    """
    assert set(nfs.NO_SPARSE_VERSIONS) == {"3", "4.1"}

    for version in ("3", "4.1"):
        text = nfs.caution_for(version)
        assert "SEEK" in text and "4.2" in text, version
        assert "fault" not in text.lower() or "not this version" in text, version
        assert "EIO" not in text or "not this version" in text, version


def test_the_identity_note_records_what_the_fault_actually_was():
    """The wrong conclusion is preserved only as the mistake not to repeat."""
    note = nfs.IDENTITY_NOTE
    assert "nfs4_unique_id" in note and "vmbackup-agent" in note
    assert "4.2 failed" in note, "4.2 saw the same fault, so no version is guilty"
    assert "nas01.lab" in note


def test_every_version_that_is_not_recommended_has_a_real_reason():
    """A table entry with no sentence would warn about nothing."""
    for version, reason in nfs.NO_SPARSE_VERSIONS.items():
        assert version != nfs.RECOMMENDED_VERSION
        assert len(reason) > 40, version
        assert nfs.caution_for(version) == reason


def test_a_shared_identity_is_warned_about_and_a_distinct_one_is_not():
    """What was measured: `vmbackup-agent` with an empty id on two hosts."""
    shared = nfs.identity_caution("vmbackup-agent", "")
    assert "nfs4_unique_id" in shared and "evict" in shared
    assert "no hostname" in nfs.identity_caution("", ""), (
        "a host that cannot even be named is warned about too"
    )

    for hostname in ("vmbackup-agent-acme-desk", "vmbackup-agent-acme-pve"):
        assert nfs.identity_caution(hostname, "") == "", hostname
    assert nfs.identity_caution("vmbackup-agent", "vmbackup-agent-acme-desk") == "", (
        "a unique id makes the owner string distinct even on the shared hostname"
    )
    assert nfs.identity_caution("localhost", "") != ""


def test_the_identity_check_cannot_apply_to_a_v3_mount():
    """NFSv3 has no owner string, so warning about one there would be noise."""
    assert nfs.identity_caution_for_options(
        "rw,nolock,vers=3", hostname="vmbackup-agent", unique_id=""
    ) == ""
    assert nfs.identity_caution_for_options(
        "rw,nolock,vers=4.1", hostname="vmbackup-agent", unique_id=""
    ) != ""
    assert nfs.identity_caution_for_options(
        "rw,nolock", hostname="vmbackup-agent", unique_id=""
    ) != "", "an unspecified version may be 4.x, so it is still a v4 identity"
    assert nfs.identity_caution_for_options(
        "rw,nolock,vers=4.2", hostname="vmbackup-agent-acme-desk", unique_id=""
    ) == ""


def test_the_local_identity_is_read_from_the_kernel_or_the_declaration(tmp_path):
    """The check must work before the first mount, not only after it."""
    param = tmp_path / "param"
    conf = tmp_path / "nfs-unique-id.conf"

    param.write_text("from-kernel\n", encoding="utf-8")
    conf.write_text("options nfs nfs4_unique_id=from-conf\n", encoding="utf-8")
    assert nfs.local_identity(param=param, conf=conf, hostname="h") == (
        "h", "from-kernel"
    )

    param.write_text("\n", encoding="utf-8")
    assert nfs.local_identity(param=param, conf=conf, hostname="h") == (
        "h", "from-conf"
    )

    conf.write_text("# nothing here\n", encoding="utf-8")
    assert nfs.local_identity(param=param, conf=conf, hostname="h") == ("h", "")

    # A missing kernel parameter file and no declaration is the measured
    # configuration, not a crash.
    assert nfs.local_identity(
        param=tmp_path / "absent", conf=tmp_path / "absent", hostname="h"
    ) == ("h", "")


def test_the_agent_installer_warns_before_it_writes_the_fstab_line():
    """The installer is where the bad version was actually set, so it must speak."""
    text = (AGENT_DIR / "vmbackup-agent-init").read_text(encoding="utf-8")

    assert "3|4.1)" in text, "the installer must catch both measured versions"
    assert "docs/NFS.md" in text, "and point at the document with the evidence"
    # The default stays the version measured working.
    assert 'NFS_VERSION="4.2"' in text


def test_the_agent_installer_gives_each_agent_its_own_nfs_identity():
    """Two agents with one hostname made the server evict them in turn.

    Measured on nas01.lab 2026-09-24: both sites' agents were named
    `vmbackup-agent` with an empty `nfs4_unique_id`, the server logged ~240
    `rpc.mountd` attach/detach events an hour with only one client ever
    registered, ACME-DESK lost locks every ~61 s, and `qemu-img convert` failed
    with EIO. The installer must write a distinct NFSv4 identity and say so when
    the hostname is the shared one.
    """
    text = (AGENT_DIR / "vmbackup-agent-init").read_text(encoding="utf-8")

    assert "nfs4_unique_id=" in text
    assert "/etc/modprobe.d/nfs-unique-id.conf" in text
    assert 'vmbackup-agent-$(echo "$SITE"' in text, "the hostname default is per site"
    assert 'HOSTNAME_NEW" == "vmbackup-agent"' in text, (
        "an agent left with the shared hostname must be warned about"
    )


def test_agent_setup_stops_when_the_repository_is_not_on_a_writable_mounted_share(tmp_path):
    """It warned and went on: a share that did not mount left the repository folder to be
    made on the agent's own disk, under the empty mount point (KB-135, 2026-10-27)."""
    import subprocess

    text = (AGENT_DIR / "vmbackup-agent-init").read_text(encoding="utf-8")
    assert "it will mount at boot" not in text
    mount_step = text[text.index('elif mount_said=$(mount "$NAS_MOUNT" 2>&1); then'):text.index("fi  # the NFS share")]
    assert "die " in mount_step and "warn " not in mount_step
    block = text[text.index("repo_mount=${LOCAL:-$NAS_MOUNT}"):text.index('log "repository $ROOT_PATH is on $repo_mount and writable"')]
    share = tmp_path / "share"
    share.mkdir()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    stub = bin_dir / "mountpoint"

    def run(root, mounted=True):
        stub.write_text(f"#!/bin/sh\nexit {0 if mounted else 1}\n")
        stub.chmod(0o755)
        script = ('die() { echo "DIE: $*"; exit 1; }\nLOCAL=""\n'
                  f'NAS_MOUNT="{share}"\nROOT_PATH="{root}"\n' + block + '\necho FINE\n')
        return subprocess.run(["bash", "-c", script], capture_output=True, text=True,
                              env={"PATH": f"{bin_dir}:/usr/bin:/bin"}).stdout

    assert "FINE" in run(share / "vmbackup") and (share / "vmbackup").is_dir()
    assert not list((share / "vmbackup").iterdir()), "the probe is removed"
    said = run(tmp_path / "elsewhere" / "vmbackup")
    assert "is not on the repository's mount" in said and not (tmp_path / "elsewhere").exists()
    said = run(share / "vmbackup", mounted=False)
    assert "is not mounted" in said
    (share / "blocked").write_text("a file where the folder should go")
    said = run(share / "blocked" / "vmbackup")
    assert "could not create" in said
