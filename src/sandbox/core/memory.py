"""What the container may use. Budgets that grow with it are derived from here."""

from __future__ import annotations

import os

_CGROUP_MEMORY_FILES = (
    "/sys/fs/cgroup/memory.max",  # cgroup v2
    "/sys/fs/cgroup/memory/memory.limit_in_bytes",  # cgroup v1
)


def _physical_bytes() -> int:
    return os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE")


def memory_limit_bytes() -> int:
    """The container's limit; the machine's memory when it is not limited."""
    physical = _physical_bytes()
    for path in _CGROUP_MEMORY_FILES:
        try:
            with open(path) as limit:
                return min(int(limit.read()), physical)
        except (OSError, ValueError):  # absent, or "max"
            continue
    return physical
