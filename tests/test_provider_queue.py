"""FIFO provider-slot admission: tickets, crash recovery, cancellation (TASK-017).

Threads cover ordering, capacity and cleanup; real subprocesses cover the
cross-process handoff and a killed waiter, using the same OS file locks the
launcher windows rely on. No network, no project database.
"""

import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from agent_sync import locks

# A waiter that records its admission order and exits, freeing its slot.
WAITER = (
    "import sys\n"
    "from pathlib import Path\n"
    "from agent_sync import locks\n"
    "name, directory, limit, order = sys.argv[1:5]\n"
    "with locks.slot(Path(directory), int(limit),\n"
    "                lambda: print('wait', flush=True), 0.05, identity=name):\n"
    "    print('on', flush=True)\n"
    "    with open(order, 'a', encoding='utf-8') as handle:\n"
    "        handle.write(name + '\\n')\n"
)

# A holder that keeps its slot until killed (the OS then releases the lock).
HOLDER = (
    "import sys\n"
    "from pathlib import Path\n"
    "from agent_sync import locks\n"
    "with locks.slot(Path(sys.argv[1]), int(sys.argv[2]),\n"
    "                lambda: print('wait', flush=True), 0.05):\n"
    "    print('on', flush=True)\n"
    "    sys.stdin.readline()\n"
)


@pytest.fixture
def spawn(tmp_path, cli_env):
    started = []

    def start(script, *args):
        process = subprocess.Popen(
            [sys.executable, "-c", script, *map(str, args)],
            env=cli_env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
        )
        started.append(process)
        return process

    yield start
    for process in started:
        if process.poll() is None:
            process.kill()
        process.communicate()


def tickets(directory):
    return sorted(
        (directory / "queue").glob("*.wait"),
        key=lambda path: int(path.stem.partition("-")[0]),
    )


def ticket_label(path):
    with open(path, "rb") as handle:
        handle.seek(1)  # byte 0 is the owner's lock (mandatory on Windows)
        return handle.read().decode("utf-8")


def wait_for_ticket_count(directory, count):
    deadline = time.monotonic() + 10
    while len(tickets(directory)) < count:
        assert time.monotonic() < deadline, "ticket was never created"
        time.sleep(0.005)


def holding(directory, limit, release, held):
    with locks.slot(directory, limit, lambda: None, 0.01):
        held.set()
        assert release.wait(10)


def start_holder(directory, limit):
    release, held = threading.Event(), threading.Event()
    thread = threading.Thread(
        target=holding, args=(directory, limit, release, held), daemon=True
    )
    thread.start()
    assert held.wait(5)
    return thread, release


def test_immediate_slot_creates_no_ticket(tmp_path):
    directory = tmp_path / "slots"
    waits = []
    with locks.slot(directory, 1, lambda: waits.append(1), 0.01):
        assert not (directory / "queue").exists()
    assert waits == []


def test_stale_cleanup_cannot_unlink_a_replacement_ticket(tmp_path):
    with locks._gate(tmp_path):
        old = locks._take_ticket(tmp_path, None)
    old[1].close()
    old[0].unlink()
    with locks._gate(tmp_path):
        replacement = locks._take_ticket(tmp_path, None)
    try:
        locks._drop_ticket(old)
        assert replacement[0].exists()
    finally:
        locks._drop_ticket(replacement)


def test_waiters_are_admitted_oldest_first(tmp_path):
    directory = tmp_path / "slots"
    holder, release = start_holder(directory, 1)
    order = []

    def waiter(name):
        with locks.slot(directory, 1, lambda: None, 0.01, identity=name):
            order.append(name)

    threads = []
    for name in ("a", "b", "c"):
        thread = threading.Thread(target=waiter, args=(name,))
        thread.start()
        threads.append(thread)
        # The ticket exists before the next waiter starts, fixing the order.
        wait_for_ticket_count(directory, len(threads))
    release.set()
    for thread in threads:
        thread.join(10)
    holder.join(10)
    assert order == ["a", "b", "c"]
    assert tickets(directory) == []


