"""Límite deslizante en memoria para un único proceso stdlib."""
from __future__ import annotations

import math
import threading
import time
from collections import defaultdict, deque
from typing import Callable, Hashable


class SlidingWindowRateLimiter:
    """Cuenta fallos recientes por clave; no persiste identidad ni credenciales."""

    def __init__(self, limit: int, window_seconds: float, *,
                 clock: Callable[[], float] = time.monotonic) -> None:
        if (not isinstance(limit, int) or isinstance(limit, bool) or limit < 1
                or isinstance(window_seconds, bool)
                or not isinstance(window_seconds, (int, float))
                or not math.isfinite(window_seconds) or window_seconds <= 0):
            raise ValueError("rate limit y ventana deben ser positivos")
        self.limit = limit
        self.window_seconds = window_seconds
        self._clock = clock
        self._events: dict[Hashable, deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()
        self._next_cleanup = 0.0

    def _prune(self, values: deque[float], now: float) -> None:
        threshold = now - self.window_seconds
        while values and values[0] <= threshold:
            values.popleft()

    def _cleanup(self, now: float) -> None:
        # Las claves abandonadas también caducan. Limitar el barrido a una vez
        # por ventana evita recorrer todo el mapa en cada intento de login.
        if now < self._next_cleanup:
            return
        for key in list(self._events):
            values = self._events[key]
            self._prune(values, now)
            if not values:
                del self._events[key]
        self._next_cleanup = now + self.window_seconds

    def retry_after(self, key: Hashable) -> int:
        with self._lock:
            now = self._clock()
            self._cleanup(now)
            values = self._events.get(key)
            if not values:
                return 0
            self._prune(values, now)
            if len(values) < self.limit:
                if not values:
                    self._events.pop(key, None)
                return 0
            return max(1, math.ceil(self.window_seconds - (now - values[0])))

    def record(self, key: Hashable) -> int:
        with self._lock:
            now = self._clock()
            self._cleanup(now)
            values = self._events[key]
            self._prune(values, now)
            values.append(now)
            if len(values) < self.limit:
                return 0
            return max(1, math.ceil(self.window_seconds - (now - values[0])))

    def reset(self, key: Hashable) -> None:
        with self._lock:
            self._events.pop(key, None)


__all__ = ["SlidingWindowRateLimiter"]
