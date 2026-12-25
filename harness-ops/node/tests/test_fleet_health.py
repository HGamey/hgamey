"""Tests for multi-phone FleetState history, GET /fleet/health alerts,
per-node remote artifact sync concurrency cap, and gray-layer zlib/HTTPException resilience."""
import http.client
from http.server import ThreadingHTTPServer
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import zlib

import test_core_flow_web_cli as core  # puts harness-ops/node on sys.path

import fleet_health
import gray_layers
from http_server_fixture import start_http_server
import job_artifacts
from node_fleet import FleetState
from node_service import Jobs, make_handler


class MultiPhoneFleetAndHealthTests(unittest.TestCase):
    def test_fleet_state_records_history_for_all_phones(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = FleetState(tmp, tmp, os.path.join(tmp, "shots"))
            try:
                fleet = {
                    "devices": [
                        {"serial": "REDMAGIC-1", "online": True, "battery": {"level_pct": 88, "temp_c": 34.0}, "thermal": {"soc_max_c": 42.0}},
                        {"serial": "ONEPLUS-2", "online": True, "battery": {"level_pct": 62, "temp_c": 36.5}, "thermal": {"soc_max_c": 40.0}},
                        {"serial": "HM71-3", "online": False, "battery": {}, "thermal": {}},
                    ],
                    "lock": {},
                }
                state._record(fleet)
                all_hist = state.device_history()
                self.assertEqual(set(all_hist.keys()), {"REDMAGIC-1", "ONEPLUS-2", "HM71-3"})
                self.assertEqual(all_hist["REDMAGIC-1"][0]["bat"], 88)
                self.assertEqual(all_hist["ONEPLUS-2"][0]["bat"], 62)
                self.assertFalse(all_hist["HM71-3"][0]["online"])
                self.assertEqual(len(state.device_history("ONEPLUS-2")), 1)
                self.assertEqual(state._history[0]["bat"], 88)
                self.assertIn("ONEPLUS-2", state._history[0]["devices"])
            finally:
                state.close()

    def test_fleet_health_detects_disconnected_node_missing_device_low_battery_and_overheat(self):
        now = 1_800_000_000.0
        local_fleet = {
            "devices": [
                {"serial": "REDMAGIC", "online": True, "battery": {"level_pct": 18, "temp_c": 44.5, "charging": False}},
                {"serial": "ONEPLUS", "online": True, "battery": {"level_pct": 80, "temp_c": 35.0, "charging": True}},
            ],
            "last_seen": {
                "REDMAGIC": now - 10,
                "ONEPLUS": now - 10,
            },
        }
        remote_nodes = [
            {
                "name": "cheng-hp-880g9",
                "node_id": "9203807c15c247d7a726dea55c61c8a3",
                "connection": {"status": "ready"},
                "snapshot": {
                    "at": now - 5,
                    "fleet": {
                        "devices": [
                            {"serial": "hdc:HM71", "online": True, "battery": {"level_pct": 91, "temp_c": 32.0}},
                        ],
                        "last_seen": {
                            "hdc:HM71": now - 5,
                            "HM43-USB": now - 4000,
                        },
                    },
                },
            },
            {
                "name": "offline-lab",
                "node_id": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
                "connection": {"status": "disconnected", "last_seen_at": now - 600},
                "snapshot": {"at": now - 600, "fleet": {"devices": []}},
            },
        ]
        report = fleet_health.evaluate(
            local_node_id="localnode00000000000000000000000",
            local_node_name="center",
            local_fleet=local_fleet,
            remote_nodes=remote_nodes,
            now=now,
        )
        self.assertFalse(report["ok"])
        codes = {(a["kind"], a.get("node_name"), a.get("serial")) for a in report["alerts"]}
        self.assertIn(("low_battery", "center", "REDMAGIC"), codes)
        self.assertIn(("high_temperature", "center", "REDMAGIC"), codes)
        self.assertIn(("device_offline", "cheng-hp-880g9", "HM43-USB"), codes)
        self.assertIn(("node_disconnected", "offline-lab", None), codes)

    def test_fleet_health_http_endpoint(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = str(Path(tmp) / "node")
            jobs = Jobs(root, {"fixture": (sys.executable, root)}, data_dir=root)
            self.addCleanup(jobs.dispatch.close)
            self.addCleanup(jobs._read_root.close)
            jobs.leases.snapshot = lambda **kw: {"status": "clear", "error": None}
            server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(core.NoDevices(), jobs, core.ADMIN))
            thread = start_http_server(server)
            self.addCleanup(lambda: (server.shutdown(), server.server_close(), thread.join(5)))
            conn = http.client.HTTPConnection(*server.server_address, timeout=10)
            try:
                conn.request("GET", "/fleet/health", headers={"Authorization": f"Bearer {core.ADMIN}"})
                resp = conn.getresponse()
                body = json.loads(resp.read())
            finally:
                conn.close()
            self.assertEqual(resp.status, 200, body)
            self.assertEqual(body["schema_version"], 1)
            self.assertIn("alerts", body)
            self.assertIn("nodes", body)


class RemoteSyncAndGrayLayerResilienceTests(unittest.TestCase):
    def test_per_node_artifact_sync_concurrency_cap_serializes_same_node(self):
        self.assertEqual(job_artifacts.CHUNK_WORKERS, 2)
        self.assertEqual(job_artifacts.MAX_CONCURRENT_PER_NODE, 1)

        with tempfile.TemporaryDirectory() as tmp:
            root = str(Path(tmp) / "node")
            jobs = Jobs(root, {"fixture": (sys.executable, root)}, data_dir=root)
            self.addCleanup(jobs.dispatch.close)
            self.addCleanup(jobs._read_root.close)

            active_by_node = {}
            max_by_node = {}
            lock = threading.Lock()
            done_events = []

            node_map = {f"aaaa0000000{idx}": "node-shanghai" for idx in range(3)}
            node_map["bbbb00000001"] = "node-other"

            def fake_sync(jid):
                nid = node_map[jid]
                with lock:
                    active_by_node[nid] = active_by_node.get(nid, 0) + 1
                    max_by_node[nid] = max(max_by_node.get(nid, 0), active_by_node[nid])
                time.sleep(0.15)
                with lock:
                    active_by_node[nid] -= 1
                done_events.append(jid)

            arts = jobs.center.artifacts
            with patch.object(arts, "collect", side_effect=fake_sync):
                for jid, nid in node_map.items():
                    arts.observed({
                        "id": jid,
                        "execution_node_id": nid,
                        "observation": {"state": "finished", "outcome": "succeeded", "queue": {"state": "done"}},
                        "artifacts_sync": {"status": "pending"},
                    })
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline and len(done_events) < len(node_map):
                    time.sleep(0.02)
            self.assertEqual(len(done_events), len(node_map))
            self.assertEqual(max_by_node.get("node-shanghai"), 1)
            self.assertEqual(max_by_node.get("node-other"), 1)

    def test_gray_layer_zlib_decode_http_exception_and_progress_file(self):
        raw = b"\x7fELF" + b"A" * 8192
        comp = zlib.compress(raw, level=1)
        out = gray_layers._decode_gray_chunk(
            {"body": comp, "headers": {"X-HG-Compressed": "zlib", "X-HG-Raw-Length": str(len(raw))}},
            len(raw),
        )
        self.assertEqual(out, raw)

        # HTTPException during download is cleanly converted to ValueError and progress file is written.
        with tempfile.TemporaryDirectory() as tmp:
            root = str(Path(tmp) / "worker")
            jobs = Jobs(root, {"fixture": (sys.executable, root)}, data_dir=root)
            self.addCleanup(jobs.dispatch.close)
            self.addCleanup(jobs._read_root.close)
            jobs.connection = {"url": "http://127.0.0.1:1", "token": "t", "center_id": "a" * 32}
            jid = "bbbb00000001"
            os.makedirs(jobs.path(jid), exist_ok=True)
            with patch.object(gray_layers, "_exchange_with_retry",
                              side_effect=http.client.RemoteDisconnected("remote closed mid-download")):
                with self.assertRaises(ValueError) as ctx:
                    gray_layers._fetch_blob_from_center(jobs, jid, "0" * 64, len(raw), layer_id="gles-test")
            self.assertIn("failed", str(ctx.exception).lower())
            prog = json.loads(Path(jobs.path(jid, "prepare-progress.json")).read_text(encoding="utf-8"))
            self.assertEqual(prog["stage"], "gray_layer_download")
            self.assertEqual(prog["layer_id"], "gles-test")
            self.assertEqual(prog["total_bytes"], len(raw))


if __name__ == "__main__":
    unittest.main()
