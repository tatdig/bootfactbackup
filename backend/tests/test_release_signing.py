"""A release proves it is ours, not only that it arrived whole (2026-10-31).

Found 2026-10-30: the only check of a downloaded release was its own SHA256SUMS,
which travels with it, so a changed release with its sums written again passed,
and the manager then signed it for every agent. A public release is now signed
(SHA256SUMS.sig, the release key); a manager installed from one pins the keys and
takes later releases only signed by them, checked from the release it already
has (deploy/verify-release.sh); and no file may be added beside the signed ones.
"""

from __future__ import annotations

import hashlib
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
COMMIT = "d" * 40
NAMESPACE = "bootfact-release"
PRINCIPAL = "release@bootfact.org"


def keypair(where: Path, name: str) -> Path:
    key = where / name
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", name, "-f", str(key)], check=True)
    return key


def signers_line(key: Path) -> str:
    kind, material = key.with_suffix(".pub").read_text().split()[:2]
    return f'{PRINCIPAL} namespaces="{NAMESPACE}" {kind} {material} {key.name}\n'


def make_release(where: Path, signers: list[Path], sign_with: Path | None) -> Path:
    tree = where / "bootfact"
    (tree / "deploy").mkdir(parents=True)
    (tree / "backend/vmbackup").mkdir(parents=True)
    for script in ("source.sh", "verify-release.sh"):
        shutil.copy2(REPO / "deploy" / script, tree / "deploy" / script)
    (tree / "deploy/upgrade-manager.sh").write_text("#!/bin/bash\necho the real upgrade\n")
    (tree / "backend/vmbackup/_build.py").write_text(f"COMMIT = '{COMMIT}'\n")
    (tree / "deploy/release-signers").write_text("".join(signers_line(k) for k in signers))
    resum(tree, sign_with)
    return tree


def resum(tree: Path, sign_with: Path | None) -> None:
    lines = [f"{hashlib.sha256(p.read_bytes()).hexdigest()}  ./{p.relative_to(tree)}"
             for p in sorted(tree.rglob("*")) if p.is_file() and p.name not in ("SHA256SUMS", "SHA256SUMS.sig")]
    (tree / "SHA256SUMS").write_text("\n".join(lines) + "\n")
    (tree / "SHA256SUMS.sig").unlink(missing_ok=True)
    if sign_with:
        subprocess.run(["ssh-keygen", "-q", "-Y", "sign", "-n", NAMESPACE, "-f", str(sign_with),
                        str(tree / "SHA256SUMS")], check=True)


def pin(where: Path, keys: list[Path]) -> Path:
    pinned = where / "release-signers"
    pinned.write_text("".join(signers_line(k) for k in keys))
    return pinned


def verify(installed: Path, new: Path, pinned: Path):
    return subprocess.run(["bash", str(installed / "deploy/verify-release.sh"), str(new)], capture_output=True,
                          text=True, env={"PATH": "/usr/bin:/bin", "RELEASE_SIGNERS": str(pinned)})


@pytest.fixture
def keys(tmp_path):
    keydir = tmp_path / "keys"
    keydir.mkdir()
    return {name: keypair(keydir, name) for name in ("release", "backup", "attacker", "next")}


@pytest.fixture
def installed(tmp_path, keys):
    """The release this manager runs, from which every new one is checked."""
    return make_release(tmp_path / "installed", [keys["release"], keys["backup"]], keys["release"])


def test_a_signed_release_is_taken_and_says_which_commit(tmp_path, keys, installed):
    pinned = pin(tmp_path, [keys["release"], keys["backup"]])
    new = make_release(tmp_path / "new", [keys["release"], keys["backup"]], keys["release"])
    done = verify(installed, new, pinned)
    assert done.returncode == 0, done.stderr
    assert f"is {COMMIT[:7]}: signed" in done.stdout and "Good" in done.stdout


