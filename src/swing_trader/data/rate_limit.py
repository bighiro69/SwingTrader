"""Small synchronous provider pacing primitive with injectable time for tests."""
from __future__ import annotations

import threading
import time

_limiters = {}
_registry_lock = threading.Lock()


class RequestRateLimiter:
    def __init__(self, requests_per_minute: int, *, monotonic=time.monotonic, sleep=time.sleep):
        if requests_per_minute < 1:
            raise ValueError("requests_per_minute must be positive")
        self.interval = 60.0 / requests_per_minute
        self.monotonic, self.sleep = monotonic, sleep
        self._last = None
        self._lock = threading.Lock()

    def wait(self) -> None:
        with self._lock:
            now = self.monotonic()
            if self._last is not None:
                remaining = self.interval - (now - self._last)
                if remaining > 0:
                    self.sleep(remaining)
                    now = self.monotonic()
            self._last = now


def shared_provider_limiter(name: str, requests_per_minute: int) -> RequestRateLimiter:
    key = (name, requests_per_minute)
    with _registry_lock:
        return _limiters.setdefault(key, RequestRateLimiter(requests_per_minute))
