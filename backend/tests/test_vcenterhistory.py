"""vCenter's own tasks and events for a support bundle (vmbackup.vcenterhistory,
support's G5, 2026-11-03): read a page at a time, repeated events counted."""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace

from vmbackup import vcenterhistory as vh

AT = datetime(2026, 11, 3, 12, tzinfo=timezone.utc)


class Collector:
    def __init__(self, items):
        self.items, self.destroyed = list(items), False

    def read(self, count):
        page, self.items = self.items[:count], self.items[count:]
        return page

    def DestroyCollector(self):  # noqa: N802 - vSphere's name
        self.destroyed = True


def test_a_collector_is_read_to_the_end_and_destroyed_keeping_the_newest(monkeypatch):
    monkeypatch.setattr(vh, "PAGE", 3)
    collector = Collector(range(10))
    assert vh._drain(collector, lambda c, n: c.read(n), most=4) == [6, 7, 8, 9]
    assert collector.destroyed


def test_a_task_says_what_on_which_vm_who_and_how_it_ended():
    task = SimpleNamespace(startTime=AT, completeTime=AT, descriptionId="vm.Snapshot.remove", entityName="w11",
                           state="error", error=SimpleNamespace(localizedMessage="An error occurred while "
                                                                "consolidating disks"),
                           reason=SimpleNamespace(userName="VSPHERE.LOCAL\\vmbackup"))
    assert vh.task_view(task) == {"started_utc": "2026-11-03T12:00:00Z", "finished_utc": "2026-11-03T12:00:00Z",
                                  "task": "vm.Snapshot.remove", "vm": "w11", "state": "error",
                                  "error": "An error occurred while consolidating disks",
                                  "by": "VSPHERE.LOCAL\\vmbackup"}


def test_an_event_said_again_and_again_is_kept_five_times_then_counted():
    """4,319 failed logins in 3 days were 94% of this vCenter's events (2026-11-03)."""
    login = SimpleNamespace(createdTime=AT, fullFormattedMessage="Cannot login administrator@lab@10.0.0.9",
                            userName="administrator@lab", vm=None, host=None)
    reconfig = SimpleNamespace(createdTime=AT, fullFormattedMessage="Reconfigured w11", userName="vmbackup",
                               vm=SimpleNamespace(name="w11"), host=SimpleNamespace(name="esx1"))
    events = [vh.event_view(login) for _ in range(40)] + [vh.event_view(reconfig)]
    kept, repeated = vh.collapse(events)
    assert len(kept) == 6 and kept[-1]["vm"] == "w11" and kept[-1]["host"] == "esx1"
    assert repeated == [{"event": "SimpleNamespace", "vm": "", "message": "Cannot login administrator@lab@10.0.0.9",
                         "count": 40, "first_utc": "2026-11-03T12:00:00Z", "last_utc": "2026-11-03T12:00:00Z"}]


class Stuck:
    """A collector as vCenter's behaves with an event the library cannot read
    (2026-11-04: ``ContentLibraryItem``): a page that holds it fails, and the
    cursor stays where it was, so every read after fails the same."""

    def __init__(self, events, begin):
        self.items = [e for e in events if e.createdTime >= begin]
        self.destroyed = False

    def read(self, count):
        page = self.items[:count]
        if any(getattr(e, "bad", False) for e in page):
            raise TypeError("ContentLibraryItem")
        self.items = self.items[count:]
        return page

    def DestroyCollector(self):  # noqa: N802 - vSphere's name
        self.destroyed = True


def _events(bad_at=()):
    from datetime import timedelta
    return [SimpleNamespace(key=i, createdTime=AT + timedelta(minutes=i), bad=i in bad_at) for i in range(60)]


def test_an_unreadable_event_is_stepped_over_and_the_rest_kept(monkeypatch):
    from datetime import timedelta
    monkeypatch.setattr(vh, "PAGE", 7)
    events = _events(bad_at={20, 41})
    made = []
    def make(begin):
        made.append(Stuck(events, begin))
        return made[-1]
    found, skipped = vh._drain_events(make, lambda c, n: c.read(n), AT, AT + timedelta(hours=2))
    keys = {e.key for e in found}
    assert keys == set(range(60)) - {20, 41}, "only the two unreadable events are missing"
    assert [(s["after_utc"], s["until_utc"]) for s in skipped] == [
        ("2026-11-03T12:19:00Z", "2026-11-03T12:20:01Z"), ("2026-11-03T12:40:00Z", "2026-11-03T12:41:01Z")]
    assert all(s["error"] == "TypeError: ContentLibraryItem" for s in skipped)
    assert all(c.destroyed for c in made)


def test_a_second_unreadable_event_does_not_hide_the_readable_ones_before_it(monkeypatch):
    """Bundle 20261107T153028Z: halving from the end probed past the second
    unreadable event, failed there, and left out the 30 readable events between."""
    from datetime import timedelta
    monkeypatch.setattr(vh, "PAGE", 7)
    events = _events(bad_at={20, 23})       # halving from 14:00 probed 12:22:07 and failed there
    found, skipped = vh._drain_events(lambda begin: Stuck(events, begin), lambda c, n: c.read(n), AT,
                                      AT + timedelta(hours=2))
    assert {e.key for e in found} == set(range(60)) - {20, 23}
    assert [(s["after_utc"], s["until_utc"]) for s in skipped] == [
        ("2026-11-03T12:19:00Z", "2026-11-03T12:20:01Z"), ("2026-11-03T12:22:00Z", "2026-11-03T12:23:01Z")]


class Short(Stuck):
    """vCenter's collector gives an empty page before the end when asked for one
    event (seen 2026-11-07: 1, 1, 1, 1, then nothing of 296)."""

    def read(self, count):
        if count == 1 and len(self.items) % 5 == 0:
            return []
        return super().read(count)


def test_an_empty_page_before_the_end_does_not_end_the_reading(monkeypatch):
    from datetime import timedelta
    monkeypatch.setattr(vh, "PAGE", 7)
    events = _events(bad_at={20})
    found, skipped = vh._drain_events(lambda begin: Short(events, begin), lambda c, n: c.read(n), AT,
                                      AT + timedelta(hours=2))
    assert {e.key for e in found} == set(range(60)) - {20}
    assert len(skipped) == 1


def test_without_an_unreadable_event_one_collector_reads_it_all(monkeypatch):
    from datetime import timedelta
    monkeypatch.setattr(vh, "PAGE", 7)
    made = []
    def make(begin):
        made.append(Stuck(_events(), begin))
        return made[-1]
    found, skipped = vh._drain_events(make, lambda c, n: c.read(n), AT, AT + timedelta(hours=2))
    assert [e.key for e in found] == list(range(60)) and skipped == [] and len(made) == 1


def test_too_many_unreadable_events_leave_the_rest_out_and_say_so(monkeypatch):
    from datetime import timedelta
    monkeypatch.setattr(vh, "PAGE", 7)
    monkeypatch.setattr(vh, "MOST_UNREADABLE", 2)
    events = _events(bad_at={10, 20, 30})
    found, skipped = vh._drain_events(lambda b: Stuck(events, b), lambda c, n: c.read(n), AT,
                                      AT + timedelta(hours=2))
    assert max(e.key for e in found) < 30
    assert skipped[-1]["error"] == "more than 2 unreadable events: the rest left out"
    assert skipped[-1]["until_utc"] == "2026-11-03T14:00:00Z"
