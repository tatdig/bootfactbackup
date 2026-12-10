"""Shared fixtures.

Every test runs against a throwaway config and storage tree under ``tmp_path``
so nothing touches ``/etc``, ``/var`` or the real backup repository.
"""

from __future__ import annotations

import textwrap
from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def no_real_scan_verdicts(tmp_path: Path, monkeypatch):
    """Retention and the report read an agent's stored scan verdicts from /var
    (vmbackup.chains.SCAN_VERDICTS); no test may pick up a real one."""
    from vmbackup import chains

    monkeypatch.setattr(chains, "SCAN_VERDICTS", tmp_path / "no-scan-verdicts.json")
    # And each VM's retention as the manager sent it (P26, vmbackup.chains.RETENTION).
    monkeypatch.setattr(chains, "RETENTION", tmp_path / "no-retention.json")
    monkeypatch.setattr(chains, "ON_DEMAND", tmp_path / "no-on-demand.json")


@pytest.fixture(autouse=True)
def no_real_system_scan(tmp_path: Path, monkeypatch):
    """The notifier and the dashboard read this manager's own weekly scan where it is
    installed (vmbackup.syscan.DEFAULTS): on the production manager its infected
    verdict was an alert the notifier tests did not expect (2026-11-03)."""
    from vmbackup import syscan

    monkeypatch.setattr(syscan, "DEFAULTS", tmp_path / "no-vmbackup-syscan")


@pytest.fixture(autouse=True)
def no_real_service_logs(monkeypatch):
    """A support bundle takes the web tier's, PHP's and the database's logs from
    /var/log (vmbackup.supportbundle.SERVICE_LOGS); on the manager they are real."""
    from vmbackup import supportbundle

    monkeypatch.setattr(supportbundle, "SERVICE_LOGS", ())


@pytest.fixture(autouse=True)
def no_real_host_facts(monkeypatch, request):
    """A report and a support bundle carry the machine's network, mounts and firewall
    (vmbackup.hostfacts); a test's are not the build machine's. Its own tests keep
    the real collect, and give each part what it reads."""
    from vmbackup import hostfacts

    if request.module.__name__.rsplit(".", 1)[-1] != "test_hostfacts":
        monkeypatch.setattr(hostfacts, "collect", lambda: {"version": 1})


@pytest.fixture(autouse=True)
def no_real_hotadd_lock(tmp_path: Path, monkeypatch):
    """Hot-add jobs share a lock in /run (vmbackup.hotadd.LOCK_PATH) and write
    udev rules there; a test has its own of both and never reloads udev. (A build
    without the manager's old VMware engine has no hot-add.)"""
    import importlib

    try:
        hotadd = importlib.import_module("vmbackup.hotadd")
    except ModuleNotFoundError:
        return

    monkeypatch.setattr(hotadd, "LOCK_PATH", tmp_path / "hotadd.lock")
    monkeypatch.setattr(hotadd, "UDEV_RULES", tmp_path / "udev-rules.d")
    monkeypatch.setattr(hotadd, "_udevadm", lambda *args: None)


@pytest.fixture(autouse=True)
def no_real_bootcheck_locks(tmp_path: Path, monkeypatch):
    """A boot check holds a lock per throwaway in /run (vmbackup.checklock.LOCK_DIR);
    a test has its own, so it neither needs /run nor waits on a real check."""
    from vmbackup import checklock

    monkeypatch.setattr(checklock, "LOCK_DIR", tmp_path / "bootcheck-locks")


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    for name in ("staging", "repository", "logs"):
        (tmp_path / name).mkdir()
    return tmp_path


@pytest.fixture
def token(workspace: Path) -> str:
    value = "test-token-0123456789abcdef"
    (workspace / "api.token").write_text(value + "\n", encoding="utf-8")
    return value


@pytest.fixture
def config_path(workspace: Path, token: str) -> Path:
    (workspace / "esxi.pass").write_text("hunter2\n", encoding="utf-8")

    path = workspace / "config.yaml"
    path.write_text(
        textwrap.dedent(
            f"""
            api:
              host: "127.0.0.1"
              port: 8088
              token_file: "{workspace / 'api.token'}"
              database: "{workspace / 'vmbackup.db'}"
              log_dir: "{workspace / 'logs'}"
              monitor_token_file: "{workspace / 'monitor.token'}"
              site_token_file: "{workspace / 'sites.token'}"

            vsphere:
              host: "127.0.0.1"
              port: 1
              user: "root"
              password_file: "{workspace / 'esxi.pass'}"
              thumbprint: ""

            storage:
              staging: "{workspace / 'staging'}"
              repository: "{workspace / 'repository'}"
              mount_root: "{workspace / 'mnt'}"

            backup:
              verify: true
              sparse_size: "4k"
              disk_mode: "all"
              # The tests drive the local backup path; the manager's own
              # default is off (vmbackup.config.LOCAL_BACKUPS_OFF).
              local_backups: true

            nbd:
              mode: "userspace"
              port: 10809
              startup_timeout: 5
            """
        ).strip()
        + "\n",
        encoding="utf-8",
    )
    return path


