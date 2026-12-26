"""Tests for W6-DASH-SLIM PR-1: retired page 302 redirects, HEAD support, O(1) paginated jobs,
SnapshotCache single-flight, fleet_health hdc:/adb: dedup & retired hiding, dataset_catalog #258 fields,
requirements unverified_redteam_evidence warning, /dash/api/summary, no passive USB wake, and zombie hiding."""
import http.client
import json
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import test_core_flow_web_cli as core  # puts harness-ops/node on sys.path

import dash  # noqa: E402
import dash_cache  # noqa: E402
import dataset_catalog  # noqa: E402
import dataset_storage  # noqa: E402
import fleet_health  # noqa: E402
import meeting_requirements  # noqa: E402
import redteam_signoff  # noqa: E402


class SnapshotCacheTests(unittest.TestCase):
    def test_single_flight_and_stale_while_revalidate(self):
        calls = []
        gate = threading.Event()

        def builder():
            n = len(calls) + 1
            calls.append(n)
            if n == 2:
                gate.wait(timeout=2.0)
            return {"seq": n}

        cache = dash_cache.SnapshotCache("test", builder, ttl_s=0.05)
        self.assertEqual(cache.get(), {"seq": 1})
        self.assertEqual(cache.get(), {"seq": 1})
        self.assertEqual(len(calls), 1)

        # Wait past TTL: stale-while-revalidate returns seq=1 immediately and runs exactly one async refresh.
        time.sleep(0.08)
        v1 = cache.get(sync_refresh=False)
        v2 = cache.get(sync_refresh=False)
        self.assertEqual(v1, {"seq": 1})
        self.assertEqual(v2, {"seq": 1})
        gate.set()
        for _ in range(50):
            if cache.peek() == {"seq": 2}:
                break
            time.sleep(0.02)
        self.assertEqual(cache.peek(), {"seq": 2})
        self.assertEqual(len(calls), 2)

        # Hard clear forces synchronous rebuild on next get().
        cache.clear()
        self.assertIsNone(cache.peek())
        self.assertEqual(cache.get(), {"seq": 3})

    def test_invalidate_trigger_async_keeps_swr_and_failed_refresh_never_poisons_cache(self):
        state = {"n": 0, "fail": False}
        gate = threading.Event()

        def builder():
            state["n"] += 1
            if state["fail"]:
                raise RuntimeError("transient backend failure")
            if state["n"] == 2:
                gate.wait(timeout=2.0)
            return {"ver": state["n"]}

        cache = dash_cache.SnapshotCache("swr", builder, ttl_s=60.0)
        self.assertEqual(cache.get(), {"ver": 1})

        # Write-side invalidate(trigger_async=True) keeps serving warm v1 immediately without blocking.
        cache.invalidate(trigger_async=True)
        t0 = time.monotonic()
        self.assertEqual(cache.get(sync_refresh=False), {"ver": 1})
        self.assertLess(time.monotonic() - t0, 0.2)
        gate.set()
        for _ in range(50):
            if cache.peek() == {"ver": 2}:
                break
            time.sleep(0.02)
        self.assertEqual(cache.peek(), {"ver": 2})

        # A failing async refresh records last_error but NEVER clears or overwrites the warm snapshot.
        state["fail"] = True
        cache.invalidate(trigger_async=True)
        for _ in range(50):
            if cache.meta()["last_error"]:
                break
            time.sleep(0.02)
        self.assertEqual(cache.peek(), {"ver": 2})
        self.assertIn("RuntimeError", cache.meta()["last_error"])


class FleetHealthNormalizationAndRetiredTests(unittest.TestCase):
    def test_hdc_prefix_dedup_and_retired_hiding(self):
        now = 1_770_000_000.0
        local = {
            "at": now - 5.0,
            "error": None,
            "devices": [
                {"serial": "LOCAL1", "model": "NX809J", "online": True, "battery": {"level_pct": 85, "temp_c": 34.0}},
            ],
            "last_seen": {"LOCAL1": now - 5.0, "OP-OLD": now - 5 * 86400},
        }
        remotes = [
            {
                "node_id": "shanghai-1",
                "name": "cheng-hp-880g9",
                "connection": {"status": "ready", "last_seen_at": now - 10.0},
                "snapshot": {
                    "at": now - 10.0,
                    "remote": {
                        "devices": [
                            {"serial": "4YM0125120000150", "model": "HUAWEI", "online": True, "battery": {"level_pct": 92}},
                        ],
                    },
                    "fleet": {
                        "devices": [
                            {"serial": "hdc:4YM0125120000150", "model": "HUAWEI", "online": True, "battery": {"temp_c": 33.0}},
                        ]
                    },
                },
            },
            {
                "node_id": "retired-mini3",
                "name": "mini3",
                "connection": {"status": "disconnected", "last_seen_at": now - 9 * 86400},
                "snapshot": {"at": now - 9 * 86400},
            },
        ]

        # Default (include_retired=False): hdc:4YM... deduplicated to 1 device; mini3 and OP-OLD hidden into retired_*.
        rep = fleet_health.evaluate(
            local_node_id="local",
            local_fleet=local,
            remote_nodes=remotes,
            now=now,
            include_retired=False,
        )
        sh = next(n for n in rep["nodes"] if n["node_id"] == "shanghai-1")
        self.assertEqual(sh["device_count"], 1)
        self.assertEqual(sh["online_count"], 1)
        sh_devs = [d for d in rep["devices"] if d["node_id"] == "shanghai-1"]
        self.assertEqual([d["normalized_serial"] for d in sh_devs], ["4YM0125120000150"])
        self.assertEqual(sh_devs[0]["temp_c"], 33.0)
        self.assertEqual(sh_devs[0]["battery_pct"], 92)

        self.assertEqual([n["node_id"] for n in rep["retired_nodes"]], ["retired-mini3"])
        self.assertNotIn("retired-mini3", [n["node_id"] for n in rep["nodes"]])
        self.assertEqual([d["serial"] for d in rep["retired_devices"]], ["OP-OLD"])
        self.assertEqual(rep["alerts"], [])

        # include_retired=True surfaces retired nodes & alerts again.
        full = fleet_health.evaluate(
            local_node_id="local",
            local_fleet=local,
            remote_nodes=remotes,
            now=now,
            include_retired=True,
        )
        self.assertIn("retired-mini3", [n["node_id"] for n in full["nodes"]])
        self.assertTrue(any(a["kind"] == "node_disconnected" and a["node_id"] == "retired-mini3" for a in full["alerts"]))

    def test_retired_devices_and_nodes_not_re_alerted_via_device_registry_or_offline_fleet(self):
        now = 1_770_000_000.0
        local = {
            "at": now - 5.0,
            "error": None,
            "devices": [
                {"serial": "LOCAL1", "model": "NX809J", "online": True, "battery": {"level_pct": 85, "temp_c": 34.0}},
                # 22.5-day-old dead device still listed with online=False in fleet snapshot (e.g. OP-PHP110)
                {"serial": "OP-PHP110", "model": "PHP110", "online": False, "last_seen": now - 22.5 * 86400},
            ],
            "last_seen": {"LOCAL1": now - 5.0, "OP-PHP110": now - 22.5 * 86400},
        }
        remotes = [
            {
                "node_id": "shanghai-1",
                "name": "cheng-hp-880g9",
                "connection": {"status": "ready", "last_seen_at": now - 10.0},
                "snapshot": {
                    "at": now - 10.0,
                    "fleet": {
                        "devices": [
                            # <3d real offline device (e.g. HM 4.3 offline 20.8h) MUST still alert critical
                            {"serial": "4VF0125116000116", "model": "HM43", "online": False, "last_seen": now - 20.8 * 3600},
                            # >3d retired offline device on remote node MUST be hidden into retired_devices
                            {"serial": "REMOTE-DEAD", "model": "OLD", "online": False, "last_seen": now - 10 * 86400},
                        ],
                    },
                },
            },
            {
                "node_id": "mini3-id",
                "name": "mini3",
                "connection": {"status": "disconnected", "last_seen_at": now - 9 * 86400},
                "snapshot": {"at": now - 9 * 86400},
            },
        ]
        reg_devices = [
            {"device_id": "mini3-phone", "node_id": "mini3-id", "serial": "MINI3SER", "aliases": ["MINI3SER"], "enabled": True},
            {"device_id": "op-old", "serial": "OP-PHP110", "aliases": ["OP-PHP110"], "enabled": True},
            {"device_id": "remote-dead", "node_id": "shanghai-1", "serial": "REMOTE-DEAD", "aliases": ["REMOTE-DEAD"], "enabled": True},
        ]
        rep = fleet_health.evaluate(
            local_node_id="local",
            local_fleet=local,
            remote_nodes=remotes,
            registered_devices=reg_devices,
            now=now,
            include_retired=False,
        )
        # Only the 20.8h HM 4.3 offline device alerts; mini3, OP-PHP110, REMOTE-DEAD do NOT alert and never mislabel as local.
        alert_serials = [a.get("serial") for a in rep["alerts"]]
        self.assertEqual(alert_serials, ["4VF0125116000116"], rep["alerts"])
        retired_serials = {d["normalized_serial"] for d in rep["retired_devices"]}
        self.assertEqual(retired_serials, {"OP-PHP110", "REMOTE-DEAD"})
        self.assertEqual([n["node_id"] for n in rep["retired_nodes"]], ["mini3-id"])