def test_a_changed_release_with_its_sums_written_again_is_refused(tmp_path, keys, installed):
    """The finding itself: the sums agree, but nobody holding the key wrote them."""
    pinned = pin(tmp_path, [keys["release"]])
    new = make_release(tmp_path / "new", [keys["release"]], keys["release"])
    (new / "deploy/upgrade-manager.sh").write_text("#!/bin/bash\necho something else\n")
    old_sig = (new / "SHA256SUMS.sig").read_bytes()
    resum(new, None)
    (new / "SHA256SUMS.sig").write_bytes(old_sig)
    done = verify(installed, new, pinned)
    assert done.returncode != 0 and "REFUSED" in done.stderr and "not signed by a key" in done.stderr


def test_a_release_signed_by_another_key_that_names_itself_is_refused(tmp_path, keys, installed):
    """Its own list says the attacker's key is the project's; the pin says otherwise."""
    pinned = pin(tmp_path, [keys["release"]])
    new = make_release(tmp_path / "new", [keys["attacker"]], keys["attacker"])
    done = verify(installed, new, pinned)
    assert done.returncode != 0 and "REFUSED" in done.stderr
    assert pinned.read_text() == signers_line(keys["release"]), "the pin must not move"


def test_an_unsigned_release_is_refused(tmp_path, keys, installed):
    pinned = pin(tmp_path, [keys["release"]])
    new = make_release(tmp_path / "new", [keys["release"]], None)
    done = verify(installed, new, pinned)
    assert done.returncode != 0 and "is not signed" in done.stderr


def test_a_file_added_beside_the_signed_ones_is_refused(tmp_path, keys, installed):
    pinned = pin(tmp_path, [keys["release"]])
    new = make_release(tmp_path / "new", [keys["release"]], keys["release"])
    (new / "backend/vmbackup/extra.py").write_text("print('also me')\n")
    done = verify(installed, new, pinned)
    assert done.returncode != 0 and "does not name" in done.stderr and "extra.py" in done.stderr


def repin(offered: Path, pinned: Path):
    script = f'. "{REPO}/deploy/source.sh"; release_repin "{offered}" "{pinned}"'
    return subprocess.run(["bash", "-c", script], capture_output=True, text=True, env={"PATH": "/usr/bin:/bin"})


def test_a_release_signed_with_a_pinned_key_may_name_new_keys(tmp_path, keys, installed):
    """How the keys change: the backup signs a release that names the next key."""
    before = signers_line(keys["release"]) + signers_line(keys["backup"])
    pinned = pin(tmp_path, [keys["release"], keys["backup"]])
    new = make_release(tmp_path / "new", [keys["next"], keys["backup"]], keys["backup"])
    done = verify(installed, new, pinned)
    assert done.returncode == 0, done.stderr
    assert "this release changes the release keys" in done.stdout
    # The check only says so (the rotation drill, acme-kvm 2026-11-13: --update --plan re-pinned,
    # and the manager, still on the old release, then refused the old key's releases).
    assert pinned.read_text() == before
    # The update pins them once the new release runs.
    done = repin(new / "deploy/release-signers", pinned)
    assert done.returncode == 0 and "the release keys changed" in done.stdout, done.stderr
    assert pinned.read_text() == signers_line(keys["next"]) + signers_line(keys["backup"])
    assert "release keys" not in verify(new, new, pinned).stdout, "once pinned, the same keys are no change"


def test_a_comment_or_the_order_is_not_a_change_of_keys(tmp_path, keys, installed):
    pinned = pin(tmp_path, [keys["release"], keys["backup"]])
    new = make_release(tmp_path / "new", [keys["backup"], keys["release"]], keys["release"])
    signers = new / "deploy/release-signers"
    signers.write_text("# the project's release keys\n" + signers.read_text())
    resum(new, keys["release"])
    before = pinned.read_text()
    done = verify(installed, new, pinned)
    assert done.returncode == 0 and "release keys" not in done.stdout, done.stdout + done.stderr
    done = repin(signers, pinned)
    assert done.returncode == 0 and done.stdout == "" and pinned.read_text() == before


