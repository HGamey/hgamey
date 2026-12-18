"""Outbound node enrollment and calls; the center never dials the worker."""
import base64
import http.client
import json
import logging
import os
import socket
import threading
import time
from urllib.parse import urlsplit, urlencode, unquote
import urllib.request

from artifact_io import SafeRoot
from node_directory import REFRESH_S
from node_identity import load_identity

BODY_PIECE = 4 << 20   # a call's upload is fetched in pieces; a dropped connection is retried from the piece it cut
BODY_ATTEMPTS = 5
POOL_MAX_IDLE = 4
POOL_IDLE_TTL_S = 50.0
_REUSE_RETRY_ERRORS = (
    http.client.RemoteDisconnected,
    http.client.BadStatusLine,
    BrokenPipeError,
    ConnectionResetError,
)


def _open_connection(url, *, timeout=35, connections=None, guard=None, stop=None):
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
        return endpoint, connection, sock
    except BaseException:
        connection.close()
        if connections is not None:
            with guard:
                connections.discard(sock)
        raise


def exchange(url, method, path, body=b'', headers=None, *, timeout=35, connections=None, guard=None,
             stop=None, max_bytes=2 << 20):
    endpoint, connection, sock = _open_connection(
        url, timeout=timeout, connections=connections, guard=guard, stop=stop)
    try:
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


class _ConnectionPool:
    """Small LIFO HTTP/1.1 keep-alive pool for a NodeConnector's outbound center URL."""

    def __init__(self, url, connections, guard, stop, *, max_idle=POOL_MAX_IDLE, idle_ttl_s=POOL_IDLE_TTL_S):
        self.url = url
        self._connections = connections
        self._guard = guard
        self._stop = stop
        self._max_idle = max_idle
        self._idle_ttl_s = idle_ttl_s
        self._idle = []

    def _drop(self, connection, sock):
        try:
            connection.close()
        finally:
            with self._guard:
                self._connections.discard(sock)

    def _acquire(self, timeout, *, allow_reuse=True):
        if allow_reuse:
            now = time.monotonic()
            stale = []
            picked = None
            with self._guard:
                if self._stop.is_set():
                    raise ConnectionError('node connector is closed')
                while self._idle:
                    endpoint, connection, sock, idle_since = self._idle.pop()
                    if now - idle_since <= self._idle_ttl_s and connection.sock is not None:
                        picked = (endpoint, connection, sock)
                        break
                    stale.append((connection, sock))
            for connection, sock in stale:
                self._drop(connection, sock)
            if picked is not None:
                endpoint, connection, sock = picked
                try:
                    sock.settimeout(timeout)
                except OSError:
                    self._drop(connection, sock)
                    if self._stop.is_set():
                        raise ConnectionError('node connector is closed') from None
                else:
                    return endpoint, connection, sock, True
        endpoint, connection, sock = _open_connection(
            self.url, timeout=timeout, connections=self._connections, guard=self._guard, stop=self._stop)
        return endpoint, connection, sock, False

    def _release(self, endpoint, connection, sock):
        evicted = None
        keep = False
        with self._guard:
            if not self._stop.is_set() and connection.sock is not None and sock in self._connections:
                self._idle.append((endpoint, connection, sock, time.monotonic()))
                keep = True
                if len(self._idle) > self._max_idle:
                    _, old_conn, old_sock, _ = self._idle.pop(0)
                    evicted = (old_conn, old_sock)
        if not keep:
            self._drop(connection, sock)
        if evicted is not None:
            self._drop(*evicted)

    def exchange(self, method, path, body=b'', headers=None, *, timeout=35, max_bytes=2 << 20):
        allow_reuse = True
        while True:
            endpoint, connection, sock, reused = self._acquire(timeout, allow_reuse=allow_reuse)
            reusable = False
            try:
                connection.request(method, endpoint.path.rstrip('/') + path, body=body,
                                   headers={'User-Agent': 'phonefarm-target/1', **(headers or {})})
                response = connection.getresponse()
                length = response.length
                data = response.read(max_bytes + 1)
                if length is not None and len(data) != length:
                    raise http.client.IncompleteRead(data, length - len(data))
                if (not response.will_close and response.status < 500
                        and len(data) <= max_bytes and response.isclosed()):
                    reusable = True
                return {'status': response.status, 'headers': dict(response.getheaders()), 'body': data}
            except _REUSE_RETRY_ERRORS:
                reusable = False
                if reused and not self._stop.is_set():
                    allow_reuse = False
                    continue
                raise
            finally:
                if reusable:
                    self._release(endpoint, connection, sock)
                else:
                    self._drop(connection, sock)

    def close(self):
        with self._guard:
            idle = self._idle
            self._idle = []
        for _, connection, sock, _ in idle:
            self._drop(connection, sock)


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
        self._pool = _ConnectionPool(config['url'], self._connections, self._guard, self._stop)
        self._threads = []

    def _send(self, method, path, body=b'', headers=None, max_bytes=2 << 20):
        return self._pool.exchange(method, path, body, {
            'Authorization': 'Bearer ' + self.config['token'],
            'X-Expected-Node-ID': self.config['center_id'], **(headers or {})},
            max_bytes=max_bytes)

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
        self._pool.close()
        close_sockets(self._connections, self._guard)
        self.backend.close()
        for thread in threads:
            thread.join()