def test_younger_waiter_cannot_take_a_free_slot(tmp_path):
    """The oldest waiter polls slowly; a fast younger one must not pass it."""
    directory = tmp_path / "slots"
    holder, release = start_holder(directory, 1)
    order = []

    def waiter(name, poll):
        with locks.slot(directory, 1, lambda: None, poll, identity=name):
            order.append(name)

    slow = threading.Thread(target=waiter, args=("a", 0.5))
    slow.start()
    wait_for_ticket_count(directory, 1)
    fast = threading.Thread(target=waiter, args=("b", 0.01))
    fast.start()
    wait_for_ticket_count(directory, 2)
    release.set()  # the slot is free while the oldest waiter still sleeps
    slow.join(10)
    fast.join(10)
    holder.join(10)
    assert order == ["a", "b"]
    assert tickets(directory) == []


def test_capacity_under_contention(tmp_path):
    directory = tmp_path / "slots"
    active, peak = 0, []
    guard = threading.Lock()
    release = threading.Event()
    errors = []

    def work():
        nonlocal active
        try:
            with locks.slot(directory, 3, lambda: None, 0.01):
                with guard:
                    active += 1
                    peak.append(active)
                    if active == 3:
                        release.set()
                if not release.wait(10):
                    errors.append("three slots were not admitted together")
                # Keep admitted workers inside the slot briefly so an
                # over-admission bug has time to show up in peak.
                time.sleep(0.02)
                with guard:
                    active -= 1
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=work) for _ in range(12)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
        assert not thread.is_alive()
    assert not errors, errors
    assert len(peak) == 12 and max(peak) == 3
    assert tickets(directory) == []


def test_lowered_limit_counts_every_holder(tmp_path):
    directory = tmp_path / "slots"
    holders = [start_holder(directory, 2) for _ in range(2)]
    admitted, waits = threading.Event(), []

    def late():
        with locks.slot(directory, 1, lambda: waits.append(1), 0.01):
            admitted.set()

    thread = threading.Thread(target=late)
    thread.start()
    wait_for_ticket_count(directory, 1)
    holders[0][1].set()
    holders[0][0].join(10)
    time.sleep(0.1)  # several polls with one holder still running
    assert not admitted.is_set()
    holders[1][1].set()
    holders[1][0].join(10)
    thread.join(10)
    assert admitted.is_set() and waits == [1]
    assert tickets(directory) == []


def test_stale_tickets_do_not_block(tmp_path):
    directory = tmp_path / "slots"
    queue = directory / "queue"
    queue.mkdir(parents=True)
    # A dead owner's ticket, and a crash between create and write (size 0).
    (queue / "0.wait").write_text("pid:999999:dead\n", encoding="utf-8")
    (queue / "7.wait").write_bytes(b"")
    waits = []
    with locks.slot(directory, 1, lambda: waits.append(1), 0.01):
        assert tickets(directory) == []
    assert waits == []


def test_cancelled_waiter_removes_its_ticket(tmp_path):
    directory = tmp_path / "slots"
    holder, release = start_holder(directory, 1)

    def cancel():
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        with locks.slot(directory, 1, cancel, 0.01):
            pytest.fail("a full provider must not admit")
    assert tickets(directory) == []
    release.set()
    holder.join(10)
    waits = []
    with locks.slot(directory, 1, lambda: waits.append(1), 0.01):
        pass
    assert waits == []  # the cancelled run left nothing to wait behind


