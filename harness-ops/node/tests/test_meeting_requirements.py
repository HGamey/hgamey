"""Tests for meeting requirements compliance matrix (meeting_requirements.py,
/requirements API, live evidence resolution, rerun triggers, and /dash/requirements UI)."""
import collections
import http.client
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest

import test_core_flow_web_cli as core  # puts node directory on sys.path

import dash
from http_server_fixture import start_http_server
import meeting_requirements
from node_service import Jobs, make_handler


INDEX = "c0ffee123456"


def _sample_manifest():
    return {
        "frames": [
            {
                "frame": "frame_000010",
                "scene": "主城",
                "segment": "burst_01",
                "present_ns": 1_000_000_000,
                "interval_ns": 16_666_667,
                "tiers": {
                    "1200x540": {
                        "width": 1200,
                        "height": 540,
                        "tonemapped": {"path": "archive:frames/f10/540/tonemapped.png", "bytes": 1000, "format": "R8G8B8A8_UNORM"},
                        "motion_vectors": {"path": "archive:frames/f10/540/mv.exr", "bytes": 1200, "format": "EXR_RGBA16F"},
                    },
                    "2400x1080": {
                        "width": 2400,
                        "height": 1080,
                        "tonemapped": {"path": "archive:frames/f10/1080/tonemapped.png", "bytes": 2000, "format": "R8G8B8A8_UNORM"},
                        "motion_vectors": {"path": "archive:frames/f10/1080/mv.exr", "bytes": 2400, "format": "EXR_RGBA16F"},
                    },
                },
            },
            {
                "frame": "frame_000011",
                "scene": "主城",
                "segment": "burst_01",
                "present_ns": 1_016_666_667,
                "interval_ns": 16_666_667,
                "tiers": {
                    "1200x540": {
                        "width": 1200,
                        "height": 540,
                        "tonemapped": {"path": "archive:frames/f11/540/tonemapped.png", "bytes": 1000, "format": "R8G8B8A8_UNORM"},
                        "motion_vectors": {"path": "archive:frames/f11/540/mv.exr", "bytes": 1200, "format": "EXR_RGBA16F"},
                    },
                    "2400x1080": {
                        "width": 2400,
                        "height": 1080,
                        "tonemapped": {"path": "archive:frames/f11/1080/tonemapped.png", "bytes": 2000, "format": "R8G8B8A8_UNORM"},
                        "motion_vectors": {"path": "archive:frames/f11/1080/mv.exr", "bytes": 2400, "format": "EXR_RGBA16F"},
                    },
                },
            },
        ]
    }


def _sample_qc():
    return {
        "frames": [
            {"frame": "frame_000010", "keep": True, "fence_ok": True, "unreplayed": 0, "native_lap_ratio": {"tonemapped": 12.5}},
            {"frame": "frame_000011", "keep": True, "fence_ok": True, "unreplayed": 0, "native_lap_ratio": {"tonemapped": 13.0}},
        ]
    }


