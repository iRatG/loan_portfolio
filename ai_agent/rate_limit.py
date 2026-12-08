"""Ограничение числа запросов к LLM в минуту (OPENAI_MAX_REQUESTS_PER_MINUTE)."""
from __future__ import annotations

import time
from collections import deque
from typing import Callable, Deque


class RateLimiter:
    """Скользящее окно: не больше ``max_per_minute`` вызовов ``acquire`` за ``window`` секунд.

    Если лимит исчерпан, ``acquire`` ждёт, пока из окна выйдет самый старый вызов.
    ``max_per_minute <= 0`` — без ограничения. Часы и сон подменяются в тестах.
    """

    def __init__(self, max_per_minute: int, clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep, window: float = 60.0) -> None:
        self.max_per_minute = int(max_per_minute)
        self.clock = clock
        self.sleep = sleep
        self.window = float(window)
        self._calls: Deque[float] = deque()

    def _drop_old(self, now: float) -> None:
        while self._calls and self._calls[0] <= now - self.window:
            self._calls.popleft()

    def acquire(self) -> None:
        if self.max_per_minute <= 0:
            return
        now = self.clock()
        self._drop_old(now)
        if len(self._calls) >= self.max_per_minute:
            wait = self._calls[0] + self.window - now
            if wait > 0:
                self.sleep(wait)
            now = self.clock()
            self._drop_old(now)
        self._calls.append(now)