def test_interrupted_poll_removes_its_ticket(tmp_path, monkeypatch):
    directory = tmp_path / "slots"
    holder, release = start_holder(directory, 1)

    class InterruptedTime:
        def __init__(self):
            self.calls = 0

        def sleep(self, seconds):
            self.calls += 1
            if self.calls >= 2:
                raise KeyboardInterrupt
            time.sleep(seconds)

    monkeypatch.setattr(locks, "time", InterruptedTime())
    with pytest.raises(KeyboardInterrupt):
        with locks.slot(directory, 1, lambda: None, 0.01):
            pytest.fail("a full provider must not admit")
    monkeypatch.undo()
    assert tickets(directory) == []
    release.set()
    holder.join(10)


def test_repeated_cancellations_do_not_grow_the_queue(tmp_path):
    directory = tmp_path / "slots"
    holder, release = start_holder(directory, 1)

    def cancel():
        raise KeyboardInterrupt

    for _ in range(15):
        with pytest.raises(KeyboardInterrupt):
            with locks.slot(directory, 1, cancel, 0.01):
                pass
        assert tickets(directory) == []
    release.set()
    holder.join(10)


def test_ticket_metadata_is_only_a_label(tmp_path):
    directory = tmp_path / "slots"
    holder, release = start_holder(directory, 1)
    admitted = threading.Event()

    def waiter(identity):
        with locks.slot(directory, 1, lambda: None, 0.01, identity=identity):
            admitted.set()

    named = threading.Thread(target=waiter, args=("delegation:0123456789ab",))
    named.start()
    wait_for_ticket_count(directory, 1)
    default = threading.Thread(target=waiter, args=(None,))
    default.start()
    wait_for_ticket_count(directory, 2)
    first, second = tickets(directory)
    assert ticket_label(first) == "delegation:0123456789ab\n"
    assert ticket_label(second).startswith(f"pid:{os.getpid()}:")
    for path in (first, second):
        text = ticket_label(path)
        assert str(tmp_path) not in text and "API_KEY" not in text
    release.set()
    named.join(10)
    default.join(10)
    holder.join(10)
    assert tickets(directory) == []


def test_different_providers_do_not_block_each_other(tmp_path):
    release, held = threading.Event(), threading.Event()
    thread = threading.Thread(
        target=holding, args=(tmp_path / "a", 1, release, held), daemon=True
    )
    thread.start()
    assert held.wait(5)
    with locks.slot(tmp_path / "b", 1, lambda: pytest.fail("blocked"), 0.01):
        pass
    release.set()
    thread.join(10)


def test_cross_process_fifo_handoff(tmp_path, spawn):
    directory = tmp_path / "slots"
    order_file = tmp_path / "order.txt"
    holder = spawn(HOLDER, directory, 1)
    assert holder.stdout.readline() == "on\n"
    children = []
    for name in ("a", "b", "c"):
        child = spawn(WAITER, name, directory, 1, order_file)
        # "wait" is printed after the ticket is created and locked.
        assert child.stdout.readline() == "wait\n"
        children.append(child)
    holder.kill()  # the OS frees its slot; the queue must hand off in order
    for child in children:
        out, _ = child.communicate(timeout=30)
        assert out == "on\n"
    assert order_file.read_text(encoding="utf-8").split() == ["a", "b", "c"]
    assert tickets(directory) == []


def test_cross_process_crash_reaps_the_ticket(tmp_path, spawn):
    directory = tmp_path / "slots"
    order_file = tmp_path / "order.txt"
    holder = spawn(HOLDER, directory, 1)
    assert holder.stdout.readline() == "on\n"
    doomed = spawn(WAITER, "a", directory, 1, order_file)
    assert doomed.stdout.readline() == "wait\n"
    doomed.kill()
    doomed.communicate(timeout=30)
    assert len(tickets(directory)) == 1  # killed before it could clean up
    survivor = spawn(WAITER, "b", directory, 1, order_file)
    assert survivor.stdout.readline() == "wait\n"
    holder.kill()
    out, _ = survivor.communicate(timeout=30)
    assert out == "on\n"
    assert order_file.read_text(encoding="utf-8").split() == ["b"]
    assert tickets(directory) == []  # the dead ticket was reaped, not inherited
