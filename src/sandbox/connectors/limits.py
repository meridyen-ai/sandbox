"""
Bounds on what one query result, and all results being built, may hold.

A connector reads a result in batches and stops at one row more than the row
limit (that row is how truncation is told) or when the byte budget is spent.
The byte budget is an estimate of the memory the values take. A result costs
a few times that while it is turned into rows and JSON, and Python runs may use
up to half of the container, so all results together get a twelfth of it
(about 680 MB of 8 GB) and one result a thirty-second (256 MB).

The worst case in an 8 GB container, at the measured 2.65 bytes of memory per
counted byte: Python runs 4 GB, results in flight 682 MB x 2.65 = 1.8 GB, 24
PostgreSQL queries (eight sources of three) each holding one uninterrupted
read, which is not counted in flight, 24 x 16 MB x 2.65 = 1.0 GB, and 0.75 GB
for the rest of the process: 7.5 GB. Nothing caps the number of sources, so more
queries than that at once need more.

Settings override the derived values: ``SANDBOX_SQL_MAX_RESULT_MB`` (one
result) and ``SANDBOX_SQL_MAX_INFLIGHT_MB`` (all results not yet sent).
"""

from __future__ import annotations

import sys
import threading
from typing import Any, Callable, Iterable

from sandbox.core.config import get_config
from sandbox.core.env import env_int
from sandbox.core.exceptions import BusyError
from sandbox.core.memory import memory_limit_bytes

_MB = 1024 * 1024
# How much one batch is meant to hold, and the most rows asked for at once
# (a single-node Redshift cursor refuses more than 1000).
_BATCH_BYTES = 4 * _MB
_FIRST_BATCH = 50
_MAX_BATCH = 1000


def result_capacity() -> int:
    """What one result may hold."""
    default = max(32, memory_limit_bytes() // 32 // _MB)
    return env_int("SANDBOX_SQL_MAX_RESULT_MB", default) * _MB


def inflight_capacity() -> int:
    """What all results not yet sent may hold together."""
    default = max(64, memory_limit_bytes() // 12 // _MB)
    return env_int("SANDBOX_SQL_MAX_INFLIGHT_MB", default) * _MB


class InFlightBytes:
    """The process-wide count of result bytes read and not yet sent."""

    def __init__(self) -> None:
        self._lock = threading.RLock()  # release may run from the collector
        self.used = 0

    def take(self, size: int) -> None:
        capacity = inflight_capacity()
        with self._lock:
            if self.used + size > capacity:
                raise BusyError(
                    "The sandbox is holding as much query data as it can; "
                    "try again shortly, or select fewer rows or columns"
                )
            self.used += size

    def give_back(self, size: int) -> None:
        with self._lock:
            self.used = max(0, self.used - size)


in_flight = InFlightBytes()


def _value_bytes(value: Any) -> int:
    if isinstance(value, (list, tuple)):
        return sys.getsizeof(value) + sum(_value_bytes(v) for v in value)
    if isinstance(value, dict):
        return sys.getsizeof(value) + sum(_value_bytes(v) for v in value.values())
    return sys.getsizeof(value)


class ResultLimit:
    """The bounds of one result, and what it has read so far.

    ``shared`` counts the bytes against the process-wide budget; whoever
    passes it gives them back with :meth:`release` once the result is sent.
    """

    def __init__(
        self,
        max_rows: int | None = None,
        max_bytes: int | None = None,
        shared: InFlightBytes | None = None,
        timeout_seconds: int | None = None,
    ) -> None:
        self.max_rows = get_config().resource_limits.max_rows if max_rows is None else max_rows
        self.max_bytes = max_bytes or result_capacity()
        # How long the request allows, for drivers that enforce a limit per statement.
        self.timeout_seconds = timeout_seconds
        self._shared = shared
        self.rows: list[tuple[Any, ...]] = []
        self.bytes = 0
        self.truncated = False

    @property
    def batch_size(self) -> int:
        """Rows to ask for next: few until their width is known."""
        left = self.max_rows + 1 - len(self.rows)
        if not self.rows:
            return max(1, min(_FIRST_BATCH, left))
        return max(1, min(_MAX_BATCH, left, _BATCH_BYTES * len(self.rows) // max(1, self.bytes)))

    def add(self, batch: Iterable[Any], convert: Callable[[Any], tuple] = tuple) -> bool:
        """Keep what fits of ``batch``; False when nothing more should be read."""
        taken = 0
        for raw in batch:
            row = convert(raw)
            size = _value_bytes(row)
            # The first row is kept whatever its size.
            if self.rows and self.bytes + taken + size > self.max_bytes:
                self.truncated = True
                break
            self.rows.append(row)
            taken += size
            if len(self.rows) > self.max_rows:
                self.truncated = True
                break
        if self._shared is not None:
            self._shared.take(taken)
        self.bytes += taken
        return not self.truncated

    def read(self, fetch: Callable[[int], Any], convert: Callable[[Any], tuple] = tuple) -> list:
        """Read with a DB-API ``fetchmany`` until it ends or a bound is met."""
        while True:
            batch = fetch(self.batch_size)
            if not batch or not self.add(batch, convert):
                return self.rows

    def release(self) -> None:
        if self._shared is not None:
            self._shared.give_back(self.bytes)
            self._shared = None
