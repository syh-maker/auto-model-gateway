from __future__ import annotations

import asyncio
import secrets
import time
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from typing import Any


@dataclass
class CircuitState:
    failures: int = 0
    opened_until: float = 0.0
    half_open_probe: bool = False
    last_error: str | None = None
    last_failure_at: float | None = None
    last_success_at: float | None = None


class CircuitOpen(RuntimeError):
    def __init__(self, retry_after: float) -> None:
        self.retry_after = max(0.0, retry_after)
        super().__init__(f"Circuit open for {self.retry_after:.1f}s")


class CircuitRegistry:
    """In-process circuit breaker with a single half-open probe.

    This intentionally keeps state local. Multi-process deployments should use
    one worker or replace this registry with Redis-backed state.
    """

    def __init__(self) -> None:
        self._states: dict[str, CircuitState] = {}
        self._lock = asyncio.Lock()

    async def acquire(self, key: str) -> bool:
        """Acquire permission for a route and report whether this is the half-open probe."""
        now = time.monotonic()
        async with self._lock:
            state = self._states.setdefault(key, CircuitState())
            if state.opened_until > now:
                raise CircuitOpen(state.opened_until - now)
            if state.opened_until and state.opened_until <= now:
                if state.half_open_probe:
                    raise CircuitOpen(1.0)
                state.half_open_probe = True
                return True
            return False

    async def success(self, key: str) -> None:
        async with self._lock:
            state = self._states.setdefault(key, CircuitState())
            state.failures = 0
            state.opened_until = 0.0
            state.half_open_probe = False
            state.last_error = None
            state.last_success_at = time.time()

    async def failure(self, key: str, *, threshold: int, recovery_seconds: float, error: str) -> None:
        now_mono = time.monotonic()
        async with self._lock:
            state = self._states.setdefault(key, CircuitState())
            state.failures += 1
            state.last_error = error[:300]
            state.last_failure_at = time.time()
            state.half_open_probe = False
            if state.failures >= max(1, threshold):
                state.opened_until = now_mono + max(1.0, recovery_seconds)

    async def release_probe(self, key: str) -> None:
        async with self._lock:
            state = self._states.get(key)
            if state is not None:
                state.half_open_probe = False

    async def reset(self, key: str | None = None) -> None:
        async with self._lock:
            if key is None:
                self._states.clear()
            else:
                self._states.pop(key, None)

    def reset_local_state(self) -> None:
        """Synchronous reset for process-local config/test reloads.

        Call only when replacing runtime configuration; active requests retain
        their own state and will recreate entries as needed.
        """
        self._states.clear()

    async def snapshot(self) -> dict[str, dict[str, Any]]:
        now = time.monotonic()
        async with self._lock:
            return {
                key: {
                    "failures": state.failures,
                    "open": state.opened_until > now,
                    "retry_after_seconds": round(max(0.0, state.opened_until - now), 3),
                    "half_open_probe": state.half_open_probe,
                    "last_error": state.last_error,
                    "last_failure_at": state.last_failure_at,
                    "last_success_at": state.last_success_at,
                }
                for key, state in self._states.items()
            }


circuits = CircuitRegistry()
_JITTER = secrets.SystemRandom()


def parse_retry_after(value: str | None, *, cap_seconds: float) -> float | None:
    if not value:
        return None
    value = value.strip()
    try:
        seconds = float(value)
    except ValueError:
        try:
            dt = parsedate_to_datetime(value)
            seconds = dt.timestamp() - time.time()
        except (TypeError, ValueError, OverflowError):
            return None
    if seconds < 0:
        return 0.0
    return min(seconds, max(0.0, cap_seconds))


def backoff_delay(attempt: int, *, retry_after: float | None = None, cap_seconds: float = 10.0) -> float:
    if retry_after is not None:
        return min(max(0.0, retry_after), cap_seconds)
    base = min(cap_seconds, 0.35 * (2 ** max(0, attempt)))
    return min(cap_seconds, _JITTER.uniform(base * 0.5, base * 1.5))
