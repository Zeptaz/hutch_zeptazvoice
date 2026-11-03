"""Circuit breaker for the model provider connection.

Without it, every call during a Gemini outage waits for the full connect
timeout (12 s) before reaching a person. With it: after ``failure_threshold``
connect failures inside ``window_seconds`` the breaker opens and calls fail
immediately (the phone path sends the caller straight to the agent queue).
After ``open_seconds`` one trial call is let through (half-open); success
closes the breaker, failure opens it again.

State is per process: each worker discovers an outage from its own calls,
which is enough because an outage affects every worker at once.
"""

from __future__ import annotations

import time
from collections import deque


class CircuitBreaker:
    def __init__(self, *, failure_threshold: int = 3, window_seconds: float = 60.0,
                 open_seconds: float = 30.0, clock=time.monotonic) -> None:
        self.failure_threshold, self.window, self.open_seconds = failure_threshold, window_seconds, open_seconds
        self._clock = clock
        self._failures: deque[float] = deque()
        self._opened_at: float | None = None
        self._trial_in_flight = False

    @property
    def state(self) -> str:
        if self._opened_at is None:
            return "closed"
        return "half_open" if self._clock() - self._opened_at >= self.open_seconds else "open"

    def allow(self) -> bool:
        state = self.state
        if state == "closed":
            return True
        if state == "half_open" and not self._trial_in_flight:
            self._trial_in_flight = True
            return True
        return False

    def success(self) -> None:
        self._failures.clear()
        self._opened_at = None
        self._trial_in_flight = False

    def failure(self) -> None:
        now = self._clock()
        if self._trial_in_flight or self.state != "closed":
            self._opened_at, self._trial_in_flight = now, False
            return
        self._failures.append(now)
        while self._failures and now - self._failures[0] > self.window:
            self._failures.popleft()
        if len(self._failures) >= self.failure_threshold:
            self._opened_at = now


PROVIDER_BREAKER = CircuitBreaker()