def test_a_release_that_names_no_key_does_not_empty_the_pin(tmp_path, keys):
    pinned = pin(tmp_path, [keys["release"], keys["backup"]])
    before = pinned.read_text()
    offered = tmp_path / "offered"
    offered.write_text("# no keys here\n")
    done = repin(offered, pinned)
    assert done.returncode == 0 and pinned.read_text() == before


def test_no_pin_means_nothing_to_check_against(tmp_path, keys, installed):
    new = make_release(tmp_path / "new", [keys["release"]], keys["release"])
    done = verify(installed, new, tmp_path / "absent")
    assert done.returncode != 0 and "pins no release key" in done.stderr


def source_init(tree: Path, pinned: Path, **env):
    script = f'. "{REPO}/deploy/source.sh"; source_init "{REPO}" "{tree}" && echo "took $SRC_SHORT"'
    return subprocess.run(["bash", "-c", script], capture_output=True, text=True,
                          env={"PATH": "/usr/bin:/bin", "RELEASE_SIGNERS": str(pinned), **env})


def test_the_builders_take_a_release_only_signed_once_a_key_is_pinned(tmp_path, keys):
    pinned = pin(tmp_path, [keys["release"]])
    good = make_release(tmp_path / "good", [keys["release"]], keys["release"])
    assert "took ddddddd" in source_init(good, pinned).stdout
    unsigned = make_release(tmp_path / "unsigned", [keys["release"]], None)
    refused = source_init(unsigned, pinned)
    assert refused.returncode != 0 and "BOOTFACT_UNSIGNED=1" in refused.stderr
    taken = source_init(unsigned, pinned, BOOTFACT_UNSIGNED="1")
    assert taken.returncode == 0 and "not signed (a development build)" in taken.stderr
    forged = make_release(tmp_path / "forged", [keys["attacker"]], keys["attacker"])
    assert source_init(forged, pinned, BOOTFACT_UNSIGNED="1").returncode != 0, "a bad signature, never"
    assert source_init(unsigned, tmp_path / "absent").returncode == 0, "no pin: a development install"


def test_what_installing_leaves_in_a_release_is_tolerated_but_never_in_a_download(tmp_path, keys):
    tree = make_release(tmp_path / "r", [keys["release"]], keys["release"])
    build = tree / "backend/build/lib/vmbackup"
    build.mkdir(parents=True)
    (build / "api.py").write_text("")
    check = f'. "{REPO}/deploy/source.sh"; release_sums "{tree}" $MODE'
    run = lambda mode: subprocess.run(["bash", "-c", check], env={"PATH": "/usr/bin:/bin", "MODE": mode},
                                      capture_output=True, text=True)
    assert run("").returncode == 0
    assert run("strict").returncode != 0


def test_the_release_build_signs_with_the_key_the_agent_holds_and_checks_it():
    build = (REPO / "deploy/kvm/build-bundle.sh").read_text()
    assert 'RELEASE_SIGN:-} == 1' in build and "ssh-add -L" in build
    assert 'ssh-keygen -q -Y sign -n "$RELEASE_NAMESPACE"' in build
    assert 'release_signature "$B" "$SIGNERS"' in build and 'release_sums "$B" strict' in build
    assert build.index("ssh-keygen -q -Y sign") < build.index('tar czf "$OUT"')


def test_the_install_checks_the_signature_and_the_manager_pins_the_keys():
    installer = (REPO / "deploy/kvm/bootfact-kvm-install.sh").read_text()
    assert '--unsigned) UNSIGNED=1' in installer
    assert 'release_sums "$bundle_dir" strict' in installer
    assert 'release_signature "$bundle_dir" "$bundle_dir/deploy/release-signers"' in installer
    assert "compare that key with the one on https://www.bootfact.org/" in installer
    manager = (REPO / "deploy/kvm/manager-firstboot.sh").read_text()
    assert '/deploy/release-signers" /etc/vmbackup/release-signers' in manager


