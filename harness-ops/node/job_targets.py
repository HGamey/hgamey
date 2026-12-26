"""Durable routing facts only; execution queues remain on their owning computers."""
import json
import time

from job_queue import RequestConflict


class JobTargets:
    def __init__(self, queue):
        self.queue = queue
        with queue._transaction(write=True) as db:
            db.execute('CREATE TABLE IF NOT EXISTS job_targets (job_id TEXT PRIMARY KEY, request_id TEXT UNIQUE, value TEXT NOT NULL)')

    @staticmethod
    def _value(row):
        return json.loads(row['value']) if row else None

    def get(self, jid):
        with self.queue._transaction() as db:
            return self._value(db.execute('SELECT value FROM job_targets WHERE job_id=?', (jid,)).fetchone())

    def get_many(self, jids):
        ids = [j for j in dict.fromkeys(jids) if isinstance(j, str) and j]
        if not ids:
            return {}
        out = {}
        with self.queue._transaction() as db:
            for idx in range(0, len(ids), 500):
                chunk = ids[idx:idx + 500]
                slots = ','.join('?' for _ in chunk)
                for row in db.execute(f'SELECT job_id, value FROM job_targets WHERE job_id IN ({slots})', tuple(chunk)):
                    out[row['job_id']] = json.loads(row['value'])
        return out

    def by_request(self, key):
        with self.queue._transaction() as db:
            return self._value(db.execute('SELECT value FROM job_targets WHERE request_id=?', (key,)).fetchone())

    def rows(self):
        with self.queue._transaction() as db:
            return [self._value(row) for row in db.execute('SELECT value FROM job_targets')]

    def list_recent(self, limit=200, offset=0, *, research=None, search=None):
        """SQL-paginated remote job targets ordered newest-first by submitted_at."""
        clauses, params = [], []
        if research:
            clauses.append("json_extract(value, '$.request.spec.research_id') = ?")
            params.append(research)
        if search:
            like = f"%{search}%"
            clauses.append("(lower(job_id) LIKE ? OR lower(value) LIKE ?)")
            params.extend((like, like))
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = (
            f"SELECT value FROM job_targets{where} "
            "ORDER BY COALESCE(json_extract(value, '$.submitted_at'), 0) DESC, job_id DESC "
            "LIMIT ? OFFSET ?"
        )
        params.extend((int(limit), int(offset)))
        with self.queue._transaction() as db:
            return [self._value(row) for row in db.execute(sql, tuple(params))]

    def job_id_set(self):
        with self.queue._transaction() as db:
            return {row[0] for row in db.execute('SELECT job_id FROM job_targets')}

    def active_rows(self, states=('queued', 'claimed', 'blocked', 'unknown')):
        """SQL-filtered remote job targets matching `states` (avoids deserializing historical done rows)."""
        states = tuple(states)
        if not states:
            return []
        slots = ','.join('?' for _ in states)
        clauses = [f"json_extract(value, '$.observation.queue.state') IN ({slots})"]
        params = list(states)
        if 'unknown' in states or 'done' in states:
            clauses.append("json_extract(value, '$.observation') IS NULL")
        sql = f"SELECT value FROM job_targets WHERE {' OR '.join(clauses)}"
        with self.queue._transaction() as db:
            return [self._value(row) for row in db.execute(sql, tuple(params))]

    def duty_rows(self, local_node_id, *, since=None, include_unbounded=True):
        """SQL-filtered remote job targets that can affect agent check-in / dashboard duties."""
        clauses = [
            "json_extract(value, '$.observation') IS NULL",
            "json_extract(value, '$.observation.queue.state') != 'done'",
            "json_extract(value, '$.observation.storage_error') IS NOT NULL",
        ]
        params = [local_node_id]
        if include_unbounded:
            clauses.append("json_extract(value, '$.observation.recovery.status') = 'required'")
        if since is not None:
            clauses.append(
                "COALESCE(json_extract(value, '$.status_observed_at'), json_extract(value, '$.observed_at'), 0) > ?"
            )
            params.append(since)
        sql = (
            "SELECT value FROM job_targets "
            "WHERE json_extract(value, '$.execution_node_id') != ? "
            f"AND ({' OR '.join(clauses)})"
        )
        with self.queue._transaction() as db:
            return [self._value(row) for row in db.execute(sql, tuple(params))]

    def reserve(self, value):
        with self.queue._transaction(write=True) as db:
            previous = self._value(db.execute('SELECT value FROM job_targets WHERE request_id=?', (value['request_id'],)).fetchone())
            if previous:
                if previous['fingerprint'] != value['fingerprint']:
                    raise RequestConflict('request ID was already used with different content')
                return previous
            db.execute('INSERT INTO job_targets VALUES (?,?,?)', (value['id'], value['request_id'], json.dumps(value)))
            return value

    def update(self, jid, **fields):
        with self.queue._transaction(write=True) as db:
            value = self._value(db.execute('SELECT value FROM job_targets WHERE job_id=?', (jid,)).fetchone())
            if 'observation' in fields:
                previous = value.get('observation') or {}
                changed = not previous or previous.get('status_revision') != fields['observation'].get('status_revision')
                # Compare the saved version under the write transaction: a
                # repeated heartbeat (or concurrent observer) is not a change.
                value['status_observed_at'] = (fields['observed_at'] if changed else
                    value.get('status_observed_at', value.get('observed_at')))
            value.update(fields)
            db.execute('UPDATE job_targets SET value=? WHERE job_id=?', (json.dumps(value), jid))
            return value

    def mark_sent(self, jid):
        with self.queue._transaction(write=True) as db:
            value = self._value(db.execute('SELECT value FROM job_targets WHERE job_id=?', (jid,)).fetchone())
            if value.get('stop'):
                return False
            value['sent_at'] = time.time()
            db.execute('UPDATE job_targets SET value=? WHERE job_id=?', (json.dumps(value), jid))
            return True

    def import_events(self, node_id, events):
        with self.queue._transaction(write=True) as db:
            for event in events:
                record = self._value(db.execute('SELECT value FROM job_targets WHERE job_id=?',
                                               (event['job_id'],)).fetchone())
                if record is None or record['execution_node_id'] != node_id:
                    continue
                db.execute('''INSERT OR IGNORE INTO job_events
                    (event_id,job_id,revision,kind,at,committed_status) VALUES (?,?,?,?,?,?)''',
                    (*(event[key] for key in ('event_id', 'job_id', 'revision', 'kind', 'at')),
                     json.dumps(event['committed_status'])))
