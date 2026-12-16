"""External derived exports retain source identity, original locks and errors."""
from contextlib import contextmanager, ExitStack
import http.client
from http.server import ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

NODE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(NODE))
import artifact_io
import job_export_cache
import node_service
from node_service import Jobs, make_handler, readonly_token

JID = "0123456789ab"
TOKEN = readonly_token("export-cache-fixture-admin-not-production")


@contextmanager
def endpoint(jobs):
    handler = make_handler(None, jobs, "export-cache-fixture-admin-not-production")
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    def get(path, headers=None, *, method="GET", body=None):
        connection = http.client.HTTPConnection(*server.server_address, timeout=3)
        try:
            connection.request(method, path, body=body,
                               headers={"Authorization": "Bearer " + TOKEN, **(headers or {})})
            response = connection.getresponse()
            return response.status, dict(response.getheaders()), response.read()
        finally:
            connection.close()
    try:
        yield f"http://127.0.0.1:{server.server_port}", get
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)
        jobs.history.close()
        jobs.directory.close()
        jobs.games.close()
        if thread.is_alive():
            raise RuntimeError("export fixture HTTP thread did not exit")


class ExportCacheTests(unittest.TestCase):
    def test_cli_announces_export_preparation_before_the_first_directory_is_packed(self):
        with tempfile.TemporaryDirectory(prefix="export-progress-") as temporary, ExitStack() as cleanup:
            root = Path(temporary)
            jobs = Jobs(str(root / "node"), {}, export_cache_root=str(root / "cache"))
            cleanup.callback(jobs._read_root.close)
            cleanup.callback(jobs.export_cache.close)
            out = Path(jobs.path(JID, "out"))
            out.mkdir(parents=True)
            raw = b"dataset fixture bytes"
            (out / "dataset.bin").write_bytes(raw)
            jobs._write_meta(JID, {"id": JID, "bin": "fixture", "started": 1, "exit": 0})
            errors = root / "stderr"
            seen_before_packing = []
            metadata = node_service.DirectoryTar.metadata

            def preparing(archive, rel, cache, lock, need_hash):
                # The CLI cannot receive metadata until this returns. Observe a
                # real stderr file here, so a buffered or late message fails too.
                if need_hash:
                    seen_before_packing.append(errors.read_text())
                return metadata(archive, rel, cache, lock, need_hash)

            with endpoint(jobs) as (url, request):
                identity = json.loads(request("/node")[2])
                env = {"PATH": os.defpath, "HOME": str(root), "NO_PROXY": "*", "LANG": "C.UTF-8",
                       "PF_NODE_URL": url, "PF_NODE_ID": identity["node_id"], "PF_NODE_TOKEN": TOKEN}
                with errors.open("w") as stderr, patch.object(node_service.DirectoryTar, "metadata", preparing):
                    cli = subprocess.run([sys.executable, str(NODE / "pf-node"), "--out-dir",
                                          str(root / "download"), "out", JID], env=env, cwd=root,
                                         stdout=subprocess.PIPE, stderr=stderr, timeout=10)
                self.assertEqual(cli.returncode, 0, errors.read_text())
                self.assertEqual(len(seen_before_packing), 1)
                self.assertIn("正在准备导出", seen_before_packing[0])
                self.assertIn("打包", seen_before_packing[0])
                self.assertIn("sha256 已校验", errors.read_text())
                self.assertEqual((root / "download/dataset.bin").read_bytes(), raw)

    def test_overview_and_clear_all_are_bounded_and_regenerable_only(self):
        with tempfile.TemporaryDirectory(prefix="export-overview-") as temporary, ExitStack() as cleanup:
            root = Path(temporary).resolve()
            jobs = Jobs(str(root / "node"), {}, export_cache_root=str(root / "cache"))
            cleanup.callback(jobs._read_root.close)
            cleanup.callback(jobs.export_cache.close)
            second = "ba9876543210"
            for jid in (JID, second):
                job = Path(jobs.path(jid))
                (job / "out").mkdir(parents=True)
                (job / "out" / "result.bin").write_bytes(("original " + jid).encode())
                jobs._write_meta(jid, {"id": jid, "bin": "fixture", "started": 1, "exit": 0})
            originals = {jid: (Path(jobs.path(jid)) / "out/result.bin").read_bytes() for jid in (JID, second)}
            for jid in (JID, second):
                opened, _ = jobs.out_blob(jid)
                opened.read()
                opened.close()
            cache = root / "cache" / jobs.export_cache.namespace
            seeded = {jid: len(list((cache / jid).glob("*.tar.gz*"))) for jid in (JID, second)}
            self.assertTrue(all(count >= 1 for count in seeded.values()), "fixture expects cache entries per job")
            (cache / "not-a-job").mkdir()
            (cache / "not-a-job" / ".outcache-0123456789.tar.gz").write_bytes(b"untracked place")

            with endpoint(jobs) as (url, request):
                identity = json.loads(request("/node")[2])
                read_headers = {"X-Expected-Node-ID": identity["node_id"]}
                write_headers = {**read_headers, "Content-Type": "application/json",
                                 "Authorization": "Bearer export-cache-fixture-admin-not-production"}
                code, _, raw = request("/export-caches", read_headers)
                value = json.loads(raw)
                self.assertEqual(code, 200)
                self.assertEqual(value["schema"], "phonefarm/export-cache-overview@1")
                self.assertEqual([item["job_id"] for item in value["jobs"]], [JID, second],
                                 "only real job namespaces are enumerated")
                self.assertEqual(value["totals"]["count"], sum(seeded.values()))
                self.assertTrue(value["complete"])
                # 只读 token 可以查看聚合；管理员对专用 /clear 的显式 POST 即可清理。
                self.assertEqual(request("/export-caches/clear", read_headers, method="POST",
                                         body=b"{}")[0], 401)
                code, _, raw = request("/export-caches/clear", write_headers, method="POST", body=b"{}")
                value = json.loads(raw)
                self.assertEqual(code, 200)
                self.assertEqual(value["deleted"]["count"], sum(seeded.values()))
                self.assertEqual(value["totals"]["count"], 0)
                self.assertTrue(value["complete"])
                for jid in (JID, second):
                    self.assertEqual(list((cache / jid).glob("*.tar.gz*")), [])
                    self.assertEqual((Path(jobs.path(jid)) / "out/result.bin").read_bytes(), originals[jid])
                self.assertTrue((cache / "not-a-job" / ".outcache-0123456789.tar.gz").exists(),
                                "non-job namespaces must not be touched")
                # 清理后聚合回到零，且不创建任何新目录。
                code, _, raw = request("/export-caches", read_headers)
                self.assertEqual(json.loads(raw)["totals"]["count"], 0)

    def test_explicit_cleanup_uses_export_lock_and_preserves_open_download_and_originals(self):
        with tempfile.TemporaryDirectory(prefix="export-cleanup-") as temporary, ExitStack() as cleanup:
            root = Path(temporary).resolve()
            jobs = Jobs(str(root / "node"), {}, export_cache_root=str(root / "cache"))
            cleanup.callback(jobs._read_root.close)
            cleanup.callback(jobs.export_cache.close)
            job = Path(jobs.path(JID))
            (job / "out").mkdir(parents=True)
            (job / "in").mkdir()
            (job / "out" / "result.bin").write_bytes(b"original result")
            (job / "in" / "input.bin").write_bytes(b"original input")
            jobs._write_meta(JID, {"id": JID, "bin": "fixture", "started": 1, "exit": 0})
            originals = {path: path.read_bytes() for path in (job / "meta.json", job / "in/input.bin", job / "out/result.bin")}
            path = f"/jobs/{JID}/export-cache"
            destination = root / "cache" / jobs.export_cache.namespace / JID
            with endpoint(jobs) as (url, request):
                identity = json.loads(request("/node")[2])
                self.assertIn("jobs.export-cache-cleanup-v1", identity["capabilities"])
                read_headers = {"X-Expected-Node-ID": identity["node_id"]}
                write_headers = {**read_headers, "Content-Type": "application/json",
                                 "Authorization": "Bearer export-cache-fixture-admin-not-production"}
                code, _, raw = request(path, read_headers)
                self.assertEqual((code, json.loads(raw)["count"], json.loads(raw)["bytes"]), (200, 0, 0))
                self.assertFalse(destination.parent.exists())
                self.assertFalse((job / ".out-export.lock").exists())
                self.assertEqual(request(path, {**read_headers, "Content-Type": "application/json"},
                                         method="POST", body=b"{}")[0], 401)
                self.assertEqual(request(path, {"Authorization": write_headers["Authorization"], "Content-Type": "application/json"},
                                         method="POST", body=b"{}")[0], 400)
                opened, _ = jobs.out_blob(JID)
                cleanup.callback(opened.close)
                expected = opened.read(); opened.seek(0)
                archives = list(destination.glob("*.tar.gz"))
                metadata = Path(str(archives[0]) + ".json")
                kept = destination / ".outcache-0123456789.tar.gz.tmp"
                kept.write_bytes(b"retained partial")
                link = destination / ".outcache-aaaaaaaaaa.tar.gz"
                link.symlink_to(job / "out/result.bin")
                with artifact_io.export_lock(jobs._read_root, JID):
                    code, _, raw = request(path, write_headers, method="POST", body=b"{}")
                    self.assertEqual((code, json.loads(raw)["code"]), (409, "export_busy"))
                real_unlink = os.unlink
                def deny_metadata(name, *args, **kwargs):
                    if name == metadata.name:
                        raise PermissionError("fixture metadata removal denied")
                    return real_unlink(name, *args, **kwargs)
                with patch.object(job_export_cache.os, "unlink", side_effect=deny_metadata):
                    code, _, raw = request(path, write_headers, method="POST", body=b"{}")
                value = json.loads(raw)
                self.assertEqual((code, value["deleted"], value["count"], value["bytes"], value["complete"]),
                                 (200, {"count": 1, "bytes": len(expected)}, 1, metadata.stat().st_size, False))
                self.assertEqual({error["operation"] for error in value["errors"]}, {"inspect", "unlink"})
                self.assertTrue(link.is_symlink())
                self.assertEqual(opened.read(), expected, "unlink must allow the original download FD to finish")
                link.unlink()  # Remove only the intentionally invalid fixture entry before the successful CLI pass.
                process = subprocess.run([sys.executable, str(NODE / "pf-node"), "--url", url,
                    "--node-id", identity["node_id"], "export-cache", JID, "--clear"],
                    env={"PATH": os.defpath, "HOME": str(root), "PF_NODE_TOKEN": "export-cache-fixture-admin-not-production",
                         "NO_PROXY": "*", "no_proxy": "*", "PYTHONDONTWRITEBYTECODE": "1"},
                    cwd=root, capture_output=True, text=True, timeout=10)
                self.assertEqual(process.returncode, 0, process.stderr + process.stdout)
                cleared = json.loads(process.stdout)
                self.assertEqual((cleared["deleted"]["count"], cleared["count"], cleared["complete"]), (1, 0, True))
                code, _, raw = request(path, write_headers, method="POST", body=b"{}")
                self.assertEqual((code, json.loads(raw)["deleted"]), (200, {"count": 0, "bytes": 0}))
                self.assertEqual(kept.read_bytes(), b"retained partial")
                self.assertEqual({path: path.read_bytes() for path in originals}, originals)
                self.assertTrue((job / ".out-export.lock").is_file())
                self.assertEqual(request(f"/jobs/{JID}/out?meta=1")[0], 200)
                self.assertEqual(json.loads(request(path)[2])["count"], 2)

    def test_external_cache_isolates_sources_reopens_and_never_falls_back(self):
        with tempfile.TemporaryDirectory(prefix="export-cache-") as temporary, ExitStack() as cleanup:
            root = Path(temporary).resolve()
            cache_root = root / "external cache"

            def jobs_at(name, cache=None):
                jobs = Jobs(str(root / name), {}, export_cache_root=str(cache) if cache else None)
                cleanup.callback(jobs._read_root.close)
                cleanup.callback(jobs.export_cache.close)
                return jobs

            def seed(jobs, content):
                job = Path(jobs.path(JID))
                (job / "out" / "nested").mkdir(parents=True)
                (job / "out" / "nested" / "result.bin").write_bytes(content)
                (job / "log").write_bytes(b"synthetic source log\n")
                jobs._write_meta(JID, {"id": JID, "bin": "offline-fixture", "started": 1, "exit": 0})
                return job

            def archive(jobs):
                opened, info = jobs.out_blob(JID)
                with opened:
                    data = opened.read()
                return data, info

            def payload(data):
                with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as source:
                    return source.extractfile("./nested/result.bin").read()

            def files(paths):
                return {str(path): (path.stat().st_ino, path.stat().st_mtime_ns, path.read_bytes()) for path in paths}

            def legacy_files(job):
                return files(job.glob(".outcache-*"))

            def cli(url, node_id, destination, *args):
                return subprocess.run([sys.executable, str(NODE / "pf-node"), "--url", url,
                    "--node-id", node_id, "--out-dir", str(destination), "out", JID, *args],
                    env={"PATH": os.defpath, "HOME": str(root), "PF_NODE_TOKEN": TOKEN,
                         "NO_PROXY": "*", "no_proxy": "*", "PYTHONDONTWRITEBYTECODE": "1"},
                    cwd=root, capture_output=True, text=True, timeout=10)

            legacy = jobs_at("source A")
            job_a = seed(legacy, b"source A original bytes")
            old_bytes, _ = archive(legacy)
            old_cache = legacy_files(job_a)
            self.assertTrue(old_cache)
            lock_inode = (job_a / ".out-export.lock").stat().st_ino
            a = jobs_at("source A", cache_root)
            b = jobs_at("source B", cache_root)
            job_b = seed(b, b"source B different original bytes")
            original_paths = [job / name for job in (job_a, job_b)
                              for name in ("meta.json", "log", "out/nested/result.bin")]
            originals = files(original_paths)
            bytes_a, info_a = archive(a)
            bytes_b, _ = archive(b)
            self.assertEqual(payload(bytes_a), b"source A original bytes")
            self.assertEqual(payload(bytes_b), b"source B different original bytes")
            self.assertEqual(payload(old_bytes), payload(bytes_a))
            store_a, prefix_a, binding_a = a.export_cache.target(JID)
            _, prefix_b, binding_b = b.export_cache.target(JID)
            self.assertNotEqual(prefix_a, prefix_b)
            self.assertNotEqual(binding_a["inode"], binding_b["inode"])
            self.assertEqual(binding_a["job"], JID)
            destination = cache_root / prefix_a
            external_cache = files(destination.glob(".outcache-*"))
            self.assertEqual(len(list(cache_root.rglob("*.tar.gz"))), 2)

            # New service readers use the same pinned source namespace and cache.
            reopened = jobs_at("source A", cache_root)
            with endpoint(reopened) as (url, get):
                status, _, raw = get("/node")
                self.assertEqual(status, 200, raw)
                identity = json.loads(raw)
                self.assertIn("jobs.export-cache-root-v1", identity["capabilities"])
                self.assertEqual(identity["storage"]["export_cache"], reopened.export_cache.public())
                self.assertEqual(identity["storage"]["export_cache"], {
                    "scope": "directory_export", "mode": "external", "configured_root": str(cache_root),
                    "effective_root": str(destination.parent), "availability": "available",
                    "reason": None})
                with patch.object(node_service, "archive_directory", side_effect=AssertionError("reopened cache rebuilt")):
                    status, _, raw = get(f"/jobs/{JID}/out?meta=1")
                    self.assertEqual((status, json.loads(raw)), (200, info_a))
                    status, headers, raw = get(f"/jobs/{JID}/out", {"Range": "bytes=1-8"})
                    self.assertEqual((status, raw), (206, bytes_a[1:9]))
                    self.assertEqual(headers["Content-Range"], f"bytes 1-8/{len(bytes_a)}")
                    downloaded = root / "download directory"
                    process = cli(url, identity["node_id"], downloaded)
                    self.assertEqual(process.returncode, 0, process.stderr)
                    self.assertEqual((downloaded / "nested" / "result.bin").read_bytes(), payload(bytes_a))
                # Old-layout and external readers must share the original stable lock.
                with artifact_io.export_lock(legacy._read_root, JID):
                    status, _, raw = get(f"/jobs/{JID}/out?meta=1")
                    self.assertEqual((status, json.loads(raw)), (200, info_a))
                    status, _, raw = get(f"/jobs/{JID}/out?path=nested&meta=1")
                    self.assertEqual((status, json.loads(raw)["code"]), (409, "export_busy"))
                self.assertEqual((job_a / ".out-export.lock").stat().st_ino, lock_inode)

                # Only the destination directory reports low space; a mistaken
                # source-volume check would allow the export and fail this test.
                expected = destination.stat()
                observed = []
                def space(fd):
                    value = os.fstat(fd)
                    key = (value.st_dev, value.st_ino)
                    observed.append((key, stat.S_ISDIR(value.st_mode)))
                    return SimpleNamespace(f_bavail=0 if key == (expected.st_dev, expected.st_ino) else 1 << 30,
                                           f_frsize=4096)
                with patch.object(artifact_io.os, "fstatvfs", space):
                    status, _, raw = get(f"/jobs/{JID}/out?path=nested&meta=1")
                self.assertEqual((status, json.loads(raw)["code"]), (507, "export_space_insufficient"))
                self.assertTrue(observed)
                self.assertTrue(all(key == (expected.st_dev, expected.st_ino) and is_directory
                                    for key, is_directory in observed))
                self.assertEqual(files(destination.glob(".outcache-*")), external_cache)
                self.assertEqual(list(destination.glob("*.tmp")), [])

            # An unavailable configured root is retained as an error, including
            # when this job has a usable old legacy cache. Files remain readable.
            unavailable = root / "not a directory"
            unavailable.write_bytes(b"explicit cache destination is unavailable")
            broken = jobs_at("source A", unavailable)
            with endpoint(broken) as (url, get):
                status, _, raw = get("/node")
                self.assertEqual(status, 200, raw)
                identity = json.loads(raw)
                state = identity["storage"]["export_cache"]
                self.assertEqual((state["mode"], state["availability"], state["configured_root"]),
                                 ("external", "unavailable", str(unavailable)))
                status, _, raw = get(f"/jobs/{JID}/out?meta=1")
                self.assertEqual((status, json.loads(raw)["code"]), (503, "export_storage_unavailable"))
                status, _, raw = get(f"/jobs/{JID}/out?path=nested/result.bin")
                self.assertEqual((status, raw), (200, b"source A original bytes"))
                downloaded = root / "download file"
                process = cli(url, identity["node_id"], downloaded, "nested/result.bin")
                self.assertEqual(process.returncode, 0, process.stderr)
                self.assertEqual((downloaded / "nested" / "result.bin").read_bytes(), payload(bytes_a))
            self.assertEqual(files(original_paths), originals)
            self.assertEqual(legacy_files(job_a), old_cache)
            self.assertEqual(legacy_files(job_b), {})
            self.assertEqual(files(destination.glob(".outcache-*")), external_cache)

    def test_clear_all_and_overview_cover_all_jobs_beyond_512_in_legacy_mode(self):
        with tempfile.TemporaryDirectory(prefix="export-clear-512-") as temporary, ExitStack() as cleanup:
            root = Path(temporary).resolve()
            jobs = Jobs(str(root / "node"), {})  # legacy_job_directory mode
            cleanup.callback(jobs._read_root.close)
            cleanup.callback(jobs.export_cache.close)

            # Seed 540 job dirs; place export caches ONLY on jobs #520..#539 (beyond old 512 cutoff!).
            all_jids = [f"{i:012x}" for i in range(540)]
            cached_jids = all_jids[520:]
            cacheless_jids = all_jids[:520]
            for jid in all_jids:
                job = Path(jobs.path(jid))
                (job / "out").mkdir(parents=True)
                jobs._write_meta(jid, {"id": jid, "bin": "fixture", "started": 1, "exit": 0})
            for jid in cached_jids:
                (Path(jobs.path(jid)) / "out" / "payload.bin").write_bytes((f"data-{jid}" * 20).encode())
                opened, _ = jobs.out_blob(jid)
                opened.read()
                opened.close()

            with endpoint(jobs) as (_url, request):
                identity = json.loads(request("/node")[2])
                read_headers = {"X-Expected-Node-ID": identity["node_id"]}
                write_headers = {**read_headers, "Content-Type": "application/json",
                                 "Authorization": "Bearer export-cache-fixture-admin-not-production"}

                # GET /export-caches reports full totals across all 540 jobs and surfaces cached jobs first.
                code, _, raw = request("/export-caches", read_headers)
                self.assertEqual(code, 200)
                ov = json.loads(raw)
                self.assertEqual(ov["mode"], "legacy_job_directory")
                self.assertEqual(ov["scanned_jobs"], 540)
                self.assertTrue(ov["truncated"])
                self.assertEqual(len(ov["jobs"]), 512)
                self.assertEqual(ov["totals"]["jobs"], 540)
                self.assertEqual(ov["totals"]["count"], len(cached_jids) * 2)
                self.assertGreater(ov["totals"]["bytes"], 0)
                self.assertTrue(ov["complete"])
                top_jids = {row["job_id"] for row in ov["jobs"][:len(cached_jids)]}
                self.assertEqual(top_jids, set(cached_jids))

                # POST /export-caches/clear clears ALL 20 cached jobs past index 512 without locking cacheless jobs!
                code, _, raw = request("/export-caches/clear", write_headers, method="POST", body=b"{}")
                self.assertEqual(code, 200)
                cl = json.loads(raw)
                self.assertEqual(cl["scanned_jobs"], 540)
                self.assertEqual(cl["deleted"]["count"], len(cached_jids) * 2)
                self.assertEqual(cl["deleted"]["bytes"], ov["totals"]["bytes"])
                self.assertEqual(cl["totals"]["count"], 0)
                self.assertEqual(cl["totals"]["bytes"], 0)
                self.assertTrue(cl["complete"])
                for jid in cached_jids:
                    self.assertEqual(list(Path(jobs.path(jid)).glob(".outcache-*")), [])
                    self.assertTrue((Path(jobs.path(jid)) / "out" / "payload.bin").is_file())
                for jid in cacheless_jids[:20]:
                    self.assertFalse((Path(jobs.path(jid)) / ".out-export.lock").exists(),
                                     "clear-all must not create lock files on cacheless jobs")

                code, _, raw = request("/export-caches", read_headers)
                self.assertEqual(json.loads(raw)["totals"]["count"], 0)

    def test_total_cache_cap_lru_eviction_preserves_open_fd_locks_and_same_job_subpaths(self):
        for use_external in (False, True):
            with self.subTest(external=use_external), \
                 tempfile.TemporaryDirectory(prefix="export-lru-") as temporary, \
                 ExitStack() as cleanup:
                root = Path(temporary).resolve()
                cache_root = str(root / "cache") if use_external else None
                # Create a preliminary Jobs instance to measure one fixture cache unit size cleanly.
                probe = Jobs(str(root / "probe"), {}, export_cache_root=cache_root)
                cleanup.callback(probe._read_root.close)
                cleanup.callback(probe.export_cache.close)
                j_probe = "000000000001"
                (Path(probe.path(j_probe)) / "out").mkdir(parents=True)
                (Path(probe.path(j_probe)) / "out" / "blob.bin").write_bytes(os.urandom(8192))
                probe._write_meta(j_probe, {"id": j_probe, "bin": "fixture", "started": 1, "exit": 0})
                op, _ = probe.out_blob(j_probe)
                op.close()
                unit_bytes = probe.export_cache.inspect(j_probe)["bytes"]
                self.assertGreater(unit_bytes, 8000)

                # Cap fits 2 cache units comfortably, NOT 3!
                cap = int(unit_bytes * 2.5)
                jobs = Jobs(str(root / "node"), {}, export_cache_root=cache_root, export_cache_max_bytes=cap)
                cleanup.callback(jobs._read_root.close)
                cleanup.callback(jobs.export_cache.close)

                j_a, j_b, j_c, j_d = "aaaaaaaa0001", "aaaaaaaa0002", "aaaaaaaa0003", "aaaaaaaa0004"
                for idx, jid in enumerate((j_a, j_b, j_c, j_d)):
                    p = Path(jobs.path(jid))
                    (p / "out" / "sub1").mkdir(parents=True)
                    (p / "out" / "sub2").mkdir(parents=True)
                    # Distinct incompressible payloads so each tar.gz is ~unit_bytes.
                    (p / "out" / "sub1" / "f.bin").write_bytes(os.urandom(8192))
                    (p / "out" / "sub2" / "f.bin").write_bytes(os.urandom(8192))
                    jobs._write_meta(jid, {"id": jid, "bin": "fixture", "started": 1, "exit": 0})

                # Build A/sub1 and B/sub1 (total <= cap).
                f_a, _ = jobs.out_blob(j_a, "sub1")
                f_a.close()
                f_b, _ = jobs.out_blob(j_b, "sub1")
                cleanup.callback(f_b.close)
                b_bytes = f_b.read()
                f_b.seek(0)

                # Add a symlink and a .tmp file in j_b cache dir to confirm eviction never touches them.
                b_dir = Path(jobs.export_cache.inspect(j_b)["cache_path"])
                tmp_marker = b_dir / ".outcache-1111111111.tar.gz.tmp"
                tmp_marker.write_bytes(b"in-flight")
                sym_marker = b_dir / ".outcache-2222222222.tar.gz"
                sym_marker.symlink_to(Path(jobs.path(j_b)) / "out" / "sub1" / "f.bin")

                # Cache hit on A/sub1 refreshes A's LRU rank WITHOUT changing its disk mtime!
                a_dir = Path(jobs.export_cache.inspect(j_a)["cache_path"])
                a_mtimes_before = {p.name: p.stat().st_mtime_ns for p in a_dir.glob(".outcache-*")}
                f_a_hit, _ = jobs.out_blob(j_a, "sub1")
                f_a_hit.close()
                a_mtimes_after = {p.name: p.stat().st_mtime_ns for p in a_dir.glob(".outcache-*")}
                self.assertEqual(a_mtimes_after, a_mtimes_before)

                # Build C/sub1 -> total > cap -> MUST evict B/sub1 (LRU!), keeping A/sub1 and C/sub1!
                f_c, _ = jobs.out_blob(j_c, "sub1")
                f_c.close()
                self.assertEqual(jobs.export_cache.inspect(j_b)["count"], 0, "LRU entry j_b must be evicted")
                self.assertEqual(jobs.export_cache.inspect(j_a)["count"], 2, "recently hit j_a must be kept")
                self.assertEqual(jobs.export_cache.inspect(j_c)["count"], 2, "newly built j_c must be kept")
                self.assertLessEqual(jobs.export_cache.overview()["totals"]["bytes"], cap)
                # Open FD on evicted j_b STILL reads completely to EOF, and .tmp/symlink/originals stay intact!
                self.assertEqual(f_b.read(), b_bytes)
                self.assertEqual(tmp_marker.read_bytes(), b"in-flight")
                self.assertTrue(sym_marker.is_symlink())
                sym_marker.unlink()

                # Busy job holding export_lock is skipped safely: lock j_a (oldest now), build j_d -> evicts j_c!
                with artifact_io.export_lock(jobs._read_root, j_a):
                    f_d, _ = jobs.out_blob(j_d, "sub1")
                    f_d.close()
                self.assertEqual(jobs.export_cache.inspect(j_a)["count"], 2, "locked j_a must not be evicted")
                self.assertEqual(jobs.export_cache.inspect(j_c)["count"], 0, "unlocked j_c evicted instead")
                self.assertEqual(jobs.export_cache.inspect(j_d)["count"], 2)

                # Exporting another subpath on the SAME job (j_d/sub2) evicts oldest unlocked unit (j_a/sub1),
                # and building j_d/sub1 + j_d/sub2 with tight cap evicts older subpath on the SAME job!
                jobs.export_cache.max_bytes = int(unit_bytes * 1.4)
                f_d2, _ = jobs.out_blob(j_d, "sub2")
                f_d2.close()
                self.assertEqual(jobs.export_cache.inspect(j_a)["count"], 0)
                self.assertEqual(jobs.export_cache.inspect(j_d)["count"], 2, "older subpath on same job evicted")
                self.assertLessEqual(jobs.export_cache.overview()["totals"]["bytes"], jobs.export_cache.max_bytes)

                # Startup enforcement when reopened with a tighter cap evicts pre-existing oldest-mtime caches.
                jobs.export_cache.max_bytes = int(unit_bytes * 5)
                f_a2, _ = jobs.out_blob(j_a, "sub1")
                f_a2.close()
                a_cache_dir = Path(jobs.export_cache.inspect(j_a)["cache_path"])
                d_cache_dir = Path(jobs.export_cache.inspect(j_d)["cache_path"])
                for p_old in a_cache_dir.glob(".outcache-*"):
                    os.utime(p_old, (1_700_000_000, 1_700_000_000))
                for p_new in d_cache_dir.glob(".outcache-*"):
                    os.utime(p_new, (1_700_000_500, 1_700_000_500))
                reopened = Jobs(str(root / "node"), {}, export_cache_root=cache_root,
                                export_cache_max_bytes=int(unit_bytes * 1.4))
                cleanup.callback(reopened._read_root.close)
                cleanup.callback(reopened.export_cache.close)
                self.assertEqual(reopened.export_cache.inspect(j_a)["count"], 0, "older-mtime cache evicted on startup")
                self.assertEqual(reopened.export_cache.inspect(j_d)["count"], 2, "newer-mtime cache preserved on startup")

                # Single entry exceeding cap (including max_bytes == 0): open FD still reads intact, disk stays <= cap.
                reopened.export_cache.max_bytes = 0
                f_zero, info_zero = reopened.out_blob(j_c, "sub1")
                try:
                    data_zero = f_zero.read()
                finally:
                    f_zero.close()
                self.assertEqual(len(data_zero), info_zero["size"])
                self.assertEqual(reopened.export_cache.overview()["totals"]["count"], 0)
                self.assertEqual(reopened.export_cache.overview()["totals"]["bytes"], 0)

                # External-mode orphan job cache (original job dir removed) must NOT crash clear-all with 500.
                if use_external:
                    reopened.export_cache.max_bytes = int(unit_bytes * 5)
                    f_ok, _ = reopened.out_blob(j_a, "sub1")
                    f_ok.close()
                    orphan_dir = Path(cache_root) / reopened.export_cache.namespace / "ffffffffffff"
                    orphan_dir.mkdir(parents=True, exist_ok=True)
                    (orphan_dir / ".outcache-1234567890.tar.gz").write_bytes(b"orphan")
                    cleared = reopened.export_cache.overview(clear=True)
                    self.assertFalse(cleared["complete"])
                    self.assertEqual(reopened.export_cache.inspect(j_a)["count"], 0)
                    self.assertTrue(any(r["job_id"] == "ffffffffffff" and not r["complete"] for r in cleared["jobs"]))

        with self.assertRaises(ValueError):
            job_export_cache.validate_max_bytes(-1)
        with self.assertRaises(ValueError):
            job_export_cache.validate_max_bytes(True)

    def test_oversized_export_preserves_hot_caches_and_busy_eviction_never_stays_over_cap(self):
        # Covers Finding 1 (single archive > cap must not evict existing hot caches) and
        # Finding 2 (skipping a busy job must not leave disk over cap, including after failed build).
        for use_external in (False, True):
            with self.subTest(external=use_external), \
                 tempfile.TemporaryDirectory(prefix="export-edge-") as temporary, \
                 ExitStack() as cleanup:
                root = Path(temporary).resolve()
                cache_root = str(root / "cache") if use_external else None
                cap = 20_000
                jobs = Jobs(str(root / "node"), {}, export_cache_root=cache_root, export_cache_max_bytes=cap)
                cleanup.callback(jobs._read_root.close)
                cleanup.callback(jobs.export_cache.close)

                j_a, j_b, j_big = "111111110001", "111111110002", "111111110003"
                payloads = {
                    j_a: os.urandom(5_000),
                    j_b: os.urandom(5_000),
                    j_big: os.urandom(48_000),
                }
                for jid, data in payloads.items():
                    p = Path(jobs.path(jid))
                    (p / "out").mkdir(parents=True)
                    (p / "out" / "blob.bin").write_bytes(data)
                    jobs._write_meta(jid, {"id": jid, "bin": "fixture", "started": 1, "exit": 0})

                with endpoint(jobs) as (_url, request):
                    # 1. Establish two hot caches (~11 KB total <= 20 KB cap) over real HTTP.
                    for jid in (j_a, j_b):
                        code, _, body = request(f"/jobs/{jid}/out")
                        self.assertEqual(code, 200)
                        with tarfile.open(fileobj=io.BytesIO(body), mode="r:gz") as tf:
                            self.assertEqual(tf.extractfile("./blob.bin").read(), payloads[jid])
                    self.assertEqual(jobs.export_cache.inspect(j_a)["count"], 2)
                    self.assertEqual(jobs.export_cache.inspect(j_b)["count"], 2)
                    hot_total = jobs.export_cache.overview()["totals"]["bytes"]
                    self.assertLessEqual(hot_total, cap)

                    # 2. Export ~48 KB archive (> 20 KB cap) over real HTTP: HTTP 200 intact,
                    #    j_big leaves 0 cache files, AND both j_a and j_b hot caches survive!
                    code, _, big_body = request(f"/jobs/{j_big}/out")
                    self.assertEqual(code, 200)
                    with tarfile.open(fileobj=io.BytesIO(big_body), mode="r:gz") as tf:
                        self.assertEqual(tf.extractfile("./blob.bin").read(), payloads[j_big])
                    self.assertEqual(jobs.export_cache.inspect(j_big)["count"], 0)
                    self.assertEqual(jobs.export_cache.inspect(j_a)["count"], 2,
                                     "oversized export must not evict hot cache j_a")
                    self.assertEqual(jobs.export_cache.inspect(j_b)["count"], 2,
                                     "oversized export must not evict hot cache j_b")
                    self.assertEqual(jobs.export_cache.overview()["totals"]["bytes"], hot_total)

                    # 2b. Metadata-boundary oversized case: archive_size <= cap < archive_size + json_size
                    #     (passes pre-check, caught in Step 1 of evict_if_needed, refreshes artifact_stamp -> HTTP 200!).
                    j_edge = "111111110004"
                    edge_data = os.urandom(12_000)
                    (Path(jobs.path(j_edge)) / "out").mkdir(parents=True)
                    (Path(jobs.path(j_edge)) / "out" / "blob.bin").write_bytes(edge_data)
                    jobs._write_meta(j_edge, {"id": j_edge, "bin": "fixture", "started": 1, "exit": 0})
                    # Measure archive size cleanly on a generous cap, then set cap between tar.gz size and tar.gz+json size.
                    jobs.export_cache.max_bytes = 200_000
                    code, _, edge_probe = request(f"/jobs/{j_edge}/out")
                    self.assertEqual(code, 200)
                    edge_unit_bytes = jobs.export_cache.inspect(j_edge)["bytes"]
                    edge_tar_size = len(edge_probe)
                    self.assertGreater(edge_unit_bytes, edge_tar_size)
                    jobs.export_cache.inspect(j_edge, clear=True)
                    jobs.export_cache.max_bytes = edge_tar_size + 1  # archive fits, archive+json exceeds cap!
                    code, _, edge_body = request(f"/jobs/{j_edge}/out")
                    self.assertEqual(code, 200)
                    with tarfile.open(fileobj=io.BytesIO(edge_body), mode="r:gz") as tf:
                        self.assertEqual(tf.extractfile("./blob.bin").read(), edge_data)
                    self.assertEqual(jobs.export_cache.inspect(j_edge)["count"], 0)
                    self.assertEqual(jobs.export_cache.inspect(j_a)["count"], 2,
                                     "boundary-oversized export must not evict hot cache j_a")

        # 3. Finding 2: Busy job skipped during eviction + failed build releasing lock never stays over cap!
        with tempfile.TemporaryDirectory(prefix="export-busy-cap-") as temporary, ExitStack() as cleanup:
            root = Path(temporary).resolve()
            cap = 10_000
            jobs = Jobs(str(root / "node"), {}, export_cache_max_bytes=cap)
            cleanup.callback(jobs._read_root.close)
            cleanup.callback(jobs.export_cache.close)

            j_a, j_b, j_c = "222222220001", "222222220002", "222222220003"
            data_a1, data_a2 = os.urandom(6_500), os.urandom(3_000)
            data_b1, data_c1 = os.urandom(6_500), os.urandom(6_500)
            for jid, subs in (
                (j_a, {"sub1": data_a1, "sub2": data_a2}),
                (j_b, {"sub1": data_b1}),
                (j_c, {"sub1": data_c1}),
            ):
                for sub, content in subs.items():
                    d = Path(jobs.path(jid)) / "out" / sub
                    d.mkdir(parents=True)
                    (d / "f.bin").write_bytes(content)
                jobs._write_meta(jid, {"id": jid, "bin": "fixture", "started": 1, "exit": 0})

            with endpoint(jobs) as (_url, request):
                # Seed j_a/sub1 (~6.8 KB <= 10 KB cap).
                code, _, body_a1 = request(f"/jobs/{j_a}/out?path=sub1")
                self.assertEqual(code, 200)
                self.assertEqual(jobs.export_cache.inspect(j_a)["count"], 2)

                # Start j_a/sub2 in a thread, holding export_lock(j_a) and pausing inside archive_directory.
                real_archive = node_service.archive_directory
                a2_entered = threading.Event()
                a2_release = threading.Event()

                def hooked_archive(directory, output, limits=None, space_fd=None):
                    try:
                        fsize = os.stat("f.bin", dir_fd=directory).st_size
                    except OSError:
                        fsize = 999999
                    if not a2_entered.is_set() and fsize < 4500:
                        a2_entered.set()
                        a2_release.wait(10)
                    return real_archive(directory, output, limits=limits, space_fd=space_fd)

                a2_out = {}

                def run_a2():
                    a2_out["res"] = request(f"/jobs/{j_a}/out?path=sub2")

                with patch.object(node_service, "archive_directory", side_effect=hooked_archive):
                    t_a2 = threading.Thread(target=run_a2)
                    t_a2.start()
                    self.assertTrue(a2_entered.wait(5), "j_a/sub2 never entered archive_directory")
                    # While j_a holds export_lock(j_a), j_b/sub1 downloads over HTTP: skips busy j_a,
                    # sees total > cap, drops j_b's cache and refreshes stamp -> HTTP 200, total <= cap!
                    code_b, _, body_b = request(f"/jobs/{j_b}/out?path=sub1")
                    self.assertEqual(code_b, 200)
                    with tarfile.open(fileobj=io.BytesIO(body_b), mode="r:gz") as tf:
                        self.assertEqual(tf.extractfile("./f.bin").read(), data_b1)
                    self.assertLessEqual(jobs.export_cache.overview()["totals"]["bytes"], cap)
                    self.assertEqual(jobs.export_cache.inspect(j_b)["count"], 0)
                    self.assertEqual(jobs.export_cache.inspect(j_a)["count"], 2)
                    # Modify j_a/sub2 source before resuming so j_a/sub2 fails with ArtifactChanged!
                    (Path(jobs.path(j_a)) / "out" / "sub2" / "f.bin").write_bytes(os.urandom(3_100))
                    a2_release.set()
                    t_a2.join(10)

                self.assertEqual(a2_out["res"][0], 409)
                self.assertLessEqual(jobs.export_cache.overview()["totals"]["bytes"], cap)

                # 3b. Two busy jobs exceed lowered cap -> _eviction_pending fires when failed build releases lock!
                jobs.export_cache.max_bytes = 30_000
                self.assertEqual(request(f"/jobs/{j_c}/out?path=sub1")[0], 200)
                self.assertEqual(jobs.export_cache.inspect(j_a)["count"], 2)
                self.assertEqual(jobs.export_cache.inspect(j_c)["count"], 2)
                jobs.export_cache.max_bytes = cap  # now j_a + j_c (~13.6 KB) > 10 KB!

                a2_entered2 = threading.Event()
                a2_release2 = threading.Event()

                def hooked_archive2(directory, output, limits=None, space_fd=None):
                    try:
                        fsize = os.stat("f.bin", dir_fd=directory).st_size
                    except OSError:
                        fsize = 999999
                    if not a2_entered2.is_set() and fsize < 4500:
                        a2_entered2.set()
                        a2_release2.wait(10)
                    return real_archive(directory, output, limits=limits, space_fd=space_fd)

                a2_out2 = {}

                def run_a2_again():
                    a2_out2["res"] = request(f"/jobs/{j_a}/out?path=sub2")

                with patch.object(node_service, "archive_directory", side_effect=hooked_archive2), \
                     artifact_io.export_lock(jobs._read_root, j_c):
                    t_a2b = threading.Thread(target=run_a2_again)
                    t_a2b.start()
                    self.assertTrue(a2_entered2.wait(5))
                    # Both j_a and j_c are locked; j_b triggers eviction -> drops j_b, sets _eviction_pending=True!
                    code_b2, _, body_b2 = request(f"/jobs/{j_b}/out?path=sub1")
                    self.assertEqual(code_b2, 200)
                    self.assertTrue(jobs.export_cache.eviction_pending())
                    # Cause j_a/sub2 to fail with ArtifactChanged -> on lock release, pending eviction trims j_a!
                    (Path(jobs.path(j_a)) / "out" / "sub2" / "f.bin").write_bytes(os.urandom(3_200))
                    a2_release2.set()
                    t_a2b.join(10)

                self.assertEqual(a2_out2["res"][0], 409)
                self.assertFalse(jobs.export_cache.eviction_pending())
                self.assertLessEqual(jobs.export_cache.overview()["totals"]["bytes"], cap)

    def test_concurrent_eviction_does_not_409_open_cached_http_download_while_mutation_still_409s(self):
        """Finding 1 (round 2): request A opens a cached tar.gz FD and pauses before HTTP response headers;
        request B publishes and evicts A's cache entry (unlinking it and bumping st_ctime_ns). Request A
        must still return HTTP 200 with intact archive bytes, while real archive content mutation still 409s."""
        with tempfile.TemporaryDirectory(prefix="export-evict-race-") as temporary, ExitStack() as cleanup:
            root = Path(temporary).resolve()
            cap = 10_000
            jobs = Jobs(str(root / "node"), {}, export_cache_max_bytes=cap)
            cleanup.callback(jobs._read_root.close)
            cleanup.callback(jobs.export_cache.close)

            j_a, j_b = "333333330001", "333333330002"
            data_a, data_b = os.urandom(6_500), os.urandom(6_500)
            for jid, data in ((j_a, data_a), (j_b, data_b)):
                (Path(jobs.path(jid)) / "out").mkdir(parents=True)
                (Path(jobs.path(jid)) / "out" / "f.bin").write_bytes(data)
                jobs._write_meta(jid, {"id": jid, "bin": "fixture", "started": 1, "exit": 0})

            with endpoint(jobs) as (_url, request):
                # Warm cache for j_a.
                code0, _, body0 = request(f"/jobs/{j_a}/out")
                self.assertEqual(code0, 200)
                self.assertEqual(jobs.export_cache.inspect(j_a)["count"], 2)

                # Pause request A right after out_blob() returns its cached FD, before _stream_out() checks stamp.
                a_opened = threading.Event()
                a_resume = threading.Event()
                real_out_blob = jobs.out_blob

                def hooked_out_blob(jid, *args, **kwargs):
                    res = real_out_blob(jid, *args, **kwargs)
                    if jid == j_a and not a_opened.is_set():
                        a_opened.set()
                        a_resume.wait(10)
                    return res

                a_res = {}

                def run_a():
                    a_res["out"] = request(f"/jobs/{j_a}/out")

                with patch.object(jobs, "out_blob", side_effect=hooked_out_blob):
                    t_a = threading.Thread(target=run_a)
                    t_a.start()
                    self.assertTrue(a_opened.wait(5))
                    # Request B publishes (~6.8 KB) and evicts j_a's cache (~6.8 KB) under 10 KB cap!
                    code_b, _, body_b = request(f"/jobs/{j_b}/out")
                    self.assertEqual(code_b, 200)
                    self.assertEqual(jobs.export_cache.inspect(j_a)["count"], 0)
                    self.assertEqual(jobs.export_cache.inspect(j_b)["count"], 2)
                    a_resume.set()
                    t_a.join(10)

                self.assertEqual(a_res["out"][0], 200, "concurrent LRU eviction must not turn cached HTTP download into 409")
                self.assertEqual(a_res["out"][2], body0)
                with tarfile.open(fileobj=io.BytesIO(a_res["out"][2]), mode="r:gz") as tf:
                    self.assertEqual(tf.extractfile("./f.bin").read(), data_a)

                # Negative control: real in-place content mutation of cached archive MUST still return 409!
                tar_path = next(Path(jobs.path(j_b)).glob(".outcache-*.tar.gz"))

                def mutate_after_open(jid, *args, **kwargs):
                    opened, info = real_out_blob(jid, *args, **kwargs)
                    if jid == j_b:
                        with tar_path.open("r+b") as w:
                            w.seek(0)
                            b0 = w.read(1)
                            w.seek(0)
                            w.write(bytes([b0[0] ^ 0xFF]))
                    return opened, info

                with patch.object(jobs, "out_blob", side_effect=mutate_after_open):
                    code_mut, _, _ = request(f"/jobs/{j_b}/out")
                self.assertEqual(code_mut, 409, "actual archive content mutation must still be rejected with 409")


if __name__ == "__main__":
    unittest.main()
