"""File locks, which the operating system releases even if a process is killed."""

from __future__ import annotations

import os
import time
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


def _take_slot(directory: Path, limit: int):
    """An open, locked slot file, or None if *limit* slots are in use."""
    with open(directory / "gate", "ab+") as gate:
        while not try_lock(gate):
            time.sleep(0.02)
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


@contextmanager
def slot(
    directory: Path, limit: int, on_wait: Callable[[], None], poll: float = 2
):
    """Hold one of *limit* slots for the block, waiting until one is free."""
    directory.mkdir(parents=True, exist_ok=True)
    handle = _take_slot(directory, limit)
    if handle is None:
        on_wait()
        while handle is None:
            time.sleep(poll)
            handle = _take_slot(directory, limit)
    with handle:
        yield
