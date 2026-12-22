"""Business intake and job sources; execution owns the only resource queue."""
from collections import Counter
import os
import re
import secrets
import json
import time
import uuid
import threading

from job_targets import JobTargets
from job_artifacts import JobArtifacts
from job_dispatch import request_fingerprint
from job_queue import RequestConflict
import node_directory
from node_directory import DirectoryError, DEADLINE_S
import job_selection
import center_disk_gate

# An upload sent with a job to another computer is fetched by it from the center, through Cloudflare at about 180 KB/s
# measured. The center waits for it at this rate on top of DEADLINE_S, and refuses uploads it could not deliver in about
# nine minutes, within pf-node's 600-second submission timeout.
DELIVERY_RATE = 128 << 10
REMOTE_UPLOAD = 64 << 20
READY_RPC_DEADLINE_S = 25   # ready remote nodes behind high-latency/proxy links need >DEADLINE_S for submit/status RPCs


class JobCenter:
    def __init__(self, local):
        self.local = local
        self.artifacts = JobArtifacts(local)
        self.targets = JobTargets(local.dispatch.queue)
        self._guard = threading.Lock()
        self._stopping = {}
        self._delivering = Counter()   # jobs whose transfer is still waiting for the node
        self._closed = False

    def prepare_request(self, spec, *, resolve_default_layer=True):
        """Resolve business references once, before selecting an execution source."""
        if not isinstance(spec, dict):
            raise ValueError('job spec must be an object')
        spec = dict(spec)
        actor_id = spec.get('actor_id')
        if actor_id is not None:
            if not isinstance(actor_id, str) or not actor_id.strip() or len(actor_id) > 64:
                raise ValueError('actor_id 必须是 1-64 字符的非空字符串')
            spec['actor_id'] = actor_id.strip()
        research_id = spec.get('research_id')
        research_devices = []
        store = getattr(self.local, 'research', None)
        if research_id is not None:
            try:
                if store is None:
                    raise ValueError('this node keeps no research records')
                research_devices = store.get('research', research_id)['data'].get('device_requirements') or []
            except ValueError as error:
                raise ValueError(f'research_id must name a research on this node: {error}') from None
        direction_id = spec.get('direction_id')
        if direction_id is not None:
            if research_id is None:
                raise ValueError('direction_id requires research_id')
            try:
                if store is None:
                    raise ValueError('this node keeps no research records')
                if store.get('direction', direction_id)['research_id'] != research_id:
                    raise ValueError('direction_id must belong to research_id')
            except ValueError as error:
                raise ValueError(f'direction_id must name a direction on research {research_id}: {error}') from None
        layers = getattr(self.local, 'gray_layers', None)
        if layers is not None:
            spec = layers.resolve_for_spec(spec, resolve_default=resolve_default_layer)
        elif 'gray_layer' in spec:
            import gray_layers
            spec['gray_layer'] = gray_layers.validate_frozen_spec(
                spec['gray_layer'], binname=spec.get('bin'), argv=spec.get('argv'))
        return {'spec': spec, 'research_devices': list(research_devices)}

    def select_request(self, spec, *, infer_access=True, resolve_default_layer=True):
        return job_selection.select(
            self.local,
            self.prepare_request(spec, resolve_default_layer=resolve_default_layer),
            infer_access=infer_access,
        )

    def start(self, spec, body, request_id=None, *, admit=None, selection=None, internal=False, job_id=None):
        key = self.local.dispatch.request_key(request_id or uuid.uuid4().hex)
        previous = self.targets.by_request(key)
        fingerprint = request_fingerprint(spec, body)
        if previous:
            if previous['fingerprint'] != fingerprint:
                raise RequestConflict('request ID was already used with different content')
            if previous.get('stop') or self.refresh(previous):
                return self.status(previous['id'])
            return self.transfer(previous, body)
        # Requests already in the local queue retain their original defaults,
        # even if an argv item has become a registered alias or default gray layer changed since submission.
        prior_local = self.local.dispatch.queue.by_request(key)
        effective_spec = spec
        resolve_default_layer = True
        if prior_local is not None:
            same_command = (
                spec.get('bin') == prior_local['spec'].get('bin')
                and (spec.get('argv') or []) == (prior_local['spec'].get('argv') or [])
            )
            raw_gl = spec.get('gray_layer')
            prior_gl = prior_local['spec'].get('gray_layer')
            if same_command and 'gray_layer' not in spec:
                if isinstance(prior_gl, dict) and prior_gl.get('selection') == 'default':
                    effective_spec = {**spec, 'gray_layer': prior_gl}
                elif prior_gl is None:
                    resolve_default_layer = False
            elif same_command and isinstance(raw_gl, str) and raw_gl.strip().lower() == 'default':
                if isinstance(prior_gl, dict) and prior_gl.get('selection') == 'default':
                    effective_spec = {**spec, 'gray_layer': prior_gl}
        if prior_local is None and not internal:
            # Fail closed on a full center disk before anything is queued (a retried request is never refused here).
            archive = getattr(self.local.dataset_archive, "path", None)
            center_disk_gate.check(spec, getattr(self.local, "admit_min_free_bytes", 0), [self.local.dir, archive])
        node_id, request, phone = selection or self.select_request(
            effective_spec, infer_access=prior_local is None, resolve_default_layer=resolve_default_layer)
        if node_id == self.local.node_id and phone is None:
            return self.local.accept(
                request, body, key, job_id=job_id or secrets.token_hex(6), admit=admit, internal=internal
            )
        if spec.get('bin') == 'dataset_storage':
            raise ValueError('dataset_storage jobs can only run locally on the center')
        # The center's queue never reserves the worker's CPU or phone.
        if self.local.dispatch.queue.by_request(key):
            raise RequestConflict('request ID already belongs to a local job')
        if node_id != self.local.node_id:
            self.node(node_id)
        record = self.targets.reserve({'id': secrets.token_hex(6), 'request_id': key, 'fingerprint': fingerprint,
            'execution_node_id': node_id, 'request': request, 'submitted_at': time.time(),
            'device_selection': ({key: phone[key] for key in ('ref', 'node_id', 'device_id', 'serial', 'model')}
                                 if phone else None),
            'sent_at': None, 'stop': None, 'observation': None})
        return self.transfer(record, body)

    def node(self, node_id, entries=None):
        entries = self.local.directory.list() if entries is None else entries
        entry = next((entry for entry in entries if entry['node_id'] == node_id), None)
        if entry is None:
            raise ValueError('execution node is not registered: ' + str(node_id))
        return entry

    def connection(self, node_id, entries=None):
        """The link to the computer a job was sent to. One no longer in the directory (removed, or the job came
        with a center export) is not reached; the job is shown as last recorded."""
        try:
            return self.node(node_id, entries)['connection']
        except ValueError:
            return {'status': 'unregistered', 'last_seen_at': None}

    def remote(self, jid):
        record = self.targets.get(jid)
        return record if record and record['execution_node_id'] != self.local.node_id else None

    def _rpc_deadline(self, record, deadline_s):
        if deadline_s is not None:
            return deadline_s
        if DEADLINE_S != node_directory.DEADLINE_S:
            return DEADLINE_S
        if self.connection(record['execution_node_id']).get('status') == 'ready':
            return READY_RPC_DEADLINE_S
        return DEADLINE_S

    def rpc(self, record, method, path, body=b'', headers=None, *, max_bytes=2 << 20, response_bytes=0, deadline_s=None, deliver=None):
        base_deadline = self._rpc_deadline(record, deadline_s)
        return self.local.directory.link.call(record['execution_node_id'], {
            'method': method, 'path': path, 'headers': headers or {}, 'max_bytes': max_bytes}, body,
            deadline=time.monotonic() + base_deadline + (len(body) + max(0, response_bytes)) / DELIVERY_RATE,
            deliver=deliver)

    def observe(self, record, observation):
        record = self.targets.update(record['id'], observation=observation, observed_at=time.time())
        if record['execution_node_id'] != self.local.node_id:
            self.artifacts.observed(record)
            self._recollect_recovery_parents(record)
        if record['stop'] and observation.get('queue', {}).get('state') != 'done':
            self._send_stop_in_background(record)

    def _recollect_recovery_parents(self, record):
        parent = record['request']['spec'].get('recovery_for')
        observation = record.get('observation') or {}
        if (not parent or record.get('recovery_parents_invalidated')
                or observation.get('state') != 'finished' or observation.get('queue', {}).get('state') != 'done'):
            return
        while parent:
            original = self.remote(parent)
            self.artifacts.recollect(parent)
            parent = original['request']['spec'].get('recovery_for')
        # Each parent's pending copy is durable before acknowledging invalidation.
        # A crash before this write repeats it; a crash after it resumes that copy.
        self.targets.update(record['id'], recovery_parents_invalidated=True)

    def refresh(self, record):
        if record['execution_node_id'] == self.local.node_id:
            if self.local.dispatch.queue.get(record['id']) is None:
                return False
            self.observe(record, self.local.status(record['id']))
            return True
        if ((record.get('observation') or {}).get('queue', {}).get('state') == 'done'
                or self.connection(record['execution_node_id'])['status'] in ('disconnected', 'unregistered')):
            return record.get('observation') is not None
        try:
            response = self.rpc(record, 'GET', '/jobs/' + record['id'])
        except ConnectionError:
            return False
        if response['status'] == 200:
            self.observe(record, json.loads(response['body']))
            return True
        return False

    def transfer(self, record, body):
        if record.get('stop'):
            return self.status(record['id'])
        request = record['request']
        if (isinstance((request.get('spec') or {}).get('gray_layer'), dict)
                and getattr(self.local, 'gray_layers', None) is not None):
            resolved_spec = self.local.gray_layers.resolve_for_spec(request['spec'], resolve_default=False)
            request = {**request, 'spec': resolved_spec}
        if record['execution_node_id'] == self.local.node_id:
            from job_capacity import check_fit
            if self.targets.mark_sent(record['id']):
                job = self.local.accept(request, body, record['request_id'], job_id=record['id'],
                    admit=lambda: check_fit(request['spec'], self.local.dispatch.queue.capacity()))
                self.observe(record, job)
            return self.status(record['id'])
        with self._guard:
            self._delivering[record['id']] += 1
        try:
            response = self.rpc(record, 'POST', '/node/executions/' + record['id'], body,
                {'X-Execution': json.dumps({**request, 'center_id': self.local.node_id}),
                 'X-Request-ID': 'center:' + self.local.node_id + ':' + record['id']},
                deliver=lambda: self.targets.mark_sent(record['id']))
        except ConnectionError:
            return self.status(record['id'])
        finally:
            with self._guard:
                self._delivering[record['id']] -= 1
                if not self._delivering[record['id']]:
                    del self._delivering[record['id']]
        value = json.loads(response['body'])
        if response['status'] != 200:
            raise DirectoryError(response['status'], value.get('error', 'execution request failed'), value.get('code'))
        self.observe(record, value)
        return self.status(record['id'])

    def status(self, jid, *, record=None, nodes=None):
        record = self.targets.get(jid) if record is None else record
        if record['execution_node_id'] == self.local.node_id and record['observation'] is not None:
            return {**self.local.status(jid), 'device_selection': record['device_selection']}
        if record['observation'] is not None:
            value = dict(record['observation'])
        else:
            spec = record['request']['spec']
            value = {**spec, 'id': jid, 'started': record['submitted_at'], 'state': 'unknown',
                     'phase': 'submission_unknown', 'exit': None,
                     'queue': {'state': 'unknown', 'resources': []},
                     'recovery': {'status': 'unknown', 'reason': 'execution has not been reported'}}
            if record['stop'] and record['sent_at'] is None:
                value.update(state='finished', phase='finished', outcome='cancelled', ended=record['stop']['at'],
                             queue={'state': 'done', 'resources': []},
                             recovery={'status': 'not_needed', 'reason': 'cancelled before delivery'})
        for key in ('actor_id', 'research_id', 'direction_id', 'gray_layer'):
            if key in record['request']['spec']:
                value.setdefault(key, record['request']['spec'][key])
        value.update(request_id=record['request_id'], execution_node_id=record['execution_node_id'],
                     observed_at=record.get('observed_at'),
                     stop_requested=record['stop'],
                     device_selection=record['device_selection'],
                     artifacts_sync=record.get('artifacts_sync', {'status': 'pending'}),
                     connection=self.connection(record['execution_node_id'], nodes))
        return value

    def operation(self, jid, method, suffix, body=None, request_id=None):
        record = self.remote(jid)
        try:
            response = self.rpc(record, method, '/jobs/' + jid + suffix,
                b'' if body is None else json.dumps(body).encode(),
                {'Content-Type': 'application/json', **({'X-Request-ID': request_id} if request_id else {})})
        except ConnectionError as error:
            raise DirectoryError(503, str(error)) from error
        value = json.loads(response['body'])
        if response['status'] != 200:
            from node_session import SessionError
            raise SessionError(response['status'], value.get('code', 'execution_unavailable'),
                               value.get('error', 'execution operation failed'))
        if 'node_id' in value:
            value.update(node_id=self.local.node_id, execution_node_id=record['execution_node_id'])
        return value

    def recover(self, jid, kind, body, request_id):
        if body != {}:
            raise ValueError('recovery body must be empty; the original node derives the session')
        parent = self.remote(jid)
        key = self.local.dispatch.request_key(request_id)
        recovery = {'source_job_id': jid, 'kind': kind, 'body': body}
        original = parent['request']['spec']
        spec = {'bin': 'phonefarm', 'argv': [], 'device_access': 'recovery', 'recovery_for': jid,
                **{key: original[key] for key in ('actor_id', 'research_id', 'direction_id') if key in original}}
        record = self.targets.reserve({'id': secrets.token_hex(6), 'request_id': key,
            'fingerprint': request_fingerprint(recovery, b''), 'execution_node_id': parent['execution_node_id'],
            'request': {'spec': spec, 'research_devices': [], 'recovery': recovery},
            'device_selection': parent.get('device_selection'), 'submitted_at': time.time(),
            'sent_at': None, 'stop': None, 'observation': None})
        if record.get('stop') or record.get('observation') or record.get('sent_at') and self.refresh(record):
            return self.status(record['id'])
        return self.transfer(record, b'')

    def reset(self, jid, note):
        self.stop(jid, 'reset', {'note': note})
        status = self.status(jid)
        released = status['queue']['state'] == 'done'
        return {'released': released,
                'storage_committed': released and status['state'] == 'finished' and 'storage_error' not in status,
                'pending': not released, 'job': status}

    def cancel(self, jid, force):
        self.stop(jid, 'cancel', {'force': force})
        status = self.status(jid)
        return {'accepted': True, 'pending': status['queue']['state'] != 'done', 'job': status}

    def stop(self, jid, action, body):
        record = self.targets.update(jid, stop={'at': time.time(), 'action': action, **body})
        if self.connection(record['execution_node_id'])['status'] in ('disconnected', 'unregistered'):
            return
        if record['observation'] is None and record['sent_at'] is not None:
            # Handed to the node but never reported, as when its upload did not arrive. While the transfer still waits,
            # the job is reported and stopped once it arrives. After that, a node without the job never received it, so
            # the stop finishes it undelivered; one that still arrives late is reported and stopped then.
            with self._guard:
                if self._delivering[jid]:
                    return
            try:
                response = self.rpc(record, 'GET', '/jobs/' + jid)
            except ConnectionError:
                return
            if response['status'] == 404:
                self.targets.update(jid, sent_at=None)
                return
            if response['status'] == 200:
                self.observe(record, json.loads(response['body']))
            record = self.targets.get(jid)
        if record['observation'] is not None:
            thread = self._send_stop_in_background(record, explicit=True)
            if thread is not None:
                thread.join()

    def deliver_stop(self, record, explicit=False):
        if not explicit and (record['observation'] or {}).get('queue', {}).get('state') == 'done':
            return
        try:
            response = self.rpc(record, 'POST', '/jobs/' + record['id'] + '/' + record['stop']['action'],
                json.dumps({key: value for key, value in record['stop'].items() if key not in ('at', 'action')}).encode(),
                {'Content-Type': 'application/json'})
        except ConnectionError:
            return
        if response['status'] == 200:
            self.observe(record, json.loads(response['body'])['job'])

    def report(self, node_id, observations, events=()):
        self.targets.import_events(node_id, events)
        for observation in observations:
            record = self.targets.get(observation['id'])
            if record is None or record['execution_node_id'] != node_id:
                continue  # A machine reports only its own already-routed public jobs.
            self.observe(record, observation)
        for record in self.targets.rows():
            if record['execution_node_id'] == node_id:
                self.artifacts.observed(record)
                self._recollect_recovery_parents(record)
            if (record['execution_node_id'] == node_id and record['stop'] and record['observation'] is not None
                    and record['observation'].get('queue', {}).get('state') != 'done'):
                self._send_stop_in_background(record)

    def _send_stop_in_background(self, record, explicit=False):
        def run():
            try:
                self.deliver_stop(record, explicit)
            finally:
                with self._guard:
                    self._stopping.pop(record['id'])
        with self._guard:
            if self._closed:
                return
            if record['id'] in self._stopping:
                return self._stopping[record['id']]
            thread = threading.Thread(target=run, daemon=True, name='center-reset')
            self._stopping[record['id']] = thread
            thread.start()
            return thread

    def close(self):
        with self._guard:
            self._closed = True
            threads = list(self._stopping.values())
        for thread in threads:
            thread.join()
        self.artifacts.close()

    def by_request(self, key):
        record = self.targets.by_request(key)
        if record:
            self.refresh(record)
            return self.status(record['id'])
        row = self.local.dispatch.queue.by_request(key)
        if row:
            return self.local.status(row['job_id'])
        raise KeyError(key)

    def job_ids(self, rows=None, targets=None):
        # The local source is already durable. Do not copy its queue into a second ledger.
        rows = self.local.dispatch.queue.rows() if rows is None else rows
        targets = self.targets.rows() if targets is None else targets
        return {jid for jid in os.listdir(self.local.dir) if re.fullmatch(r'[0-9a-f]{12}', jid)} | {
            row['job_id'] for row in rows} | {row['id'] for row in targets}

    @staticmethod
    def _remote_task_row(record):
        status = record.get('observation') or {'queue': {'state': (
            'done' if record.get('stop') and record.get('sent_at') is None else 'unknown')}}
        # Check-in cursors are local: the worker may have committed before
        # the previous check-in, while its report arrived afterwards.
        return {'job_id': record['id'], 'spec': record['request']['spec'],
                'state': status['queue']['state'],
                'status_committed_at': record.get('status_observed_at', record.get('observed_at')),
                'observation': record.get('observation')}

    def task_rows(self):
        rows = self.local.dispatch.queue.rows()
        for record in self.targets.rows():
            if record['execution_node_id'] == self.local.node_id:
                continue
            rows.append(self._remote_task_row(record))
        return rows

    def active_task_rows(self, states=('queued', 'claimed', 'blocked', 'unknown')):
        """Only active/non-done rows across local queue and remote targets (no historical done scan)."""
        local_states = tuple(s for s in states if s in ('preparing', 'queued', 'claimed', 'blocked', 'done'))
        rows = self.local.dispatch.queue.rows(local_states) if local_states else []
        state_set = set(states)
        for record in self.targets.active_rows(states):
            if record['execution_node_id'] == self.local.node_id:
                continue
            row = self._remote_task_row(record)
            if row['state'] in state_set:
                rows.append(row)
        return rows

    def duty_task_rows(self, *, since=None, include_unbounded=True):
        """Only rows that can contribute to agent duties (filtered in SQL across local and remote tables)."""
        rows = self.local.dispatch.queue.duty_rows(since=since, include_unbounded=include_unbounded)
        for record in self.targets.duty_rows(
                self.local.node_id, since=since, include_unbounded=include_unbounded):
            if record['execution_node_id'] == self.local.node_id:
                continue
            rows.append(self._remote_task_row(record))
        return rows

    def queue_snapshot(self):
        local = self.local.dispatch.snapshot()
        nodes = [{'node_id': self.local.node_id, 'name': 'local', 'observed_at': time.time(),
                  'connection': {'status': 'ready'}, 'queue': local}]
        entries = self.local.directory.list() if self.local.directory else []
        nodes.extend({'node_id': entry['node_id'], 'name': entry['name'], 'connection': entry['connection'],
                      'observed_at': (entry.get('snapshot') or {}).get('at'),
                      'queue': (entry.get('snapshot') or {}).get('queue')} for entry in entries)
        return {**local, 'node_id': self.local.node_id, 'execution_queues': nodes}
