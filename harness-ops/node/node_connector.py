"""Outbound node enrollment and calls; the center never dials the worker."""
import base64
import http.client
import json
import logging
import os
import socket
import threading
from urllib.parse import urlsplit, urlencode, unquote
import urllib.request

from artifact_io import SafeRoot
from node_directory import REFRESH_S
from node_identity import load_identity

BODY_PIECE = 4 << 20   # a call's upload is fetched in pieces; a dropped connection is retried from the piece it cut
BODY_ATTEMPTS = 5


def exchange(url, method, path, body=b'', headers=None, *, timeout=35, connections=None, guard=None,
             stop=None, max_bytes=2 << 20):
    endpoint = urlsplit(url)
    cls = http.client.HTTPSConnection if endpoint.scheme == 'https' else http.client.HTTPConnection
    proxy = (urllib.request.getproxies().get('https') if endpoint.scheme == 'https'
             and not urllib.request.proxy_bypass(endpoint.hostname) else None)
    if proxy:
        proxy = urlsplit(proxy if '://' in proxy else 'http://' + proxy)
        if proxy.scheme != 'http' or not proxy.hostname:
            raise ValueError('HTTPS node connections require an HTTP CONNECT proxy')
        connection = cls(proxy.hostname, proxy.port or 80, timeout=35)
        proxy_headers = {}
        if proxy.username is not None:
            credential = unquote(proxy.username) + ':' + unquote(proxy.password or '')
            proxy_headers['Proxy-Authorization'] = 'Basic ' + base64.b64encode(credential.encode()).decode()
        # HTTPSConnection wraps the CONNECT tunnel in TLS and verifies the center hostname.
        connection.set_tunnel(endpoint.hostname, endpoint.port or 443, headers=proxy_headers)
    else:
        connection = cls(endpoint.hostname, endpoint.port, timeout=35)
    sock = None
    try:
        connection.connect()
        sock = connection.sock
        sock.settimeout(timeout)
        if connections is not None:
            with guard:
                if stop.is_set():
                    raise ConnectionError('node connector is closed')
                connections.add(sock)
        connection.request(method, endpoint.path.rstrip('/') + path, body=body,
                           headers={'User-Agent': 'phonefarm-target/1', **(headers or {})})
        response = connection.getresponse()
        length = response.length
        data = response.read(max_bytes + 1)
        if length is not None and len(data) != length:
            raise http.client.IncompleteRead(data, length - len(data))
        return {'status': response.status, 'headers': dict(response.getheaders()), 'body': data}
    finally:
        connection.close()
        if connections is not None:
            with guard:
                connections.discard(sock)


def close_sockets(connections, guard):
    with guard:
        sockets = list(connections)
    for sock in sockets:
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass  # A completed request may already have closed its socket.
        sock.close()


def join(center, invite, name, data_root):
    node_id = load_identity(data_root)
    response = exchange(center, 'POST', '/node-connect/join', json.dumps({
        'invite': invite, 'name': name, 'node_id': node_id}).encode(), {'Content-Type': 'application/json'})
    result = json.loads(response['body'])
    if response['status'] != 201:
        raise ValueError(result.get('error', 'node join failed'))
    store = SafeRoot(data_root)
    try:
        store.write_json('_node/center.json', {'url': center, 'center_id': result['center_id'],
                                             'token': result['token']})
        store.write_json(JOINED, {'center': center})
    finally:
        store.close()
    return result['node']


JOINED = '_node/joined.json'   # left by a join; the next start samples the phones once, so the center sees them


def just_joined(data_root):
    """Whether this start is the first since joining (it takes the mark). Otherwise phones are sampled only on request."""
    try:
        os.remove(os.path.join(data_root, JOINED))
        return True
    except FileNotFoundError:
        return False


class LocalHTTP:
    def __init__(self, url, token, node_id, sample=False):
        self.url, self.token, self.node_id, self.sample = url, token, node_id, sample
        self._connections, self._guard, self._stop = set(), threading.Lock(), threading.Event()
        self._events_cursor = self._pending_cursor = None
        self.has_more = False
        self._reports = 0

    def request(self, method, path, body, headers, max_bytes=2 << 20):
        return exchange(self.url, method, path, body, {**headers,
            'Authorization': 'Bearer ' + self.token, 'X-Expected-Node-ID': self.node_id},
            timeout=None, max_bytes=max_bytes, connections=self._connections, guard=self._guard, stop=self._stop)

    def snapshot(self):
        # Every outbound report asks the local sampler for fresh phone readings first, so they keep refreshing even when
        # nobody is reading them locally; a computer that cannot sample them falls back to a plain snapshot and reports
        # without them. The report right after joining samples the phones this way too.
        self._reports += 1
        response = self.request('GET', '/node/snapshot?devices=1', b'', {})
        if response['status'] != 200:
            response = self.request('GET', '/node/snapshot', b'', {})
        if response['status'] != 200:
            raise OSError('local snapshot returned HTTP ' + str(response['status']))
        snapshot = json.loads(response['body'])
        remote = self.request('GET', '/node/remote/devices', b'', {})
        snapshot['remote'] = json.loads(remote['body'])
        query = '?' + urlencode({'cursor': self._events_cursor}) if self._events_cursor else ''
        updates = self.request('GET', '/node/executions' + query, b'', {})
        if updates['status'] != 200:
            raise OSError('execution updates returned HTTP ' + str(updates['status']))
        page = json.loads(updates['body'])
        snapshot['executions'] = page['items']
        snapshot['execution_events'] = page['events']
        self._pending_cursor, self.has_more = page['next_cursor'], page['has_more'] or self.sample and self._reports == 1
        return snapshot

    def acknowledge(self):
        self._events_cursor = self._pending_cursor

    def close(self):
        self._stop.set()
        close_sockets(self._connections, self._guard)


