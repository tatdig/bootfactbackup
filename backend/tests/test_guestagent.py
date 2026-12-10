"""What a capture records about the guest's agent, and when a check may run.

Measured 2026-09-24: VM 10000's agent is dead on the running production guest, so
its restored image read 3225 MiB from disk and could be asked nothing —
`inconclusive`, correctly, and at ~349 s of restore. That answer was knowable when
the image was captured (the guest was up and nothing answered), so the capture now
says so and the check refuses instead of spending a restore to learn it again.

The case that must not be swept up with it is the guest that was *powered off*:
nothing could answer, but the image may boot a perfectly good agent, so a check is
still allowed. And an image captured before this record existed has no record, so
it is not accused of anything.
"""

from __future__ import annotations

import json
from pathlib import Path

from vmbackup import guestagent


def test_a_running_guest_whose_agent_answers_is_answering():
    block = guestagent.record(
        answering=True, asked=True, detail="guestToolsRunning", source="vmware-tools"
    )
    assert block["status"] == guestagent.ANSWERING
    assert block["answering"] is True and block["asked"] is True
    assert guestagent.unprovable(block) is False
    assert guestagent.refusal(block) == ""
    assert guestagent.usable({"guest_agent": block}) is True


def test_a_running_guest_whose_agent_is_silent_is_unprovable_and_says_why():
    block = guestagent.record(
        answering=False, asked=True,
        detail="the agent is configured but did not answer",
        source="qemu-guest-agent",
    )
    assert block["status"] == guestagent.SILENT
    assert guestagent.unprovable(block) is True

    refusal = guestagent.refusal(block)
    assert "cannot be proved to boot" in refusal
    assert "qemu-guest-agent" in refusal and "did not answer" in refusal
    assert "capture again" in refusal, "the operator is told what to do"
    assert guestagent.usable({"guest_agent": block}) is False


def test_a_guest_that_was_not_running_was_not_asked_and_is_still_checkable():
    """A powered-off VM may boot a good agent, so its image is not refused."""
    block = guestagent.record(
        answering=False, asked=False, detail="the guest was not running",
        source="integration-services",
    )
    assert block["status"] == guestagent.UNASKED
    assert guestagent.unprovable(block) is False
    assert guestagent.refusal(block) == ""
    assert guestagent.usable({"guest_agent": block}) is True


def test_an_image_with_no_record_is_not_declared_unprovable():
    """A missing field must not become an accusation about an old image."""
    assert guestagent.status({}) == ""
    assert guestagent.status({"guest_agent": None}) == ""
    assert guestagent.unprovable({}) is False
    assert guestagent.usable({}) is True
    assert guestagent.describe({}) == "guest agent: not recorded at capture"


def test_an_unrecognised_state_is_not_read_as_a_claim_about_the_guest():
    assert guestagent.status({"guest_agent": {"status": "maybe"}}) == ""
    assert guestagent.unprovable({"guest_agent": {"status": "maybe"}}) is False


def test_the_record_survives_the_manifest_round_trip(tmp_path):
    """It is written as JSON beside the images, so it must read back identically."""
    block = guestagent.record(
        answering=False, asked=True, detail="tools not installed",
        source="vmware-tools", now="2026-09-24T17:00:00Z",
    )
    manifest = tmp_path / "manifest.json"
    manifest.write_text(
        json.dumps({"vm": "10000", "guest_agent": block}) + "\n", encoding="utf-8"
    )
    data = json.loads(Path(manifest).read_text(encoding="utf-8-sig"))
    assert guestagent.of(data) == block
    assert guestagent.unprovable(data) is True
    assert guestagent.record(
        answering=True, asked=True, detail="x", source="y", now="2026-09-24T17:00:00Z"
    )["checked_utc"] == "2026-09-24T17:00:00Z"


def test_describe_reads_as_a_sentence_an_operator_can_act_on():
    assert guestagent.describe(
        {"guest_agent": {"status": "answering", "source": "vmware-tools",
                         "detail": "guestToolsRunning"}}
    ) == "guest agent: answering (vmware-tools: guestToolsRunning)"
    assert "a boot check cannot ask this guest" in guestagent.describe(
        {"guest_agent": {"status": "silent", "source": "qemu-guest-agent",
                         "detail": "no answer"}}
    )
    assert "not running" in guestagent.describe(
        {"guest_agent": {"status": "unasked", "source": "vmware-tools", "detail": ""}}
    )
