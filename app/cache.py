"""Cache mémoire TTL pour éviter de re-scraper à chaque requête."""

from __future__ import annotations

import threading
import time
from typing import Generic, Optional, TypeVar

T = TypeVar("T")


class TtlCache(Generic[T]):
    def __init__(self, ttl_seconds: int = 600) -> None:
        self.ttl_seconds = ttl_seconds
        self._lock = threading.Lock()
        self._value: Optional[T] = None
        self._ts: float = 0.0

    def get(self) -> Optional[T]:
        with self._lock:
            if self._value is None:
                return None
            if time.time() - self._ts > self.ttl_seconds:
                return None
            return self._value

    def set(self, value: T) -> T:
        with self._lock:
            self._value = value
            self._ts = time.time()
            return value

    def peek(self) -> Optional[T]:
        with self._lock:
            return self._value

    def clear(self) -> None:
        with self._lock:
            self._value = None
            self._ts = 0.0

    def age_seconds(self) -> Optional[float]:
        with self._lock:
            if not self._ts:
                return None
            return time.time() - self._ts