def test_the_update_steps_check_the_new_release_from_the_old_one_first():
    # The update runs on the manager through the host's command (--update, 2026-11-12):
    # the old release's verify-release.sh before anything of the new one, and the guide says so.
    command = (REPO / "deploy/kvm/manager-host-command.sh").read_text()
    update = command[command.index("update() {"):]
    assert update.index('"$CURRENT/deploy/verify-release.sh" "$NEW"') \
        < update.index('"$NEW/deploy/upgrade-manager.sh" --check')
    guide = (REPO / "docs/kvm/INSTALL.md").read_text()
    steps = guide[guide.index("### Update it"):guide.index("### Lost the admin password?")]
    assert "--update --bundle" in steps and "before\nanything in it runs" in steps


def test_the_upgrade_runs_the_new_release_only_once_the_installed_one_checked_it(tmp_path, keys, installed):
    """Ultrareview of 0.2.2 (2026-12-03): the documented upgrade ran the new release's
    own upgrade-manager.sh, whose only check was the new release's own source.sh."""
    pinned = pin(tmp_path, [keys["release"]])
    good = make_release(tmp_path / "good", [keys["release"]], keys["release"])
    (good / "deploy/upgrade-manager.sh").write_text('#!/bin/bash\necho "upgrade with $* checked=$BOOTFACT_RELEASE_CHECKED"\n')
    (good / "deploy/upgrade-manager.sh").chmod(0o755)
    resum(good, keys["release"])
    forged = make_release(tmp_path / "forged", [keys["attacker"]], keys["attacker"])
    (forged / "deploy/upgrade-manager.sh").write_text("#!/bin/bash\necho owned\n")
    (forged / "deploy/upgrade-manager.sh").chmod(0o755)
    resum(forged, keys["attacker"])

    def upgrade(new, *options):
        return subprocess.run(["bash", str(installed / "deploy/verify-release.sh"), str(new), "--upgrade", *options],
                              capture_output=True, text=True,
                              env={"PATH": "/usr/bin:/bin", "RELEASE_SIGNERS": str(pinned)})

    done = upgrade(good, "--check")
    assert done.returncode == 0 and f"upgrade with --check checked={good}" in done.stdout, done.stdout + done.stderr
    refused = upgrade(forged, "--check")
    assert refused.returncode != 0 and "REFUSED" in refused.stderr and "owned" not in refused.stdout
    stray = subprocess.run(["bash", str(installed / "deploy/verify-release.sh"), str(good), "--check"],
                           capture_output=True, text=True,
                           env={"PATH": "/usr/bin:/bin", "RELEASE_SIGNERS": str(pinned)})
    assert stray.returncode == 2 and "upgrade with" not in stray.stdout, "an option for the upgrade alone runs nothing"


def _upgrade_script_in(tree: Path) -> Path:
    """The real upgrade-manager.sh in a release, up to its first look at the machine."""
    (tree / "frontend/src").mkdir(parents=True)
    shutil.copy2(REPO / "deploy/source.sh", tree / "deploy/source.sh")
    venv = tree.parent / "venv"
    (venv / "bin").mkdir(parents=True)
    (venv / "bin/python").symlink_to(shutil.which("python3"))
    script = (REPO / "deploy/upgrade-manager.sh").read_text() \
        .replace('[ "$(id -u)" -eq 0 ] || fail "run as root"', ":") \
        .replace("VENV=/opt/vmbackup-venv", f"VENV={venv}") \
        .replace("HEALTH=http://127.0.0.1:8088/api/v1/health", "HEALTH=http://127.0.0.1:9/") \
        .replace("DB=/var/lib/vmbackup/vmbackup.db", f"DB={tree.parent / 'absent.db'}")
    (tree / "deploy/upgrade-manager.sh").write_text(script)
    return tree / "deploy/upgrade-manager.sh"


