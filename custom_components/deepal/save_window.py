"""Fixed-deadline delayed saves for Home Assistant stores.

``Store.async_delay_save`` is a trailing debounce: every call moves the write
further away, so data that changes more often than the delay is never written.
The helper here opens a window on the first request and passes the remaining
time on later ones, so the write keeps its deadline. The store's data function
is still called when the write runs, so it saves the latest state, and Home
Assistant's final write on shutdown still applies.

No Home Assistant imports, so the charging tracker can use it in its tests.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any


def delay_save_by_deadline(
    store: Any,
    data_func: Callable[[], Any],
    delay: float,
    deadline: float | None,
) -> float:
    """Request a delayed save that is written by ``deadline`` at the latest.

    Returns the deadline of the current window, which the caller keeps and
    passes back on the next request. A missing or past deadline opens a new
    window of ``delay`` seconds.
    """
    now = time.monotonic()
    if deadline is None or now >= deadline:
        deadline = now + delay
    store.async_delay_save(data_func, max(0.0, deadline - now))
    return deadline
