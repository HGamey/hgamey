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
                db.execute("UPDATE jobs SET submitted_at = ? WHERE job_id = ?", (ts, jid))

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


if __name__ == "__main__":
    unittest.main()
