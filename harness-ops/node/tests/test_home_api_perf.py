"""Home dashboard and agent check-in performance / equivalence regression tests."""
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import agent_duties
import dash
from node_agents import NodeAgents
from node_research import NodeResearch
from node_results import NodeResults
from node_service import Jobs
import test_core_flow_web_cli as core


class HomeApiPerfTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.tmp = Path(temporary.name)
        root = str(self.tmp / "node")
        self.jobs = Jobs(root, {"fixture": (sys.executable, root)}, data_dir=root)
        self.addCleanup(self.jobs._read_root.close)
        self.jobs.dispatch.close()
        self.jobs.dispatch.start = lambda: None
        self.jobs.center.artifacts.close()
        self.jobs.results = NodeResults(self.jobs, self.jobs.node_id)
        self.jobs.research = NodeResearch(self.jobs.results, self.jobs.node_id)
        self.jobs.agents = NodeAgents(self.jobs.data_root, self.jobs.node_id)

        board = dash.Dash.__new__(dash.Dash)
        board._pass = lambda: core.VIEW
        board._steer_pass = lambda: core.STEER
        board.job_service = self.jobs
        board.last_view, board.wake, board.monitor = 0, threading.Event(), core.NoDevices()
        board.showcase_dir = str(self.tmp / "showcase")
        board.shot_dir = str(self.tmp / "shots")
        self.board = board

        # Create 8 enabled agents: 6 checked in at t=1000, 2 never checked in.
        for i in range(8):
            name = f"agent-{i}"
            self.jobs.agents.create({"name": name})
            if i < 6:
                with patch("time.time", return_value=1000.0):
                    self.jobs.agents.record_checkin(name, 0, [])

        # Insert 300 historical done local jobs (committed at t=500, before checkin t=1000).
        q = self.jobs.dispatch.queue
        with q._transaction(write=True) as db:
            for i in range(300):
                jid = f"a{i:011x}"
                actor = f"agent-{i % 8}"
                spec = {"bin": "fixture", "argv": [], "actor_id": actor, "label": f"hist-{i}"}
                proj = {"phase": "finished", "outcome": "succeeded", "exit": 0, "lost": False,
                        "recovery_status": "not_needed"}
                db.execute(
                    """INSERT INTO jobs
                       (job_id, request_id, fingerprint, spec, resources, submitted_at, state,
                        status_revision, status_projection, status_committed_at)
                       VALUES (?, ?, ?, ?, '[]', ?, 'done', 2, ?, ?)""",
                    (jid, f"req-{jid}", f"fp-{jid}", json.dumps(spec), 400.0 + i * 0.01,
                     json.dumps(proj), 500.0),
                )
            # 1 done job with durability storage_error (committed before checkin -> MUST still emit reset_job).
            self.durability_jid = "b00000000001"
            db.execute(
                """INSERT INTO jobs
                   (job_id, request_id, fingerprint, spec, resources, submitted_at, state,
                    state_reason, status_revision, status_projection, status_committed_at)
                   VALUES (?, 'req-dur', 'fp-dur', ?, '[]', 450.0, 'done', ?, 2, ?, 500.0)""",
                (self.durability_jid,
                 json.dumps({"bin": "fixture", "argv": [], "actor_id": "agent-0", "label": "dur-err"}),
                 json.dumps({"kind": "durability", "message": "fsync failed"}),
                 json.dumps({"phase": "finished", "outcome": "succeeded", "recovery_status": "not_needed"})),
            )
            # 1 done job committed AFTER checkin (t=1200) requiring device recovery -> finished + restore_device.
            self.recovery_jid = "b00000000002"
            db.execute(
                """INSERT INTO jobs
                   (job_id, request_id, fingerprint, spec, resources, submitted_at, state,
                    status_revision, status_projection, status_committed_at)
                   VALUES (?, 'req-rec', 'fp-rec', ?, '[]', 1100.0, 'done', 2, ?, 1200.0)""",
                (self.recovery_jid,
                 json.dumps({"bin": "fixture", "argv": [], "actor_id": "agent-1", "label": "needs-rec"}),
                 json.dumps({"phase": "interrupted", "outcome": "interrupted", "recovery_status": "required"})),
            )
            # 1 done job for never-checked-in agent-6 requiring recovery -> restore_device.
            self.unbounded_rec_jid = "b00000000003"
            db.execute(
                """INSERT INTO jobs
                   (job_id, request_id, fingerprint, spec, resources, submitted_at, state,
                    status_revision, status_projection, status_committed_at)
                   VALUES (?, 'req-urec', 'fp-urec', ?, '[]', 450.0, 'done', 2, ?, 500.0)""",
                (self.unbounded_rec_jid,
                 json.dumps({"bin": "fixture", "argv": [], "actor_id": "agent-6", "label": "unbounded-rec"}),
                 json.dumps({"phase": "interrupted", "outcome": "interrupted", "recovery_status": "required"})),
            )
            # 1 blocked local job -> blocked + reset_job.
            self.blocked_jid = "b00000000004"
            db.execute(
                """INSERT INTO jobs
                   (job_id, request_id, fingerprint, spec, resources, submitted_at, state,
                    status_revision, status_projection, status_committed_at)
                   VALUES (?, 'req-blk', 'fp-blk', ?, '[]', 900.0, 'blocked', 2, ?, 950.0)""",
                (self.blocked_jid,
                 json.dumps({"bin": "fixture", "argv": [], "actor_id": "agent-2", "label": "blk"}),
                 json.dumps({"phase": "interrupted", "outcome": "unknown", "recovery_status": "required"})),
            )
            # 1 active claimed local job.
            self.active_jid = "b00000000005"
            db.execute(
                """INSERT INTO jobs
                   (job_id, request_id, fingerprint, spec, resources, submitted_at, state,
                    status_revision, status_projection, status_committed_at)
                   VALUES (?, 'req-act', 'fp-act', ?, '[]', 1250.0, 'claimed', 1, ?, 1250.0)""",
                (self.active_jid,
                 json.dumps({"bin": "fixture", "argv": [], "actor_id": "agent-3", "label": "act"}),
                 json.dumps({"phase": "running", "outcome": None, "recovery_status": "not_reported"})),
            )

        # Insert 100 historical done remote job_targets + 1 active claimed remote job_target.
        remote_node = "e" * 32
        for i in range(100):
            jid = f"c{i:011x}"
            self.jobs.center.targets.reserve({
                "id": jid, "request_id": f"rreq-{jid}", "fingerprint": "fp",
                "execution_node_id": remote_node,
                "request": {"spec": {"bin": "fixture", "argv": [], "actor_id": f"agent-{i % 8}", "label": f"rhist-{i}"}},
                "submitted_at": 400.0, "sent_at": 401.0, "stop": None, "device_selection": None,
                "observed_at": 500.0, "status_observed_at": 500.0,
                "observation": {"id": jid, "state": "finished", "outcome": "succeeded",
                                "queue": {"state": "done"}, "recovery": {"status": "not_needed"}},
            })
        self.remote_active_jid = "d00000000001"
        self.jobs.center.targets.reserve({
            "id": self.remote_active_jid, "request_id": "rreq-act", "fingerprint": "fp",
            "execution_node_id": remote_node,
            "request": {"spec": {"bin": "fixture", "argv": [], "actor_id": "agent-4", "label": "ract"}},
            "submitted_at": 1250.0, "sent_at": 1251.0, "stop": None,
            "device_selection": {"ref": f"{remote_node}/PHONE1", "serial": "PHONE1"},
            "observed_at": 1260.0, "status_observed_at": 1260.0,
            "observation": {"id": self.remote_active_jid, "state": "running", "actor_id": "agent-4",
                            "label": "ract", "queue": {"state": "claimed"}, "recovery": {"status": "not_reported"}},
        })

    def test_agents_reuses_single_snapshot_and_skips_historical_status_calls(self):
        duty_calls = []
        orig_duty_rows = self.jobs.center.duty_task_rows

        def spy_duty_rows(**kw):
            rows = orig_duty_rows(**kw)
            duty_calls.append(len(rows))
            return rows

        with patch.object(self.jobs.center, "duty_task_rows", side_effect=spy_duty_rows), \
             patch.object(self.jobs.center, "task_rows", side_effect=AssertionError("must not full-scan task_rows")), \
             patch.object(self.jobs, "status", side_effect=AssertionError("must not call jobs.status on projected rows")):
            agents = self.board._agents()

        # Single shared snapshot across all 8 enabled agents, returning only the 6 relevant rows (not 406!).
        self.assertEqual(len(duty_calls), 1, duty_calls)
        self.assertEqual(duty_calls[0], 6, duty_calls)

        by_name = {a["name"]: a for a in agents}
        self.assertIn("reset_job", by_name["agent-0"]["owes"])       # durability storage_error
        self.assertIn("restore_device", by_name["agent-1"]["owes"])  # done after checkin with recovery=required
        self.assertIn("reset_job", by_name["agent-2"]["owes"])       # blocked job
        self.assertIn("post_status", by_name["agent-3"]["owes"])     # active local job
        self.assertIn("post_status", by_name["agent-4"]["owes"])     # active remote job
        self.assertEqual(by_name["agent-5"]["owes"], [])             # only historical done jobs
        self.assertIn("restore_device", by_name["agent-6"]["owes"])  # never checked in + recovery=required
        self.assertEqual(by_name["agent-7"]["owes"], [])             # never checked in + only clean done jobs

        # Standalone duties() for agent-1 matches exact finished_since_last_checkin & restore_device:
        with patch.object(self.jobs, "status", side_effect=AssertionError("must not call jobs.status")):
            d1 = agent_duties.duties(self.jobs, "agent-1")
        self.assertEqual([j["job_id"] for j in d1["jobs"]["finished_since_last_checkin"]], [self.recovery_jid])
        self.assertEqual(d1["jobs"]["finished_since_last_checkin"][0]["outcome"], "interrupted")
        self.assertEqual([d["target"] for d in d1["duties"] if d["kind"] == "restore_device"], [self.recovery_jid])

    def test_remote_holders_and_tasks_do_not_full_scan_done_rows(self):
        from types import SimpleNamespace
        remote_node = "e" * 32
        ready_dir = [{"node_id": remote_node, "name": "remote-e", "connection": {"status": "ready"}}]
        with patch.object(self.jobs, "directory", SimpleNamespace(list=lambda: ready_dir), create=True), \
             patch.object(self.jobs.center.targets, "rows", side_effect=AssertionError("must use active_rows")), \
             patch.object(self.jobs.center, "task_rows", side_effect=AssertionError("must use active_task_rows")):
            held = self.board._remote_holders()
            tasks = self.board._tasks()
        self.assertIn(f"{remote_node}/PHONE1", held)
        self.assertEqual(held[f"{remote_node}/PHONE1"]["job_id"], self.remote_active_jid)
        self.assertIsInstance(tasks, list)


if __name__ == "__main__":
    unittest.main()
