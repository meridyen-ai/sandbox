"""Numeric settings read from the environment where they are used."""

from __future__ import annotations

import os


def env_int(name: str, default: int, minimum: int = 1) -> int:
    try:
        return max(minimum, int(os.environ.get(name, default)))
    except ValueError:
        return default