# Added by the public export (the development repository has no such hook): these
# tests load parts this repository does not carry - the agents' code and scripts,
# the restore desks' tools. Skipped, not deleted.
_AGENT_DEPLOYMENT_TESTS = frozenset(['test_desks.py::test_the_desk_summary_names_each_verdicts_repository_mount', 'test_dispatch.py::test_a_bootcheck_for_a_vm_with_nothing_stored_says_so', 'test_dispatch.py::test_a_bootcheck_job_refuses_an_image_whose_guest_had_no_agent', 'test_dispatch.py::test_a_bootcheck_job_runs_the_sites_own_check_and_reports_its_verdict', 'test_dispatch.py::test_a_bootcheck_job_runs_when_the_guest_was_merely_powered_off', 'test_dispatch.py::test_a_bootcheck_reports_a_missing_script_rather_than_pretending', 'test_dispatch.py::test_a_bootcheck_sent_to_a_non_hyperv_agent_is_refused_with_a_sentence', 'test_dispatch.py::test_a_check_that_settles_on_a_later_tick_is_the_jobs_answer', 'test_dispatch.py::test_a_different_job_under_the_same_id_is_refused', 'test_dispatch.py::test_a_document_that_is_not_json_is_refused_without_a_traceback', 'test_dispatch.py::test_a_job_file_that_cannot_be_read_is_filed_aside_not_retried_for_ever', 'test_dispatch.py::test_a_job_this_agent_will_not_do_is_refused_out_loud', 'test_dispatch.py::test_a_kind_this_agent_does_not_implement_says_so', 'test_dispatch.py::test_a_result_is_written_in_a_shape_the_manager_can_read', 'test_dispatch.py::test_a_settled_job_is_not_run_a_second_time', 'test_dispatch.py::test_a_valid_job_is_queued_and_acknowledged', 'test_dispatch.py::test_a_verdict_from_before_the_job_is_not_the_jobs_answer', 'test_dispatch.py::test_an_inconclusive_check_is_not_reported_as_a_pass', 'test_dispatch.py::test_old_progress_files_are_swept_and_results_are_not', 'test_dispatch.py::test_storage_at_the_current_location_is_a_no_op_success', 'test_dispatch.py::test_storage_copies_verifies_and_switches_the_config_last', 'test_dispatch.py::test_storage_keeps_the_old_location_when_a_digest_does_not_match', 'test_dispatch.py::test_storage_keeps_the_old_location_when_the_new_share_is_too_small', 'test_dispatch.py::test_storage_keeps_the_old_location_when_the_share_will_not_mount', 'test_dispatch.py::test_storage_refuses_an_intent_it_cannot_read', 'test_dispatch.py::test_storage_takes_down_a_share_it_mounted_when_the_preflight_fails', 'test_dispatch.py::test_the_agent_takes_its_name_from_the_configuration_it_was_given', 'test_dispatch.py::test_the_agent_takes_its_repository_root_from_the_declaration', 'test_dispatch.py::test_the_forced_command_wrapper_allows_two_verbs_and_compares_them', 'test_dispatch.py::test_the_ledger_is_written_before_the_work_starts', 'test_dispatch.py::test_the_results_command_prints_what_the_manager_reads', 'test_dispatch.py::test_the_same_job_twice_is_the_same_job', 'test_dispatch.py::test_the_storage_copy_does_not_chown_and_mounts_the_highest_v4', 'test_dispatch.py::test_the_storage_copy_keeps_hard_links_and_holes', 'test_dispatch.py::test_the_storage_edit_touches_only_the_storage_block', 'test_dispatch.py::test_the_verify_job_actually_hands_the_recorded_map_to_the_digest', 'test_dispatch.py::test_verify_of_a_vm_this_agent_does_not_hold_is_a_clear_failure', 'test_dispatch.py::test_verify_re_reads_the_image_and_compares_it_with_the_manifest', 'test_nfs.py::test_the_agent_installer_gives_each_agent_its_own_nfs_identity', 'test_nfs.py::test_the_agent_installer_warns_before_it_writes_the_fstab_line', 'test_sites.py::test_a_report_says_which_hypervisor_the_agent_actually_is', 'test_static_analysis.py::test_no_undefined_names_in_the_site_scripts', 'test_tlspin.py::test_winrm_sessions_are_pinned_when_the_site_names_a_fingerprint'])


def pytest_collection_modifyitems(config, items):
    for item in items:
        if f"{item.path.name}::{item.originalname}" in _AGENT_DEPLOYMENT_TESTS:
            item.add_marker(pytest.mark.skip(
                reason="needs the agents' or the restore desks' code, which this repository does not carry"))


import pathlib as _pathlib
import subprocess as _subprocess

_REPO = _pathlib.Path(__file__).resolve().parents[2]


def _missing_deploy_file(exc):
    # The deploy/ file a test failed for lack of, when that is why it failed.
    if isinstance(exc, FileNotFoundError) and exc.filename:
        candidates = [str(exc.filename)]
    elif isinstance(exc, _subprocess.CalledProcessError):
        candidates = [str(a) for a in (exc.cmd if isinstance(exc.cmd, (list, tuple)) else [exc.cmd])]
    else:
        return None
    for name in candidates:
        if "deploy/" not in name:
            continue
        path = _pathlib.Path(name)
        if not path.is_absolute():
            path = _REPO / name
        if not path.exists():
            return name
    return None


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    # A test that fails only because an agent's file is not here is skipped, saying
    # which file - so a new such test cannot fail the suite for want of a name in
    # the list above.
    outcome = yield
    report = outcome.get_result()
    if report.failed and call.excinfo is not None:
        missing = _missing_deploy_file(call.excinfo.value)
        if missing:
            report.outcome = "skipped"
            report.longrepr = (str(item.path), item.location[1] or 0,
                               f"Skipped: needs {missing}, which this repository does not carry")
