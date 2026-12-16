"""Who downloaded which dataset: one row per download request that was accepted (file, frame or whole-version tar).

The center sends no access log (log_message is silent), so before this nobody could say whether a requester ever fetched
anything. A row records the time, version, what was asked for, how it was asked (a resume has range_start > 0), the caller
class (an agent's name, 'dashboard' for the password page, 'admin' for the admin token) and the proxy-forwarded client
address hints. Writing never blocks or fails a download.
"""
import sqlite3
import threading
import time

from artifact_io import SafeRoot

HINT_HEADERS = ("CF-Connecting-IP", "X-Forwarded-For", "X-Real-IP")


class DownloadLog:
    def __init__(self, data_root):
        root = SafeRoot(data_root)
        try:
            root.mkdir("_results")
        finally:
            root.close()
        self.path = data_root.rstrip("/") + "/_results/dataset_ops.sqlite3"
        self._guard = threading.Lock()
        with self._db() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS dataset_downloads (
                id INTEGER PRIMARY KEY AUTOINCREMENT, at REAL NOT NULL, result_id TEXT NOT NULL, kind TEXT NOT NULL,
                frame TEXT, tier TEXT, channel TEXT, range_start INTEGER NOT NULL DEFAULT 0, size INTEGER,
                caller TEXT NOT NULL, client_hint TEXT, user_agent TEXT)""")
            db.execute("CREATE INDEX IF NOT EXISTS dataset_downloads_at ON dataset_downloads(at)")

    def _db(self):
        db = sqlite3.connect(self.path, timeout=5, isolation_level=None)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA busy_timeout=5000")
        return _Conn(db)

    def record(self, rid, kind, caller, headers=None, *, frame=None, tier=None, channel=None, range_start=0, size=None):
        """Best effort: any failure is swallowed so that a download never depends on its log."""
        try:
            headers = headers or {}
            hint = "; ".join(f"{h}={str(headers.get(h))[:100]}" for h in HINT_HEADERS if headers.get(h)) or None
            with self._guard, self._db() as db:
                db.execute("INSERT INTO dataset_downloads (at, result_id, kind, frame, tier, channel, range_start, size, caller,"
                           " client_hint, user_agent) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                           (time.time(), rid, kind, frame, tier, channel, int(range_start or 0), size, caller, hint,
                            (str(headers.get("User-Agent") or "")[:160] or None)))
        except Exception:  # noqa: BLE001
            pass

    def summary(self, limit=200):
        with self._db() as db:
            rows = [dict(r) for r in db.execute("SELECT * FROM dataset_downloads ORDER BY id DESC LIMIT ?", (int(limit),))]
            by_caller = {r["caller"]: r["n"] for r in db.execute(
                "SELECT caller, COUNT(*) n FROM dataset_downloads WHERE range_start=0 GROUP BY caller")}
            total = db.execute("SELECT COUNT(*) FROM dataset_downloads WHERE range_start=0").fetchone()[0]
        return {"schema_version": 1, "downloads_started": total, "by_caller": by_caller, "recent": rows}


class _Conn:
    def __init__(self, db):
        self.db = db

    def __enter__(self):
        self.db.execute("BEGIN IMMEDIATE")
        return self.db

    def __exit__(self, exc_type, *_):
        try:
            self.db.execute("ROLLBACK" if exc_type else "COMMIT")
        finally:
            self.db.close()