class ValidationTests(unittest.TestCase):
    def test_validates_fields_and_rejects_unsafe_inputs(self):
        good = meeting_requirements.validate_item({
            "id": "spec-format",
            "group": "采集规格",
            "group_order": 2,
            "item_order": 1,
            "title": "存储格式",
            "status": "met",
            "fact": "PNG/EXR 无损",
            "evidence": [{"kind": "dataset", "id": "ds-v1"}, {"kind": "job", "id": "abcdef123456"}],
            "rerun": {"kind": "link", "href": "/dash/datasets", "label": "数据集页"},
        })
        self.assertEqual(good["id"], "spec-format")
        self.assertEqual(len(good["evidence"]), 2)

        for bad in (
            {"id": "../bad", "group": "g", "title": "t", "status": "met"},
            {"id": "ok", "group": "g", "title": "t", "status": "unknown_state"},
            {"id": "ok", "group": "g", "title": "t", "status": "met", "evidence": [{"kind": "job", "id": "not-a-job"}]},
            {"id": "ok", "group": "g", "title": "t", "status": "met", "rerun": {"kind": "link", "href": "https://evil.example"}},
            {"id": "ok", "group": "g", "title": "t", "status": "met", "rerun": {"kind": "link", "href": "//evil.example/dash"}},
            {"id": "ok", "group": "g", "title": "t", "status": "met", "rerun": {"kind": "link", "href": "/dash-evil"}},
            {"id": "ok", "group": "g", "title": "t", "status": "met", "rerun": {"kind": "job_spec", "spec": {"bin": "fixture", "exe": "@in/x"}}},
            {"id": "ok", "group": "g", "title": "t", "status": "met", "rerun": {"kind": "job_clone", "job_id": "abcdef123456", "overrides": {"exe": "@in/x"}}},
            {"id": "ok", "group": "g", "title": "t", "status": "met", "rerun": {"kind": "storage", "result_id": "ds1", "target_id": "cold", "mode": "move"}},
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(meeting_requirements.RequirementError):
                    meeting_requirements.validate_item(bad)


class MeetingRequirementsApiAndUiTests(unittest.TestCase):
    _browser_page = core.CoreFlowTests._browser_page

    def request(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection(*self.address, timeout=60)
        try:
            hdrs = dict(headers or {})
            payload = None
            if body is not None:
                payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
                hdrs.setdefault("Content-Type", "application/json")
            conn.request(method, path, body=payload, headers=hdrs)
            resp = conn.getresponse()
            raw = resp.read()
            return resp.status, json.loads(raw) if raw else None
        finally:
            conn.close()

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.tmp = Path(temporary.name)
        root = str(self.tmp / "node")
        self.jobs = Jobs(root, {"fixture": (sys.executable, root)}, data_dir=root)
        self.addCleanup(self.jobs._read_root.close)
        self.jobs.leases.snapshot = lambda **kw: {"status": "clear", "error": None}
        board = dash.Dash.__new__(dash.Dash)
        board._pass = lambda: core.VIEW
        board._steer_pass = lambda: core.STEER
        board._lan_plain = True
        board.job_service = self.jobs
        board.last_view, board.wake, board.monitor = 0, threading.Event(), core.NoDevices()
        board.showcase_dir = str(self.tmp / "showcase")
        board.fails = collections.defaultdict(list)
        self.board = board
        server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(core.NoDevices(), self.jobs, core.ADMIN, board))
        thread = start_http_server(server)

        def stop():
            server.shutdown()
            server.server_close()
            thread.join(5)
            self.jobs.dispatch.close()
        self.addCleanup(stop)
        self.address = server.server_address
        self.node_id = self.jobs.games.node_id
        self.admin_headers = {"Authorization": f"Bearer {core.ADMIN}"}
        self.view_cookie = f"{dash.COOKIE}={board._cookie_val(core.VIEW)}"
        self.steer_cookie = f"{self.view_cookie}; {dash.STEER_COOKIE}={board._cookie_val(core.STEER, b'hgamey-steer-v1')}"

    def _register_dataset(self, rid, name, supersedes=None, plain=False):
        out_dir = Path(self.jobs.path(INDEX, "out"))
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / f"{rid}-manifest.json").write_text(json.dumps(_sample_manifest(), ensure_ascii=False), encoding="utf-8")
        (out_dir / f"{rid}-qc.json").write_text(json.dumps(_sample_qc(), ensure_ascii=False), encoding="utf-8")
        self.jobs._write_meta(INDEX, {"id": INDEX, "bin": "custom", "argv": ["pub"], "started": 1, "exit": 0})
        manifest = {
            "schema": "phonefarm/result@1",
            "result_id": rid,
            "title": name,
            "job_id": INDEX,
            "labels": {"game_id": "com.example.game", "device": "PhoneX"},
            "origin": {"evidence_origin": "synthetic"},
            "limitations": ["synthetic"],
            "dataset": {
                "name": name,
                "version": "2026-12-13-compact",
                "pairing": "real",
                "frames": 2,
                "scenes": 1,
                "size_bytes": 1024,
            },
            "sources": [
                {"name": "dataset-manifest", "kind": "job_output", "job_id": INDEX, "path": f"{rid}-manifest.json"},
                {"name": "release-qc", "kind": "job_output", "job_id": INDEX, "path": f"{rid}-qc.json"},
            ],
        }
        if supersedes:
            manifest["supersedes"] = supersedes
        if plain:
            del manifest["dataset"]
        code, body = self.request(
            "POST",
            "/results",
            manifest,
            {**self.admin_headers, "X-Expected-Node-ID": self.node_id},
        )
        self.assertEqual(code, 201, body)
        return body

    def _run_fixture_job(self, label="seed-job"):
        spec = {"bin": "fixture", "argv": ["-c", "print('ok')"], "label": label, "device_access": "none"}
        code, job = self.request(
            "POST",
            "/jobs",
            None,
            {**self.admin_headers, "X-Job": json.dumps(spec)},
        )
        self.assertEqual(code, 200, job)
        jid = job["id"]
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            sc, st = self.request("GET", f"/jobs/{jid}", headers=self.admin_headers)
            if sc == 200 and st.get("state") == "finished":
                return st
            time.sleep(0.1)
        self.fail(f"fixture job {jid} did not finish in time")

    def _wait_job_done(self, jid):
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            sc, st = self.request("GET", f"/jobs/{jid}", headers=self.admin_headers)
            if sc == 200 and st.get("state") == "finished":
                return st
            time.sleep(0.1)
        self.fail(f"rerun job {jid} did not finish in time")

    def test_evidence_warnings_and_unlinked_datasets(self):
        ev = lambda kind, exists, **kw: {"kind": kind, "resolved": {"exists": exists, **kw}}
        self.assertEqual(meeting_requirements.evidence_warnings("met", []), ["no_evidence"])
        self.assertEqual(meeting_requirements.evidence_warnings("met", [ev("dataset", False)]), ["no_evidence"])
        self.assertEqual(meeting_requirements.evidence_warnings("research", []), [])
        self.assertEqual(meeting_requirements.evidence_warnings("met", [ev("job", True)]), [])
        self.assertEqual(
            meeting_requirements.evidence_warnings("met", [ev("dataset", True, superseded=True, is_dataset=True)]), ["superseded_evidence"])
        self.assertEqual(meeting_requirements.evidence_warnings("in_progress", [ev("dataset", True, superseded=True, is_dataset=True)]), [])
        self.assertEqual(
            meeting_requirements.evidence_warnings("met", [ev("result", True, superseded=True, is_dataset=False)]),
            ["superseded_result"])
        self.assertEqual(
            meeting_requirements.evidence_warnings("met", [ev("dataset", True, superseded=True, is_dataset=False)]),
            ["superseded_result"])
        self.assertEqual(
            meeting_requirements.evidence_warnings("met", [ev("result", True, superseded=True, is_dataset=True)]),
            ["superseded_evidence"])
        self.assertEqual(meeting_requirements._successor(["a", "b"]), "b")
        self.assertIsNone(meeting_requirements._successor([]))

        catalog = {"native": {"games": [
            {"game": "甲", "datasets": [{"result_id": "a1", "name": "A1", "frames": 3}, {"result_id": "a2", "name": "A2"}]},
            {"game": "乙", "datasets": [{"result_id": "b1"}]},
        ]}, "history": {"games": [{"game": "丙", "datasets": [{"result_id": "h1"}]}]}}
        out = meeting_requirements.unlinked_datasets(catalog, {"a1", "b1"})
        self.assertEqual((out["total"], out["internal"]), (1, 0))
        self.assertEqual([g["game"] for g in out["games"]], ["甲"])
        self.assertEqual([d["result_id"] for d in out["games"][0]["datasets"]], ["a2"])

    def test_unlinked_datasets_set_internal_samples_apart(self):
        catalog = {"native": {"games": [
            {"game": "Megacity", "datasets": [{"result_id": "m1"}, {"result_id": "m2"}]},
            {"game": "甲", "datasets": [{"result_id": "a1"}]},
        ]}}
        out = meeting_requirements.unlinked_datasets(catalog, {"m2"})
        self.assertEqual((out["total"], out["internal"]), (1, 1))
        self.assertEqual([g["game"] for g in out["games"]], ["甲"])

    def test_api_reports_unlinked_datasets_and_row_warnings(self):
        self._register_dataset("ds-cited-v1", "被引用集")
        self._register_dataset("ds-unverified-v1", "待红队复核集")
        self._register_dataset("ds-orphan-v1", "无人引用集")
        self._register_dataset("ds-by-result-v1", "按结果引用集")
        # Approve ds-cited-v1 via redteam signoff so row-ok has zero warnings; leave ds-unverified-v1 pending.
        import redteam_signoff
        self.jobs.redteam_signoff.signoff(
            "ds-cited-v1",
            {
                "verdict": "PASS",
                "manifest_sha256": redteam_signoff.compute_manifest_sha256(self.jobs.results, "ds-cited-v1"),
                "audit_git_commit": "abc1234",
                "gate_verdicts": {"G-RT1": "PASS"},
            },
            signer_actor="redteam-1",
        )
        payload = {"items": [
            {"id": "row-ok", "group": "g", "title": "有证据", "status": "met",
             "evidence": [{"kind": "dataset", "id": "ds-cited-v1"}]},
            {"id": "row-unverified", "group": "g", "title": "未签字证据", "status": "met",
             "evidence": [{"kind": "dataset", "id": "ds-unverified-v1"}]},
            {"id": "row-bare", "group": "g", "title": "无证据", "status": "met", "evidence": []},
            {"id": "row-as-result", "group": "g", "title": "按结果引用", "status": "met",
             "evidence": [{"kind": "result", "id": "ds-by-result-v1"}]},
            # a legitimate requirement id must stay readable next to the catalog route
            {"id": "unlinked-datasets", "group": "g", "title": "同名需求", "status": "research", "evidence": []},
        ]}
        code, saved = self.request("POST", "/requirements", payload, self.admin_headers)
        self.assertEqual(code, 200, saved)
        code, listed = self.request("GET", "/requirements", headers=self.admin_headers)
        self.assertEqual(code, 200, listed)
        by_id = {i["id"]: i for i in listed["items"]}
        self.assertEqual(by_id["row-ok"]["warnings"], [])
        self.assertEqual(by_id["row-unverified"]["warnings"], ["unverified_redteam_evidence"])
        self.assertEqual(by_id["row-bare"]["warnings"], ["no_evidence"])
        code, unlinked = self.request("GET", "/datasets/unlinked", headers=self.admin_headers)
        self.assertEqual(code, 200, unlinked)
        listed_ids = [d["result_id"] for g in unlinked["games"] for d in g["datasets"]]
        self.assertIn("ds-orphan-v1", listed_ids)
        self.assertNotIn("ds-cited-v1", listed_ids)
        self.assertNotIn("ds-by-result-v1", listed_ids)
        code, detail = self.request("GET", "/requirements/unlinked-datasets", headers=self.admin_headers)
        self.assertEqual(code, 200, detail)
        self.assertEqual(detail["id"], "unlinked-datasets")

    def test_api_superseded_evidence_follows_registered_type(self):
        self._register_dataset("ds-old-v1", "旧数据集")
        self._register_dataset("ds-new-v2", "新数据集", supersedes=["ds-old-v1"])
        import redteam_signoff
        self.jobs.redteam_signoff.signoff(
            "ds-old-v1",
            {
                "verdict": "PASS",
                "manifest_sha256": redteam_signoff.compute_manifest_sha256(self.jobs.results, "ds-old-v1"),
                "audit_git_commit": "abc1234",
                "gate_verdicts": {"G-RT1": "PASS"},
            },
            signer_actor="redteam-1",
        )
        self._register_dataset("res-old-v1", "旧结果", plain=True)
        self._register_dataset("res-new-v2", "新结果", supersedes=["res-old-v1"], plain=True)
        rows = [("as-dataset-ds", "dataset", "ds-old-v1"), ("as-result-ds", "result", "ds-old-v1"),
                ("as-dataset-plain", "dataset", "res-old-v1"), ("as-result-plain", "result", "res-old-v1")]
        payload = {"items": [{"id": rid, "group": "g", "title": rid, "status": "met",
                              "evidence": [{"kind": kind, "id": target}]} for rid, kind, target in rows]}
        code, saved = self.request("POST", "/requirements", payload, self.admin_headers)
        self.assertEqual(code, 200, saved)
        code, listed = self.request("GET", "/requirements", headers=self.admin_headers)
        by_id = {i["id"]: i for i in listed["items"]}
        for rid, _, target in rows:
            want = ["superseded_evidence"] if target.startswith("ds-") else ["superseded_result"]
            self.assertEqual(by_id[rid]["warnings"], want, rid)
            resolved = by_id[rid]["evidence"][0]["resolved"]
            self.assertEqual(resolved["superseded_by"], target.replace("old-v1", "new-v2"), rid)

    def test_auto_evidence_rules_validate_match_and_keep_across_edits(self):
        v = meeting_requirements.validate_item
        base = {"id": "r", "group": "g", "title": "t", "status": "met"}
        self.assertIsNone(v(base)["auto_evidence"])                      # absent: stored rules are kept
        self.assertEqual(v({**base, "auto_evidence": []})["auto_evidence"], [])
        self.assertEqual(v({**base, "auto_evidence": [{"game": "甲", "tier": "2160p"}]})["auto_evidence"],
                         [{"kind": "dataset", "game": "甲", "tier": "2160p"}])
        for bad in ([{}], [{"kind": "job", "game": "甲"}], [{"colour": "x"}], [{"game": ""}], "x", [{"game": "甲"}] * 9):
            with self.assertRaises(meeting_requirements.RequirementError):
                v({**base, "auto_evidence": bad})

        card = {"game": "甲", "name": "甲·雪原", "channels": ["彩色", "深度"], "tiers": ["540p (1x1)", "2160p (2x2)"],
                "scene_names": ["雪原·夜晚"], "limitations": ["相机位姿逐帧导出"], "purpose": "", "capture_method": ""}
        m = meeting_requirements.rule_matches
        self.assertTrue(m({"game": "甲", "tier": "2160p", "channel": "深度", "scene_contains": "夜晚",
                           "name_contains": "雪", "text_contains": "位姿"}, card))
        for rule in ({"game": "乙"}, {"channel": "运动矢量"}, {"tier": "1080p"}, {"scene_contains": "白天"},
                     {"name_contains": "海"}, {"text_contains": "无此字"}):
            self.assertFalse(m(rule, card), rule)

        cards = [{**card, "result_id": "a"}, {**card, "result_id": "b", "game": "乙"}]
        auto, ids = meeting_requirements.auto_evidence([{"kind": "dataset", "game": "甲"}, {"kind": "dataset", "game": "丙"}], cards)
        self.assertEqual(ids, {"a"})
        self.assertEqual(auto["match_counts"], [1, 0])
        self.assertEqual([e["id"] for e in auto["items"]], ["a"])
        self.assertEqual(meeting_requirements.evidence_warnings("met", [], auto), ["auto_rule_empty"])
        down = {"rules": [], "match_counts": [0], "total": 0, "items": [], "more": 0, "unavailable": True}
        self.assertEqual(meeting_requirements.evidence_warnings("met", [], down), [])   # unreadable catalog: no verdict
        many = meeting_requirements.auto_evidence(
            [{"kind": "dataset", "game": "甲"}], [{**card, "result_id": f"x{i}"} for i in range(20)])[0]
        self.assertEqual((many["total"], len(many["items"]), many["more"]), (20, meeting_requirements.AUTO_SHOWN, 4))

    def test_api_auto_evidence_follows_the_catalog(self):
        self.jobs.requirements.catalog_ttl = 0
        self._register_dataset("auto-a-v1", "自动甲")
        payload = {"items": [
            {"id": "row-auto", "group": "g", "title": "自动", "status": "met", "evidence": [],
             "auto_evidence": [{"name_contains": "自动"}]},
            {"id": "row-none", "group": "g", "title": "没选到", "status": "research", "evidence": [],
             "auto_evidence": [{"name_contains": "不存在的名字"}]},
        ]}
        code, saved = self.request("POST", "/requirements", payload, self.admin_headers)
        self.assertEqual(code, 200, saved)
        code, listed = self.request("GET", "/requirements", headers=self.admin_headers)
        by_id = {i["id"]: i for i in listed["items"]}
        auto = by_id["row-auto"]["auto_evidence"]
        self.assertEqual([e["id"] for e in auto["items"]], ["auto-a-v1"])
        self.assertTrue(auto["items"][0]["auto"])
        self.assertEqual(by_id["row-auto"]["warnings"], [])           # met with only auto evidence is fine
        self.assertEqual(by_id["row-auto"]["evidence"], [])            # pinned evidence is untouched
        self.assertEqual(by_id["row-none"]["warnings"], ["auto_rule_empty"])

        # a later edit that does not mention auto_evidence keeps the stored rules
        code, _ = self.request("POST", "/requirements", {"id": "row-auto", "group": "g", "title": "自动改", "status": "met"},
                               self.admin_headers)
        self.assertEqual(code, 200)
        code, one = self.request("GET", "/requirements/row-auto", headers=self.admin_headers)
        self.assertEqual(one["title"], "自动改")
        self.assertEqual([e["id"] for e in one["auto_evidence"]["items"]], ["auto-a-v1"])

        # rule-selected datasets count as linked
        code, unlinked = self.request("GET", "/datasets/unlinked", headers=self.admin_headers)
        self.assertNotIn("auto-a-v1", [d["result_id"] for g in unlinked["games"] for d in g["datasets"]])

        # a new dataset appears under the rule without anyone editing the row
        self._register_dataset("auto-b-v1", "自动乙")
        code, one = self.request("GET", "/requirements/row-auto", headers=self.admin_headers)
        self.assertEqual(sorted(e["id"] for e in one["auto_evidence"]["items"]), ["auto-a-v1", "auto-b-v1"])

    def test_crud_live_evidence_and_rerun_api(self):
        self._register_dataset("ds-format-v1", "格式样板集")
        seed_job = self._run_fixture_job("mv-check-seed")
        seed_jid = seed_job["id"]

        # Unauthenticated write rejected
        code, _ = self.request("POST", "/requirements", {"id": "x", "group": "g", "title": "t", "status": "met"})
        self.assertEqual(code, 401)

        # Bulk upsert
        payload = {
            "items": [
                {
                    "id": "spec-format",
                    "group": "采集规格",
                    "group_order": 2,
                    "item_order": 1,
                    "title": "存储格式",
                    "status": "met",
                    "fact": "PNG/EXR 无损",
                    "evidence": [
                        {"kind": "dataset", "id": "ds-format-v1"},
                        {"kind": "job", "id": seed_jid, "label": "质检作业"},
                    ],
                    "rerun": {"kind": "job_clone", "job_id": seed_jid, "label": "重跑质检"},
                },
                {
                    "id": "issue-mv",
                    "group": "当前问题",
                    "group_order": 1,
                    "item_order": 1,
                    "title": "d MV 真实性",
                    "status": "in_progress",
                    "fact": "像素+MV+引擎dt",
                    "evidence": [
                        {"kind": "job", "id": seed_jid},
                        {"kind": "result", "id": "missing-res-id"},
                    ],
                    "rerun": {
                        "kind": "job_spec",
                        "label": "跑规格核对",
                        "spec": {"bin": "fixture", "argv": ["-c", "print('spec-ok')"], "device_access": "none"},
                    },
                },
                {
                    "id": "verify-pc",
                    "group": "下一步能力验证",
                    "group_order": 3,
                    "item_order": 1,
                    "title": "平台 PC",
                    "status": "unsupported",
                    "fact": "不做",
                    "evidence": [],
                    "rerun": {"kind": "link", "href": "/dash/datasets", "label": "数据集"},
                },
            ]
        }
        code, saved = self.request("POST", "/requirements", payload, self.admin_headers)
        self.assertEqual(code, 200, saved)
        self.assertEqual(saved["updated"], 3)

        # List with ordering & live enrichment
        code, listed = self.request("GET", "/requirements", headers=self.admin_headers)
        self.assertEqual(code, 200, listed)
        self.assertEqual(listed["summary"], {"total": 3, "met": 1, "in_progress": 1, "research": 0, "unsupported": 1, "blocked": 0})
        self.assertEqual([g["name"] for g in listed["groups"]], ["当前问题", "采集规格", "下一步能力验证"])

        fmt = next(i for i in listed["items"] if i["id"] == "spec-format")
        ds_ev = fmt["evidence"][0]
        self.assertEqual(ds_ev["href"], "/dash/datasets#result=ds-format-v1")
        self.assertTrue(ds_ev["resolved"]["exists"])
        self.assertEqual(ds_ev["resolved"]["frames"], 2)
        self.assertEqual(ds_ev["resolved"]["tiers"], ["540p", "1080p"])
        self.assertEqual(ds_ev["resolved"]["channels"], ["彩色", "运动矢量"])
        self.assertEqual(ds_ev["resolved"]["qc_verdict"], "passed")
        job_ev = fmt["evidence"][1]
        self.assertEqual(job_ev["href"], f"/dash/jobs#job={seed_jid}")
        self.assertEqual(job_ev["resolved"]["state"], "finished")
        self.assertEqual(job_ev["resolved"]["outcome"], "succeeded")

        mv = next(i for i in listed["items"] if i["id"] == "issue-mv")
        self.assertFalse(mv["evidence"][1]["resolved"]["exists"])

        # Filter by status
        code, only_met = self.request("GET", "/requirements?status=met", headers=self.admin_headers)
        self.assertEqual(code, 200)
        self.assertEqual([i["id"] for i in only_met["items"]], ["spec-format"])

        # Trigger job_clone rerun
        code, rerun_res = self.request("POST", "/requirements/spec-format/rerun", {}, self.admin_headers)
        self.assertEqual(code, 202, rerun_res)
        new_jid = rerun_res["job_id"]
        self.assertNotEqual(new_jid, seed_jid)
        done = self._wait_job_done(new_jid)
        self.assertEqual(done["outcome"], "succeeded")

        # Trigger job_spec rerun
        code, spec_res = self.request("POST", "/requirements/issue-mv/rerun", {}, self.admin_headers)
        self.assertEqual(code, 202, spec_res)
        done2 = self._wait_job_done(spec_res["job_id"])
        self.assertEqual(done2["outcome"], "succeeded")

        # Link rerun cannot be triggered via POST
        code, err = self.request("POST", "/requirements/verify-pc/rerun", {}, self.admin_headers)
        self.assertEqual(code, 409, err)

        # GET single item includes run history & live status
        code, detail = self.request("GET", "/requirements/spec-format", headers=self.admin_headers)
        self.assertEqual(code, 200)
        self.assertEqual(detail["last_run"]["job_id"], new_jid)
        self.assertEqual(detail["last_run"]["outcome"], "succeeded")
        self.assertEqual(len(detail["runs"]), 1)

        # Replace mode removes omitted items while preserving run history for retained items
        code, rep = self.request(
            "POST",
            "/requirements",
            {
                "replace": True,
                "items": [
                    {
                        "id": "spec-format",
                        "group": "采集规格",
                        "title": "存储格式",
                        "status": "met",
                        "evidence": [{"kind": "dataset", "id": "ds-format-v1"}],
                    }
                ],
            },
            self.admin_headers,
        )
        self.assertEqual(code, 200, rep)
        self.assertEqual(rep["deleted"], 2)
        code, after = self.request("GET", "/requirements/spec-format", headers=self.admin_headers)
        self.assertEqual(after["last_run"]["job_id"], new_jid)

        # Delete item
        code, deleted = self.request("DELETE", "/requirements/spec-format", headers=self.admin_headers)
        self.assertEqual(code, 200, deleted)
        code, _ = self.request("DELETE", "/requirements/spec-format", headers=self.admin_headers)
        self.assertEqual(code, 404)

    def test_dashboard_page_renders_filters_reruns_and_deep_links(self):
        self._register_dataset("ds-ui-v1", "界面测试集")
        seed_job = self._run_fixture_job("ui-rerun-seed")

        code, body = self.request(
            "POST",
            "/requirements",
            {
                "items": [
                    {
                        "id": "spec-res",
                        "group": "采集规格",
                        "group_order": 1,
                        "item_order": 1,
                        "title": "分辨率档位",
                        "status": "met",
                        "fact": "短边 540–1080",
                        "evidence": [{"kind": "dataset", "id": "ds-ui-v1"}],
                        "rerun": {"kind": "job_clone", "job_id": seed_job["id"], "label": "重跑核验"},
                    },
                    {
                        "id": "verify-pose",
                        "group": "采集规格",
                        "group_order": 1,
                        "item_order": 2,
                        "title": "相机位姿",
                        "status": "research",
                        "evidence": [],
                        "rerun": {"kind": "link", "href": "/dash/jobs", "label": "作业页"},
                    },
                ]
            },
            self.admin_headers,
        )
        self.assertEqual(code, 200, body)

        base = f"http://{self.address[0]}:{self.address[1]}"
        with self._browser_page() as page:
            page.set_viewport_size({"width": 1280, "height": 800})
            resp = page.goto(base + "/dash/requirements")
            self.assertEqual(resp.status, 200)
            page.wait_for_selector("tr.req-row")

            # Nav highlights 要求对照 under 更多
            self.assertEqual(page.text_content(".shell-more-btn"), "要求对照")
            self.assertEqual(page.get_attribute(".shell-more-btn", "aria-current"), "page")

            # Table renders both rows with live dataset specs and zero horizontal overflow
            self.assertEqual(page.locator("tr.req-row").count(), 2)
            row_text = page.locator('tr.req-row[data-req-id="spec-res"]').inner_text()
            self.assertIn("分辨率档位", row_text)
            self.assertIn("已满足", row_text)
            self.assertIn("2帧", row_text)
            self.assertIn("540p/1080p", row_text)
            self.assertIn("QC通过", row_text)

            overflow = page.eval_on_selector("#req-board", "el => el.scrollWidth - el.clientWidth")
            self.assertEqual(overflow, 0)

            # Filter pills filter rows
            page.click('button.req-filter:has-text("已满足")')
            self.assertEqual(page.locator("tr.req-row").count(), 1)
            page.click('button.req-filter:has-text("全部")')
            self.assertEqual(page.locator("tr.req-row").count(), 2)

            # Clicking rerun without steer prompts unlock; entering steer password unlocks and submits job
            page.click('tr.req-row[data-req-id="spec-res"] button.req-run-btn')
            page.wait_for_selector("form.req-unlock input")
            page.fill("form.req-unlock input", core.STEER)
            page.click('form.req-unlock button[type="submit"]')
            page.wait_for_selector('tr.req-row[data-req-id="spec-res"] a.req-last-run')
            last_href = page.get_attribute('tr.req-row[data-req-id="spec-res"] a.req-last-run', "href")
            self.assertTrue(last_href.startswith("/dash/jobs"), last_href)
            self.assertIn("#job=", last_href)

            # Edit mode allows adding an item directly from the UI (already unlocked)
            page.click("#req-edit-toggle")
            page.click("#req-add")
            page.fill('#req-form input[name="id"]', "ui-added-1")
            page.fill('#req-form input[name="group"]', "采集规格")
            page.fill('#req-form input[name="title"]', "新增检查项")
            page.select_option('#req-form select[name="status"]', "in_progress")
            page.click("#req-save")
            page.wait_for_selector('tr.req-row[data-req-id="ui-added-1"]')

            # Clicking dataset evidence opens /dash/datasets#result=ds-ui-v1 with that row expanded
            page.click('tr.req-row[data-req-id="spec-res"] a.req-ev')
            page.wait_for_selector('tr.ds-version[data-result="ds-ui-v1"] button.ds-open[aria-expanded="true"]')


if __name__ == "__main__":
    unittest.main()
