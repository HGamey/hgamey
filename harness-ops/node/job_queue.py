"""Durable admission and declared-resource scheduling; not a device lease."""
from contextlib import contextmanager
import json
import math
from pathlib import Path
import secrets
import sqlite3
import time
from device_scope import conflicts, scope, device_access, canonical_resources
import job_capacity
import job_events


STATES = ("preparing", "queued", "claimed", "blocked", "done")
_SORT_UPPER_EXPR = "COALESCE(started_at, MAX(submitted_at, COALESCE(status_committed_at, submitted_at)))"


def build_job_search_text(job_id, spec):
    """Decoded, casefolded search haystack matching NodeRead.list_jobs() semantics (supports CJK & Unicode)."""
    if not isinstance(spec, dict):
        spec = {}
    payload = {
        "id": job_id,
        "bin": spec.get("bin"),
        "label": spec.get("label"),
        "argv": spec.get("argv"),
    }
    return json.dumps(payload, ensure_ascii=False).casefold()


class RequestConflict(ValueError):
    """Request content or resource state conflicts with an existing operation."""


def job_priority(spec):
    value = spec.get("priority", 0)
    if type(value) is not int or not -10 <= value <= 10:
        raise ValueError("priority must be an integer between -10 and 10")
    return value


def reservation_conflicts(row, owner, snapshot=None):
    left, right = scope(row["spec"], snapshot), scope(owner["spec"], snapshot)
    if left["scope"] == right["scope"] == "device":
        return conflicts(left, right)
    return (bool(set(row["resources"]) & set(owner["resources"]))
            or conflicts(left, right))


def blocking_owners(row, owners, snapshot=None):
    return [owner for owner in owners if reservation_conflicts(row, owner, snapshot)]


