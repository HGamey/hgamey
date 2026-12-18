"""Calls carried by a node's outbound poll; no retries or resource ownership."""
import secrets
import threading
import time


class NodeLink:
    def __init__(self):
        self._condition = threading.Condition()
        self._calls = {}
        self._pending = {}
        self._poll_gen = {}
        self._closed = False

    def poll(self, node_id, wait=15):
        with self._condition:
            gen = self._poll_gen.get(node_id, 0) + 1
            self._poll_gen[node_id] = gen
            # Wake any older superseded poller immediately so a stale/half-open socket cannot steal pending calls.
            self._condition.notify_all()
            pending = self._pending.setdefault(node_id, {})
            self._condition.wait_for(
                lambda: self._closed or self._poll_gen.get(node_id) != gen or pending,
                wait,
            )
            if self._closed or self._poll_gen.get(node_id) != gen:
                return []
            commands = []
            for call_id, call in pending.items():
                if call['deliver'] is not None and not call['deliver']():
                    call['cancelled'] = True
                else:
                    commands.append({'id': call_id, **call['request'], 'body_size': len(call['body'])})
            pending.clear()
            self._condition.notify_all()
            return commands

    def abort(self, node_id, call_ids):
        """Wake callers whose delivery or reply already failed instead of waiting out the full deadline."""
        with self._condition:
            changed = False
            for call_id in call_ids:
                call = self._calls.get(call_id)
                if call is not None and call['node_id'] == node_id and call['response'] is None:
                    call['cancelled'] = True
                    changed = True
            if changed:
                self._condition.notify_all()

    def call(self, node_id, request, body=b'', deadline=None, *, deliver=None):
        call_id = secrets.token_hex(16)
        call = {'node_id': node_id, 'request': request, 'body': body, 'response': None,
                'deliver': deliver, 'cancelled': False}
        with self._condition:
            self._calls[call_id] = call
            self._pending.setdefault(node_id, {})[call_id] = call
            self._condition.notify_all()
            try:
                wait = None if deadline is None else max(0, deadline - time.monotonic())
                self._condition.wait_for(lambda: self._closed or call['cancelled'] or call['response'] is not None, wait)
                if call['response'] is None:
                    raise ConnectionError('node call result is unknown; query the original operation')
                return call['response']
            finally:
                self._calls.pop(call_id, None)
                self._pending[node_id].pop(call_id, None)

    def body(self, node_id, call_id):
        with self._condition:
            call = self._calls[call_id]
            if call['node_id'] != node_id:
                raise KeyError(call_id)
            return call['body']

    def reply(self, node_id, call_id, status, headers, body):
        with self._condition:
            call = self._calls[call_id]
            if call['node_id'] != node_id:
                raise KeyError(call_id)
            call['response'] = {'status': status, 'headers': headers, 'body': body}
            self._condition.notify_all()

    def close(self):
        with self._condition:
            self._closed = True
            self._condition.notify_all()
