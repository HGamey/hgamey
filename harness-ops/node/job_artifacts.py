"""Materialize remote originals one file at a time; execution resources are unrelated."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
import threading
import time
from urllib.parse import urlencode
import zlib

from artifact_io import relative_path
from node_directory import DirectoryError

CHUNK = 1 << 20
CHUNK_WORKERS = 2
MAX_CONCURRENT_PER_NODE = 1
COMPRESS_MIN_BYTES = 4096
INCOMPRESSIBLE_EXTS = frozenset({
    '.png', '.exr', '.jpg', '.jpeg', '.webp', '.avif',
    '.gz', '.tgz', '.xz', '.bz2', '.zst', '.zip', '.7z', '.rar',
    '.mp4', '.mkv', '.webm', '.mov', '.apk', '.so',
})
ARTIFACT_DEADLINE_S = 25
REQUEST_ATTEMPTS = 3
REQUEST_BACKOFF_S = 1.0


def _should_compress(path, length):
    return length >= COMPRESS_MIN_BYTES and os.path.splitext(path)[1].lower() not in INCOMPRESSIBLE_EXTS


def _header(headers, name):
    target = name.lower()
    for key, value in (headers or {}).items():
        if key.lower() == target:
            return value
    return None


def _decode_chunk(response, expected_len):
    encoding = (_header(response.get('headers'), 'x-hg-compressed') or '').strip().lower()
    raw = response['body']
    if not encoding:
        block = raw
    elif encoding == 'zlib':
        try:
            decompressor = zlib.decompressobj()
            block = decompressor.decompress(raw, expected_len + 1)
            if not decompressor.eof or decompressor.unconsumed_tail:
                raise OSError('compressed artifact chunk exceeded expected length or was truncated')
        except zlib.error as error:
            raise OSError(f'compressed artifact chunk could not be decoded: {error}') from error
    else:
        raise OSError(f'unsupported artifact chunk compression: {encoding}')
    if len(block) != expected_len:
        raise OSError('artifact range was interrupted or changed')
    return block


class JobArtifacts:
    def __init__(self, executor, *, max_concurrent_per_node=None):
        self.executor = executor
        self.store = executor._read_root
        self._guard = threading.Lock()
        self._files, self._threads = {}, {}
        self._node_semaphores = {}
        self.max_concurrent_per_node = max(
            1, int(MAX_CONCURRENT_PER_NODE if max_concurrent_per_node is None else max_concurrent_per_node)
        )
        self._closed = False

    def _node_semaphore(self, node_id):
        key = node_id or ""
        with self._guard:
            sem = self._node_semaphores.get(key)
            if sem is None:
                sem = threading.Semaphore(self.max_concurrent_per_node)
                self._node_semaphores[key] = sem
            return sem

    @property
    def center(self):
        return self.executor.center

    def require_job(self, jid):
        self.executor.path(jid)
        if self.center.remote(jid) or self.executor.dispatch.queue.get(jid):
            return
        os.close(self.store.open_fd(jid, directory=True))

    def request(self, jid, path, *, headers=None, maximum=2 << 20, response_bytes=0, attempts=None, backoff_s=None, record=None):
        record = self.center.remote(jid) if record is None else record
        ready = self.center.connection(record['execution_node_id']).get('status') == 'ready'
        max_attempts = max(1, int(REQUEST_ATTEMPTS if attempts is None else attempts)) if ready else 1
        deadline_s = ARTIFACT_DEADLINE_S if ready else None
        base_backoff = REQUEST_BACKOFF_S if backoff_s is None else backoff_s
        last_error = None
        last_response = None
        for attempt in range(max_attempts):
            try:
                response = self.center.rpc(
                    record,
                    'GET',
                    path,
                    headers=headers,
                    max_bytes=maximum,
                    response_bytes=response_bytes,
                    deadline_s=deadline_s,
                )
            except ConnectionError as error:
                last_error = error
                last_response = None
                if attempt + 1 >= max_attempts or self._closed:
                    raise DirectoryError(503, str(error)) from error
            else:
                if response['status'] == 404:
                    raise FileNotFoundError(path)
                if response['status'] in (200, 206):
                    return response
                last_response = response
                last_error = None
                if response['status'] < 500 or attempt + 1 >= max_attempts or self._closed:
                    raise DirectoryError(response['status'], 'execution source could not be read: ' + path)
            if base_backoff > 0:
                time.sleep(min(4.0, base_backoff * (2 ** attempt)))
        if last_error is not None:
            raise DirectoryError(503, str(last_error)) from last_error
        raise DirectoryError(last_response['status'], 'execution source could not be read: ' + path)

    def source(self, jid, *, record=None, persist=True):
        record = self.center.remote(jid) if record is None else record
        saved = record.get('artifact_source')
        if (saved and saved['job']['state'] == 'finished' and saved['completion_problem'] is None
                and 'log_size' in saved):
            return saved
        value = json.loads(self.request(jid, '/node/executions/' + jid + '/source', record=record)['body'])
        if persist:
            self.center.targets.update(jid, artifact_source=value)
        return value

    def metadata(self, jid):
        if self.center.remote(jid):
            return self.source(jid)['job']
        return self.executor._read_meta(jid)

    def completion_problem(self, jid, *, record=None, persist=True):
        remote_rec = self.center.remote(jid) if record is None else (
            record if record.get('execution_node_id') != self.center.local.node_id else None
        )
        if remote_rec:
            if self.center.status(jid, record=remote_rec)['state'] != 'finished':
                return 'source job has not finished'
            return self.source(jid, record=remote_rec, persist=persist)['completion_problem']
        return self.executor.source_completion_problem(jid, self.executor.status(jid))

    def _directories(self, jid, path):
        self.store.mkdir(jid)
        self.store.mkdir(jid + '/out')
        self.store.mkdir(jid + '/.collected')
        parent = jid + '/out'
        for part in path.split('/')[:-1]:
            if part:
                parent += '/' + part
                self.store.mkdir(parent)

    def _receipt(self, path):
        try:
            return self.store.read_json(path)
        except FileNotFoundError:
            return {}

    def _lock(self, jid, path):
        with self._guard:
            return self._files.setdefault((jid, path), threading.Lock())

    def _target_present(self, target):
        try:
            with self.store.open_file(target):
                return True
        except OSError:
            return False

    def ensure_file(self, jid, path, *, record=None, persist=True):
        relative_path(path)
        with self._lock(jid, path):
            self._directories(jid, path)
            key = hashlib.sha256(path.encode()).hexdigest()
            receipt_path = jid + '/.collected/' + key + '.json'
            partial = jid + '/.collected/' + key + '.partial'
            target = jid + '/out/' + path
            previous = self._receipt(receipt_path)
            if previous.get('complete') and previous.get('final') and self._target_present(target):
                return
            final = self.completion_problem(jid, record=record, persist=persist) is None
            url = '/jobs/' + jid + '/out?' + urlencode({'path': path})
            info = json.loads(self.request(jid, url + '&meta=1', record=record)['body'])
            if (previous.get('complete')
                    and (previous['size'], previous['sha256']) == (info['size'], info['sha256'])
                    and self._target_present(target)):
                if persist:
                    self.store.write_json(receipt_path, {**previous, 'final': final})
                return
            same = previous.get('size') == info['size'] and previous.get('sha256') == info['sha256']
            if not same:
                try:
                    self.store.unlink(partial)
                except FileNotFoundError:
                    pass
            digest, offset = hashlib.sha256(), 0
            try:
                with self.store.open_file(partial) as stream:
                    for block in iter(lambda: stream.read(CHUNK), b''):
                        digest.update(block)
                        offset += len(block)
            except FileNotFoundError:
                with self.store.create_file(partial):
                    pass
            if offset >= info['size'] and (offset != info['size'] or digest.hexdigest() != info['sha256']):
                # A complete but corrupt transfer is not a resumable prefix.
                self.store.unlink(partial)
                with self.store.create_file(partial):
                    pass
                digest, offset = hashlib.sha256(), 0
            receipt = {'path': path, 'size': info['size'], 'sha256': info['sha256'],
                       'received_bytes': offset, 'complete': False, 'final': final, 'error': None}
            self.store.write_json(receipt_path, receipt)
            try:
                chunk_size = CHUNK
                workers = max(1, int(CHUNK_WORKERS))

                def fetch_range(chunk_start, chunk_end):
                    expected_len = chunk_end - chunk_start
                    req_headers = {'Range': f'bytes={chunk_start}-{chunk_end - 1}', 'If-Range': info['etag']}
                    if _should_compress(path, expected_len):
                        req_headers['X-HG-Compress'] = 'zlib'
                    response = self.request(
                        jid,
                        url,
                        headers=req_headers,
                        maximum=chunk_size,
                        response_bytes=expected_len,
                        record=record,
                    )
                    if response['status'] != 206:
                        raise OSError('artifact range was interrupted or changed')
                    return _decode_chunk(response, expected_len)

                with self.store.append_file(partial) as stream:
                    remaining = info['size'] - offset
                    if remaining <= chunk_size or workers == 1:
                        while offset < info['size']:
                            end = min(info['size'], offset + chunk_size)
                            block = fetch_range(offset, end)
                            stream.write(block)
                            stream.flush()
                            digest.update(block)
                            offset = end
                            receipt['received_bytes'] = offset
                            self.store.write_json(receipt_path, receipt)
                    else:
                        num_chunks = (remaining + chunk_size - 1) // chunk_size
                        window = min(workers, num_chunks)
                        next_submit = offset
                        in_flight = {}
                        with ThreadPoolExecutor(max_workers=window) as pool:
                            try:
                                while next_submit < info['size'] and len(in_flight) < window:
                                    end = min(info['size'], next_submit + chunk_size)
                                    in_flight[next_submit] = (end, pool.submit(fetch_range, next_submit, end))
                                    next_submit = end
                                while offset < info['size']:
                                    if self._closed:
                                        raise OSError('artifact collector is closed')
                                    end, future = in_flight.pop(offset)
                                    block = future.result()
                                    stream.write(block)
                                    stream.flush()
                                    digest.update(block)
                                    offset = end
                                    receipt['received_bytes'] = offset
                                    self.store.write_json(receipt_path, receipt)
                                    if next_submit < info['size']:
                                        if self._closed:
                                            raise OSError('artifact collector is closed')
                                        nxt_end = min(info['size'], next_submit + chunk_size)
                                        in_flight[next_submit] = (nxt_end, pool.submit(fetch_range, next_submit, nxt_end))
                                        next_submit = nxt_end
                            except BaseException:
                                for _, fut in in_flight.values():
                                    fut.cancel()
                                raise
                    os.fsync(stream.fileno())
                if offset != info['size'] or digest.hexdigest() != info['sha256']:
                    raise OSError('artifact bytes differ from the original size or SHA-256')
                self.store.replace(partial, target)
                self.store.sync(target, directory=False)
                self.store.write_json(receipt_path, {**receipt, 'complete': True})
            except (OSError, ValueError) as error:
                self.store.write_json(receipt_path, {**receipt, 'error': str(error)})
                raise

    def open_output(self, jid, path):
        if self.center.remote(jid):
            self.ensure_file(jid, path)
        return self.store.open_file(jid + '/out/' + path)

    def ensure_output(self, jid, path):
        if not path:
            return self.collect_tree(jid)
        relative_path(path)
        key = hashlib.sha256(path.encode()).hexdigest()
        receipt = self._receipt(jid + '/.collected/' + key + '.json')
        if receipt.get('complete') and receipt.get('final'):
            return
        parent = path.rpartition('/')[0]
        query = {'path': [parent], 'limit': ['100']}
        while True:
            page = self.list(jid, query)
            entry = next((item for item in page['items'] if item['path'] == path), None)
            if entry:
                if entry['kind'] == 'directory':
                    return self.collect_tree(jid, path)
                return self.ensure_file(jid, path)
            if page['next_cursor'] is None:
                raise FileNotFoundError(path)
            query['cursor'] = [page['next_cursor']]

    def list(self, jid, query):
        from node_read import artifact_page
        record = self.center.remote(jid)
        sync = (record or {}).get('artifacts_sync') or {}
        if record and sync.get('status') != 'complete' and not sync.get('final'):
            return json.loads(self.request(jid, '/jobs/' + jid + '/artifacts?' + urlencode(query, doseq=True))['body'])
        return artifact_page(self.store, jid, query)

    def sync_status(self, jid):
        record = self.center.remote(jid)
        if record is None:
            self.require_job(jid)
            return {'status': 'local', 'files': []}
        files = []
        try:
            directory = self.store.open_fd(jid + '/.collected', directory=True)
        except FileNotFoundError:
            directory = None
        if directory is not None:
            try:
                for name in sorted(os.listdir(directory)):
                    if name.endswith('.json') and name != 'inputs.json':
                        files.append(self.store.read_json(jid + '/.collected/' + name))
            finally:
                os.close(directory)
        return {**record.get('artifacts_sync', {'status': 'pending'}), 'files': files}

    def inputs(self, jid):
        path = jid + '/.collected/inputs.json'
        try:
            return self.store.read_json(path)
        except FileNotFoundError:
            pass
        value = json.loads(self.request(jid, '/jobs/' + jid + '/inputs')['body'])
        value.update(node_id=self.executor.node_id, execution_node_id=self.center.remote(jid)['execution_node_id'])
        if self.completion_problem(jid) is None:
            self._directories(jid, '')
            self.store.write_json(path, value)
        return value

    def collect_tree(self, jid, path=''):
        self._directories(jid, path + '/_')
        cursor = None
        while True:
            query = {'path': [path], 'limit': ['100']}
            if cursor:
                query['cursor'] = [cursor]
            page = self.list(jid, query)
            for item in page['items']:
                if item['kind'] == 'directory':
                    self.collect_tree(jid, item['path'])
                elif item['kind'] == 'file':
                    self.ensure_file(jid, item['path'])
                else:
                    raise ValueError('artifact is not a regular file or directory: ' + item['path'])
            cursor = page['next_cursor']
            if cursor is None:
                return

    def collect(self, jid):
        with self._lock(jid, ''):
            self._collect(jid)

    def _collect(self, jid):
        try:
            problem = self.completion_problem(jid)
            if problem:
                return
            self.center.targets.update(jid, artifacts_sync={'status': 'copying', 'at': time.time(), 'error': None})
            self.collect_tree(jid)
            source = self.source(jid)
            self.store.write_json(jid + '/meta.json', source['job'])
            self.inputs(jid)
            # A short read is not EOF: the finished source supplies the exact length.
            size = source.get('log_size')
            if 'log_size' in source and size is None:
                self.center.targets.update(jid, artifacts_sync={'status': 'error', 'at': time.time(),
                    'error': 'finished execution has no log', 'final': True})
                return
            if size is None:
                raise ValueError('execution source has not confirmed its finished log size')
            temporary = jid + '/.collected/log.partial'
            try:
                self.store.unlink(temporary)
            except FileNotFoundError:
                pass
            with self.store.create_file(temporary) as stream:
                offset = 0
                while offset < size:
                    length = min(CHUNK, size - offset)
                    block = self.request(
                        jid,
                        f'/jobs/{jid}/log?offset={offset}&limit={length}',
                        maximum=CHUNK,
                        response_bytes=length,
                    )['body']
                    if len(block) != length:
                        raise OSError('log range was interrupted or differs from the finished source size')
                    stream.write(block)
                    offset += len(block)
                stream.flush()
                os.fsync(stream.fileno())
            self.store.replace(temporary, jid + '/log')
            self.store.sync(jid + '/log', directory=False)
            self.center.targets.update(jid, artifacts_sync={'status': 'complete', 'at': time.time(), 'error': None})
        except (OSError, ValueError) as error:
            self.center.targets.update(jid, artifacts_sync={'status': 'error', 'at': time.time(), 'error': str(error)})

    def recollect(self, jid):
        # A recovery writes new reports into its original session directory.
        # Unchanged files keep their inode and existing result-source bindings.
        with self._lock(jid, ''):
            for receipt in self.sync_status(jid)['files']:
                with self._lock(jid, receipt['path']):
                    key = hashlib.sha256(receipt['path'].encode()).hexdigest()
                    path = jid + '/.collected/' + key + '.json'
                    self.store.write_json(path, {**self._receipt(path), 'final': False})
            record = self.center.targets.update(jid, artifacts_sync={'status': 'pending'})
        self.observed(record)

    def observed(self, record):
        status = record.get('observation') or {}
        sync = record.get('artifacts_sync') or {}
        if (status.get('state') != 'finished' or status.get('queue', {}).get('state') != 'done'
                or sync.get('status') == 'complete' or sync.get('final')):
            return
        jid = record['id']
        node_id = record.get('execution_node_id') or ''
        sem = self._node_semaphore(node_id)

        def run():
            sem.acquire()
            try:
                self.collect(jid)
            finally:
                sem.release()
                with self._guard:
                    self._threads.pop(jid, None)

        with self._guard:
            if self._closed or jid in self._threads:
                return
            thread = threading.Thread(target=run, daemon=True, name='job-artifacts')
            self._threads[jid] = thread
            thread.start()

    def close(self):
        with self._guard:
            self._closed = True
            threads = list(self._threads.values())
        for thread in threads:
            thread.join()