def test_a_release_run_by_hand_refuses_to_upgrade_a_manager_that_pins_keys(tmp_path, keys):
    pinned = pin(tmp_path, [keys["release"]])
    tree = make_release(tmp_path / "new", [keys["release"]], None)
    script = _upgrade_script_in(tree)
    resum(tree, keys["release"])
    env = {"PATH": "/usr/bin:/bin", "RELEASE_SIGNERS": str(pinned)}
    run = lambda **more: subprocess.run(["bash", str(script), "--check"], capture_output=True, text=True,
                                        env={**env, **more})
    by_hand = run()
    assert by_hand.returncode != 0, by_hand.stdout
    assert f"/opt/vmbackup/release-check/verify-release.sh {tree} --upgrade --check" in by_hand.stderr
    assert "Upgrade the manager" not in by_hand.stdout
    elsewhere = run(BOOTFACT_RELEASE_CHECKED=str(tmp_path / "other"))
    assert elsewhere.returncode != 0 and "Upgrade the manager" not in elsewhere.stdout, "a check of another folder"
    checked = run(BOOTFACT_RELEASE_CHECKED=str(tree))
    assert "Upgrade the manager to ddddddd" in checked.stdout, checked.stdout + checked.stderr
    unpinned = subprocess.run(["bash", str(script), "--check"], capture_output=True, text=True,
                              env={**env, "RELEASE_SIGNERS": str(tmp_path / "absent")})
    assert "Upgrade the manager to ddddddd" in unpinned.stdout, "no pin: a development install runs it itself"


def test_the_plain_install_pins_the_keys_and_keeps_the_check_for_the_next_release():
    install = (REPO / "deploy/install.sh").read_text()
    block = install[install.index('if ! git -C "${REPO_DIR}" rev-parse'):install.index('if [[ ${#CA_FILES[@]} -gt 0 ]]')]
    assert 'release_sums "${REPO_DIR}"' in block
    assert 'release_signature "${REPO_DIR}" "${REPO_DIR}/deploy/release-signers"' in block
    assert 'install -m 0444 "${REPO_DIR}/deploy/release-signers" "$PINNED"' in block
    assert "[[ $UNSIGNED -eq 1 ]] || die" in block and '*) die "the release\'s signature' in block
    assert 'verify-release.sh" "${CHECKER}/"' in block
    assert install.index(block) < install.index('bash "${SCRIPT_DIR}/trust-ca.sh"'), "checked before anything else of it runs"
    upgrade = (REPO / "deploy/upgrade-manager.sh").read_text()
    keep = upgrade.index('install -m 0755 "$REPO/deploy/source.sh" "$REPO/deploy/verify-release.sh" "$CHECKER/"')
    assert upgrade.index('say "API restarted and serving $SHORT"') < keep < upgrade.index("deploy/update-agents.sh\"; then")
    firstboot = (REPO / "deploy/kvm/manager-firstboot.sh").read_text()
    assert "[[ -f $BUNDLE_DIR/SHA256SUMS.sig ]] || CA_ARGS+=(--unsigned)" in firstboot
    command = (REPO / "deploy/kvm/manager-host-command.sh").read_text()
    assert command.count('BOOTFACT_RELEASE_CHECKED=$NEW "$NEW/deploy/upgrade-manager.sh"') == 2


def test_an_upgrade_by_hand_pins_the_keys_the_new_release_names():
    """Ultrareview of 0.2.2: upgrade-manager.sh never repinned, so after a key rotation
    a manager upgraded by hand refused the first release signed by the new key only."""
    upgrade = (REPO / "deploy/upgrade-manager.sh").read_text()
    repin = upgrade.index('release_repin "$REPO/deploy/release-signers" "$PINNED"')
    assert upgrade.index('say "API restarted and serving $SHORT"') < repin, "only once the release is proved serving"
    block = upgrade[upgrade.rindex('if [ "$SRC_KIND" = tree ] && [ "$BACKEND" = 1 ]', 0, repin):repin]
    assert 'install -m 0755 "$REPO/deploy/source.sh" "$REPO/deploy/verify-release.sh" "$CHECKER/"' in block
    assert 'if [ -f "$PINNED" ]; then' in block, "no pin, nothing pinned: a development install"
    assert upgrade.index('BOOTFACT_RELEASE_CHECKED:-}" != "$REPO"') < repin, "checked by the installed release first"
