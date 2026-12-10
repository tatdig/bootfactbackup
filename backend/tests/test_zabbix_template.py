"""The Zabbix template must still describe what /monitor actually returns.

Importing a template is a manual step, and Zabbix accepts a template whose
JSONPATH matches nothing -- the item simply becomes unsupported and its trigger
never fires. So a field renamed in `api.py` breaks monitoring *silently*, and the
first symptom is an alarm that does not go off.

Two things are checked here, both without needing a Zabbix instance:

* every JSONPATH in the template resolves against a real `/monitor` payload, built
  by the same code that serves it;
* the structural rules that a failed import teaches you -- triggers nest inside
  the item they belong to, item prototypes carry no `triggers` key, trigger
  prototypes live in the discovery rule, and UUIDs are unique and well formed.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

from test_api import API, MONITOR_TOKEN, FakeSession, seed_monitor_data

TEMPLATE_PATH = (
    Path(__file__).resolve().parent.parent.parent
    / "deploy"
    / "monitoring"
    / "zabbix_template.yaml"
)

FILTER_PREFIX = "vms[?(@.name=='"
SITE_FILTER_PREFIX = "sites[?(@.name=='"
#: The agent the payload fixture records, so per-site prototypes resolve.
SITE = "ACME-TEST"


@pytest.fixture(scope="module")
def template() -> dict:
    with TEMPLATE_PATH.open(encoding="utf-8") as handle:
        document = yaml.safe_load(handle)

    return document["zabbix_export"]["templates"][0]


def resolve(path: str, payload: dict, vm: str):
    """Resolve the small JSONPATH subset the template uses.

    Supports ``$.a.b`` and ``$.vms[?(@.name=='X')].field``, with an optional
    trailing ``.first()``. Deliberately hand-rolled: the point is to check the
    paths against the real payload, not to reimplement JSONPath.
    """
    text = path.replace("{#VM}", vm).replace("{#SITE}", SITE)
    assert text.startswith("$."), f"unsupported JSONPATH: {path}"
    text = text[2:]

    if text.endswith(".first()"):
        text = text[: -len(".first()")]

    node = payload
    while text:
        if text.startswith(SITE_FILTER_PREFIX):
            # `$.sites.sites[?(@.name=='X')]`: by now `node` is the sites block.
            end = text.index("')]")
            wanted = text[len(SITE_FILTER_PREFIX) : end]
            text = text[end + 3 :].lstrip(".")
            matches = [entry for entry in node["sites"] if entry["name"] == wanted]
            assert matches, f"{path}: no site {wanted!r} in the payload"
            node = matches[0]
            continue
        if text.startswith(FILTER_PREFIX):
            end = text.index("')]")
            wanted = text[len(FILTER_PREFIX) : end]
            text = text[end + 3 :].lstrip(".")
            matches = [entry for entry in node["vms"] if entry["name"] == wanted]
            assert matches, f"{path}: no VM {wanted!r} in the payload"
            node = matches[0]
            continue

        segment, _, text = text.partition(".")
        if isinstance(node, list):
            assert node, f"{path}: the list at '{segment}' is empty"
            node = node[0]
        assert isinstance(node, dict), f"{path}: '{segment}' hit a {type(node).__name__}"
        assert segment in node, (
            f"{path}: no field {segment!r} in the payload "
            f"(present: {', '.join(sorted(node))})"
        )
        node = node[segment]

    return node


def preprocessing_paths(template: dict):
    """Every JSONPATH preprocessing step, with the item that carries it."""
    groups = [template.get("items") or []]
    for rule in template.get("discovery_rules") or []:
        groups.append(rule.get("item_prototypes") or [])

    for items in groups:
        for item in items:
            for step in item.get("preprocessing") or []:
                if step.get("type") == "JSONPATH":
                    yield item, step


@pytest.fixture
def payload(config_path: Path, token: str, monkeypatch) -> dict:
    """A real /monitor response, with a scrub result in it."""
    import vmbackup.api as api_module

    (config_path.parent / "monitor.token").write_text(
        MONITOR_TOKEN + "\n", encoding="utf-8"
    )
    monkeypatch.setattr("vmbackup.vcenter.session", FakeSession)

    app = api_module.create_app(str(config_path))
    with TestClient(app) as client:
        client.headers.update({"X-API-Token": token})
        seed_monitor_data(app)

        database = app.state.context.require_database()
        # One agent, so the per-site discovery's paths resolve against a real row.
        database.record_site_report(SITE, {
            "site": SITE, "agent_version": "0.1.1", "hypervisor": "vmware",
            "generated_utc": "2026-10-07T12:00:00Z", "vms": 1, "runs": 1,
            "repository": {"stored_bytes": 1, "free_bytes": 2, "total_bytes": 3},
            "last_error": "",
            "scrub": {"state": "done", "finished_utc": "2026-10-07T11:00:00Z",
                      "runs": 1, "ok": 1, "bad": 0},
        })
        app.state.context.repository_sampler.refresh()
        scrub_id = database.start_scrub(when="2026-09-13T03:00:00Z")
        database.finish_scrub(
            scrub_id,
            status="ok",
            checked=3,
            counts={"ok": 3},
            seconds=9.0,
            when="2026-09-13T03:02:00Z",
        )

        response = client.get(
            f"{API}/monitor", headers={"X-Monitor-Token": MONITOR_TOKEN}
        )
        assert response.status_code == 200, response.text
        body = response.json()
        assert "appliance_backup" in body, (
            "the /monitor payload must carry the appliance_backup block the "
            "template's new items depend on; every field is always present, so "
            "a missing block is a lie the dependent items would keep."
        )
        return body


def first_vm(payload: dict) -> str:
    assert payload["vms"], "the fixture must seed at least one VM"
    return payload["vms"][0]["name"]


def test_every_jsonpath_resolves_against_the_monitor_payload(template, payload):
    vm = first_vm(payload)
    failures = []

    for item, step in preprocessing_paths(template):
        path = step["parameters"][0]
        discards = (
            (step.get("error_handler") or "") == "DISCARD_VALUE"
        )
        try:
            value = resolve(path, payload, vm)
        except AssertionError as exc:
            failures.append(f"{item['key']}: {exc}")
            continue
        if value is None and not discards:
            failures.append(
                f"{item['key']}: {path} resolved to null and the step does not "
                "discard on error, so the item would go unsupported"
            )

    assert not failures, "Template paths no longer match /monitor:\n" + "\n".join(failures)


def test_the_scrub_items_read_fields_the_api_actually_sends(template, payload):
    """Named explicitly, because these are the ones E2 added."""
    for key in (
        "vmbackup.scrub.problems",
        "vmbackup.scrub.failed",
        "vmbackup.scrub.overdue",
        "vmbackup.scrub.checked",
        "vmbackup.scrub.images",
    ):
        item = next(
            (entry for entry in template["items"] if entry["key"] == key), None
        )
        assert item is not None, f"item {key} is missing from the template"
        path = item["preprocessing"][0]["parameters"][0]
        value = resolve(path, payload, first_vm(payload))
        assert value is not None, f"{key}: {path} is null"


def test_the_appliance_backup_items_read_fields_the_monitor_payload_sends(
    template, payload
):
    """Named explicitly, because these are the ones the appliance backup added."""
    for key in (
        "vmbackup.appliance_backup.enabled",
        "vmbackup.appliance_backup.schedule",
        "vmbackup.appliance_backup.count",
        "vmbackup.appliance_backup.age_seconds",
        "vmbackup.appliance_backup.failed",
        "vmbackup.appliance_backup.overdue",
        "vmbackup.appliance_backup.unprotected",
    ):
        item = next(
            (entry for entry in template["items"] if entry["key"] == key), None
        )
        assert item is not None, f"item {key} is missing from the template"
        path = item["preprocessing"][0]["parameters"][0]
        value = resolve(path, payload, first_vm(payload))
        assert value is not None, f"{key}: {path} is null"


def test_the_stale_alarm_is_one_item_and_needs_no_count_conjunction(template):
    """age_seconds is 0 when there is no bundle, so a plain threshold is safe.

    The suggested 'age > 2 days and count > 0' would be two dependent items in
    one trigger. It is not needed: age is 0 when count is 0, and 0 never exceeds
    the threshold, so the count half adds nothing but the race.
    """
    item = next(
        entry
        for entry in template["items"]
        if entry["key"] == "vmbackup.appliance_backup.age_seconds"
    )
    trigger = item["triggers"][0]
    assert trigger["expression"] == (
        "last(/Bootfact Backup by Zabbix agent/"
        "vmbackup.appliance_backup.age_seconds)>{$VMBACKUP.APPLIANCE.AGE.MAX}"
    )
    assert "count" not in trigger["expression"]


def test_the_never_backed_up_alarm_derives_its_conclusion_in_one_item(template):
    """enabled and count are two dependent items; the conclusion is one value.

    The suggested alarm is 'enabled=1 and count=0', but a trigger that ANDs two
    dependent items can read them from different polls -- the race that fired a
    one-minute alarm when a schedule was created. A trigger on count alone would
    also fire on an appliance whose own backup is deliberately disabled. So the
    conclusion is computed in the item, from one snapshot, and the trigger reads
    only that item.
    """
    item = next(
        entry
        for entry in template["items"]
        if entry["key"] == "vmbackup.appliance_backup.unprotected"
    )
    types = [step["type"] for step in item["preprocessing"]]
    assert types == ["JSONPATH", "JAVASCRIPT"], (
        "the never-backed-up conclusion must be derived in a single pass over "
        f"one snapshot, not combined from two items: {types}"
    )
    script = item["preprocessing"][1]["parameters"][0]
    assert "enabled" in script and "count" in script, script

    trigger = item["triggers"][0]
    named = re.findall(
        r"vmbackup\.appliance_backup\.[a-z_]+", trigger["expression"]
    )
    assert named == ["vmbackup.appliance_backup.unprotected"], (
        f"{trigger['name']!r} reads {named}; the never-backed-up alarm must read "
        "exactly one item"
    )


def test_every_appliance_backup_alarm_has_a_trigger(template):
    """An item nobody alarms on is either deliberate or an oversight."""
    informational = {
        "vmbackup.appliance_backup.enabled",
        "vmbackup.appliance_backup.schedule",
        "vmbackup.appliance_backup.count",
    }

    for key in (
        "vmbackup.appliance_backup.age_seconds",
        "vmbackup.appliance_backup.failed",
        "vmbackup.appliance_backup.overdue",
        "vmbackup.appliance_backup.unprotected",
    ):
        item = next(entry for entry in template["items"] if entry["key"] == key)
        assert item.get("triggers"), f"{key} has no trigger"
        assert key not in informational


def test_values_are_converted_to_match_their_declared_type(template, payload):
    """Derive the required preprocessing from the payload, not from a list.

    A JSON true/false reaching a numeric item without BOOL_TO_DECIMAL makes the
    item unsupported, and Zabbix says nothing about it -- the template imports
    cleanly and the alarm never fires. Five per-VM prototypes were in exactly
    that state once. Resolving the real payload is what catches it, and it also
    catches the opposite mistake: converting a number as if it were a boolean.
    """
    vm = first_vm(payload)
    failures = []

    for item, step in preprocessing_paths(template):
        path = step["parameters"][0]
        value = resolve(path, payload, vm)
        types = [entry["type"] for entry in item["preprocessing"]]

        if isinstance(value, bool):
            if "BOOL_TO_DECIMAL" not in types:
                failures.append(
                    f"{item['key']}: {path} is a JSON boolean and the item is "
                    f"{item['value_type']} without BOOL_TO_DECIMAL"
                )
        elif isinstance(value, int) and "BOOL_TO_DECIMAL" in types:
            failures.append(
                f"{item['key']}: {path} is already a number; BOOL_TO_DECIMAL "
                "would convert it as a boolean"
            )

    assert not failures, "\n".join(failures)


def test_a_json_boolean_does_need_converting(template, payload):
    """Guard for the check above: it must have booleans to look at."""
    vm = first_vm(payload)
    booleans = [
        item["key"]
        for item, step in preprocessing_paths(template)
        if isinstance(resolve(step["parameters"][0], payload, vm), bool)
    ]

    assert booleans, "no boolean-valued items found; the type check is vacuous"


def test_the_scrub_is_also_reported_per_vm(template):
    rule = template["discovery_rules"][0]
    prototype = next(
        (
            entry
            for entry in rule["item_prototypes"]
            if entry["key"] == "vmbackup.vm.scrub_problems[{#VM}]"
        ),
        None,
    )
    assert prototype is not None, "the per-VM scrub item prototype is missing"

    triggers = [
        trigger["name"] for trigger in rule.get("trigger_prototypes") or []
    ]
    assert any("integrity" in name for name in triggers), (
        "the per-VM scrub item has no trigger, so a corrupt image would not be "
        f"attributed to a VM: {triggers}"
    )


def test_every_scrub_summary_item_has_a_trigger_except_the_informational_ones(template):
    """An item nobody alarms on is either deliberate or an oversight."""
    informational = {
        "vmbackup.monitor",
        "vmbackup.repo.used.percent",
        "vmbackup.scrub.checked",
        "vmbackup.scrub.age",
        "vmbackup.scrub.images",
    }

    for key in (
        "vmbackup.scrub.problems",
        "vmbackup.scrub.failed",
        "vmbackup.scrub.overdue",
    ):
        item = next(entry for entry in template["items"] if entry["key"] == key)
        assert item.get("triggers"), f"{key} has no trigger"
        assert key not in informational


# ---------------------------------------------------------------------------
# Structural rules an import failure teaches
# ---------------------------------------------------------------------------


def test_triggers_are_nested_in_their_item_not_at_template_level(template):
    assert "triggers" not in template, (
        "the 7.x schema has no template-level 'triggers'; each trigger belongs "
        "inside the item it triggers on"
    )


def test_item_prototypes_carry_no_triggers_key(template):
    for rule in template.get("discovery_rules") or []:
        for prototype in rule.get("item_prototypes") or []:
            assert "triggers" not in prototype, (
                f"{prototype['key']}: an item prototype's triggers belong in the "
                "rule's trigger_prototypes"
            )


def test_trigger_prototypes_live_in_the_discovery_rule(template):
    for rule in template.get("discovery_rules") or []:
        assert "trigger_prototypes" in rule


def test_the_template_declares_a_group(template):
    """A missing 'groups' entry is an import error in 7.x."""
    assert template.get("groups")


def test_uuid_are_unique_and_well_formed(template):
    found: list = []

    def walk(node) -> None:
        if isinstance(node, dict):
            if "uuid" in node:
                found.append(node["uuid"])
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(template)

    assert found, "no UUIDs found; the template would not import"
    duplicates = {uuid for uuid in found if found.count(uuid) > 1}
    assert not duplicates, f"duplicate UUID(s): {sorted(duplicates)}"
    for uuid in found:
        assert re.fullmatch(r"[0-9a-f]{32}", uuid), f"malformed UUID: {uuid}"


def test_every_trigger_expression_names_an_item_in_the_template(template):
    keys = set()
    for items in [template.get("items") or []] + [
        rule.get("item_prototypes") or []
        for rule in template.get("discovery_rules") or []
    ]:
        keys.update(item["key"] for item in items)

    # A prototype key appears in an expression with the macro already expanded
    # to the raw key, e.g. vmbackup.vm.overdue[{#VM}].
    basenames = {key.split("[")[0] for key in keys}

    def triggers(node):
        if isinstance(node, dict):
            for trigger in node.get("triggers") or []:
                yield trigger
            for trigger in node.get("trigger_prototypes") or []:
                yield trigger
            for value in node.values():
                yield from triggers(value)
        elif isinstance(node, list):
            for value in node:
                yield from triggers(value)

    for trigger in triggers(template):
        referenced = re.findall(r"/([a-z0-9._]+(?:\[\{#[A-Z]+\}\])?)", trigger["expression"])
        assert referenced, f"cannot read an item key from {trigger['expression']!r}"
        for name in referenced:
            base = name.split("[")[0]
            assert base in basenames, (
                f"{trigger['name']!r} triggers on {name}, which is not an item in "
                f"the template (items: {sorted(basenames)})"
            )


def test_discard_value_steps_carry_no_error_handler_params(template):
    """Only a custom error handler takes error_handler_params."""
    for _item, step in preprocessing_paths(template):
        if step.get("error_handler") == "DISCARD_VALUE":
            assert not step.get("error_handler_params"), (
                "DISCARD_VALUE takes no error_handler_params"
            )


def test_no_trigger_decides_on_several_per_vm_items(template):
    """A trigger has to decide on one value, not on a mixture of polls.

    Every per-VM field is its own *dependent* item, collected separately from the
    same master snapshot but stored one at a time. A trigger that ANDs two of
    them can therefore be evaluated while one still holds the previous poll's
    value — and fire on that mixture. This is not theoretical: a schedule created
    at 00:58:11 raised "scheduled but never backed up" at 00:59:34 and cleared
    itself 46 seconds later, because `scheduled` had flipped to 1 while
    `awaiting_first_run` still read the 0 it had before the schedule existed.

    The appliance reaches the conclusion instead and reports one field
    (`unprotected`, `definition_missing`), so this test is what keeps a future
    trigger from re-introducing the race.
    """

    def triggers(node):
        if isinstance(node, dict):
            for trigger in node.get("triggers") or []:
                yield trigger
            for trigger in node.get("trigger_prototypes") or []:
                yield trigger
            for value in node.values():
                yield from triggers(value)
        elif isinstance(node, list):
            for value in node:
                yield from triggers(value)

    for trigger in triggers(template):
        per_vm = set(
            re.findall(r"vmbackup\.vm\.[a-z_]+\[\{#[A-Z]+\}\]", trigger["expression"])
        )
        assert len(per_vm) <= 1, (
            f"{trigger['name']!r} combines {sorted(per_vm)}; each is collected "
            "separately, so the trigger can see values from different polls. Have "
            "the appliance report the conclusion as one field instead."
        )


def test_no_trigger_decides_on_several_appliance_backup_items(template):
    """The same one-item rule, applied to the block the appliance backup added.

    `enabled` and `count` are collected separately from the same master snapshot,
    so a trigger that ANDed them could be evaluated while one still held the
    previous poll's value. The appliance's own backup therefore derives that
    conclusion as a single item (`unprotected`) and every trigger here reads one
    value.
    """

    def triggers(node):
        if isinstance(node, dict):
            for trigger in node.get("triggers") or []:
                yield trigger
            for trigger in node.get("trigger_prototypes") or []:
                yield trigger
            for value in node.values():
                yield from triggers(value)
        elif isinstance(node, list):
            for value in node:
                yield from triggers(value)

    for trigger in triggers(template):
        named = set(
            re.findall(
                r"vmbackup\.appliance_backup\.[a-z_]+", trigger["expression"]
            )
        )
        assert len(named) <= 1, (
            f"{trigger['name']!r} combines {sorted(named)}; each is collected "
            "separately, so the trigger can see values from different polls. "
            "Have the appliance report the conclusion as one field, or derive it "
            "in a single item."
        )


def test_the_conclusions_the_triggers_use_are_single_fields(template):
    """The two triggers that used to combine items now read one each."""
    prototypes = {}
    for rule in template.get("discovery_rules") or []:
        for prototype in rule.get("item_prototypes") or []:
            prototypes[prototype["key"]] = prototype

    for key in ("vmbackup.vm.unprotected[{#VM}]", "vmbackup.vm.definition_missing[{#VM}]"):
        assert key in prototypes, f"{key} is missing from the item prototypes"

    triggers = {
        trigger["name"]: " ".join(trigger["expression"].split())
        for rule in template.get("discovery_rules") or []
        for trigger in rule.get("trigger_prototypes") or []
    }

    assert triggers["{#VM}: scheduled but never backed up"].endswith(
        "vmbackup.vm.unprotected[{#VM}])=1"
    )
    assert triggers["{#VM}: VM definition missing from the backup"].endswith(
        "vmbackup.vm.definition_missing[{#VM}])=1"
    )


def test_the_boot_check_items_read_fields_the_monitor_payload_sends(
    template, payload
):
    """Named explicitly, because these are the ones M1 added."""
    for key in (
        "vmbackup.bootchecks.enabled",
        "vmbackup.bootchecks.checked",
        "vmbackup.bootchecks.passed",
        "vmbackup.bootchecks.failed",
        "vmbackup.bootchecks.inconclusive",
    ):
        item = next(
            (entry for entry in template["items"] if entry["key"] == key), None
        )
        assert item is not None, f"item {key} is missing from the template"
        path = item["preprocessing"][0]["parameters"][0]
        value = resolve(path, payload, first_vm(payload))
        assert value is not None, f"{key}: {path} is null"


def test_the_read_cost_item_resolves_and_is_informational(template, payload):
    """An unmapped image is slow, not broken.

    It has no trigger on purpose. The repository verifies correctly either way,
    so an alarm here would be an alarm about speed, and the fix — build the maps
    — is something an operator does when the sweep stops fitting in a night.
    """
    item = next(
        (entry for entry in template["items"] if entry["key"] == "vmbackup.reading.unmapped"),
        None,
    )
    assert item is not None, "the read-cost item is missing from the template"
    path = item["preprocessing"][0]["parameters"][0]
    assert path == "$.summary.reading_unmapped"
    assert resolve(path, payload, first_vm(payload)) is not None
    assert not item.get("triggers"), "the read cost is informational"


def test_only_the_failure_verdict_alarms(template):
    """A check that proved nothing must not raise the same alarm as a check that
    proved the machine does not boot.

    Inconclusive is what a guest without VMware Tools looks like, and it is the
    common case on a real inventory. Alarming on it would train an operator to
    ignore the alarm, which is worse than not having one — and the fix is to
    install Tools, not to restore anything.
    """
    for key in (
        "vmbackup.bootchecks.enabled",
        "vmbackup.bootchecks.checked",
        "vmbackup.bootchecks.passed",
        "vmbackup.bootchecks.inconclusive",
    ):
        item = next(entry for entry in template["items"] if entry["key"] == key)
        assert not item.get("triggers"), f"{key} should be informational"

    failed = next(
        entry for entry in template["items"] if entry["key"] == "vmbackup.bootchecks.failed"
    )
    trigger = failed["triggers"][0]
    assert trigger["expression"].endswith("vmbackup.bootchecks.failed)>0")
    named = re.findall(r"vmbackup\.bootchecks\.[a-z_]+", trigger["expression"])
    assert named == ["vmbackup.bootchecks.failed"], (
        f"the did-not-boot alarm reads {named}; it must decide on one value, or it "
        "can be evaluated against a mixture of polls"
    )


def test_the_site_boot_check_items_read_fields_the_monitor_payload_sends(
    template, payload
):
    """A remote site's images: the one claim a digest cannot make.

    Both items are FLOAT because a site whose agent does not report boot checks
    sends -1, and an UNSIGNED item would go unsupported on it -- silently, which
    is the failure this file exists to prevent.
    """
    for key in (
        "vmbackup.sites.bootcheck_failed",
        "vmbackup.sites.bootcheck_unproved",
    ):
        item = next(
            (entry for entry in template["items"] if entry["key"] == key), None
        )
        assert item is not None, f"item {key} is missing from the template"
        assert item["value_type"] == "FLOAT", f"{key} must carry the -1 sentinel"
        path = item["preprocessing"][0]["parameters"][0]
        assert resolve(path, payload, first_vm(payload)) is not None


def test_only_a_site_boot_failure_alarms(template):
    """Unproved is the normal state; a check that ran and failed is the fault.

    Capturing is a full every time on client Hyper-V, so the held image is
    normally unproved -- an alarm there would never clear and would train an
    operator to ignore this whole group. A verdict that ran and did not pass is
    a real fact: the bytes restore and do not start.
    """
    unproved = next(
        entry
        for entry in template["items"]
        if entry["key"] == "vmbackup.sites.bootcheck_unproved"
    )
    assert not unproved.get("triggers"), "the unproved count is informational"

    failed = next(
        entry
        for entry in template["items"]
        if entry["key"] == "vmbackup.sites.bootcheck_failed"
    )
    trigger = failed["triggers"][0]
    assert trigger["expression"].endswith("vmbackup.sites.bootcheck_failed)>0")
    named = re.findall(r"vmbackup\.sites\.bootcheck_[a-z]+", trigger["expression"])
    assert named == ["vmbackup.sites.bootcheck_failed"], (
        f"the did-not-boot alarm reads {named}; it must decide on one value, so a "
        "sentinel of -1 cannot fire and no mixture of polls can be evaluated"
    )


def test_an_image_that_cannot_be_proved_is_its_own_alarm(template):
    """Not unproved -- unprovable -- and the difference earns a trigger.

    An unproved image is the normal state of a fresh capture and must not alarm.
    An *unprovable* one is a guest with no working agent: no check can ever pass,
    the check refuses to run, and the action is on the guest. Its trigger decides
    on its own item so a -1 sentinel cannot fire and no mixture of polls is read.
    """
    item = next(
        entry for entry in template["items"]
        if entry["key"] == "vmbackup.sites.bootcheck_unprovable"
    )
    assert item["value_type"] == "FLOAT", "the -1 sentinel has to fit"
    assert item["preprocessing"][0]["parameters"] == [
        "$.summary.sites_bootcheck_unprovable"
    ]

    trigger = item["triggers"][0]
    assert trigger["expression"].endswith("vmbackup.sites.bootcheck_unprovable)>0")
    assert re.fullmatch(r"vmbackup\.sites\.bootcheck_[a-z]+", 
                        re.search(r"vmbackup\.sites\.bootcheck_[a-z]+", trigger["expression"]).group(0))
    assert "agent" in trigger["description"].lower(), (
        "the alarm has to say what to do about it"
    )
    assert "re-running the check will not help" in trigger["description"]


def test_the_site_items_read_the_sites_summary_not_a_local_one(template):
    """The sites live 300 miles away; `vms` there is not `vms` here.

    Four site items differ only by a word from local ones (`sites_errors` beside
    `bootchecks_failed`), so a copy-paste can point a site item at this
    appliance's own inventory. The keys give it away: the sites summary is the
    only block whose fields are all prefixed `sites_`.
    """
    paths = {
        item["key"]: item["preprocessing"][0]["parameters"][0]
        for item in template["items"]
        if item["key"].startswith("vmbackup.sites.")
    }
    assert paths, "the site items are missing"

    wrong = {
        key: path
        for key, path in paths.items()
        if not path.startswith("$.summary.sites_")
    }
    assert not wrong, (
        "site items must read the appliance's sites summary, never a local "
        f"measurement: {wrong}"
    )


def test_the_leftover_restore_item_resolves_and_is_informational(template, payload):
    """A failed restore that cleaned up after itself is not an alarm.

    The count is local — whether a VM is really registered takes a vSphere lookup
    — so it is a "nobody has looked yet" number, and a scan that finds nothing
    clears it. A trigger would fire on every failed new-VM restore until then.
    """
    item = next(
        (entry for entry in template["items"] if entry["key"] == "vmbackup.leftovers.suspects"),
        None,
    )
    assert item is not None, "the leftover-restore item is missing from the template"
    path = item["preprocessing"][0]["parameters"][0]
    assert path == "$.summary.leftovers_suspects"
    assert resolve(path, payload, first_vm(payload)) is not None
    assert not item.get("triggers"), "leftover restores are informational"


def test_the_sweep_duration_is_published_with_a_threshold(template, payload):
    """E21's payoff, watched: the sweep went from 2h42m to 15 minutes.

    The item is what says whether checking the repository still fits in a night.
    It jumps back to hours if the data maps are lost — a repository copied
    without them, a restored appliance — so the trigger is the early warning for
    exactly the regression the maps fixed.
    """
    item = next(
        (entry for entry in template["items"] if entry["key"] == "vmbackup.scrub.seconds"),
        None,
    )
    assert item is not None, "the sweep-duration item is missing from the template"
    path = item["preprocessing"][0]["parameters"][0]
    assert path == "$.scrub.seconds"
    assert resolve(path, payload, first_vm(payload)) is not None
    assert item["units"] == "s"
    assert item["value_type"] == "FLOAT", (
        "a sweep is 904.27 seconds, not 904: truncating it would hide a sweep that "
        "was fast for its size"
    )

    trigger = item["triggers"][0]
    assert trigger["priority"] == "WARNING"
    named = re.findall(r"vmbackup\.[a-z_.]+", trigger["expression"])
    assert named == ["vmbackup.scrub.seconds"], (
        f"the sweep-duration alarm reads {named}; it must decide on one value"
    )
    assert "{$VMBACKUP.SCRUB.SECONDS.MAX}" in trigger["expression"]

    macros = {macro["macro"]: macro["value"] for macro in template["macros"]}
    assert "{$VMBACKUP.SCRUB.SECONDS.MAX}" in macros
    # An hour: six times the sweep measured with maps (904 s) and a third of what
    # it took without them (9,733 s), so it fires long before a sweep stops
    # fitting in a night and never on the normal one.
    assert 3600 == int(macros["{$VMBACKUP.SCRUB.SECONDS.MAX}"])


def test_the_duplicate_bytes_item_resolves_and_is_informational(template, payload):
    """36% of this repository is the same content stored twice.

    No trigger on purpose. The copies are valid backups of the newest chain; they
    are simply not needed twice, and what to do about it is a storage decision
    rather than a fault. The item is the figure that decision needs.
    """
    item = next(
        (
            entry
            for entry in template["items"]
            if entry["key"] == "vmbackup.repository.duplicate.bytes"
        ),
        None,
    )
    assert item is not None, "the duplicate-bytes item is missing from the template"
    path = item["preprocessing"][0]["parameters"][0]
    assert path == "$.summary.held_duplicate_bytes"
    assert item["units"] == "B"
    assert resolve(path, payload, first_vm(payload)) is not None
    assert not item.get("triggers"), "duplicate bytes are informational"


def test_the_site_schedule_items_read_fields_the_monitor_payload_sends(
    template, payload
):
    """A site's schedule: the difference between images and protection.

    Both are FLOAT for the same reason the boot-check items are: an agent that
    does not report schedules sends -1, and an UNSIGNED item would go unsupported
    on it — silently, which is what this file exists to prevent.
    """
    for key in ("vmbackup.sites.vms_overdue", "vmbackup.sites.vms_never"):
        item = next(
            (entry for entry in template["items"] if entry["key"] == key), None
        )
        assert item is not None, f"item {key} is missing from the template"
        assert item["value_type"] == "FLOAT", f"{key} must carry the -1 sentinel"
        path = item["preprocessing"][0]["parameters"][0]
        assert resolve(path, payload, first_vm(payload)) is not None


def test_the_site_schedule_triggers_read_one_item_each(template):
    """Overdue and never-captured are different faults and are decided apart.

    A trigger combining them could be evaluated against a mixture of polls, and
    the two need different severities anyway: one VM that has missed a slot is a
    late backup, one that has never been captured at all means the pushes have
    probably never worked.
    """
    overdue = next(
        entry for entry in template["items"] if entry["key"] == "vmbackup.sites.vms_overdue"
    )
    never = next(
        entry for entry in template["items"] if entry["key"] == "vmbackup.sites.vms_never"
    )

    for item, suffix in ((overdue, "overdue"), (never, "never")):
        trigger = item["triggers"][0]
        assert trigger["expression"].endswith(f"vmbackup.sites.vms_{suffix})>0")
        named = re.findall(r"vmbackup\.sites\.[a-z_]+", trigger["expression"])
        assert named == [f"vmbackup.sites.vms_{suffix}"], (
            f"the {suffix} alarm reads {named}; it must decide on one value"
        )
    assert never["triggers"][0]["priority"] == "WARNING", (
        "a schedule that has not had its first slot yet is not an emergency"
    )



def test_every_site_alarm_is_per_site_and_names_it(template):
    """A sweep or share alarm about "a site" without saying which is half an alarm.

    The estate-wide totals for these stay informational, so the per-site
    triggers are the only ones and nothing fires twice for the same fault.
    """
    rule = next(r for r in template["discovery_rules"] if r["key"] == "vmbackup.sites.discovery")
    triggers = {t["expression"].split("/")[-1]: t for t in rule["trigger_prototypes"]}

    assert triggers["vmbackup.site.scrub_bad[{#SITE}])>0"]["priority"] == "DISASTER"
    assert triggers["vmbackup.site.scrub_stalled[{#SITE}])=1"]["priority"] == "AVERAGE"
    assert triggers["vmbackup.site.share_bad[{#SITE}])=1"]["priority"] == "AVERAGE"
    assert triggers["vmbackup.site.proxmox_bad[{#SITE}])=1"]["priority"] == "AVERAGE"
    for trigger in rule["trigger_prototypes"]:
        assert "{#SITE}" in trigger["name"]
    for key in ("vmbackup.sites.scrub_bad", "vmbackup.sites.scrub_stalled",
                "vmbackup.sites.share_bad", "vmbackup.sites.proxmox_bad"):
        item = next(entry for entry in template["items"] if entry["key"] == key)
        assert not item.get("triggers"), f"{key} is the total; the alarm is per site"


def test_the_site_discovery_is_not_the_first_rule(template):
    """Several tests read the per-VM rule as discovery_rules[0]."""
    assert template["discovery_rules"][0]["key"] == "vmbackup.vms.discovery"


def test_the_new_estate_alarms_exist(template):
    expected = {
        "vmbackup.sites.never_reported": "WARNING",
        "vmbackup.sites.pending": "WARNING",
        "vmbackup.vms.unrestorable": "HIGH",
        "vmbackup.snapshots.old": "WARNING",
    }
    for key, priority in expected.items():
        item = next(entry for entry in template["items"] if entry["key"] == key)
        assert [t["priority"] for t in item["triggers"]] == [priority], key



def test_a_vm_never_backed_up_has_its_null_age_discarded(template):
    """JSONPATH returns a JSON null as the text "null", not as an error.

    So `error_handler: DISCARD_VALUE` on that step never runs, the text reaches a
    numeric item, and the item goes unsupported for every VM that has never had
    a successful backup - five of them on 2026-10-07. A step that fails on
    exactly "null" and discards is what keeps those items quiet.
    """
    rule = template["discovery_rules"][0]
    item = next(p for p in rule["item_prototypes"] if p["key"] == "vmbackup.vm.last_success_age[{#VM}]")
    steps = item["preprocessing"]

    assert [s["type"] for s in steps] == ["JSONPATH", "NOT_MATCHES_REGEX"]
    assert steps[1]["parameters"] == ["^null$"]
    assert steps[1]["error_handler"] == "DISCARD_VALUE"
    assert not steps[1].get("error_handler_params")
