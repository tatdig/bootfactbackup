"""Any VM name maps to one safe repository folder (vmbackup.util.vm_folder, 2026-10-20).

A public project cannot choose the names a site gives its VMs; the folder must
be safe, stable, unique per name, and unchanged for every name that was already
a safe folder name (so no existing repository moves).
"""

import json

import pytest

from vmbackup.util import VM_FOLDER_MAX, held_vms, safe_slug, vm_dir, vm_folder


@pytest.mark.parametrize("name", ["dc-kvm.lab_", "10000", "linux-hv01", "PC-TEST01", "mail01.lab_"])
def test_a_name_that_is_already_a_safe_folder_is_its_own_folder(name):
    assert vm_folder(name) == name


@pytest.mark.parametrize("name", ["VMware vCenter Server", "../../etc", "a/b", "a\\b", "Windows 7 x86 rus",
                                  "Сервер", "x" * 300, "", ".", "..", " lead", "name\0nul"])
def test_any_other_name_gets_a_safe_fingerprinted_folder(name):
    folder = vm_folder(name)
    assert folder == safe_slug(folder) and "/" not in folder and ".." not in folder
    assert folder not in (".", "..") and len(folder) <= VM_FOLDER_MAX
    assert folder == vm_folder(name)                          # stable
    assert len(folder.rsplit("-", 1)[-1]) == 8


def test_names_with_the_same_safe_form_do_not_share_a_folder():
    names = ["web 01", "web/01", "web-01", "web..01", "web_01 "]
    assert len({vm_folder(n) for n in names}) == len(names)


def test_vm_dir_stays_inside_the_repository(tmp_path):
    for name in ("../../etc/passwd", "/abs", "ok"):
        assert vm_dir(tmp_path, name).parent == tmp_path / "repository"


def test_held_vms_lists_folders_by_the_name_their_runs_were_made_from(tmp_path):
    for name in ("VMware vCenter Server", "app01"):
        run = vm_dir(tmp_path, name) / "20261020T040000Z"
        run.mkdir(parents=True)
        (run / "manifest.json").write_text(json.dumps({"vm": name}))
    (tmp_path / "repository" / "no-manifest").mkdir()
    # A manifest whose name does not map to its folder is not believed.
    stray = tmp_path / "repository" / "stray" / "r"
    stray.mkdir(parents=True)
    (stray / "manifest.json").write_text(json.dumps({"vm": "something else"}))
    held = held_vms(tmp_path)
    assert held["VMware vCenter Server"].name == vm_folder("VMware vCenter Server")
    assert set(held) == {"VMware vCenter Server", "app01", "no-manifest", "stray"}
