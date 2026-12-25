"""First come, first served for something there is only so much of."""

from __future__ import annotations

import asyncio
from collections import deque
from typing import Any, Callable


class LineFull(Exception):
    pass


class Line:
    """Who waits, in the order they came.

    ``enter`` asks with three callables: ``ready`` says whether it could be
    served now, ``claim`` takes its share and returns it, ``give_back`` returns
    a share nobody will use. Only the head of the line is ever served, so a
    newcomer cannot overtake it. Call ``serve`` whenever room may have come free.
    """

    def __init__(self) -> None:
        self._waiting: deque[tuple[asyncio.Future, Callable[[], bool], Callable[[], Any]]] = deque()

    def serve(self) -> None:
        while self._waiting:
            turn, ready, claim = self._waiting[0]
            if not turn.done():
                if not ready():
                    return
                turn.set_result(claim())
            self._waiting.popleft()

    async def enter(
        self,
        ready: Callable[[], bool],
        claim: Callable[[], Any],
        give_back: Callable[[Any], None],
        timeout: float,
        max_waiting: int,
        first: bool = False,
    ) -> Any:
        """The claimed share. ``first`` puts a caller that already had its turn
        back at the head. Raises LineFull, or TimeoutError after ``timeout``."""
        self.serve()
        if ready() and (first or not self._waiting):
            return claim()
        if not first and len(self._waiting) >= max_waiting:
            raise LineFull
        turn = asyncio.get_running_loop().create_future()
        entry = (turn, ready, claim)
        if first:
            self._waiting.appendleft(entry)
        else:
            self._waiting.append(entry)
        try:
            return await asyncio.wait_for(turn, timeout)
        except BaseException:
            if turn.done() and not turn.cancelled():
                give_back(turn.result())
            if entry in self._waiting:
                self._waiting.remove(entry)
            self.serve()
            raise
