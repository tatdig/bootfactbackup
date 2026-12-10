"""One boot check of a VM at a time (vmbackup.checklock)."""

from __future__ import annotations

import threading

from vmbackup import checklock


def test_a_second_check_of_the_same_vm_waits_and_says_so():
    order, said = [], []
    first_in, let_go = threading.Event(), threading.Event()

    def first():
        with checklock.one_check("deb12-bios-bootcheck"):
            order.append("first in")
            first_in.set()
            let_go.wait(10)
            order.append("first out")

    def second():
        with checklock.one_check("deb12-bios-bootcheck", log=said.append):
            order.append("second in")

    one = threading.Thread(target=first)
    one.start()
    assert first_in.wait(10)
    two = threading.Thread(target=second)
    two.start()
    two.join(0.3)
    assert two.is_alive() and order == ["first in"]
    let_go.set()
    one.join(10)
    two.join(10)
    assert order == ["first in", "first out", "second in"]
    assert said and "waiting" in said[0]


def test_checks_of_other_vms_are_not_held_up():
    with checklock.one_check("busy-uefi-bootcheck"):
        with checklock.one_check("lvm-raw-bootcheck"):
            pass
    assert checklock.lock_path("a b/c-bootcheck").name == "a-b-c-bootcheck.lock"
