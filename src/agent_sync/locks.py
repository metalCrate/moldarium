"""File locks, which the operating system releases even if a process is killed.

Provider slots are handed out under the gate lock. A waiter that must queue
takes a FIFO ticket in ``queue/`` and keeps it locked; admission considers only
the oldest live ticket, so a ticket whose owner died or cancelled (unlocked)
is reaped by the next admission pass. Waiters from an older AgentSync still
race for slots directly, so ordering holds among ticketed waiters only; D26's
"order is not guaranteed" is unchanged for mixed versions.
"""

from __future__ import annotations

import os
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Callable


def try_lock(handle) -> bool:
    """Lock an open file without waiting; closing the file releases the lock."""
    try:
        if os.name == "nt":
            import msvcrt

            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    return True


@contextmanager
def _gate(directory: Path):
    """Hold the provider admission mutex; closing the file releases it."""
    with open(directory / "gate", "ab+") as gate:
        while not try_lock(gate):
            time.sleep(0.02)
        yield


def _take_slot_locked(directory: Path, limit: int):
    """Return a locked slot file while the gate is already held, if available."""
    # Count all used slots, not just the first ones: the limit may have
    # been lowered while sessions were running.
    used, free = 0, None
    for path in sorted(directory.glob("*.slot")):
        handle = open(path, "ab+")
        if not try_lock(handle):
            used += 1
            handle.close()
        elif free is None:
            free = handle
        else:
            handle.close()
    if used >= limit:
        if free is not None:
            free.close()
        return None
    if free is None:
        free = open(directory / f"{used}.slot", "ab+")
        if not try_lock(free):  # cannot happen while we hold the gate
            free.close()
            return None
    return free


def _tickets(directory: Path) -> list[tuple[int, Path]]:
    """Queue tickets in FIFO order; foreign file names are ignored."""
    found = []
    for path in (directory / "queue").glob("*.wait"):
        try:
            found.append((int(path.stem.partition("-")[0]), path))
        except ValueError:
            continue
    found.sort()
    return found


def _take_ticket(directory: Path, identity: str | None):
    """Create and lock the next ticket; the gate must be held.

    The ticket carries only a caller label (default: this process, with no
    paths or credentials). Its lock proves the owner is alive: the OS releases
    it if the process exits, and cancellation closes it explicitly. Byte 0 is
    a space held by the lock — Windows byte-range locks are mandatory, so a
    reader skips it to read the label while the owner lives.
    """
    queue = directory / "queue"
    queue.mkdir(exist_ok=True)
    tickets = _tickets(directory)
    seq = tickets[-1][0] + 1 if tickets else 0
    # A cancelled owner may unlink after another process reaps its ticket.
    # Keep filenames unique even when an empty queue restarts at sequence 0.
    path = queue / f"{seq}-{uuid.uuid4().hex}.wait"
    handle = open(path, "xb+")
    label = (
        identity if identity is not None
        else f"pid:{os.getpid()}:{uuid.uuid4().hex[:8]}"
    )
    handle.write(b" " + label.encode("utf-8") + b"\n")
    handle.flush()
    if not try_lock(handle):  # cannot happen: a fresh name under the gate
        handle.close()
        raise OSError(f"cannot lock queue ticket {path.name}")
    return path, handle


def _drop_ticket(ticket) -> None:
    """Release and remove our own ticket (on admission or cancellation)."""
    path, handle = ticket
    handle.close()
    try:
        path.unlink()
    except OSError:
        # Windows may refuse while a probe holds it open; the ticket is
        # unlocked now, so the next admission pass reaps it.
        pass


def _admit(directory: Path, limit: int, ticket):
    """Under the gate: reap dead tickets, then take a slot if *ticket* is the
    oldest live waiter — or, with no ticket, if nobody is waiting."""
    mine = ticket[0] if ticket is not None else None
    older_live = False
    for seq, path in _tickets(directory):
        if path == mine:
            continue  # our own ticket, locked by us
        try:
            # A live ticket always has its label written before the lock, so
            # a zero-length one is a crash between create and write, not a
            # live owner (and try_lock on empty files is unreliable on Windows).
            empty = path.stat().st_size == 0
            probe = None if empty else open(path, "r+b")
        except FileNotFoundError:
            continue  # a cancelled owner removed it outside the gate
        if empty or try_lock(probe):
            if probe is not None:
                probe.close()
            try:
                path.unlink()
            except OSError:
                pass
        else:
            probe.close()
            if mine is None or seq < int(mine.stem.partition("-")[0]):
                older_live = True
    if older_live:
        return None
    return _take_slot_locked(directory, limit)


@contextmanager
def slot(
    directory: Path, limit: int, on_wait: Callable[[], None], poll: float = 2,
    *, identity: str | None = None,
):
    """Hold one of *limit* slots for the block, waiting until one is free.

    A waiter that must queue takes a FIFO ticket and is admitted oldest-first
    under the gate. Ctrl+C (or any error) removes the ticket; a killed process
    leaves it unlocked for the next admission pass to reap. Closing the slot
    handle releases the capacity, as before.
    """
    directory.mkdir(parents=True, exist_ok=True)
    ticket = None
    handle = None
    try:
        with _gate(directory):
            handle = _admit(directory, limit, None)
            if handle is None:
                ticket = _take_ticket(directory, identity)
        if handle is None:
            on_wait()
            while handle is None:
                time.sleep(poll)
                with _gate(directory):
                    handle = _admit(directory, limit, ticket)
                    if handle is not None:
                        _drop_ticket(ticket)
                        ticket = None
        yield
    finally:
        if handle is not None:
            handle.close()
        if ticket is not None:
            _drop_ticket(ticket)
