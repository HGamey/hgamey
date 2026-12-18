"""Central artifact bytes remain usable after their execution computer disconnects."""
import http.client
import errno
import json
import threading
import sys
import unittest
from unittest.mock import patch

import test_multi_node_jobs as job_fixture
from test_node_results import registration, dataset
import test_node_evaluation as evaluation_fixture


class MultiNodeArtifactsTests(unittest.TestCase):
    def setUp(self):
        self.flow = job_fixture.MultiNodeJobTests()
        self.flow.setUp()
        self.addCleanup(self.flow.doCleanups)
        self.center, self.worker = self.flow.center, self.flow.worker
        from artifact_io import SafeRoot
        store = SafeRoot(self.worker.jobs.data_root)
        try:
            store.write_json('_node/center.json', self.flow.config)
        finally:
            store.close()

    def get(self, path, headers=None):
        connection = http.client.HTTPConnection(*self.center.server.server_address, timeout=15)
        try:
            connection.request('GET', path, headers={'Authorization': 'Bearer ' + self.flow.agent, **(headers or {})})
            reply = connection.getresponse()
            return reply.status, dict(reply.getheaders()), reply.read()
        finally:
            connection.close()

    def test_missing_paths_keep_the_remote_job_identity_before_and_after_collection(self):
        connector = self.flow.start_worker()
        artifacts = self.center.jobs.center.artifacts
        artifacts.close()
        completed = threading.Event()
        commit = self.worker.jobs.dispatch._commit_completion

        def committed(*args, **kwargs):
            result = commit(*args, **kwargs)
            completed.set()
            return result

        with patch.object(self.worker.jobs.dispatch, '_commit_completion', side_effect=committed):
            code, job = self.flow.submit({'bin': 'fixture', 'argv': ['-c', 'pass'],
                'device_access': 'none', 'execution_node_id': self.worker.jobs.node_id}, 'missing-output')
            self.assertEqual(code, 200, job)
            self.assertTrue(completed.wait(10))
        jid = job['id']
        self.assertEqual(self.center.call('GET', '/jobs/' + jid)[1]['state'], 'finished')
        for collected in (False, True):
            if collected:
                artifacts.collect(jid)
                self.assertEqual(artifacts.sync_status(jid)['status'], 'complete')
                connector.close()
            for route in ('out', 'out?meta=1', 'artifacts'):
                with self.subTest(collected=collected, route=route):
                    query = '&' if '?' in route else '?'
                    code, _, raw = self.get('/jobs/' + jid + '/' + route + query + 'path=missing/nested')
                    value = json.loads(raw)
                    self.assertEqual(code, 404, value)
                    self.assertEqual(value['code'], 'artifact_path_not_found', value)
                    self.assertEqual(value['path'], 'missing/nested')
                    self.assertIn('missing/nested', value['error'])

    def test_intake_failure_before_log_creation_is_a_terminal_collection_error(self):
        connector = self.flow.start_worker()
        artifacts = self.center.jobs.center.artifacts
        artifacts.close()  # Collect explicitly after the failed intake has returned.
        write_meta = self.worker.jobs._write_meta
        failed = []

        def no_space(jid, meta):
            write_meta(jid, meta)
            if not failed:
                failed.append(jid)
                raise OSError(errno.ENOSPC, 'fixture disk full before log creation')

        with patch.object(self.worker.jobs, '_write_meta', side_effect=no_space):
            code, job = self.flow.submit({'bin': 'fixture', 'argv': ['-c', 'pass'],
                'device_access': 'none', 'execution_node_id': self.worker.jobs.node_id}, 'intake-without-log')
        self.assertEqual(code, 200, job)
        jid = job['id']
        status = self.worker.jobs.status(jid)
        self.assertEqual((status['state'], status['queue']['state'], status['outcome']),
                         ('finished', 'done', 'failed'))
        self.assertFalse((self.worker.root / 'jobs' / jid / 'log').exists())
        code, source = self.worker.call('GET', '/node/executions/' + jid + '/source')
        self.assertEqual(code, 200, source)
        self.assertEqual(source['job']['id'], jid)
        self.assertIsNone(source['completion_problem'])
        self.assertIsNone(source['log_size'])
        self.assertEqual(self.worker.call('GET', '/node/executions/ffffffffffff/source')[0], 404)
        artifacts.collect(jid)
        synced = artifacts.sync_status(jid)
        self.assertEqual((synced['status'], synced['final']), ('error', True))
        self.assertEqual(synced['error'], 'finished execution has no log')
        self.assertEqual(self.center.jobs._read_root.read_json(jid + '/meta.json')['id'], jid)
        self.assertFalse((self.center.root / 'jobs' / jid / 'log').exists())
        self.assertFalse((self.center.root / 'jobs' / jid / '.collected/log.partial').exists())
        code, reply = self.worker.call('GET', '/jobs/' + jid + '/log')
        self.assertEqual((code, reply['error']), (409, 'execution has no log'))
        connector.close()
        from job_artifacts import JobArtifacts
        restarted = JobArtifacts(self.center.jobs)
        self.addCleanup(restarted.close)
        # Reopening the collector and receiving another terminal observation
        # must not retry a permanently absent log or forget the known job.
        with patch('job_artifacts.threading.Thread', side_effect=AssertionError('retried terminal absence')):
            record = self.center.jobs.center.remote(jid)
            restarted.observed(record)
        with patch.object(self.center.jobs.center, 'rpc', side_effect=AssertionError('reread missing log')):
            self.assertEqual(restarted.metadata(jid)['id'], jid)
            self.assertIsNone(restarted.completion_problem(jid))
            self.assertEqual(restarted.inputs(jid)['job_id'], jid)
            self.assertEqual(restarted.list(jid, {})['items'], [])
            code, reply = self.center.call('GET', '/jobs/' + jid + '/log')
            self.assertEqual((code, reply['error']), (409, 'finished execution has no log'))
        self.assertEqual(len(self.worker.jobs.dispatch.queue.rows()), 1)

    def test_short_log_transfers_never_replace_a_previous_log_or_publish_complete(self):
        self.flow.start_worker()
        artifacts = self.center.jobs.center.artifacts
        # Explicit collection keeps the transfer fault active for this exact job.
        artifacts.close()
        finished = threading.Event()
        commit = self.worker.jobs.dispatch._commit_completion

        def committed(*args, **kwargs):
            value = commit(*args, **kwargs)
            finished.set()
            return value

        with patch.object(self.worker.jobs.dispatch, '_commit_completion', side_effect=committed):
            code, job = self.flow.submit({'bin': 'fixture', 'argv': ['-c', "print('x' * 513)"],
                'device_access': 'none', 'execution_node_id': self.worker.jobs.node_id}, 'short-log')
            self.assertEqual(code, 200, job)
            self.assertTrue(finished.wait(10))
        jid = job['id']
        self.center.call('GET', '/jobs/' + jid)
        # Completed metadata cached by the previous version has no log length.
        # It must be refreshed before it can prove the log transfer complete.
        self.center.jobs.center.targets.update(jid, artifact_source={
            'job': self.worker.jobs.status(jid), 'completion_problem': None})
        original = self.worker.jobs.log_from(jid, 0)
        self.assertEqual(len(original), 514)
        cached = self.center.root / 'jobs' / jid / 'log'
        cached.parent.mkdir(exist_ok=True)
        cached.write_bytes(b'previous complete log')
        before = cached.stat().st_ino
        inherited = self.worker.server.RequestHandlerClass
        for declared in (len(original), 11):
            with self.subTest(declared=declared):
                class ShortLog(inherited):
                    def do_GET(handler):
                        if handler.path.startswith('/jobs/' + jid + '/log?'):
                            handler.send_response(200)
                            handler.send_header('Content-Length', str(declared))
                            handler.end_headers()
                            handler.wfile.write(original[:11])
                            handler.wfile.flush()
                            handler.close_connection = True
                            return
                        super().do_GET()

                self.worker.server.RequestHandlerClass = ShortLog
                artifacts.collect(jid)
                self.assertEqual(artifacts.sync_status(jid)['status'], 'error')
                self.assertEqual(self.center.jobs.center.targets.get(jid)['artifact_source']['log_size'], len(original))
                self.assertEqual(cached.read_bytes(), b'previous complete log')
                self.assertEqual(cached.stat().st_ino, before)
        self.worker.server.RequestHandlerClass = inherited
        artifacts.collect(jid)
        self.assertEqual(artifacts.sync_status(jid)['status'], 'complete')
        self.assertEqual(cached.read_bytes(), original)
        self.assertEqual(len(self.worker.jobs.dispatch.queue.rows()), 1)

    def test_finished_outputs_are_collected_in_chunks_and_results_survive_a_disconnected_worker(self):
        connector = self.flow.start_worker()
        finished, collected = threading.Event(), threading.Event()
        commit, update = self.worker.jobs.dispatch._commit_completion, self.center.jobs.center.targets.update
        ranges = []
        request = connector.backend.request

        def called(method, path, body, headers, **options):
            if '/out?' in path and 'Range' in headers:
                ranges.append(headers['Range'])
            return request(method, path, body, headers, **options)

        connector.backend.request = called

        def committed(*args, **kwargs):
            value = commit(*args, **kwargs)
            finished.set()
            return value

        def stored(jid, **fields):
            value = update(jid, **fields)
            if fields.get('artifacts_sync', {}).get('status') == 'complete':
                collected.set()
            return value

        program = ("from pathlib import Path; import sys; out=Path(sys.argv[1]); "
                   "(out/'report.json').write_text('{\"timing\":{\"gpu_ms\":2.413}}'); "
                   "(out/'large.bin').write_bytes(b'abcdefgh' * 400001); "
                   "(out/'image.png').write_bytes(%r); print('archived-original-log')" % evaluation_fixture.png())
        spec = {'bin': 'fixture', 'argv': ['-c', program, '@out'], 'device_access': 'none',
                'execution_node_id': self.worker.jobs.node_id}
        import job_artifacts
        with patch.object(job_artifacts, 'ARTIFACT_DEADLINE_S', 2), \
                patch.object(job_artifacts, 'REQUEST_ATTEMPTS', 1), \
                patch.object(self.worker.jobs.dispatch, '_commit_completion', side_effect=committed), \
                patch.object(self.center.jobs.center.targets, 'update', side_effect=stored):
            code, job = self.flow.submit(spec, 'collect-originals')
            self.assertEqual(code, 200, job)
            self.assertTrue(finished.wait(10))
            self.center.call('GET', '/jobs/' + job['id'])
            code, listing = self.center.call('GET', '/jobs/' + job['id'] + '/artifacts')
            self.assertEqual(code, 200, listing)
            self.assertTrue(collected.wait(15), 'finished originals were not collected in the background')
        self.assertGreaterEqual(len(ranges), 2)
        connector.close()
        code, _, data = self.get('/jobs/' + job['id'] + '/out?path=large.bin')
        self.assertEqual(code, 200)
        self.assertEqual(data, b'abcdefgh' * 400001)
        self.assertIn(b'archived-original-log', self.get('/jobs/' + job['id'] + '/log')[2])
        code, reference = self.center.call('GET', '/jobs/' + job['id'] + '/input-reference?path=report.json')
        self.assertEqual(code, 200, reference)
        manifest = registration('remote-result', job['id'])
        manifest['dataset'] = dataset()
        manifest['sources'] += [{'name': name, 'kind': 'job_output', 'job_id': job['id'], 'path': 'image.png'}
                                for name in ('image-a', 'image-b')]
        code, result = self.center.call('POST', '/results', manifest,
            token=self.flow.agent, headers={'X-Expected-Node-ID': self.center.jobs.node_id})
        self.assertEqual(code, 201, result)
        self.assertEqual(result['metric_evidence'][0]['status'], 'matched_source')
        self.assertEqual(result['provenance']['execution_node_id'], self.worker.jobs.node_id)
        self.assertEqual(result['manifest']['dataset'], dataset())
        code, collected_results = self.center.call('GET', '/results?datasets=1',
            token=self.flow.agent, headers={'X-Expected-Node-ID': self.center.jobs.node_id})
        self.assertEqual(code, 200, collected_results)
        self.assertEqual([item['result_id'] for item in collected_results['items']], ['remote-result'])
        self.assertEqual(collected_results['items'][0]['dataset'], dataset())
        url = next(item['url'] for item in result['current']['sources'] if item['name'] == 'report')
        self.assertEqual(self.get(url)[0], 200)
        envelope = evaluation_fixture.NodeEvaluationTests.envelope
        code, study = self.center.call('POST', '/research-state/research/study', envelope('create-study',
            {'title': 'Offline media fixture', 'objective': 'Read collected originals'}),
            headers={'X-Expected-Node-ID': self.center.jobs.node_id})
        self.assertEqual(code, 201, study)
        refs = [{'kind': 'result_source', 'node_id': self.center.jobs.node_id,
                 'result_id': 'remote-result', 'source_name': name} for name in ('image-a', 'image-b')]
        question = evaluation_fixture.NodeEvaluationTests.question(None, refs)
        code, evaluation = self.center.call('POST', '/research-state/request/offline-images',
            envelope('create-question', question), headers={'X-Expected-Node-ID': self.center.jobs.node_id})
        self.assertEqual(code, 201, evaluation)
        code, headers, image = self.get('/research-state/request/offline-images/media/A?revision=1',
                                       {'X-Expected-Node-ID': self.center.jobs.node_id})
        self.assertEqual((code, headers.get('Content-Type'), image), (200, 'image/png', evaluation_fixture.png()))
        self.assertEqual(self.center.jobs.dispatch.queue.rows(), [])

    def test_interrupted_copy_keeps_its_prefix_and_disk_failure_never_reserves_execution(self):
        connector = self.flow.start_worker()
        finished, failed = threading.Event(), threading.Event()
        commit, update = self.worker.jobs.dispatch._commit_completion, self.center.jobs.center.targets.update
        request = connector.backend.request
        ranges = []

        def interrupted(method, path, body, headers, **options):
            result = request(method, path, body, headers, **options)
            if 'path=large.bin' in path and 'Range' in headers:
                ranges.append(headers['Range'])
                if headers['Range'].startswith('bytes=1048576-'):
                    result['body'] = result['body'][:11]
            return result

        connector.backend.request = interrupted

        def committed(*args, **kwargs):
            value = commit(*args, **kwargs)
            finished.set()
            return value

        def stored(jid, **fields):
            value = update(jid, **fields)
            if fields.get('artifacts_sync', {}).get('status') == 'error':
                failed.set()
            return value

        program = ("from pathlib import Path; import sys; p=Path(sys.argv[1]); "
                   "(p/'large.bin').write_bytes(b'x'*2500000); (p/'small.json').write_bytes(b'{}')")
        spec = {'bin': 'fixture', 'argv': ['-c', program, '@out'], 'device_access': 'none',
                'execution_node_id': self.worker.jobs.node_id}
        import job_artifacts
        with patch.object(job_artifacts, 'ARTIFACT_DEADLINE_S', 2), \
                patch.object(job_artifacts, 'REQUEST_ATTEMPTS', 1), \
                patch.object(self.worker.jobs.dispatch, '_commit_completion', side_effect=committed), \
                patch.object(self.center.jobs.center.targets, 'update', side_effect=stored):
            code, job = self.flow.submit(spec, 'partial-originals')
            self.assertEqual(code, 200, job)
            self.assertTrue(finished.wait(10))
            self.center.call('GET', '/jobs/' + job['id'])
            self.assertTrue(failed.wait(15))
        status = self.center.jobs.status(job['id'])
        self.assertEqual((status['state'], status['queue']['state']), ('finished', 'done'))
        self.assertEqual(status['artifacts_sync']['status'], 'error')
        code, progress = self.center.call('GET', '/jobs/' + job['id'] + '/artifacts-sync')
        self.assertEqual(code, 200, progress)
        large = next(item for item in progress['files'] if item['path'] == 'large.bin')
        self.assertEqual((large['received_bytes'], large['complete']), (1048576, False))
        with self.assertRaises(FileNotFoundError):
            self.center.jobs._read_root.open_file(job['id'] + '/out/large.bin')
        # A different complete file can be used while the large transfer is broken.
        code, reference = self.center.call('GET', '/jobs/' + job['id'] + '/input-reference?path=small.json')
        self.assertEqual(code, 200, reference)
        with self.subTest('complete file remains readable while its sibling is incomplete and the node is offline'), \
                patch.object(self.center.jobs.center, 'rpc', side_effect=ConnectionError('fixture offline')):
            code, _, original = self.get('/jobs/' + job['id'] + '/out?path=small.json')
            self.assertEqual((code, original), (200, b'{}'))
        connector.backend.request = request
        with patch.object(self.center.jobs._read_root, 'append_file', side_effect=OSError(errno.ENOSPC, 'fixture disk full')):
            self.center.jobs.center.artifacts.collect(job['id'])
            with self.subTest('HTTP reports storage failure without publishing the partial file'):
                code, _, error = self.get('/jobs/' + job['id'] + '/out?path=large.bin')
                self.assertEqual(code, 507, error)
        self.assertIn('fixture disk full', self.center.jobs.status(job['id'])['artifacts_sync']['error'])
        self.assertEqual(self.worker.jobs.status(job['id'])['queue']['host_capacity']['state'], 'released')
        resumed = []

        def resumed_read(method, path, body, headers, **options):
            if 'path=large.bin' in path and 'Range' in headers:
                resumed.append(headers['Range'])
            return request(method, path, body, headers, **options)

        connector.backend.request = resumed_read
        self.center.jobs.center.artifacts.collect(job['id'])
        self.assertTrue(any(r.startswith('bytes=1048576-') for r in resumed), resumed)
        self.assertFalse(any(r.startswith('bytes=0-') for r in resumed), resumed)
        self.assertEqual(self.center.jobs.status(job['id'])['artifacts_sync']['status'], 'complete')
        self.assertEqual(self.get('/jobs/' + job['id'] + '/out?path=large.bin')[2], b'x' * 2500000)
        self.assertEqual(len(self.worker.jobs.dispatch.queue.rows()), 1)

    def test_corrupt_completed_transfer_can_be_fetched_again_without_reexecuting(self):
        connector = self.flow.start_worker()
        completed, failed = threading.Event(), threading.Event()
        commit, update = self.worker.jobs.dispatch._commit_completion, self.center.jobs.center.targets.update
        request = connector.backend.request
        corrupt = True
        def received(method, path, body, headers, **options):
            reply = request(method, path, body, headers, **options)
            if corrupt and 'path=original' in path and 'Range' in headers:
                reply['body'] = b'X' + reply['body'][1:]
            return reply
        connector.backend.request = received
        def committed(*args, **kwargs):
            value = commit(*args, **kwargs)
            completed.set()
            return value
        def stored(jid, **fields):
            value = update(jid, **fields)
            if fields.get('artifacts_sync', {}).get('status') == 'error':
                failed.set()
            return value
        spec = {'bin': 'fixture', 'argv': ['-c',
            "from pathlib import Path; import sys; Path(sys.argv[1]).write_bytes(b'original bytes')", '@out/original'],
            'device_access': 'none', 'execution_node_id': self.worker.jobs.node_id}
        import job_artifacts
        with patch.object(job_artifacts, 'ARTIFACT_DEADLINE_S', 2), \
                patch.object(job_artifacts, 'REQUEST_ATTEMPTS', 1), \
                patch.object(self.worker.jobs.dispatch, '_commit_completion', side_effect=committed), \
                patch.object(self.center.jobs.center.targets, 'update', side_effect=stored):
            code, job = self.flow.submit(spec, 'corrupt-transfer')
            self.assertEqual(code, 200, job)
            self.assertTrue(completed.wait(10))
            self.center.call('GET', '/jobs/' + job['id'])
            self.assertTrue(failed.wait(15))
        self.assertFalse((self.center.root / 'jobs' / job['id'] / 'out' / 'original').exists())
        corrupt = False
        self.center.jobs.center.artifacts.collect(job['id'])
        self.assertEqual(self.center.jobs.status(job['id'])['artifacts_sync']['status'], 'complete')
        self.assertEqual(self.get('/jobs/' + job['id'] + '/out?path=original')[2], b'original bytes')
        self.assertEqual(len(self.worker.jobs.dispatch.queue.rows()), 1)

    def test_live_prefix_and_finished_directory_use_center_urls(self):
        import socket
        import io
        import tarfile
        self.flow.start_worker()
        listener = socket.socket()
        self.addCleanup(listener.close)
        listener.bind(('127.0.0.1', 0))
        listener.listen()
        listener.settimeout(10)
        program = ("from pathlib import Path; import sys,socket; p=Path(sys.argv[1]); "
                   "p.mkdir(); f=p/'sample'; f.write_bytes(b'prefix'); "
                   "s=socket.create_connection(%r); s.sendall(b'ready'); s.recv(1); "
                   "f.write_bytes(b'prefix-complete')" % (listener.getsockname(),))
        code, job = self.flow.submit({'bin': 'fixture', 'argv': ['-c', program, '@out/nested'],
            'device_access': 'none', 'execution_node_id': self.worker.jobs.node_id}, 'live-file')
        self.assertEqual(code, 200, job)
        self.addCleanup(self.worker.jobs.reset_queue, job['id'], 'fixture cleanup')
        child, _ = listener.accept()
        self.addCleanup(child.close)
        self.assertEqual(child.recv(5), b'ready')
        self.assertEqual(self.get('/jobs/' + job['id'] + '/out?path=nested/sample')[2], b'prefix')
        self.assertEqual(self.center.call('GET', '/jobs/' + job['id'] + '/input-reference?path=nested/sample')[0], 409)
        finished = threading.Event()
        commit = self.worker.jobs.dispatch._commit_completion
        def committed(*args, **kwargs):
            value = commit(*args, **kwargs)
            finished.set()
            return value
        with patch.object(self.worker.jobs.dispatch, '_commit_completion', side_effect=committed):
            child.sendall(b'x')
            self.assertTrue(finished.wait(10))
        self.center.call('GET', '/jobs/' + job['id'])
        code, _, archive = self.get('/jobs/' + job['id'] + '/out?path=nested')
        self.assertEqual(code, 200, archive)
        with tarfile.open(fileobj=io.BytesIO(archive), mode='r:gz') as bundle:
            member = next(item for item in bundle.getmembers() if item.isfile())
            self.assertEqual(bundle.extractfile(member).read(), b'prefix-complete')

    def test_worker_consumes_a_finished_center_input_without_another_agent_token(self):
        connector = self.flow.start_worker()
        self.center.jobs.bins['fixture'] = (sys.executable, str(self.center.root))
        finished = threading.Event()
        commit = self.center.jobs.dispatch._commit_completion

        def committed(*args, **kwargs):
            value = commit(*args, **kwargs)
            finished.set()
            return value

        source = {'bin': 'fixture', 'argv': ['-c', "from pathlib import Path; import sys; Path(sys.argv[1]).write_bytes(b'original input')", '@out/source'],
                  'device_access': 'none'}
        with patch.object(self.center.jobs.dispatch, '_commit_completion', side_effect=committed):
            code, source_job = self.flow.submit(source, 'central-input')
            self.assertEqual(code, 200, source_job)
            self.assertTrue(finished.wait(10))
        code, reference = self.center.call('GET', '/jobs/' + source_job['id'] + '/input-reference?path=source')
        self.assertEqual(code, 200, reference)
        inputs = {'schema': 'phonefarm/job-inputs@1', 'node_id': self.center.jobs.node_id,
                  'cwd': 'default', 'files': [{'name': 'original', 'target': 'original', 'source': reference['source']}],
                  'bindings': []}
        consumer = {'bin': 'fixture', 'argv': ['-c',
            "from pathlib import Path; import sys; Path(sys.argv[2]).write_bytes(Path(sys.argv[1]).read_bytes())", '@in/original', '@out/copied'],
            'device_access': 'none', 'inputs': inputs, 'execution_node_id': self.worker.jobs.node_id}
        copied = threading.Event()
        worker_commit = self.worker.jobs.dispatch._commit_completion

        def worker_committed(*args, **kwargs):
            value = worker_commit(*args, **kwargs)
            copied.set()
            return value

        with patch.object(self.worker.jobs.dispatch, '_commit_completion', side_effect=worker_committed):
            code, job = self.flow.submit(consumer, 'consume-central')
            self.assertEqual(code, 200, job)
            self.assertTrue(copied.wait(10))
        code, status = self.center.call('GET', '/jobs/' + job['id'])
        self.assertEqual((code, status['exit']), (200, 0), status)
        self.assertEqual(self.get('/jobs/' + job['id'] + '/out?path=copied')[2], b'original input')
        self.assertEqual(self.flow.submit(consumer, 'consume-central')[1]['id'], job['id'])
        self.assertEqual(len(self.worker.jobs.dispatch.queue.rows()), 1)
        self.center.jobs.center.artifacts.collect(job['id'])
        connector.close()
        code, input_status = self.center.call('GET', '/jobs/' + job['id'] + '/inputs')
        self.assertEqual((code, input_status.get('declared')), (200, inputs), input_status)
        self.assertEqual(input_status['preparation']['status'], 'ready')
        self.assertEqual(input_status['node_id'], self.center.jobs.node_id)

    def test_artifact_sync_retries_transient_unknown_rpc_and_completes(self):
        import job_artifacts
        connector = self.flow.start_worker()
        self.addCleanup(connector.close)
        finished = threading.Event()
        commit = self.worker.jobs.dispatch._commit_completion

        def committed(*args, **kwargs):
            value = commit(*args, **kwargs)
            finished.set()
            return value

        payload = b'z' * (600 << 10)
        program = ("from pathlib import Path; import sys; "
                   "Path(sys.argv[1]).write_bytes(b'z' * (600 << 10))")
        spec = {'bin': 'fixture', 'argv': ['-c', program, '@out/blob.bin'], 'device_access': 'none',
                'execution_node_id': self.worker.jobs.node_id}
        real_rpc = self.center.jobs.center.rpc
        injected = {'source': False, 'chunk0': False, 'chunk1': False}

        def flaky_rpc(record, method, path, *args, **kwargs):
            if path.endswith('/source') and not injected['source']:
                injected['source'] = True
                raise ConnectionError('node call result is unknown; query the original operation')
            hdrs = kwargs.get('headers') or {}
            if 'path=blob.bin' in path and hdrs.get('Range', '').startswith('bytes=0-') and not injected['chunk0']:
                injected['chunk0'] = True
                raise ConnectionError('node call result is unknown; query the original operation')
            if ('path=blob.bin' in path
                    and hdrs.get('Range', '').startswith(f'bytes={job_artifacts.CHUNK}-')
                    and not injected['chunk1']):
                injected['chunk1'] = True
                return {'status': 503, 'headers': {}, 'body': b'transient'}
            return real_rpc(record, method, path, *args, **kwargs)

        with patch.object(self.worker.jobs.dispatch, '_commit_completion', side_effect=committed), \
                patch.object(job_artifacts, 'CHUNK', 256 << 10), \
                patch.object(job_artifacts, 'REQUEST_BACKOFF_S', 0.0), \
                patch.object(self.center.jobs.center, 'rpc', side_effect=flaky_rpc):
            code, job = self.flow.submit(spec, 'retry-artifacts')
            self.assertEqual(code, 200, job)
            self.assertTrue(finished.wait(10))
            self.center.call('GET', '/jobs/' + job['id'])
            self.center.jobs.center.artifacts.collect(job['id'])

        self.assertTrue(all(injected.values()), injected)
        self.assertEqual(self.center.jobs.status(job['id'])['artifacts_sync']['status'], 'complete')
        self.assertEqual(self.get('/jobs/' + job['id'] + '/out?path=blob.bin')[2], payload)

    def test_newer_poll_evicts_stale_poller_without_stealing_pending_call(self):
        import time
        from node_link import NodeLink
        link = NodeLink()
        first_result = []
        second_result = []
        first_entered = threading.Event()
        second_entered = threading.Event()

        def poller(out, entered):
            entered.set()
            out.append(link.poll('node-a', wait=5))

        t1 = threading.Thread(target=poller, args=(first_result, first_entered))
        t1.start()
        self.assertTrue(first_entered.wait(2))
        time.sleep(0.05)

        t2 = threading.Thread(target=poller, args=(second_result, second_entered))
        t2.start()
        self.assertTrue(second_entered.wait(2))
        t1.join(timeout=2)
        self.assertFalse(t1.is_alive(), 'stale poller should wake immediately when superseded')
        self.assertEqual(first_result, [[]])

        def caller():
            try:
                link.call('node-a', {'method': 'GET', 'path': '/ping', 'headers': {}, 'max_bytes': 1024},
                          deadline=time.monotonic() + 2)
            except ConnectionError:
                pass

        tc = threading.Thread(target=caller)
        tc.start()
        t2.join(timeout=2)
        self.assertEqual(len(second_result), 1)
        self.assertEqual(len(second_result[0]), 1)
        self.assertEqual(second_result[0][0]['path'], '/ping')
        link.abort('node-a', [second_result[0][0]['id']])
        tc.join(timeout=2)
        link.close()

    def test_connector_reply_retries_transient_error(self):
        import node_connector
        connector = self.flow.start_worker()
        self.addCleanup(connector.close)
        real_send = connector._send
        injected = {'err': False, 's503': False}

        def flaky_send(method, path, body=b'', headers=None, max_bytes=2 << 20):
            if method == 'POST' and path.endswith('/reply'):
                if not injected['err']:
                    injected['err'] = True
                    raise OSError('transient reply reset')
                if not injected['s503']:
                    injected['s503'] = True
                    return {'status': 503, 'headers': {}, 'body': b'transient'}
            return real_send(method, path, body, headers, max_bytes=max_bytes)

        with patch.object(connector, '_send', side_effect=flaky_send):
            spec = {'bin': 'fixture', 'argv': ['-c', 'print("ok")'], 'device_access': 'none',
                    'execution_node_id': self.worker.jobs.node_id}
            code, job = self.flow.submit(spec, 'reply-retry')
        self.assertEqual(code, 200, job)
        self.assertTrue(all(injected.values()), injected)

    def test_parallel_chunks_and_selective_zlib_compression_accelerate_raw_and_skip_png(self):
        import time
        import job_artifacts
        connector = self.flow.start_worker()
        finished, collected = threading.Event(), threading.Event()
        commit, update = self.worker.jobs.dispatch._commit_completion, self.center.jobs.center.targets.update
        raw_payload = (b'0123456789abcdef' * 220000)  # 3.52 MB highly compressible raw
        png_payload = evaluation_fixture.png() + (b'\x00' * 16384)
        stats = {'raw_compress_req': 0, 'raw_compressed_resp': 0, 'raw_wire_bytes': 0,
                 'png_compress_req': 0, 'in_flight': 0, 'peak_in_flight': 0}
        guard = threading.Lock()
        real_request = connector.backend.request

        def observed_request(method, path, body, headers, **options):
            is_raw = 'path=frame.raw' in path and 'Range' in headers
            is_png = 'path=preview.png' in path and 'Range' in headers
            if is_raw:
                with guard:
                    if headers.get('X-HG-Compress') == 'zlib':
                        stats['raw_compress_req'] += 1
                    stats['in_flight'] += 1
                    stats['peak_in_flight'] = max(stats['peak_in_flight'], stats['in_flight'])
                time.sleep(0.05)
                try:
                    reply = real_request(method, path, body, headers, **options)
                finally:
                    with guard:
                        stats['in_flight'] -= 1
                with guard:
                    if any(k.lower() == 'x-hg-compressed' and v == 'zlib' for k, v in reply['headers'].items()):
                        stats['raw_compressed_resp'] += 1
                    stats['raw_wire_bytes'] += len(reply['body'])
                return reply
            if is_png:
                with guard:
                    if 'X-HG-Compress' in headers:
                        stats['png_compress_req'] += 1
            return real_request(method, path, body, headers, **options)

        connector.backend.request = observed_request

        def committed(*args, **kwargs):
            value = commit(*args, **kwargs)
            finished.set()
            return value

        def stored(jid, **fields):
            value = update(jid, **fields)
            if fields.get('artifacts_sync', {}).get('status') == 'complete':
                collected.set()
            return value

        program = (
            "from pathlib import Path; import sys; out=Path(sys.argv[1]); "
            "(out/'frame.raw').write_bytes(b'0123456789abcdef' * 220000); "
            f"(out/'preview.png').write_bytes({evaluation_fixture.png()!r} + (b'\\x00' * 16384))"
        )
        spec = {'bin': 'fixture', 'argv': ['-c', program, '@out'], 'device_access': 'none',
                'execution_node_id': self.worker.jobs.node_id}
        with patch.object(self.worker.jobs.dispatch, '_commit_completion', side_effect=committed), \
                patch.object(self.center.jobs.center.targets, 'update', side_effect=stored):
            code, job = self.flow.submit(spec, 'parallel-compress')
            self.assertEqual(code, 200, job)
            self.assertTrue(finished.wait(10))
            self.center.call('GET', '/jobs/' + job['id'])
            self.assertTrue(collected.wait(15))
        self.assertGreaterEqual(stats['raw_compress_req'], 4, stats)
        self.assertEqual(stats['raw_compressed_resp'], stats['raw_compress_req'], stats)
        self.assertLess(stats['raw_wire_bytes'], len(raw_payload) // 10, stats)
        self.assertEqual(stats['png_compress_req'], 0, stats)
        self.assertGreaterEqual(stats['peak_in_flight'], 2, stats)
        self.assertEqual(self.get('/jobs/' + job['id'] + '/out?path=frame.raw')[2], raw_payload)
        self.assertEqual(self.get('/jobs/' + job['id'] + '/out?path=preview.png')[2], png_payload)

    def test_backward_compatible_with_old_worker_and_resumes_legacy_partial_prefix(self):
        import hashlib
        connector = self.flow.start_worker()
        finished = threading.Event()
        commit = self.worker.jobs.dispatch._commit_completion
        payload = b'LEGACY_RAW_BLOCK' * 150000  # 2.4 MB
        legacy_prefix_len = 300000  # non-1MiB boundary from legacy 256 KiB chunking
        real_request = connector.backend.request
        seen_ranges = []

        def old_worker_request(method, path, body, headers, **options):
            # Simulate an older worker that ignores X-HG-Compress and always replies uncompressed.
            stripped = {k: v for k, v in headers.items() if k.lower() != 'x-hg-compress'}
            if 'path=legacy.raw' in path and 'Range' in stripped:
                seen_ranges.append(stripped['Range'])
            return real_request(method, path, body, stripped, **options)

        def committed(*args, **kwargs):
            value = commit(*args, **kwargs)
            finished.set()
            return value

        program = "from pathlib import Path; import sys; (Path(sys.argv[1])/'legacy.raw').write_bytes(b'LEGACY_RAW_BLOCK' * 150000)"
        spec = {'bin': 'fixture', 'argv': ['-c', program, '@out'], 'device_access': 'none',
                'execution_node_id': self.worker.jobs.node_id}
        with patch.object(self.center.jobs.center.artifacts, 'observed', lambda record: None), \
                patch.object(self.worker.jobs.dispatch, '_commit_completion', side_effect=committed):
            code, job = self.flow.submit(spec, 'legacy-resume')
            self.assertEqual(code, 200, job)
            self.assertTrue(finished.wait(10))
            self.center.call('GET', '/jobs/' + job['id'])

        # Pre-seed a legacy .partial file + matching receipt (as if interrupted under 256 KiB chunking).
        jid = job['id']
        sha = hashlib.sha256(payload).hexdigest()
        key = hashlib.sha256(b'legacy.raw').hexdigest()
        artifacts = self.center.jobs.center.artifacts
        artifacts._directories(jid, 'legacy.raw')
        with artifacts.store.create_file(jid + '/.collected/' + key + '.partial') as fh:
            fh.write(payload[:legacy_prefix_len])
        artifacts.store.write_json(jid + '/.collected/' + key + '.json', {
            'path': 'legacy.raw', 'size': len(payload), 'sha256': sha,
            'received_bytes': legacy_prefix_len, 'complete': False, 'final': True, 'error': 'interrupted',
        })

        connector.backend.request = old_worker_request
        artifacts.collect(jid)
        self.assertEqual(self.center.jobs.status(jid)['artifacts_sync']['status'], 'complete')
        self.assertTrue(any(r.startswith(f'bytes={legacy_prefix_len}-') for r in seen_ranges), seen_ranges)
        self.assertFalse(any(r.startswith('bytes=0-') for r in seen_ranges), seen_ranges)
        self.assertEqual(self.get(f'/jobs/{jid}/out?path=legacy.raw')[2], payload)

    def test_decode_chunk_rejects_corrupt_oversized_and_unknown_compression(self):
        import zlib
        import job_artifacts
        with self.assertRaises(OSError):
            job_artifacts._decode_chunk({'headers': {'X-HG-Compressed': 'zlib'}, 'body': b'not-zlib'}, 16)
        with self.assertRaises(OSError):
            job_artifacts._decode_chunk({'headers': {'X-HG-Compressed': 'zlib'}, 'body': zlib.compress(b'A' * 32)}, 16)
        with self.assertRaises(OSError):
            job_artifacts._decode_chunk({'headers': {'X-HG-Compressed': 'zlib'}, 'body': zlib.compress(b'A' * 16)[:-4]}, 16)
        with self.assertRaises(OSError):
            job_artifacts._decode_chunk({'headers': {'X-HG-Compressed': 'br'}, 'body': b'1234'}, 4)


if __name__ == '__main__':
    unittest.main()
