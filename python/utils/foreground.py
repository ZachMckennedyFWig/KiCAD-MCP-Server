"""Foreground-work tracking, so speculative background work yields to real work.

The symbol-library warm-up (``commands/library_symbol.py``) parses every installed
``.kicad_sym`` file on a daemon thread when the worker starts. That is pure-Python work that
holds the GIL, and geometry-heavy commands (shapely / numpy loops in the completion,
escape-planning and power tools) ran about 50x slower while it was going, i.e. for the first
minutes of a fresh server. Commands and async jobs mark themselves busy with :func:`busy`;
the warm-up calls :func:`wait_until_idle` between libraries, so it only runs while the worker
is idle.
"""

from __future__ import annotations

import threading
import time
from contextlib import contextmanager
from typing import Iterator, Optional

_lock = threading.Lock()
_active = 0


@contextmanager
def busy() -> Iterator[None]:
    """Mark the enclosed block as foreground work (nests; thread-safe)."""
    global _active
    with _lock:
        _active += 1
    try:
        yield
    finally:
        with _lock:
            _active -= 1


def is_busy() -> bool:
    """Whether any command or job is running."""
    return _active > 0


def wait_until_idle(poll: float = 0.05, max_wait: Optional[float] = None) -> bool:
    """Block while foreground work runs. Returns False if ``max_wait`` ran out first."""
    deadline = None if max_wait is None else time.monotonic() + max_wait
    while _active > 0:
        if deadline is not None and time.monotonic() >= deadline:
            return False
        time.sleep(poll)
    return True