class DashSlimPR1IntegrationTests(unittest.TestCase):
    setUp = core.CoreFlowTests.setUp
    request = core.CoreFlowTests.request
    web = core.CoreFlowTests.web
    cli = core.CoreFlowTests.cli
    write = core.CoreFlowTests.write

    def _raw(self, method, path, *, login=True):
        conn = http.client.HTTPConnection(*self.address, timeout=10)
        headers = {"Cookie": self.view_cookie} if login else {}
        conn.request(method, path, headers=headers)
        resp = conn.getresponse()
        body = resp.read()
        hdrs = dict(resp.getheaders())
        conn.close()
        return resp.status, hdrs, body

    def test_retired_routes_302_and_single_source_of_truth_and_purged_static(self):
        self.assertEqual(dash.TARGET_PAGES, dash.LOGIN_PAGES)
        for retired, dest in dash.RETIRED_REDIRECTS.items():
            # Authenticated gets 302 to new destination (preserving query string)
            code, hdrs, _ = self._raw("GET", f"{retired}?foo=bar", login=True)
            self.assertEqual(code, 302, retired)
            want_loc = f"{dest}?foo=bar" if "?" not in dest else f"{dest}&foo=bar"
            if "#" in dest:
                base_dest, frag = dest.split("#", 1)
                want_loc = f"{base_dest}?foo=bar#{frag}"
            self.assertEqual(hdrs.get("Location"), want_loc, retired)

            # Unauthenticated gets 303 redirect to login?next=...
            code_u, hdrs_u, _ = self._raw("GET", retired, login=False)
            self.assertEqual(code_u, 303, retired)
            self.assertIn("/dash/login", hdrs_u.get("Location", ""), retired)

        # Purged Three.js & dead-page static assets are gone (404)
        for dead_static in ("three.module.js", "command.js", "approvals.js", "gol.js", "tour.js", "maint.js"):
            code, _, _ = self._raw("GET", f"/dash/static/{dead_static}", login=True)
            self.assertEqual(code, 404, dead_static)

        # Open Redirect & CRLF injection rejections on _login_next and login?next=
        for evil in ("//evil.com/dash", "/\\evil.com", "https://evil.com/dash", "/dash\r\nX-Inject: 1", "/dash/../etc"):
            self.assertFalse(dash._login_next(evil), evil)
        code, hdrs, _ = self._raw("GET", "/dash/command?ok=1%0d%0aSet-Cookie:%20evil=1", login=True)
        self.assertEqual(code, 302)
        self.assertNotIn("\r", hdrs.get("Location", ""))
        self.assertNotIn("\n", hdrs.get("Location", ""))

    def test_head_requests_return_200_or_302_without_body_never_501(self):
        # Static asset HEAD
        code, hdrs, body = self._raw("HEAD", "/dash/static/app.css", login=True)
        self.assertEqual(code, 200)
        self.assertEqual(body, b"")
        self.assertGreater(int(hdrs.get("Content-Length", "0")), 0)

        # Dashboard HTML page HEAD
        code, hdrs, body = self._raw("HEAD", "/dash", login=True)
        self.assertEqual(code, 200)
        self.assertEqual(body, b"")
        self.assertGreater(int(hdrs.get("Content-Length", "0")), 0)

        # Retired page HEAD -> 302
        code, hdrs, body = self._raw("HEAD", "/dash/command", login=True)
        self.assertEqual(code, 302)
        self.assertEqual(body, b"")
        self.assertEqual(hdrs.get("Location"), "/dash")

        # /dash/meeting/ static asset HEAD
        meeting_dir = self.tmp / "meeting"
        self.board.meeting_dir = str(meeting_dir)
        meeting_dir.mkdir(parents=True, exist_ok=True)
        (meeting_dir / "MEETING.html").write_text("<html><body>meeting</body></html>", encoding="utf-8")
        code, hdrs, body = self._raw("HEAD", "/dash/meeting/MEETING.html", login=True)
        self.assertEqual(code, 200)
        self.assertEqual(body, b"")
        self.assertGreater(int(hdrs.get("Content-Length", "0")), 0)

        # HEAD /dash/api/live/stream returns 200 headers immediately with 0 body bytes (never enters MJPEG loop).
        class FakeSession:
            def __init__(self):
                self.left = False
            def wait_frame(self, *args, **kwargs):
                raise AssertionError("HEAD /live/stream must never wait for MJPEG frames")
            def leave(self):
                self.left = True

        fake_sess = FakeSession()
        self.board.live = mock.Mock(known=lambda s: s == "S1", open=lambda s, v=None: fake_sess)
        code, hdrs, body = self._raw("HEAD", "/dash/api/live/stream?serial=S1", login=True)
        self.assertEqual(code, 200)
        self.assertEqual(body, b"")
        self.assertTrue(fake_sess.left)

    def test_list_jobs_paginates_via_sqlite_without_full_status_scan(self):
        q = self.jobs.dispatch.queue
        now = time.time()
        # Insert 180 finished jobs with spread timestamps so 1 bounded SQLite batch (~80) stops well short of scanning all 180.
        for i in range(180):
            jid = f"{i + 1:012x}"
            q.reserve(f"req-{i}", f"fp-{i}", {"bin": "fixture", "argv": [], "device_access": "none"}, [], job_id=jid)
            q.set_state(jid, "done")
            out_dir = Path(self.jobs.path(jid, "out"))
            out_dir.mkdir(parents=True, exist_ok=True)
            ts = now - (180 - i) * 30
            self.jobs._write_meta(jid, {"id": jid, "bin": "fixture", "argv": [], "started": ts, "ended": ts + 5, "exit": 0})
            with q._transaction(write=True) as db:
                db.execute("UPDATE jobs SET submitted_at = ?, status_committed_at = ? WHERE job_id = ?", (ts, ts + 5, jid))

        import node_read
        reader = node_read.NodeRead(self.jobs, self.jobs.data_root, str(Path(dash.__file__).resolve().parent))
        orig_status = self.jobs._status
        calls = []

        def counted_status(jid, *args, **kwargs):
            calls.append(jid)
            return orig_status(jid, *args, **kwargs)

        with mock.patch.object(self.jobs, "_status", side_effect=counted_status):
            res1 = reader.list_jobs({"limit": ["10"]})
            page1 = res1["items"]
            self.assertEqual(len(page1), 10)
            self.assertLessEqual(len(calls), 100, f"expected bounded _status calls (<100 of 181), got {len(calls)}")
            self.assertTrue(res1.get("next_cursor"))

            calls.clear()
            res2 = reader.list_jobs({"limit": ["10"], "cursor": [res1["next_cursor"]]})
            page2 = res2["items"]
            self.assertEqual(len(page2), 10)
            self.assertLessEqual(len(calls), 100)
            self.assertEqual(set(j["id"] for j in page1) & set(j["id"] for j in page2), set())

    def test_list_jobs_search_pushdown_and_long_queued_job_not_dropped(self):
        q = self.jobs.dispatch.queue
        now = time.time()
        # Populate 280 finished jobs (>250 fallback cap) + 1 unique needle + 1 long-queued (>600s) recent job.
        for i in range(280):
            jid = f"{i + 100:012x}"
            label = "unique-needle-xyz" if i == 5 else f"bulk-{i}"
            q.reserve(f"req-s-{i}", f"fp-s-{i}", {"bin": "fixture", "argv": [], "label": label, "device_access": "none"}, [], job_id=jid)
            q.set_state(jid, "done")
            out_dir = Path(self.jobs.path(jid, "out"))
            out_dir.mkdir(parents=True, exist_ok=True)
            ts = now - (300 - i) * 30
            self.jobs._write_meta(jid, {"id": jid, "bin": "fixture", "argv": [], "label": label, "started": ts, "ended": ts + 5, "exit": 0})
            with q._transaction(write=True) as db:
                db.execute("UPDATE jobs SET submitted_at = ?, status_committed_at = ? WHERE job_id = ?", (ts, ts + 5, jid))

        # Long-queued job: submitted 3000s ago (> SLACK_S=600s), but started/committed just now.
        lq_jid = "ffffffff0001"
        q.reserve("req-lq", "fp-lq", {"bin": "fixture", "argv": [], "label": "long-queue-hero", "device_access": "none"}, [], job_id=lq_jid)
        q.set_state(lq_jid, "done")
        Path(self.jobs.path(lq_jid, "out")).mkdir(parents=True, exist_ok=True)
        self.jobs._write_meta(lq_jid, {"id": lq_jid, "bin": "fixture", "argv": [], "label": "long-queue-hero", "started": now + 50, "ended": now + 55, "exit": 0})
        with q._transaction(write=True) as db:
            db.execute("UPDATE jobs SET submitted_at = ?, status_committed_at = ? WHERE job_id = ?", (now - 3000, now + 55, lq_jid))

        import node_read
        reader = node_read.NodeRead(self.jobs, self.jobs.data_root, str(Path(dash.__file__).resolve().parent))
        orig_status = self.jobs._status
        calls = []

        def counted_status(jid, *args, **kwargs):
            calls.append(jid)
            return orig_status(jid, *args, **kwargs)

        with mock.patch.object(self.jobs, "_status", side_effect=counted_status):
            # 1) ?query= uses SQLite pushdown on >250 rows (does NOT scan all 280+ jobs)
            found = reader.list_jobs({"query": ["unique-needle-xyz"], "limit": ["10"]})
            self.assertEqual([j["id"] for j in found["items"]], [f"{105:012x}"])
            self.assertLessEqual(len(calls), 10, f"expected SQL search pushdown (<=10 calls), got {len(calls)}")

            # 2) Long-queued job (waited 3000s > SLACK_S=600s) MUST appear first on Page 1
            calls.clear()
            page1 = reader.list_jobs({"limit": ["10"]})
            self.assertEqual(page1["items"][0]["id"], lq_jid)

    def test_dataset_catalog_exposes_redteam_fields_and_include_vetoed(self):
        jid = "abababababab"
        out = Path(self.jobs.path(jid, "out"))
        out.mkdir(parents=True, exist_ok=True)
        self.jobs._write_meta(jid, {"id": jid, "bin": "custom", "argv": ["capture"], "started": 1, "exit": 0})
        (out / "preview.png").write_bytes(b"\x89PNG\r\n\x1a\n")
        (out / "dataset-manifest.json").write_text(json.dumps({"frames": []}), encoding="utf-8")

        def reg(rid):
            body = {
                "schema": "phonefarm/result@1",
                "result_id": rid,
                "title": rid,
                "job_id": jid,
                "labels": {"game_id": "genshin", "device": "REDMAGIC"},
                "origin": {"evidence_origin": "synthetic"},
                "limitations": ["fixture"],
                "sources": [
                    {"name": "preview.png", "kind": "job_output", "job_id": jid, "path": "preview.png"},
                    {"name": "dataset-manifest", "kind": "job_output", "job_id": jid, "path": "dataset-manifest.json"},
                ],
                "dataset": {"name": rid, "version": "v1", "pairing": "real", "frames": 10},
            }
            code, res = self.cli("POST", "/results", body)
            self.assertEqual(code, 201, res)

        for rid in ("ds-pass", "ds-pending", "ds-veto"):
            reg(rid)

        self.jobs.redteam_signoff.signoff(
            "ds-pass",
            {
                "verdict": "PASS",
                "manifest_sha256": redteam_signoff.compute_manifest_sha256(self.jobs.results, "ds-pass"),
                "audit_git_commit": "1234567",
                "gate_verdicts": {"G-RT1": "PASS", "G-RT9": "PASS"},
                "note": "all green",
            },
            signer_actor="redteam-1",
        )
        self.jobs.redteam_signoff.signoff(
            "ds-veto",
            {
                "verdict": "VETO",
                "manifest_sha256": redteam_signoff.compute_manifest_sha256(self.jobs.results, "ds-veto"),
                "audit_git_commit": "1234567",
                "gate_verdicts": {"G-RT1": "PASS", "G-RT9": "FAIL"},
                "note": "wall clipping",
            },
            signer_actor="redteam-1",
        )

        # Default catalog hides vetoed from native/history but exposes audit_status + redteam_counts
        code, cat = self.web("GET", "/datasets/catalog")
        self.assertEqual(code, 200, cat)
        cards = [
            c
            for sec in (cat["native"], cat["history"])
            for g in sec.get("games", [])
            for c in g.get("datasets", [])
        ]
        all_ids = [c["result_id"] for c in cards]
        self.assertIn("ds-pass", all_ids)
        self.assertIn("ds-pending", all_ids)
        self.assertNotIn("ds-veto", all_ids)
        by_id = {c["result_id"]: c for c in cards}
        self.assertEqual(by_id["ds-pass"]["audit_status"], "approved")
        self.assertEqual(by_id["ds-pass"]["verdict"], "PASS")
        self.assertEqual(by_id["ds-pass"]["signer_actor"], "redteam-1")
        self.assertTrue(by_id["ds-pass"]["manifest_matches"])
        self.assertEqual(by_id["ds-pending"]["audit_status"], "pending_redteam")
        self.assertEqual(cat["redteam_counts"]["approved"], 1)
        self.assertEqual(cat["redteam_counts"]["pending_redteam"], 1)
        self.assertEqual(cat["redteam_counts"]["vetoed"], 1)

        # ?include_vetoed=1 returns separate vetoed section
        code, cat_v = self.web("GET", "/datasets/catalog?include_vetoed=1")
        self.assertEqual(code, 200, cat_v)
        vetoed_cards = [c for g in cat_v["vetoed"].get("games", []) for c in g.get("datasets", [])]
        self.assertEqual([c["result_id"] for c in vetoed_cards], ["ds-veto"])
        self.assertEqual(vetoed_cards[0]["audit_status"], "vetoed")
        self.assertEqual(vetoed_cards[0]["note"], "wall clipping")

    def test_summary_endpoint_no_passive_usb_wake_and_zombie_hiding(self):
        # Create one disabled agent (zombie) and one active enabled agent, both with >30d open questions.
        self.jobs.agents.create({"name": "zombie-agent"})
        tok_z = self.jobs.agents.issue_token("zombie-agent")["token"]
        self.jobs.agents.create({"name": "active-agent"})
        tok_a = self.jobs.agents.issue_token("active-agent")["token"]
        self.assertEqual(self.web("POST", "/research-state/research/sr-z", core.CoreFlowTests.write(
            "create-sr-z", {"title": "僵尸任务", "objective": "旧"}))[0], 201)
        for nid, tok, text in (("n-z", tok_z, "40天前禁用Agent提问"), ("n-a", tok_a, "35天前活跃Agent提问")):
            hdrs = {"Authorization": f"Bearer {tok}", "Content-Type": "application/json", "X-Expected-Node-ID": self.node_id}
            note_payload = core.CoreFlowTests.write(
                f"create-{nid}",
                {"research_id": "sr-z", "text": text, "reply_to": None, "decision": None, "ask": True, "evidence_refs": []},
            )
            code_n, body_n = self.request("POST", f"/research-state/note/{nid}", note_payload, hdrs)
            self.assertEqual(code_n, 201, body_n)
        self.jobs.agents.disable("zombie-agent", self.jobs.agents.get("zombie-agent")["revision"])
        old_ts_z = time.time() - 40 * 86400
        old_ts_a = time.time() - 35 * 86400
        with self.jobs.research._db() as db:
            db.execute("UPDATE objects SET created_at = ?, updated_at = ? WHERE kind = 'note' AND id = ?", (old_ts_z, old_ts_z, "n-z"))
            db.execute("UPDATE revisions SET at = ? WHERE kind = 'note' AND id = ?", (old_ts_z, "n-z"))
            db.execute("UPDATE objects SET created_at = ?, updated_at = ? WHERE kind = 'note' AND id = ?", (old_ts_a, old_ts_a, "n-a"))
            db.execute("UPDATE revisions SET at = ? WHERE kind = 'note' AND id = ?", (old_ts_a, "n-a"))

        # Spy on monitor.request to ensure passive /summary, /home, /state NEVER wake USB observe=True
        self.board.goals = mock.Mock(list=lambda: [], harness_support=lambda: {"ok": False, "error": None})
        meeting_dir = self.tmp / "meeting"
        meeting_dir.mkdir(parents=True, exist_ok=True)
        (meeting_dir / "MEETING.html").write_text("<html>ok</html>", encoding="utf-8")
        self.board.meeting_dir = str(meeting_dir)
        self.board.shot_dir = str(self.tmp / "screens")
        self.board.jobs_dir = str(self.jobs.dir)
        self.board.monitor.history = lambda: []
        with mock.patch.object(self.board.monitor, "request", wraps=self.board.monitor.request) as req_spy:
            code, summary = self.web("GET", "/summary")
            self.assertEqual(code, 200, summary)
            self.assertIn("fleet_health", summary)
            self.assertIn("redteam", summary)
            self.assertIn("storage", summary)
            self.assertIn("recent_jobs", summary)
            self.assertEqual(summary["meeting"]["status"], "untracked")
            # Disabled agent's 40d note is archived; active agent's 35d note MUST remain visible!
            self.assertEqual(summary["archived_questions_count"], 1)
            self.assertEqual([q["id"] for q in summary["questions"]], ["n-a"])

            code_h, home = self.web("GET", "/home")
            self.assertEqual(code_h, 200)
            self.assertEqual([q["id"] for q in home["questions"]], ["n-a"])
            self.assertEqual(home["archived_questions_count"], 1)

            code_ha, home_all = self.web("GET", "/home?include_archived=1")
            self.assertEqual(code_ha, 200)
            self.assertEqual({q["id"] for q in home_all["questions"]}, {"n-a", "n-z"})

            code_s, _ = self.web("GET", "/state")
            self.assertEqual(code_s, 200)

            observe_calls = [c for c in req_spy.call_args_list if c.kwargs.get("observe") is True]
            self.assertEqual(observe_calls, [], f"passive GETs must never call monitor.request(observe=True): {observe_calls}")

    def test_games_dedup_collapses_duplicate_history(self):
        # Write two identical (game_id, title) game manifests directly into _games/catalog/
        now = time.time()
        cat_dir = Path(self.jobs.data_root) / "_games" / "catalog" / "doom3"
        cat_dir.mkdir(parents=True, exist_ok=True)
        for ver, ts in (("v-old", now - 1000), ("v-new", now - 10)):
            (cat_dir / f"{ver}.json").write_text(
                json.dumps({
                    "game_id": "doom3",
                    "version": ver,
                    "created_at": ts,
                    "manifest": {
                        "schema": "phonefarm/game@1",
                        "game_id": "doom3",
                        "version": ver,
                        "title": "Doom 3",
                        "assets": [],
                    },
                }),
                encoding="utf-8",
            )
        all_items = self.jobs.games.list(dedup=False)["items"]
        dedup_res = self.jobs.games.list(dedup=True)
        dedup_items = dedup_res["items"]
        self.assertEqual(len(all_items), 2)
        self.assertEqual(dedup_res["hidden_duplicates"], 1)
        self.assertEqual([g["version"] for g in dedup_items], ["v-new"])

    def test_list_jobs_pagination_no_drops_local_delayed_and_remote_running(self):
        import node_read

        q = self.jobs.dispatch.queue
        targets = self.jobs.center.targets
        pre_existing = q.count()
        base_t = time.time() + 100_000.0
        local_ids = []
        # 301 local done jobs submitted at T + 40*i; job #1 starts late at T + 10450 (rank 41 by started DESC).
        for i in range(1, 302):
            jid = f"aa{i:010x}"
            local_ids.append(jid)
            sub_ts = base_t + 40.0 * i
            started_ts = (base_t + 10450.0) if i == 1 else sub_ts
            committed_ts = started_ts + 2.0
            q.reserve(f"req-p1-{i}", f"fp-p1-{i}", {"bin": "fixture", "argv": [], "label": f"loc-{i}", "device_access": "none"}, [], job_id=jid)
            q.set_state(jid, "done")
            Path(self.jobs.path(jid, "out")).mkdir(parents=True, exist_ok=True)
            self.jobs._write_meta(jid, {
                "id": jid, "bin": "fixture", "argv": [], "label": f"loc-{i}",
                "started": started_ts, "ended": committed_ts, "exit": 0,
            })
            with q._transaction(write=True) as db:
                db.execute(
                    "UPDATE jobs SET submitted_at = ?, status_committed_at = ? WHERE job_id = ?",
                    (sub_ts, committed_ts, jid),
                )

        reader = node_read.NodeRead(self.jobs, self.jobs.data_root, str(Path(dash.__file__).resolve().parent))

        def drain(params):
            collected = []
            cur = None
            seen_cursors = set()
            while True:
                qp = {**params}
                if cur is not None:
                    self.assertNotIn(cur, seen_cursors)
                    seen_cursors.add(cur)
                    qp["cursor"] = [cur]
                page = reader.list_jobs(qp)
                collected.extend(page["items"])
                cur = page["next_cursor"]
                if not cur:
                    break
            return collected

        local_set = set(local_ids)
        for extra_q in ({"limit": ["30"]}, {"limit": ["30"], "state": ["finished"]}, {"limit": ["50"]}):
            got = drain(extra_q)
            got_local = [j for j in got if j["id"] in local_set]
            self.assertEqual(len(got_local), 301, f"dropped rows for {extra_q}: got {len(got_local)}")
            self.assertEqual(len({j["id"] for j in got}), len(got))
            self.assertEqual(got[40]["id"], local_ids[0], "delayed job #1 must appear at exact rank 41 (index 40)")
            keys = [(j["started"], j["id"]) for j in got]
            self.assertEqual(keys, sorted(keys, reverse=True))

        # 301 remote targets where earliest-submitted job #1 started last and is still running.
        remote_node = "f" * 32
        remote_ids = []
        for i in range(1, 302):
            jid = f"bb{i:010x}"
            remote_ids.append(jid)
            sub_ts = base_t + 40.0 * i
            is_delayed_running = (i == 1)
            started_ts = (base_t + 20000.0) if is_delayed_running else sub_ts
            targets.reserve({
                "id": jid,
                "request_id": f"rreq-p1-{i}",
                "fingerprint": f"rfp-p1-{i}",
                "execution_node_id": remote_node,
                "request": {"spec": {"bin": "fixture", "argv": [], "label": f"rem-{i}"}},
                "submitted_at": sub_ts,
                "sent_at": sub_ts + 0.5,
                "stop": None,
                "device_selection": None,
                "observed_at": started_ts + 1.0,
                "status_observed_at": started_ts + 1.0,
                "observation": {
                    "id": jid,
                    "bin": "fixture",
                    "argv": [],
                    "label": f"rem-{i}",
                    "started": started_ts,
                    "state": "running" if is_delayed_running else "finished",
                    "phase": "running" if is_delayed_running else "finished",
                    "outcome": None if is_delayed_running else "succeeded",
                    "exit": None if is_delayed_running else 0,
                    "queue": {"state": "claimed" if is_delayed_running else "done", "resources": []},
                    "recovery": {"status": "not_needed"},
                },
            })

        first_page = reader.list_jobs({"limit": ["30"]})
        self.assertEqual(first_page["items"][0]["id"], remote_ids[0], "delayed remote running job must be #1 on Page 1")
        all_items = drain({"limit": ["30"]})
        self.assertEqual(len(all_items), 602 + pre_existing)
        self.assertTrue((set(local_ids) | set(remote_ids)).issubset({j["id"] for j in all_items}))

    def test_list_jobs_chinese_search_over_250_rows_local_and_remote(self):
        import node_read

        q = self.jobs.dispatch.queue
        targets = self.jobs.center.targets
        now = time.time()
        remote_node = "e" * 32
        local_hit = "cc0000000007"
        local_legacy_hit = "cc0000000008"
        remote_hit = "dd0000000009"

        for i in range(260):
            jid = f"cc{i:010x}"
            label = "海星样本-本地" if jid == local_hit else ("海星样本-旧行" if jid == local_legacy_hit else f"filler-local-{i}")
            q.reserve(f"req-cn-{i}", f"fp-cn-{i}", {"bin": "fixture", "argv": [], "label": label, "device_access": "none"}, [], job_id=jid)
            q.set_state(jid, "done")
            Path(self.jobs.path(jid, "out")).mkdir(parents=True, exist_ok=True)
            ts = now - (300 - i)
            self.jobs._write_meta(jid, {"id": jid, "bin": "fixture", "argv": [], "label": label, "started": ts, "ended": ts + 1, "exit": 0})
            with q._transaction(write=True) as db:
                db.execute("UPDATE jobs SET submitted_at = ?, status_committed_at = ? WHERE job_id = ?", (ts, ts + 1, jid))
                if jid == local_legacy_hit:
                    # Simulate a pre-migration / raw-SQL row with NULL search_text and ensure_ascii=True JSON
                    db.execute("UPDATE jobs SET search_text = NULL WHERE job_id = ?", (jid,))

        for i in range(260):
            jid = f"dd{i:010x}"
            label = "海星样本-远端" if jid == remote_hit else f"filler-remote-{i}"
            ts = now - (300 - i)
            targets.reserve({
                "id": jid,
                "request_id": f"rreq-cn-{i}",
                "fingerprint": f"rfp-cn-{i}",
                "execution_node_id": remote_node,
                "request": {"spec": {"bin": "fixture", "argv": [], "label": label}},
                "submitted_at": ts,
                "sent_at": ts + 0.1,
                "stop": None,
                "device_selection": None,
                "observed_at": ts + 1.0,
                "status_observed_at": ts + 1.0,
                "observation": {
                    "id": jid, "bin": "fixture", "argv": [], "label": label, "started": ts,
                    "state": "finished", "phase": "finished", "outcome": "succeeded", "exit": 0,
                    "queue": {"state": "done", "resources": []}, "recovery": {"status": "not_needed"},
                },
            })

        reader = node_read.NodeRead(self.jobs, self.jobs.data_root, str(Path(dash.__file__).resolve().parent))
        found = reader.list_jobs({"query": ["海星样本"], "limit": ["20"]})
        self.assertEqual({j["id"] for j in found["items"]}, {local_hit, local_legacy_hit, remote_hit})

    def test_snapshot_cache_generation_prevents_stale_overwrite_and_space_probe_race(self):
        # (a) MeetingRequirements async refresh paused after reading 'old'; upsert writes 'new' and clears cache.
        req_svc = self.jobs.requirements
        req_svc.upsert({"id": "req-race", "group": "G", "title": "old", "status": "in_progress"})
        first = req_svc.list(cached=True)
        self.assertEqual(first["items"][0]["title"], "old")

        orig_compute = req_svc._compute_list_all
        entered = threading.Event()
        release = threading.Event()
        call_num = {"n": 0}

        def paused_compute(*args, **kwargs):
            call_num["n"] += 1
            res = orig_compute(*args, **kwargs)
            if call_num["n"] == 1:
                entered.set()
                release.wait(timeout=5.0)
            return res

        with mock.patch.object(req_svc._list_cache, "_builder", side_effect=paused_compute):
            # Trigger stale async refresh that reads "old" then pauses before committing
            req_svc.list(cached=True, refresh=True)
            self.assertTrue(entered.wait(timeout=3.0))
            req_svc.upsert({"id": "req-race", "group": "G", "title": "new", "status": "met"})
            self.assertIsNone(req_svc._list_cache.peek())
            release.set()
            req_svc._list_cache._refresh_done.wait(timeout=3.0)

        after_cached = req_svc.list(cached=True)
        self.assertEqual(after_cached["items"][0]["title"], "new")

        # (b) DatasetStorage space probe completes BEFORE pending snapshot finishes building
        cfg_path = self.tmp / "storage-race.json"
        cfg_path.write_text(json.dumps({
            "schema": dataset_storage.SCHEMA,
            "targets": [{
                "id": "race-ssh", "name": "Race SSH", "kind": "ssh_tar", "role": "replica",
                "layout": "dataset_tar", "ssh": {"destination": "example@127.0.0.1"},
                "remote_dir": "/tmp/x",
            }],
        }), encoding="utf-8")
        ds = dataset_storage.DatasetStorage(self.jobs, self.jobs.results, config_path=str(cfg_path))
        probe_done = threading.Event()
        orig_compute_ds = ds._compute_all_datasets

        def fast_probe(target, *, timeout=10):
            return {"ok": True, "free_bytes": 130, "total_bytes": 1000, "error": None}

        def delayed_compute(*args, **kwargs):
            res = orig_compute_ds(*args, **kwargs)
            # Wait for the async space probe to finish & invalidate BEFORE this pending snapshot commits!
            for _ in range(100):
                if ds._space_cache.get("race-ssh") is not None and "race-ssh" not in ds._space_refreshing:
                    probe_done.set()
                    break
                time.sleep(0.01)
            return res

        try:
            with mock.patch.object(dataset_storage, "probe_target_space", side_effect=fast_probe), \
                 mock.patch.object(ds, "_compute_all_datasets", side_effect=delayed_compute):
                ds.all_datasets(cached=True)
                self.assertTrue(probe_done.is_set(), "space probe should finish before pending snapshot commits")
            with mock.patch.object(dataset_storage, "probe_target_space", side_effect=fast_probe):
                second = ds.all_datasets(cached=True)
            t_info = second["targets"][0]["space"]
            self.assertEqual(t_info["free_bytes"], 130)
            self.assertFalse(t_info.get("pending", False))
        finally:
            ds.close()

    def test_fleet_health_local_last_seen_alias_normalization_order_independent(self):
        now = 1_700_000_000.0
        orders = [
            {"hdc:X": now - 4 * 86400, "X": now - 1 * 86400},
            {"X": now - 1 * 86400, "hdc:X": now - 4 * 86400},
        ]
        for include_retired in (False, True):
            results = []
            for ls in orders:
                out = fleet_health.evaluate(
                    local_node_id="local-1",
                    local_node_name="center",
                    local_fleet={"devices": [], "last_seen": ls},
                    now=now,
                    include_retired=include_retired,
                )
                results.append(out)
                self.assertEqual(len(out["retired_devices"]), 0)
                offline_alerts = [a for a in out["alerts"] if a["kind"] == "device_offline"]
                self.assertEqual(len(offline_alerts), 1, f"expected 1 alert for include_retired={include_retired}, ls={ls}: {offline_alerts}")
                self.assertEqual(offline_alerts[0]["serial"], "X")
            self.assertEqual(results[0]["alerts"], results[1]["alerts"])
            self.assertEqual(results[0]["retired_devices"], results[1]["retired_devices"])

    def test_cold_cache_single_flight_and_close_prevents_post_close_writes(self):
        # (a) 8 concurrent cold SnapshotCache.get() callers invoke builder exactly ONCE
        calls = {"n": 0}
        entered = threading.Event()
        release = threading.Event()

        def slow_builder():
            calls["n"] += 1
            entered.set()
            release.wait(timeout=3.0)
            return {"built": calls["n"]}

        sc = dash_cache.SnapshotCache("cold-sf", slow_builder, ttl_s=60.0)
        results = [None] * 8

        def worker(idx):
            results[idx] = sc.get()

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
        for t in threads:
            t.start()
        self.assertTrue(entered.wait(timeout=2.0))
        time.sleep(0.05)  # let all 7 other callers queue behind _build_lock
        release.set()
        for t in threads:
            t.join(timeout=3.0)
        sc.close()
        self.assertEqual(calls["n"], 1, f"expected single-flight cold build (1 call), got {calls['n']}")
        self.assertTrue(all(r == {"built": 1} for r in results))

        # (b) JobDiscard evicting >16 keys still stops & joins in-flight refresh on close()
        jd = self.jobs.job_discard
        first_entered = threading.Event()
        first_release = threading.Event()
        orig_compute = jd._compute_list_unreferenced
        block_first = {"active": False}

        def gated_compute(**kwargs):
            if block_first["active"] and kwargs.get("min_bytes") == 0:
                first_entered.set()
                first_release.wait(timeout=5.0)
            return orig_compute(**kwargs)

        with mock.patch.object(jd, "_compute_list_unreferenced", side_effect=gated_compute):
            jd.list_unreferenced(min_bytes=0, cached=True)
            block_first["active"] = True
            jd.list_unreferenced(min_bytes=0, cached=True, refresh=True)
            self.assertTrue(first_entered.wait(timeout=3.0))
            # Trigger >16 distinct keys to evict key #0 while its refresh is still blocked
            for mb in range(1, 18):
                jd.list_unreferenced(min_bytes=mb, cached=True)
            self.assertTrue(any(c.has_active_threads() for c in jd._retired_caches))
            closer = threading.Thread(target=jd.close)
            closer.start()
            time.sleep(0.05)
            first_release.set()
            closer.join(timeout=4.0)
            self.assertFalse(closer.is_alive())
            self.assertEqual(jd._retired_caches, [])
            self.assertEqual(jd._unreferenced_caches, {})

        # (c) DatasetStorage hanging space probe finishing after close() does NOT write back to _space_cache
        cfg_path = self.tmp / "storage-close.json"
        cfg_path.write_text(json.dumps({
            "schema": dataset_storage.SCHEMA,
            "targets": [{
                "id": "close-ssh", "name": "Close SSH", "kind": "ssh_tar", "role": "replica",
                "layout": "dataset_tar", "ssh": {"destination": "example@127.0.0.1"},
                "remote_dir": "/tmp/y",
            }],
        }), encoding="utf-8")
        ds = dataset_storage.DatasetStorage(self.jobs, self.jobs.results, config_path=str(cfg_path))
        probe_entered = threading.Event()
        probe_release = threading.Event()

        def hanging_probe(target, *, timeout=10):
            probe_entered.set()
            probe_release.wait(timeout=5.0)
            return {"ok": True, "free_bytes": 999, "total_bytes": 1000, "error": None}

        with mock.patch.object(dataset_storage, "probe_target_space", side_effect=hanging_probe):
            ds.probe_space_nonblocking(ds._targets[0])
            self.assertTrue(probe_entered.wait(timeout=3.0))
            closer = threading.Thread(target=ds.close)
            closer.start()
            time.sleep(0.05)
            probe_release.set()
            closer.join(timeout=4.0)
            self.assertFalse(closer.is_alive())
            self.assertNotIn("close-ssh", ds._space_cache)

    def test_space_cache_stale_async_probe_cannot_overwrite_newer_probe(self):
        # Reproduce both global invalidate_space_cache() and single-target invalidate_space_cache(tid)
        for mode in ("global", "single"):
            cfg_path = self.tmp / f"storage-stale-{mode}.json"
            cfg_path.write_text(json.dumps({
                "schema": dataset_storage.SCHEMA,
                "targets": [{
                    "id": "sim-ssh", "name": "Sim SSH", "kind": "ssh_tar", "role": "replica",
                    "layout": "dataset_tar", "min_free_bytes": 500,
                    "ssh": {"destination": "example@127.0.0.1"},
                    "remote_dir": "/tmp/sim",
                }],
            }), encoding="utf-8")
            ds = dataset_storage.DatasetStorage(self.jobs, self.jobs.results, config_path=str(cfg_path))
            probe_a_paused = threading.Event()
            probe_a_release = threading.Event()
            free_val = {"bytes": 900}
            calls = {"n": 0}

            def controlled_probe(target, *, timeout=10):
                calls["n"] += 1
                my_call = calls["n"]
                val = free_val["bytes"]
                if my_call == 1:
                    probe_a_paused.set()
                    probe_a_release.wait(timeout=5.0)
                return {
                    "ok": True,
                    "free_bytes": val,
                    "total_bytes": 2000,
                    "min_free_bytes": 500,
                    "below_floor": val < 500,
                    "error": None,
                }

            try:
                with mock.patch.object(dataset_storage, "probe_target_space", side_effect=controlled_probe):
                    # 1. Trigger async Probe A (captures 900 then pauses)
                    ds.all_datasets(cached=True)
                    self.assertTrue(probe_a_paused.wait(timeout=3.0))

                    # 2. Drop free space to 130, invalidate, sync-refresh targets & outer snapshot
                    free_val["bytes"] = 130
                    if mode == "global":
                        ds.invalidate_space_cache(wait_s=0.0)
                    else:
                        ds.invalidate_space_cache("sim-ssh", wait_s=0.0)
                    t_list = ds.targets(refresh=True)
                    self.assertEqual(t_list[0]["space"]["free_bytes"], 130)
                    self.assertTrue(t_list[0]["space"]["below_floor"])

                    ds.all_datasets(cached=True, refresh=True)
                    ds._all_datasets_cache._refresh_done.wait(timeout=3.0)
                    mid = ds.all_datasets(cached=True)
                    self.assertEqual(mid["targets"][0]["space"]["free_bytes"], 130)
                    self.assertTrue(mid["targets"][0]["space"]["below_floor"])
                    gen_before = ds._all_datasets_cache._generation

                    # 3. Release obsolete Probe A (900) and wait for its thread to finish
                    with ds._space_cache_lock:
                        in_flight = list(ds._space_threads)
                    probe_a_release.set()
                    for th in in_flight:
                        th.join(timeout=3.0)
                    ds._all_datasets_cache._refresh_done.wait(timeout=3.0)

                    # Neither inner _space_cache nor outer SnapshotCache may regress to 900!
                    direct = ds.targets(refresh=False)
                    self.assertEqual(direct[0]["space"]["free_bytes"], 130, f"mode={mode}: inner cache regressed")
                    self.assertTrue(direct[0]["space"]["below_floor"], f"mode={mode}: inner below_floor regressed")
                    cached_after = ds.all_datasets(cached=True)
                    self.assertEqual(cached_after["targets"][0]["space"]["free_bytes"], 130, f"mode={mode}: outer cache regressed")
                    self.assertTrue(cached_after["targets"][0]["space"]["below_floor"], f"mode={mode}: outer below_floor regressed")
                    self.assertEqual(ds._all_datasets_cache._generation, gen_before, f"mode={mode}: stale probe bumped outer generation")
            finally:
                ds.close()

    def test_close_cancels_space_subprocess_and_reports_incomplete_timeout_with_retained_tracking(self):
        import sys

        # (a) DatasetStorage.close() cancels an active synthetic subprocess space probe immediately (<1s)
        cfg_path = self.tmp / "storage-subproc.json"
        cfg_path.write_text(json.dumps({
            "schema": dataset_storage.SCHEMA,
            "targets": [{
                "id": "subproc-ssh", "name": "Subproc SSH", "kind": "ssh_tar", "role": "replica",
                "layout": "dataset_tar", "ssh": {"destination": "example@127.0.0.1"},
                "remote_dir": "/tmp/subproc",
            }],
        }), encoding="utf-8")
        marker = self.tmp / "subproc-started"
        ds = dataset_storage.DatasetStorage(self.jobs, self.jobs.results, config_path=str(cfg_path))
        fake_cmd = [
            sys.executable, "-c",
            f"import pathlib, time; pathlib.Path({str(marker)!r}).write_text('1'); time.sleep(10)",
        ]
        try:
            with mock.patch.object(dataset_storage, "_ssh_base_cmd", return_value=fake_cmd):
                ds.probe_space_nonblocking(ds._targets[0], timeout=15.0)
                deadline = time.monotonic() + 3.0
                while not marker.exists() and time.monotonic() < deadline:
                    time.sleep(0.02)
                self.assertTrue(marker.exists(), "synthetic space subprocess did not start")
                t0 = time.monotonic()
                closed_ok = ds.close(timeout=1.5)
                elapsed = time.monotonic() - t0
                self.assertTrue(closed_ok, f"expected clean close after killing subprocess, alive={ds.alive_threads()}")
                self.assertLess(elapsed, 1.2, f"expected fast cancellation, took {elapsed:.2f}s")
                self.assertEqual(ds.alive_threads(), [])
        finally:
            ds.close(timeout=1.0)

        # (b) SnapshotCache & evicted JobDiscard retain thread tracking and return False when close() times out
        entered = threading.Event()
        release = threading.Event()

        def blocked_builder():
            entered.set()
            release.wait(timeout=5.0)
            return {"ok": True}

        sc = dash_cache.SnapshotCache("timeout-track", blocked_builder, ttl_s=60.0)
        sc.trigger_async()
        self.assertTrue(entered.wait(timeout=2.0))
        self.assertFalse(sc.close(timeout=0.1))
        self.assertTrue(len(sc.alive_threads()) >= 1, "still-alive thread must remain tracked after close timeout")
        release.set()
        self.assertTrue(sc.close(timeout=2.0))
        self.assertEqual(sc.alive_threads(), [])
        self.assertIsNone(sc.peek(), "stopped cache must never commit after close")

        jd = self.jobs.job_discard
        # Reset jd._closed for this sub-test using a fresh JobDiscard instance
        jd2 = type(jd)(self.jobs, self.jobs.results)
        jd_entered = threading.Event()
        jd_release = threading.Event()
        orig_compute = jd2._compute_list_unreferenced
        block_flag = {"on": False}

        def gated(**kwargs):
            if block_flag["on"] and kwargs.get("min_bytes") == 0:
                jd_entered.set()
                jd_release.wait(timeout=5.0)
            return orig_compute(**kwargs)

        try:
            with mock.patch.object(jd2, "_compute_list_unreferenced", side_effect=gated):
                jd2.list_unreferenced(min_bytes=0, cached=True)
                block_flag["on"] = True
                jd2.list_unreferenced(min_bytes=0, cached=True, refresh=True)
                self.assertTrue(jd_entered.wait(timeout=3.0))
                for mb in range(1, 18):
                    jd2.list_unreferenced(min_bytes=mb, cached=True)
                self.assertFalse(jd2.close(timeout=0.1))
                self.assertTrue(len(jd2.alive_threads()) >= 1, "evicted cache thread must stay tracked on close timeout")
                self.assertTrue(len(jd2._retired_caches) >= 1)
                jd_release.set()
                self.assertTrue(jd2.close(timeout=3.0))
                self.assertEqual(jd2.alive_threads(), [])
                self.assertEqual(jd2._retired_caches, [])
        finally:
            jd_release.set()
            jd2.close(timeout=2.0)

    def test_close_kills_entire_probe_pgid_leader_exit_and_sigterm_ignoring_child(self):
        import os
        import signal
        import sys

        if os.name == "nt":
            self.skipTest("POSIX process group semantics")

        def run_pgid_case(name, script_body):
            cfg_path = self.tmp / f"storage-pgid-{name}.json"
            cfg_path.write_text(json.dumps({
                "schema": dataset_storage.SCHEMA,
                "targets": [{
                    "id": f"pgid-{name}", "name": f"PGID {name}", "kind": "ssh_tar", "role": "replica",
                    "layout": "dataset_tar", "ssh": {"destination": "example@127.0.0.1"},
                    "remote_dir": f"/tmp/pgid-{name}",
                }],
            }), encoding="utf-8")
            info_path = self.tmp / f"pgid-{name}.json"
            ds = dataset_storage.DatasetStorage(self.jobs, self.jobs.results, config_path=str(cfg_path))
            recorded = {}
            try:
                with mock.patch.object(
                    dataset_storage, "_ssh_base_cmd",
                    return_value=[sys.executable, "-c", script_body.format(info_path=repr(str(info_path)))],
                ):
                    ds.probe_space_nonblocking(ds._targets[0], timeout=15.0)
                    deadline = time.monotonic() + 3.0
                    while not info_path.exists() and time.monotonic() < deadline:
                        time.sleep(0.02)
                    self.assertTrue(info_path.exists(), f"{name}: probe subprocess did not start")
                    recorded = json.loads(info_path.read_text(encoding="utf-8"))
                    if name == "leader-exits-child-inherits":
                        # Wait until leader actually exits while child still holds pipes open
                        wait_dl = time.monotonic() + 2.0
                        while time.monotonic() < wait_dl:
                            try:
                                os.kill(recorded["leader_pid"], 0)
                            except ProcessLookupError:
                                break
                            time.sleep(0.02)
                    closed_ok = ds.close(timeout=2.0)
                    self.assertTrue(closed_ok, f"{name}: close returned False, alive_threads={ds.alive_threads()}, alive_pgids={ds.alive_pgids()}")
                    self.assertEqual(ds.alive_threads(), [])
                    self.assertEqual(ds.alive_pgids(), [])
                    # Verify entire PGID and child PID are truly dead
                    with self.assertRaises(ProcessLookupError, msg=f"{name}: PGID {recorded['pgid']} still alive after close"):
                        os.killpg(recorded["pgid"], 0)
            finally:
                ds.close(timeout=1.0)
                if recorded.get("pgid"):
                    try:
                        os.killpg(recorded["pgid"], signal.SIGKILL)
                    except OSError:
                        pass

        # Case 1: Leader forks child inheriting stdout/stderr and exits cleanly while child sleeps
        script_leader_exits = (
            "import json, os, pathlib, subprocess, sys; "
            "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(10)']); "
            "pathlib.Path({info_path}).write_text(json.dumps({{'pgid': os.getpgrp(), 'leader_pid': os.getpid(), 'child_pid': child.pid}})); "
            "sys.exit(0)"
        )
        run_pgid_case("leader-exits-child-inherits", script_leader_exits)

        # Case 2: Leader sleeps; child closes stdout/stderr AND ignores SIGTERM (must escalate to SIGKILL!)
        script_child_ignores_term = (
            "import json, os, pathlib, subprocess, sys, time; "
            "child_code = 'import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(10)'; "
            "child = subprocess.Popen([sys.executable, '-c', child_code], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL); "
            "time.sleep(0.08); "
            "pathlib.Path({info_path}).write_text(json.dumps({{'pgid': os.getpgrp(), 'leader_pid': os.getpid(), 'child_pid': child.pid}})); "
            "time.sleep(10)"
        )
        run_pgid_case("child-ignores-sigterm", script_child_ignores_term)


if __name__ == "__main__":
    unittest.main()