class InputTransferFailed(Exception):
    pass


class NodeConnector:
    def __init__(self, config, backend):
        self.config, self.backend = config, backend
        self._stop = threading.Event()
        self._guard = threading.Lock()
        self._connections = set()
        self._threads = []

    def _send(self, method, path, body=b'', headers=None, max_bytes=2 << 20):
        return exchange(self.config['url'], method, path, body, {
            'Authorization': 'Bearer ' + self.config['token'],
            'X-Expected-Node-ID': self.config['center_id'], **(headers or {})},
            connections=self._connections, guard=self._guard, stop=self._stop, max_bytes=max_bytes)

    def _json(self, path, value):
        response = self._send('POST', path, json.dumps(value).encode(), {'Content-Type': 'application/json'})
        if response['status'] != 200:
            raise OSError('center returned HTTP ' + str(response['status']))
        return json.loads(response['body'])

    def _spawn(self, function, *args):
        def run():
            try:
                function(*args)
            finally:
                with self._guard:
                    self._threads.remove(threading.current_thread())
        with self._guard:
            if self._stop.is_set():
                return
            thread = threading.Thread(target=run, daemon=True, name='node-connector')
            self._threads.append(thread)
            thread.start()

    def start(self):
        self._spawn(self._poll)
        self._spawn(self._report)

    def _poll(self):
        while not self._stop.is_set():
            try:
                payload = self._json('/node-connect/poll', {})
                commands = payload.get('commands') if isinstance(payload, dict) else None
                if not isinstance(commands, list):
                    raise ValueError('invalid poll response from center')
                for command in commands:
                    self._spawn(self._execute, command)
            except (OSError, ValueError, KeyError, TypeError, http.client.HTTPException) as error:
                if not self._stop.is_set():
                    logging.warning('node connection interrupted: %s', error)
                    self._stop.wait(1)

    def _report(self):
        while not self._stop.is_set():
            try:
                self._json('/node-connect/report', self.backend.snapshot())
                self.backend.acknowledge()
                if self.backend.has_more:
                    continue
            except (OSError, ValueError, KeyError, TypeError, http.client.HTTPException) as error:
                if not self._stop.is_set():
                    logging.warning('node observation upload failed: %s', error)
            self._stop.wait(REFRESH_S)

    def _fetch_body(self, path, size):
        """The call's upload, None once the caller has left. Raises once a piece fails BODY_ATTEMPTS times running."""
        body, failures = bytearray(), 0
        while len(body) < size:
            length = min(BODY_PIECE, size - len(body))
            try:
                response = self._send('GET', path + '/body?' + urlencode({'offset': len(body), 'length': length}),
                                      max_bytes=length)
                if 400 <= response['status'] < 500:
                    return None
                if response['status'] != 200 or len(response['body']) != length:
                    raise OSError('center returned HTTP ' + str(response['status']))
            except (OSError, http.client.HTTPException) as error:
                failures += 1
                if failures == BODY_ATTEMPTS or self._stop.is_set():
                    raise InputTransferFailed(f'执行节点只收到随作业上传的输入的 {len(body)} / {size} 字节：{error}') from error
                self._stop.wait(2 ** failures)
                continue
            body += response['body']
            failures = 0
        return bytes(body)

    def _send_reply(self, path, body, headers, *, attempts=3, backoff_s=0.5):
        for attempt in range(max(1, int(attempts))):
            try:
                response = self._send('POST', path + '/reply', body, headers)
                if response['status'] < 500 or attempt + 1 >= attempts:
                    return response
            except (OSError, http.client.HTTPException):
                if attempt + 1 >= attempts or self._stop.is_set():
                    raise
            self._stop.wait(min(2.0, backoff_s * (2 ** attempt)))

    def _execute(self, command):
        try:
            path = '/node-connect/calls/' + command['id']
            body = b''
            if command['body_size']:
                try:
                    body = self._fetch_body(path, command['body_size'])
                except InputTransferFailed as error:
                    logging.warning('%s', error)
                    failure = json.dumps({'code': 'input_transfer_failed', 'error': str(error)}, ensure_ascii=False).encode()
                    self._send_reply(path, failure, {'X-Node-Response': json.dumps({
                        'status': 502, 'headers': {'Content-Type': 'application/json'}})})
                    return
                if body is None:
                    return  # The caller left before execution started.
            response = self.backend.request(command['method'], command['path'], body, command['headers'],
                                            max_bytes=command['max_bytes'])
            self._send_reply(path, response['body'], {'X-Node-Response': json.dumps({
                'status': response['status'], 'headers': response['headers']})})
        except (OSError, ValueError, http.client.HTTPException) as error:
            if not self._stop.is_set():
                logging.warning('node call response unknown; query its original operation: %s', error)

    def close(self):
        self._stop.set()
        with self._guard:
            threads = list(self._threads)
        close_sockets(self._connections, self._guard)
        self.backend.close()
        for thread in threads:
            thread.join()
