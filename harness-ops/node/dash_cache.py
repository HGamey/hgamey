"""Thread-safe single-flight materialized snapshot cache for slow dashboard/read aggregations.

Used to keep dashboard GET endpoints (<50ms) off synchronous O(N) scans and remote SSH probes.
"""
from __future__ import annotations

import threading
import time


class SnapshotCache:
    """In-memory materialized cache with stale-while-revalidate and single-flight async refresh."""

    def __init__(self, name: str, builder, *, ttl_s: float = 90.0):
        self.name = name
        self._builder = builder
        self.ttl_s = max(0.01, float(ttl_s))
        self._lock = threading.Lock()
        self._build_lock = threading.Lock()
        self._value = None
        self._built_at = 0.0
        self._refreshing = False
        self._dirty_while_refreshing = False
        self._refresh_done = threading.Event()
        self._refresh_done.set()
        self._last_error = None
        self._stop = threading.Event()
        self._bg_thread = None
        self._async_thread = None

    def get(self, *, refresh: bool = False, sync_refresh: bool = False):
        """Return cached snapshot.

        - If warm and `refresh=False`, returns immediately (<1ms).
        - If stale (or `refresh=True` with `sync_refresh=False`) and a prior snapshot exists,
          returns the prior snapshot immediately and kicks off a single background refresh thread.
        - If cold (no prior snapshot) or `sync_refresh=True`, builds synchronously under single-flight lock.
        """
        now = time.monotonic()
        with self._lock:
            has_val = self._value is not None
            fresh = has_val and (now - self._built_at) < self.ttl_s
            val = self._value
            if fresh and not refresh:
                return val
            if has_val and not sync_refresh:
                self._trigger_async_locked()
                return val
        return self._build_sync()

    def peek(self):
        """Return current cached value without blocking (or None if never built)."""
        with self._lock:
            return self._value

    def meta(self) -> dict:
        now = time.monotonic()
        with self._lock:
            age = round(now - self._built_at, 1) if self._built_at > 0 else None
            return {
                "name": self.name,
                "warm": self._value is not None,
                "age_s": age,
                "ttl_s": self.ttl_s,
                "refreshing": self._refreshing,
                "last_error": self._last_error,
            }

    def invalidate(self, *, trigger_async: bool = False, wait_s: float = 0.0):
        """Mark the cached snapshot stale so the next reader or async refresher updates it (preserves SWR).

        When `trigger_async=True`, only warms already-populated caches (never spawns unsolicited threads on
        cold caches). If `wait_s > 0`, waits at most `wait_s` seconds for the async rebuild to land so fast
        databases reflect direct UI mutations immediately while slow production databases remain bounded.
        """
        ev = None
        with self._lock:
            self._built_at = 0.0
            if trigger_async and self._value is not None and not self._stop.is_set():
                if self._refreshing:
                    self._dirty_while_refreshing = True
                else:
                    self._trigger_async_locked()
                ev = self._refresh_done
        if ev is not None and wait_s > 0:
            ev.wait(timeout=float(wait_s))

    def clear(self):
        """Drop the cached value completely (used after mutations that must reflect immediately)."""
        with self._lock:
            self._value = None
            self._built_at = 0.0

    def trigger_async(self):
        with self._lock:
            if not self._stop.is_set():
                self._trigger_async_locked()

    def _trigger_async_locked(self):
        if self._refreshing or self._stop.is_set():
            return
        self._refreshing = True
        self._dirty_while_refreshing = False
        self._refresh_done = threading.Event()
        t = threading.Thread(target=self._run_async, daemon=True, name=f"snap-{self.name}")
        self._async_thread = t
        t.start()

    def _run_async(self):
        while True:
            try:
                self._build_sync()
            except Exception:  # noqa: BLE001 - error recorded in self._last_error
                pass
            with self._lock:
                if self._dirty_while_refreshing and not self._stop.is_set():
                    self._dirty_while_refreshing = False
                    continue
                self._refreshing = False
                self._refresh_done.set()
                return

    def _build_sync(self):
        with self._build_lock:
            try:
                value = self._builder()
            except Exception as exc:
                with self._lock:
                    self._last_error = f"{type(exc).__name__}: {exc}"
                    if self._value is not None:
                        return self._value
                raise
            with self._lock:
                self._value = value
                self._built_at = time.monotonic()
                self._last_error = None
            return value

    def start_background(self, interval_s: float | None = None):
        """Start an optional periodic background refresher thread."""
        period = max(5.0, float(interval_s if interval_s is not None else self.ttl_s))
        with self._lock:
            if self._bg_thread is not None and self._bg_thread.is_alive():
                return
            self._stop.clear()

            def loop():
                while not self._stop.wait(period):
                    if self._stop.is_set():
                        break
                    try:
                        self._build_sync()
                    except Exception:  # noqa: BLE001
                        pass

            self._bg_thread = threading.Thread(target=loop, daemon=True, name=f"snap-bg-{self.name}")
            self._bg_thread.start()

    def close(self):
        self._stop.set()
        for t in (self._bg_thread, self._async_thread):
            if t is not None and t.is_alive() and t is not threading.current_thread():
                t.join(timeout=2.0)
