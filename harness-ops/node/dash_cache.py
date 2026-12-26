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
        self._value_gen = -1
        self._generation = 0
        self._built_at = 0.0
        self._refreshing = False
        self._dirty_while_refreshing = False
        self._refresh_done = threading.Event()
        self._refresh_done.set()
        self._last_error = None
        self._stop = threading.Event()
        self._bg_thread = None
        self._async_threads = set()

    def get(self, *, refresh: bool = False, sync_refresh: bool = False):
        """Return cached snapshot.

        - If warm and `refresh=False`, returns immediately (<1ms).
        - If stale (or `refresh=True` with `sync_refresh=False`) and a prior snapshot exists,
          returns the prior snapshot immediately and kicks off a single background refresh thread.
        - If cold (no prior snapshot) or `sync_refresh=True`, builds synchronously under single-flight lock.
        """
        now = time.monotonic()
        with self._lock:
            req_gen = self._generation
            has_val = self._value is not None
            fresh = has_val and (now - self._built_at) < self.ttl_s
            val = self._value
            if fresh and not refresh:
                return val
            if has_val and not sync_refresh:
                self._trigger_async_locked()
                return val
        return self._build_sync(force=sync_refresh, min_gen=req_gen)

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

        Increments the monotonic generation so any in-flight build started before this invalidation
        cannot commit a stale snapshot over newer state. When `trigger_async=True`, only warms
        already-populated caches (never spawns unsolicited threads on cold caches).
        """
        ev = None
        with self._lock:
            self._generation += 1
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
        """Drop the cached value completely and bump generation so in-flight refreshes cannot overwrite it."""
        with self._lock:
            self._generation += 1
            self._value = None
            self._value_gen = -1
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
        self._async_threads.add(t)
        t.start()

    def _run_async(self):
        me = threading.current_thread()
        try:
            while True:
                try:
                    self._build_sync(force=True)
                except Exception:  # noqa: BLE001 - error recorded in self._last_error
                    pass
                with self._lock:
                    if self._dirty_while_refreshing and not self._stop.is_set():
                        self._dirty_while_refreshing = False
                        continue
                    self._refreshing = False
                    self._refresh_done.set()
                    return
        finally:
            with self._lock:
                self._async_threads.discard(me)

    def _build_sync(self, *, force: bool = False, min_gen: int | None = None):
        with self._build_lock:
            if not force:
                now = time.monotonic()
                with self._lock:
                    if (
                        self._value is not None
                        and (now - self._built_at) < self.ttl_s
                        and (min_gen is None or self._value_gen >= min_gen)
                    ):
                        return self._value
            with self._lock:
                start_gen = self._generation
            try:
                value = self._builder()
            except Exception as exc:
                with self._lock:
                    self._last_error = f"{type(exc).__name__}: {exc}"
                    if self._value is not None and not self._stop.is_set():
                        return self._value
                raise
            with self._lock:
                if not self._stop.is_set() and self._generation == start_gen:
                    self._value = value
                    self._value_gen = start_gen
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
                        self._build_sync(force=True)
                    except Exception:  # noqa: BLE001
                        pass

            self._bg_thread = threading.Thread(target=loop, daemon=True, name=f"snap-bg-{self.name}")
            self._bg_thread.start()

    @property
    def stop_event(self) -> threading.Event:
        """Event set when stop()/close() is called so cooperative builders can exit early."""
        return self._stop

    def stop(self):
        """Signal all refresher threads to stop and prevent any further cache commits."""
        self._stop.set()

    def alive_threads(self) -> list[threading.Thread]:
        with self._lock:
            threads = [t for t in (self._bg_thread, *self._async_threads) if t is not None and t.is_alive()]
        return threads

    def has_active_threads(self) -> bool:
        return bool(self.alive_threads())

    def close(self, *, timeout: float | None = 2.0) -> bool:
        """Stop refreshers and wait up to `timeout` seconds (None = wait indefinitely).

        Returns True when all tracked threads have exited, or False when timed out (still-alive
        threads remain tracked in `alive_threads()` and cannot commit values after stop).
        """
        self._stop.set()
        deadline = None if timeout is None else (time.monotonic() + max(0.0, float(timeout)))
        cur = threading.current_thread()
        for t in self.alive_threads():
            if t is cur:
                continue
            rem = None if deadline is None else max(0.0, deadline - time.monotonic())
            t.join(timeout=rem)
        return not any(t is not cur for t in self.alive_threads())