class JobQueue:
    def __init__(self, path, default_cpu=2, host_capacity=None):
        self.path = str(Path(path).absolute())
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        with self._transaction(write=True) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS jobs (
                sequence INTEGER PRIMARY KEY,
                job_id TEXT NOT NULL UNIQUE,
                request_id TEXT NOT NULL UNIQUE,
                fingerprint TEXT NOT NULL,
                spec TEXT NOT NULL,
                resources TEXT NOT NULL,
                submitted_at REAL NOT NULL,
                state TEXT NOT NULL CHECK (state IN
                    ('preparing', 'queued', 'claimed', 'blocked', 'done'))
            )""")
            columns = {r["name"] for r in db.execute("PRAGMA table_info(jobs)")}
            if "state_reason" not in columns:
                db.execute("ALTER TABLE jobs ADD COLUMN state_reason TEXT")
            if "host_capacity_release" not in columns:
                db.execute("ALTER TABLE jobs ADD COLUMN host_capacity_release TEXT")
            for column, declaration in (("status_revision", "INTEGER NOT NULL DEFAULT 0"),
                                        ("status_projection", "TEXT"), ("status_committed_at", "REAL"),
                                        ("paused", "INTEGER NOT NULL DEFAULT 0"),
                                        ("started_at", "REAL"),
                                        ("search_text", "TEXT")):
                if column not in columns:
                    db.execute(f"ALTER TABLE jobs ADD COLUMN {column} {declaration}")
                    if column == "search_text":
                        missing_search = db.execute("SELECT job_id, spec FROM jobs WHERE search_text IS NULL").fetchall()
                        if missing_search:
                            updates = []
                            for mrow in missing_search:
                                try:
                                    spec_obj = json.loads(mrow["spec"])
                                except ValueError:
                                    spec_obj = {}
                                updates.append((build_job_search_text(mrow["job_id"], spec_obj), mrow["job_id"]))
                            db.executemany("UPDATE jobs SET search_text=? WHERE job_id=?", updates)
            db.execute("CREATE TABLE IF NOT EXISTS job_event_stream (id INTEGER PRIMARY KEY CHECK(id=1), stream_id TEXT NOT NULL)")
            db.execute("INSERT OR IGNORE INTO job_event_stream(id,stream_id) VALUES (1,?)", (secrets.token_hex(16),))
            db.execute("""CREATE TABLE IF NOT EXISTS job_events (
                sequence INTEGER PRIMARY KEY AUTOINCREMENT, event_id TEXT NOT NULL UNIQUE,
                job_id TEXT NOT NULL, revision INTEGER NOT NULL, kind TEXT NOT NULL,
                at REAL NOT NULL, committed_status TEXT NOT NULL, UNIQUE(job_id,revision))""")
            db.execute("CREATE INDEX IF NOT EXISTS jobs_state ON jobs(state)")
            db.execute("CREATE INDEX IF NOT EXISTS idx_jobs_state_seq ON jobs(state, sequence DESC)")
            db.execute("CREATE INDEX IF NOT EXISTS jobs_committed_at ON jobs(status_committed_at)")
            db.execute(f"CREATE INDEX IF NOT EXISTS jobs_sort_upper ON jobs({_SORT_UPPER_EXPR} DESC, job_id DESC)")
            db.execute(f"CREATE INDEX IF NOT EXISTS idx_jobs_state_sort ON jobs(state, {_SORT_UPPER_EXPR} DESC, job_id DESC)")
            db.execute("CREATE INDEX IF NOT EXISTS job_events_by_job ON job_events(job_id,sequence)")
            db.execute("CREATE TABLE IF NOT EXISTS host_capacity (id INTEGER PRIMARY KEY CHECK(id=1), value TEXT NOT NULL)")
            self._configure_capacity(db, host_capacity, default_cpu)

    @staticmethod
    def _configure_capacity(db, slots, default_cpu=2):
        previous = db.execute("SELECT value FROM host_capacity WHERE id=1").fetchone()
        if previous and slots is None:
            return
        value = job_capacity.normalize_slots(slots if slots is not None else {"cpu": default_cpu, "gpu": 0, "io": 0})
        if previous and json.loads(previous["value"])["slots"] == value:
            return
        config = {"schema": "phonefarm/host-capacity@1", "slots": value,
                  "source": "file" if slots is not None else "initial_default", "updated_at": time.time(),
                  "basis": "declared_scheduler_slots"}
        db.execute("INSERT INTO host_capacity(id,value) VALUES (1,?) ON CONFLICT(id) DO UPDATE SET value=excluded.value",
                   (json.dumps(config),))

    @staticmethod
    def _capacity(db):
        return json.loads(db.execute("SELECT value FROM host_capacity WHERE id=1").fetchone()["value"])

    def capacity(self):
        with self._transaction() as db:
            return self._capacity(db)

    def capacity_snapshot(self, rows=None):
        with self._transaction() as db:
            if rows is None:
                rows = [self._row(r) for r in db.execute("SELECT * FROM jobs WHERE state IN ('claimed','blocked')")]
            return job_capacity.snapshot(self._capacity(db), rows)

    @contextmanager
    def _transaction(self, write=False):
        db = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA busy_timeout=10000")
            db.execute("PRAGMA synchronous=FULL")
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    @staticmethod
    def _row(row):
        if row is None:
            return None
        value = dict(row)
        value.pop("sequence")
        value.pop("search_text", None)
        value["spec"] = json.loads(value["spec"])
        value["resources"] = canonical_resources(json.loads(value["resources"]), value["spec"].get("device_binding"))
        value["state_reason"] = json.loads(value["state_reason"]) if value["state_reason"] else None
        value["host_capacity_release"] = json.loads(value["host_capacity_release"]) if value["host_capacity_release"] else None
        value["status_projection"] = json.loads(value["status_projection"]) if value["status_projection"] else None
        value["paused"] = bool(value.get("paused"))
        return value

    def _publish(self, db, jid, kind="queue_transition", observation=None, waiting=job_events.KEEP):
        """Commit a bounded projection and its event with the owning SQL change."""
        row = self._row(db.execute("SELECT * FROM jobs WHERE job_id=?", (jid,)).fetchone())
        if row is None:
            return None
        obs_started = None
        if isinstance(observation, dict):
            raw_started = observation.get("started")
            if isinstance(raw_started, (int, float)) and math.isfinite(raw_started):
                obs_started = float(raw_started)
        projection = job_events.projection(row, observation, waiting)
        if projection == row["status_projection"]:
            if obs_started is not None and row.get("started_at") != obs_started:
                db.execute("UPDATE jobs SET started_at=? WHERE job_id=?", (obs_started, jid))
                row["started_at"] = obs_started
            return row
        revision, at = row["status_revision"] + 1, time.time()
        if row["status_revision"] == 0 and kind != "admitted":
            kind = "baseline"
        encoded = json.dumps(projection)
        if obs_started is not None:
            db.execute(
                "UPDATE jobs SET status_revision=?,status_projection=?,status_committed_at=?,started_at=? WHERE job_id=?",
                (revision, encoded, at, obs_started, jid),
            )
            row["started_at"] = obs_started
        else:
            db.execute("UPDATE jobs SET status_revision=?,status_projection=?,status_committed_at=? WHERE job_id=?",
                       (revision, encoded, at, jid))
        db.execute("INSERT INTO job_events(event_id,job_id,revision,kind,at,committed_status) VALUES (?,?,?,?,?,?)",
                   (secrets.token_hex(16), jid, revision, kind, at, encoded))
        row.update(status_revision=revision, status_projection=projection, status_committed_at=at)
        return row

    def note_waiting(self, waiting):
        """Commit what holds each queued job ({job_id: dispatch.waiting()}); an event is written only on change.
        Rows that left the queue meanwhile, or predate committed projections, are not touched."""
        with self._transaction(write=True) as db:
            for jid, value in waiting.items():
                row = db.execute("SELECT state, status_revision FROM jobs WHERE job_id=?", (jid,)).fetchone()
                if row is not None and row["state"] == "queued" and row["status_revision"] > 0:
                    self._publish(db, jid, waiting=value)

    def observe(self, jid, observation):
        # Caller reads the worker receipt and commits it under the intake lock.
        with self._transaction(write=True) as db:
            return self._publish(db, jid, "worker_observation", observation)

    def reserve(self, request_id, fingerprint, spec, resources, *, job_id=None):
        """The caller supplies a non-secret spec and its content fingerprint."""
        if not isinstance(spec, dict):
            raise ValueError("spec must be an object")
        if not isinstance(resources, list) or any(not isinstance(r, str) for r in resources):
            raise ValueError("resources must be a list of strings")
        with self._transaction(write=True) as db:
            prior = db.execute("SELECT * FROM jobs WHERE request_id=?", (request_id,)).fetchone()
            if prior is not None:
                if prior["fingerprint"] != fingerprint:
                    raise RequestConflict("request_id was already used for different content")
                return self._row(prior), False
            # Configuration may change between the HTTP preflight and this
            # transaction. Existing IDs above retain their original admission.
            job_priority(spec)
            job_capacity.check_fit(spec, self._capacity(db))
            job_id = job_id or secrets.token_hex(6)
            db.execute("""INSERT INTO jobs
                (job_id, request_id, fingerprint, spec, resources, submitted_at, state, search_text)
                VALUES (?, ?, ?, ?, ?, ?, 'preparing', ?)""",
                (job_id, request_id, fingerprint, json.dumps(spec),
                 json.dumps(resources), time.time(), build_job_search_text(job_id, spec)))
            return self._publish(db, job_id, "admitted"), True

    def ready(self, jid):
        """Publish prepared inputs once; later states are never rewound."""
        with self._transaction(write=True) as db:
            db.execute("UPDATE jobs SET state='queued' WHERE job_id=? AND state='preparing'", (jid,))
            return self._publish(db, jid)

    def set_paused(self, jid, paused):
        """Hold or release a queued job from claim eligibility; other states are refused."""
        with self._transaction(write=True) as db:
            row = db.execute("SELECT state, paused FROM jobs WHERE job_id=?", (jid,)).fetchone()
            if row is None:
                return None
            if row["state"] != "queued":
                raise ValueError("pause applies only to queued jobs; a started command cannot be paused")
            if bool(row["paused"]) == paused:
                return self._row(db.execute("SELECT * FROM jobs WHERE job_id=?", (jid,)).fetchone())
            db.execute("UPDATE jobs SET paused=? WHERE job_id=?", (1 if paused else 0, jid))
            return self._publish(db, jid, observation={"paused": bool(paused)})

    def cancel_pending(self, jid):
        """Win cancellation only before a dispatcher has claimed the job."""
        with self._transaction(write=True) as db:
            reason = json.dumps({"kind": "cancelled_before_launch", "at": time.time()})
            release = json.dumps({"at": time.time(), "basis": "not_started"})
            result = db.execute("UPDATE jobs SET state='done', state_reason=?, host_capacity_release=COALESCE(host_capacity_release,?) WHERE job_id=? AND state IN ('preparing', 'queued')", (reason, release, jid))
            if result.rowcount == 1:
                self._publish(db, jid)
            return result.rowcount == 1

    def claim_next(self, max_running, admit=None, lease_snapshot=None):
        with self._transaction(write=True) as db:
            active = [self._row(row) for row in db.execute("SELECT * FROM jobs WHERE state IN ('claimed', 'blocked')")]
            if sum(row["state"] == "claimed" for row in active) >= max_running:
                return None
            capacity = job_capacity.snapshot(self._capacity(db), active)
            candidates = [self._row(row) for row in db.execute(
                "SELECT * FROM jobs WHERE state='queued' ORDER BY sequence") if not row["paused"]]
            # Stable sorting keeps SQL insertion order within each priority,
            # including legacy requests that omit the field (effective zero).
            for value in sorted(candidates, key=lambda row: -job_priority(row["spec"])):
                if admit and not admit(value):
                    continue
                if job_capacity.waiting(value["spec"], capacity, active):
                    continue
                if not blocking_owners(value, active, lease_snapshot):
                    db.execute("UPDATE jobs SET state='claimed' WHERE job_id=?", (value["job_id"],))
                    return self._publish(db, value["job_id"])
            return None

    def set_state(self, jid, state, reason=None, host_capacity_release=None, observation=None):
        if state not in STATES:
            raise ValueError("unknown job queue state")
        with self._transaction(write=True) as db:
            db.execute("UPDATE jobs SET state=?, state_reason=?, host_capacity_release=COALESCE(host_capacity_release,?) WHERE job_id=?",
                       (state, json.dumps(reason) if reason else None,
                        json.dumps(host_capacity_release) if host_capacity_release else None, jid))
            return self._publish(db, jid, observation=observation)

    def record_unstarted(self, jid, outcome, note, *, input_preparation_expected=False):
        """Persist caller-confirmed no-launch intent without overriding cancellation."""
        now = time.time()
        reason = {"kind": "durability", "stage": "unstarted", "message": note, "at": now,
                  "unstarted": {"outcome": outcome, "note": note, "at": now}}
        if input_preparation_expected:
            reason["unstarted"]["input_preparation_expected"] = True
        state = "blocked"
        if outcome == "cancelled":
            # A claimed task whose command never launched is the same durable
            # cancellation fact as cancel_pending, including recovery children.
            state = "done"
            reason = {"kind": "cancelled_before_launch", "at": now}
        with self._transaction(write=True) as db:
            db.execute("UPDATE jobs SET state=?, state_reason=?, host_capacity_release=COALESCE(host_capacity_release,?) WHERE job_id=? AND state!='done'",
                       (state, json.dumps(reason), json.dumps({"at": now, "basis": "not_started"}), jid))
            return self._publish(db, jid)

    def get(self, jid):
        with self._transaction() as db:
            return self._row(db.execute("SELECT * FROM jobs WHERE job_id=?", (jid,)).fetchone())

    def get_many(self, jids):
        ids = [j for j in dict.fromkeys(jids) if isinstance(j, str) and j]
        if not ids:
            return {}
        out = {}
        with self._transaction() as db:
            for idx in range(0, len(ids), 500):
                chunk = ids[idx:idx + 500]
                slots = ",".join("?" for _ in chunk)
                for row in db.execute(f"SELECT * FROM jobs WHERE job_id IN ({slots})", tuple(chunk)):
                    parsed = self._row(row)
                    out[parsed["job_id"]] = parsed
        return out

    def by_request(self, request_id):
        with self._transaction() as db:
            return self._row(db.execute("SELECT * FROM jobs WHERE request_id=?", (request_id,)).fetchone())

    def rows(self, states=None):
        with self._transaction() as db:
            if states is None:
                rows = db.execute("SELECT * FROM jobs ORDER BY sequence")
            elif not states:
                return []
            else:
                slots = ",".join("?" for _ in states)
                rows = db.execute(f"SELECT * FROM jobs WHERE state IN ({slots}) ORDER BY sequence", tuple(states))
            return [self._row(row) for row in rows]

    def rows_for_bin(self, bin_name):
        """Return only queue rows whose spec.bin equals `bin_name` (avoids full-table deserialization)."""
        with self._transaction() as db:
            rows = db.execute(
                "SELECT * FROM jobs WHERE json_extract(spec, '$.bin') = ? ORDER BY sequence",
                (bin_name,),
            )
            return [self._row(row) for row in rows]

    def rows_for_game_ops(self):
        """Return only queue rows relevant to game bundle preparation or game-deploy transactions."""
        with self._transaction() as db:
            rows = db.execute(
                "SELECT * FROM jobs WHERE json_extract(spec, '$.bin') = 'bundle_prepare' "
                "OR json_extract(spec, '$.argv[0]') = 'game-deploy' ORDER BY sequence"
            )
            return [self._row(row) for row in rows]

    @staticmethod
    def _search_clause(search):
        needle = search.casefold()
        esc_needle = json.dumps(needle, ensure_ascii=True)[1:-1].lower()
        clause = (
            "(CASE WHEN search_text IS NOT NULL THEN instr(search_text, ?) > 0 "
            "ELSE (instr(lower(job_id), ?) > 0 OR instr(lower(spec), ?) > 0 OR instr(lower(spec), ?) > 0) END)"
        )
        return clause, (needle, needle, needle, esc_needle)

    def list_recent(self, limit=200, offset=0, *, states=None, research=None, search=None, after=None):
        """SQL-paginated jobs ordered by upper-bound timestamp DESC so delayed-start jobs never drop out."""
        clauses, params = [], []
        if states is not None:
            states = tuple(states)
            if not states:
                return []
            slots = ",".join("?" for _ in states)
            clauses.append(f"state IN ({slots})")
            params.extend(states)
        if research:
            clauses.append("json_extract(spec, '$.research_id') = ?")
            params.append(research)
        if after is not None:
            after_started, after_jid = float(after[0]), str(after[1])
            clauses.append("(started_at IS NULL OR started_at < ? OR (started_at = ? AND job_id < ?))")
            params.extend((after_started, after_started, after_jid))
        if search:
            clause, sparams = self._search_clause(search)
            clauses.append(clause)
            params.extend(sparams)
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT * FROM jobs{where} ORDER BY {_SORT_UPPER_EXPR} DESC, job_id DESC LIMIT ? OFFSET ?"
        params.extend((int(limit), int(offset)))
        with self._transaction() as db:
            return [self._row(row) for row in db.execute(sql, tuple(params))]

    def job_id_set(self):
        with self._transaction() as db:
            return {row[0] for row in db.execute("SELECT job_id FROM jobs")}

    def count(self):
        with self._transaction() as db:
            row = db.execute("SELECT COUNT(*) FROM jobs").fetchone()
            return int(row[0]) if row else 0

    def recently_committed(self, limit=100, *, states=None, research=None, search=None):
        """Return recently committed jobs ordered by status_committed_at DESC."""
        clauses, params = ["status_committed_at IS NOT NULL"], []
        if states is not None:
            states = tuple(states)
            if not states:
                return []
            slots = ",".join("?" for _ in states)
            clauses.append(f"state IN ({slots})")
            params.extend(states)
        if research:
            clauses.append("json_extract(spec, '$.research_id') = ?")
            params.append(research)
        if search:
            clause, sparams = self._search_clause(search)
            clauses.append(clause)
            params.extend(sparams)
        sql = f"SELECT * FROM jobs WHERE {' AND '.join(clauses)} ORDER BY status_committed_at DESC LIMIT ?"
        params.append(int(limit))
        with self._transaction() as db:
            return [self._row(row) for row in db.execute(sql, tuple(params))]

    def duty_rows(self, *, since=None, include_unbounded=True):
        """Return only local rows that can affect agent check-in / dashboard duties:
        non-done jobs, durability-error jobs, done jobs committed after `since`, and (when an
        agent has never checked in) done jobs requiring device recovery or lacking a projection."""
        clauses = [
            "state != 'done'",
            "(state_reason IS NOT NULL AND json_extract(state_reason, '$.kind') = 'durability')",
        ]
        params = []
        if include_unbounded:
            clauses.append("status_projection IS NULL")
            clauses.append("json_extract(status_projection, '$.recovery_status') = 'required'")
        if since is not None:
            clauses.append("status_committed_at > ?")
            params.append(since)
        sql = f"SELECT * FROM jobs WHERE {' OR '.join(clauses)} ORDER BY sequence"
        with self._transaction() as db:
            return [self._row(row) for row in db.execute(sql, tuple(params))]
