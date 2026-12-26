#!/usr/bin/env python3
"""Cross-process AdsPower API throttle.

The AdsPower Local API allows roughly one request per second.  The QA runner,
every qa_hover subprocess, and the web control server share this lock file so
their combined request rate stays under the limit, which avoids the frequent
``AggregateError``.

Instead of sleeping while holding the lock, each caller *reserves* a future
slot, releases the lock, and sleeps outside it.  A second check at wake-up
marks the actual execution time, so a caller that was descheduled cannot make
two requests fire back-to-back.

The state lives in ``state/api_throttle`` (two values: reserved slot and last
execution) and the mutex in ``state/api_throttle.lock``.  Keeping them
separate means the Windows ``msvcrt.locking`` byte range is never truncated
while it is held.
"""
from __future__ import annotations

import os
import random
import threading
import time

from paths import THROTTLE, THROTTLE_LOCK, ensure_state

THROTTLE_FILE = str(THROTTLE)
LOCK_FILE = str(THROTTLE_LOCK)
MIN_INTERVAL = 1.1
# The lock is only held for a few reads/writes, so a short acquisition
# deadline is plenty even with a dozen processes.
LOCK_WAIT = 30.0
LOCK_RETRY = 0.03

# msvcrt byte-range locks are per-process: a second thread locking the same
# byte gets OSError errno 36 (EDEADLK) instead of waiting.  Serialize threads
# so the cross-process lock is only ever contended between processes.
_thread_lock = threading.Lock()

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None

try:
    import msvcrt
except ImportError:  # pragma: no cover - POSIX
    msvcrt = None


def _read_state() -> tuple[float, float]:
    """Return (reserved_slot, last_execution)."""
    try:
        with open(THROTTLE_FILE, "r", encoding="ascii") as fh:
            parts = (fh.read() or "").split()
        reserved = float(parts[0]) if parts else 0.0
        executed = float(parts[1]) if len(parts) > 1 else 0.0
        return reserved, executed
    except (OSError, ValueError):
        return 0.0, 0.0


def _write_state(reserved: float, executed: float) -> None:
    tmp = f"{THROTTLE_FILE}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="ascii") as fh:
        fh.write(f"{reserved:.6f} {executed:.6f}")
    os.replace(tmp, THROTTLE_FILE)


def _reserve_slot(min_interval: float) -> float:
    """Reserve the next API slot and return the wall-clock time to use it.

    Must be called with the cross-process lock held.  Writing the *reserved*
    time lets concurrent processes queue up future slots immediately instead
    of each sleeping while holding the lock.
    """
    now = time.time()
    reserved, executed = _read_state()
    step = min_interval * random.uniform(1.0, 1.05)
    slot = max(now, reserved + step, executed + min_interval)
    _write_state(slot, executed)
    return slot


def _claim_execution(min_interval: float) -> float:
    """Mark now as the execution time, or return seconds still to wait.

    Must be called with the cross-process lock held.  This is the guard that
    keeps actual executions at least ``min_interval`` apart even when a
    process wakes late or early relative to its reserved slot.
    """
    now = time.time()
    reserved, executed = _read_state()
    if now >= executed + min_interval:
        _write_state(reserved, now)
        return 0.0
    return executed + min_interval - now


def _sleep_until(slot: float) -> None:
    while True:
        wait = slot - time.time()
        if wait <= 0:
            return
        time.sleep(min(wait, 0.5))


def _acquire_msvcrt(fh) -> None:
    deadline = time.time() + LOCK_WAIT
    while True:
        fh.seek(0)
        try:
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            return
        except OSError:
            if time.time() >= deadline:
                raise
            time.sleep(random.uniform(LOCK_RETRY * 0.6, LOCK_RETRY * 1.6))


def _with_lock(fn):
    """Run ``fn`` while holding the cross-process lock."""
    if fcntl is not None:
        with open(LOCK_FILE, "a+", encoding="ascii") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            try:
                return fn()
            finally:
                fcntl.flock(fh, fcntl.LOCK_UN)
    if msvcrt is not None:
        with open(LOCK_FILE, "a+b") as fh:
            fh.seek(0, os.SEEK_END)
            if fh.tell() == 0:
                fh.write(b"\0")
                fh.flush()
            _acquire_msvcrt(fh)
            try:
                return fn()
            finally:
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
    return fn()


def api_throttle(min_interval: float = MIN_INTERVAL) -> None:
    ensure_state()
    with _thread_lock:
        slot = _with_lock(lambda: _reserve_slot(min_interval))
    # Sleep outside the lock so waiters never starve each other.
    _sleep_until(slot)
    while True:
        with _thread_lock:
            wait = _with_lock(lambda: _claim_execution(min_interval))
        if wait <= 0:
            return
        time.sleep(min(wait, 0.5))
