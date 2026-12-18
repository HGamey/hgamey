"""Tests for registered Vulkan gray-layer versions: registry API, auth, audit,
job default/explicit selection, @layer substitution, idempotent replay,
pf-node CLI, multi-node center->worker distribution, and /dash/games + /dash/jobs UI."""
import base64
import hashlib
import http.client
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

import test_core_flow_web_cli as core  # puts harness-ops/node on sys.path
import test_execution_node_role as role
import dash
import gray_layers
from http_server_fixture import start_http_server
from node_service import Jobs, make_handler, readonly_token


def make_elf(tag: bytes, size: int = 4096) -> bytes:
    header = b"\x7fELF\x02\x01\x01\x00" + tag
    if len(header) >= size:
        return header[:size]
    pad = (tag + b"\x00") * ((size - len(header)) // (len(tag) + 1) + 1)
    return header + pad[: size - len(header)]


FAKE_PF = r"""
import hashlib, json, os, pathlib, sys
args = sys.argv[1:]
if args[:1] == ["lease"]:
    print(json.dumps({"schema_version": 1, "status": "clear", "entries": []}))
    sys.exit(0)
so = os.environ.get("PF_GRAY_LAYER_SO")
so_sha = hashlib.sha256(pathlib.Path(so).read_bytes()).hexdigest() if so and os.path.isfile(so) else None
out_dir = pathlib.Path(os.environ["PF_JOB_OUT"])
(out_dir / "observed.json").write_text(json.dumps({
    "argv": args,
    "pf_gray_layer_so": so,
    "pf_gles_layer_so": os.environ.get("PF_GLES_LAYER_SO"),
    "pf_gray_layer_api": os.environ.get("PF_GRAY_LAYER_API"),
    "pf_gray_layer_id": os.environ.get("PF_GRAY_LAYER_ID"),
    "pf_gray_layer_commit": os.environ.get("PF_GRAY_LAYER_COMMIT"),
    "pf_gray_layer_sha256": os.environ.get("PF_GRAY_LAYER_SHA256"),
    "so_sha256": so_sha,
}), encoding="utf-8")
print("ok")
"""


class GrayLayerLocalTests(unittest.TestCase):
    cli = core.CoreFlowTests.cli
    _browser_page = core.CoreFlowTests._browser_page

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.tmp = Path(temporary.name)
        root = str(self.tmp / "node")
        os.makedirs(root, exist_ok=True)
        pf = self.tmp / "fake-pf"
        pf.write_text("#!" + sys.executable + "\n" + FAKE_PF, encoding="utf-8")
        pf.chmod(0o755)
        self.jobs = Jobs(root, {"phonefarm": (str(pf), root)}, data_dir=root)
        self.addCleanup(self.jobs.dispatch.close)
        self.addCleanup(self.jobs._read_root.close)
        self.jobs.leases.snapshot = lambda **kw: {"status": "clear", "entries": [], "error": None}
        board = dash.Dash.__new__(dash.Dash)
        board._pass = lambda: core.VIEW
        board._steer_pass = lambda: core.STEER
        board.job_service = self.jobs
        board.last_view, board.wake, board.monitor = 0, threading.Event(), core.NoDevices()
        board.showcase_dir = str(self.tmp / "showcase")
        self.board = board
        server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(core.NoDevices(), self.jobs, core.ADMIN, board))
        thread = start_http_server(server)

        def stop():
            server.shutdown()
            server.server_close()
            thread.join(5)

        self.addCleanup(stop)
        self.address = server.server_address
        self.url = f"http://{self.address[0]}:{self.address[1]}"
        self.node_id = self.jobs.node_id
        self.admin_headers = {
            "Authorization": f"Bearer {core.ADMIN}",
            "X-Expected-Node-ID": self.node_id,
        }
        self.view_cookie = f"{dash.COOKIE}={board._cookie_val(core.VIEW)}"
        self.steer_cookie = f"{dash.STEER_COOKIE}={board._cookie_val(core.STEER, b'hgamey-steer-v1')}"

    def request_raw(self, method, path, body=b"", headers=None):
        conn = http.client.HTTPConnection(*self.address, timeout=60)
        try:
            conn.request(method, path, body=body, headers=headers or {})
            resp = conn.getresponse()
            raw = resp.read()
            return resp.status, dict(resp.getheaders()), raw
        finally:
            conn.close()

    def request_json(self, method, path, body=None, headers=None):
        hdrs = dict(headers or {})
        raw_body = b""
        if body is not None:
            raw_body = json.dumps(body).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/json")
        status, _, raw = self.request_raw(method, path, raw_body, hdrs)
        return status, json.loads(raw) if raw else None

    def register_binary(self, data: bytes, meta: dict, headers=None):
        meta_b64 = base64.b64encode(json.dumps(meta, ensure_ascii=False).encode("utf-8")).decode("ascii")
        hdrs = {
            **(self.admin_headers if headers is None else headers),
            "Content-Type": "application/octet-stream",
            "X-Gray-Layer-Meta-B64": meta_b64,
        }
        status, _, raw = self.request_raw("POST", "/gray-layers", data, hdrs)
        return status, json.loads(raw)

    def submit_and_wait(self, spec, request_id=None, headers=None, body=b""):
        hdrs = {
            **(self.admin_headers if headers is None else headers),
            "X-Job": json.dumps(spec),
        }
        if request_id:
            hdrs["X-Request-ID"] = request_id
        status, _, raw = self.request_raw("POST", "/jobs", body, hdrs)
        data = json.loads(raw)
        if status != 200:
            return status, data, None
        jid = data["id"]
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            st_code, st = self.request_json("GET", f"/jobs/{jid}", headers=self.admin_headers)
            self.assertEqual(st_code, 200)
            if st.get("state") == "finished" and (st.get("queue") or {}).get("state") == "done":
                obs_path = Path(self.jobs.dir) / jid / "out" / "observed.json"
                obs = json.loads(obs_path.read_text(encoding="utf-8")) if obs_path.is_file() else None
                return status, st, obs
            time.sleep(0.05)
        self.fail(f"job {jid} did not finish in time")

    def test_registry_crud_auth_audit_and_download(self):
        so_a = make_elf(b"layer-1111aaaa", 8192)
        sha_a = hashlib.sha256(so_a).hexdigest()

        # Non-ELF rejected
        code, err = self.register_binary(b"not-an-elf-binary", {"source_commit": "1111aaaa"})
        self.assertEqual(code, 400)
        self.assertEqual(err["code"], "invalid_binary")

        # Register via binary upload with Chinese note & evidence jobs
        code, res = self.register_binary(so_a, {
            "source_commit": "1111aaaa",
            "note": "默认生产层，回归通过",
            "evidence_jobs": ["111111111111", "222222222222"],
            "set_default": True,
        })
        self.assertEqual(code, 201, res)
        self.assertTrue(res["created"])
        layer = res["layer"]
        self.assertEqual(layer["layer_id"], "1111aaaa")
        self.assertEqual(layer["source_commit"], "1111aaaa")
        self.assertEqual(layer["sha256"], sha_a)
        self.assertEqual(layer["size_bytes"], len(so_a))
        self.assertEqual(layer["evidence_jobs"], ["111111111111", "222222222222"])
        self.assertTrue(layer["is_default"])
        self.assertTrue(layer["blob_present"])

        # Identical re-registration is idempotent (200)
        code, res2 = self.register_binary(so_a, {
            "source_commit": "1111aaaa",
            "note": "默认生产层，回归通过",
            "evidence_jobs": ["111111111111", "222222222222"],
        })
        self.assertEqual(code, 200)
        self.assertFalse(res2["created"])

        # Conflicting content for same layer_id -> 409
        code, err = self.register_binary(make_elf(b"other-bytes", 8192), {"source_commit": "1111aaaa"})
        self.assertEqual(code, 409)
        self.assertEqual(err["code"], "layer_conflict")

        # Register second version via JSON base64 (not default)
        so_b = make_elf(b"layer-2222bbbb", 6000)
        sha_b = hashlib.sha256(so_b).hexdigest()
        code, res_b = self.request_json("POST", "/gray-layers", {
            "source_commit": "2222bbbb",
            "note": "候选版本，待回归",
            "evidence_jobs": ["333333333333"],
            "so_base64": base64.b64encode(so_b).decode("ascii"),
        }, headers=self.admin_headers)
        self.assertEqual(code, 201, res_b)
        self.assertFalse(res_b["layer"]["is_default"])
        self.assertEqual(res_b["layer"]["sha256"], sha_b)

        # Download binary and verify exact bytes
        code, _, dl_bytes = self.request_raw("GET", "/gray-layers/2222bbbb/download", headers=self.admin_headers)
        self.assertEqual(code, 200)
        self.assertEqual(dl_bytes, so_b)

        # Agent token can read and register (recording actor), but cannot set_default (403 admin_required)
        self.jobs.agents.create({"name": "tester-agent", "note": "test"})
        agent_tok = self.jobs.agents.issue_token("tester-agent")["token"]
        agent_headers = {
            "Authorization": f"Bearer {agent_tok}",
            "X-Expected-Node-ID": self.node_id,
        }
        code, listed = self.request_json("GET", "/gray-layers", headers=agent_headers)
        self.assertEqual(code, 200)
        self.assertEqual(listed["default_layer_id"], "1111aaaa")
        self.assertEqual(len(listed["items"]), 2)

        # Agent register succeeds and records actor=agent:<name> without changing default
        so_agent = make_elf(b"agent-reg", 4096)
        code, reg_agent = self.register_binary(
            so_agent,
            {"source_commit": "deadbeef", "note": "agent 登记测试", "evidence_jobs": ["eeeeeeeeeeee"]},
            headers=agent_headers,
        )
        self.assertEqual(code, 201, reg_agent)
        self.assertTrue(reg_agent["created"])
        self.assertEqual(reg_agent["layer"]["layer_id"], "deadbeef")
        self.assertEqual(reg_agent["layer"]["registered_by"], "agent:tester-agent")
        self.assertFalse(reg_agent["layer"]["is_default"])

        # An agent named "admin" (allowed by node_agents) must still be distinguishable
        # from the system admin identity in both registered_by and audit.actor, and still
        # cannot set_default.
        self.jobs.agents.create({"name": "admin", "note": "shadow-name-test"})
        shadow_tok = self.jobs.agents.issue_token("admin")["token"]
        shadow_headers = {
            "Authorization": f"Bearer {shadow_tok}",
            "X-Expected-Node-ID": self.node_id,
        }
        code, reg_shadow = self.register_binary(
            make_elf(b"agent-named-admin", 4096),
            {"source_commit": "9999eeee", "note": "同名 agent 区分来源"},
            headers=shadow_headers,
        )
        self.assertEqual(code, 201, reg_shadow)
        self.assertEqual(reg_shadow["layer"]["registered_by"], "agent:admin")
        code, err = self.request_json("POST", "/gray-layers/default", {"layer_id": "9999eeee"}, headers=shadow_headers)
        self.assertEqual(code, 403, err)
        self.assertEqual(err["code"], "admin_required")

        # Agent register with set_default=True is refused (403 admin_required) and does not register
        code, err = self.register_binary(
            make_elf(b"agent-try-default", 4096),
            {"source_commit": "cafebabe", "set_default": True},
            headers=agent_headers,
        )
        self.assertEqual(code, 403, err)
        self.assertEqual(err["code"], "admin_required")
        code, _ = self.request_json("GET", "/gray-layers/cafebabe", headers=self.admin_headers)
        self.assertEqual(code, 404)

        # Agent cannot call POST /gray-layers/default (set or clear)
        code, err = self.request_json("POST", "/gray-layers/default", {"layer_id": "2222bbbb"}, headers=agent_headers)
        self.assertEqual(code, 403)
        self.assertEqual(err["code"], "admin_required")
        code, err = self.request_json("POST", "/gray-layers/default", {"layer_id": None}, headers=agent_headers)
        self.assertEqual(code, 403)
        self.assertEqual(err["code"], "admin_required")

        # Agent register via JSON (so_base64) also succeeds and records actor; set_default=True is refused
        so_agent_json = make_elf(b"agent-json-reg", 4096)
        code, reg_json = self.request_json("POST", "/gray-layers", {
            "source_commit": "0123abcd",
            "note": "agent json 登记",
            "so_base64": base64.b64encode(so_agent_json).decode("ascii"),
        }, headers=agent_headers)
        self.assertEqual(code, 201, reg_json)
        self.assertEqual(reg_json["layer"]["registered_by"], "agent:tester-agent")
        self.assertFalse(reg_json["layer"]["is_default"])

        code, err = self.request_json("POST", "/gray-layers", {
            "source_commit": "abcd0123",
            "set_default": True,
            "so_base64": base64.b64encode(make_elf(b"agent-json-default", 4096)).decode("ascii"),
        }, headers=agent_headers)
        self.assertEqual(code, 403, err)
        self.assertEqual(err["code"], "admin_required")

        # Read-only token still cannot register
        ro_headers = {
            "Authorization": f"Bearer {readonly_token(core.ADMIN)}",
            "X-Expected-Node-ID": self.node_id,
        }
        code, _ = self.register_binary(make_elf(b"ro-try", 4096), {"source_commit": "feedface"}, headers=ro_headers)
        self.assertEqual(code, 401)

        # Admin switches default to 2222bbbb, then clears default back to fallback
        code, sw = self.request_json("POST", "/gray-layers/default", {"layer_id": "2222bbbb", "note": "回归通过"}, headers=self.admin_headers)
        self.assertEqual(code, 200)
        self.assertEqual(sw["previous_layer_id"], "1111aaaa")
        self.assertEqual(sw["default_layer_id"], "2222bbbb")

        code, clr = self.request_json("POST", "/gray-layers/default", {"layer_id": None, "note": "临时回退"}, headers=self.admin_headers)
        self.assertEqual(code, 200)
        self.assertEqual(clr["action"], "clear_default")
        self.assertIsNone(clr["default_layer_id"])

        code, final_list = self.request_json("GET", "/gray-layers", headers=self.admin_headers)
        self.assertEqual(code, 200)
        self.assertIsNone(final_list["default_layer_id"])
        actions = [(a["action"], a["actor"]) for a in final_list["audit"]]
        self.assertEqual(
            actions[:7],
            [
                ("clear_default", "admin"),
                ("set_default", "admin"),
                ("register", "agent:tester-agent"),
                ("register", "agent:admin"),
                ("register", "agent:tester-agent"),
                ("register", "admin"),
                ("set_default", "admin"),
            ],
        )

    def test_job_fallback_default_explicit_placeholder_and_idempotency(self):
        # 1. No default configured -> gray-layer job falls back (no PF_GRAY_LAYER_SO, no gray_layer field)
        code, st0, obs0 = self.submit_and_wait({"bin": "phonefarm", "argv": ["gray-layer", "probe", "com.example.game"]})
        self.assertEqual(code, 200, st0)
        self.assertNotIn("gray_layer", st0)
        self.assertIsNone(obs0["pf_gray_layer_so"])

        # Register two versions; set v1 as default
        so1 = make_elf(b"prod-v1-1111aaaa", 10240)
        sha1 = hashlib.sha256(so1).hexdigest()
        so2 = make_elf(b"next-v2-2222bbbb", 12288)
        sha2 = hashlib.sha256(so2).hexdigest()
        self.assertEqual(self.register_binary(so1, {"source_commit": "1111aaaa", "set_default": True})[0], 201)
        self.assertEqual(self.register_binary(so2, {"source_commit": "2222bbbb"})[0], 201)

        # 2. Default version auto-selected for gray-layer probe
        code, st1, obs1 = self.submit_and_wait(
            {"bin": "phonefarm", "argv": ["gray-layer", "probe", "com.example.game"]},
            request_id="req-default-idem-1",
        )
        self.assertEqual(code, 200, st1)
        self.assertEqual(st1["gray_layer"]["layer_id"], "1111aaaa")
        self.assertEqual(st1["gray_layer"]["source_commit"], "1111aaaa")
        self.assertEqual(st1["gray_layer"]["sha256"], sha1)
        self.assertEqual(st1["gray_layer"]["selection"], "default")
        self.assertEqual(obs1["so_sha256"], sha1)
        self.assertEqual(obs1["pf_gray_layer_id"], "1111aaaa")
        self.assertIn("/in/.gray-layer/libVkLayer_refknobs.so", obs1["pf_gray_layer_so"])

        # 3. Read-only gray-layer status does NOT attach gray_layer
        code, st_status, obs_status = self.submit_and_wait({"bin": "phonefarm", "argv": ["gray-layer", "status"]})
        self.assertEqual(code, 200, st_status)
        self.assertNotIn("gray_layer", st_status)
        self.assertIsNone(obs_status["pf_gray_layer_so"])

        # 4. Explicit --so path is respected without forcing default gray_layer
        code, st_custom, obs_custom = self.submit_and_wait({
            "bin": "phonefarm",
            "argv": ["gray-layer", "probe", "--so", "/custom/local.so", "com.example.game"],
        })
        self.assertEqual(code, 200, st_custom)
        self.assertNotIn("gray_layer", st_custom)
        self.assertIsNone(obs_custom["pf_gray_layer_so"])

        # 5. Explicit spec["gray_layer"] overrides default + @layer placeholder resolves to materialized path
        code, st2, obs2 = self.submit_and_wait({
            "bin": "phonefarm",
            "argv": ["gray-layer", "probe", "--so", "@layer", "com.example.game"],
            "gray_layer": "2222bbbb",
        })
        self.assertEqual(code, 200, st2)
        self.assertEqual(st2["gray_layer"]["layer_id"], "2222bbbb")
        self.assertEqual(st2["gray_layer"]["sha256"], sha2)
        self.assertEqual(st2["gray_layer"]["selection"], "explicit")
        self.assertEqual(obs2["so_sha256"], sha2)
        self.assertEqual(obs2["argv"][obs2["argv"].index("--so") + 1], obs2["pf_gray_layer_so"])

        # 6. Conflicting explicit gray_layer + custom --so rejected with 400
        code, err_conflict, _ = self.submit_and_wait({
            "bin": "phonefarm",
            "argv": ["gray-layer", "probe", "--so", "/other/layer.so", "com.example.game"],
            "gray_layer": "2222bbbb",
        })
        self.assertEqual(code, 400, err_conflict)

        # 7. Switch default to 2222bbbb, then replay req-default-idem-1 -> idempotent return of original job!
        self.assertEqual(self.request_json("POST", "/gray-layers/default", {"layer_id": "2222bbbb"}, headers=self.admin_headers)[0], 200)
        code, st1_replay, _ = self.submit_and_wait(
            {"bin": "phonefarm", "argv": ["gray-layer", "probe", "com.example.game"]},
            request_id="req-default-idem-1",
        )
        self.assertEqual(code, 200, st1_replay)
        self.assertEqual(st1_replay["id"], st1["id"])
        self.assertEqual(st1_replay["gray_layer"]["layer_id"], "1111aaaa")

    def test_pf_node_cli_gray_layers_and_job_flag(self):
        so_path = self.tmp / "libVkLayer_refknobs.so"
        so_data = make_elf(b"cli-layer-1111aaaa", 8192)
        so_path.write_bytes(so_data)
        token_file = self.tmp / "admin.token"
        token_file.write_text(core.ADMIN, encoding="utf-8")
        token_file.chmod(0o600)
        pf_node = str(core.NODE / "pf-node")
        base_cmd = [sys.executable, pf_node, "--url", self.url, "--node-id", self.node_id, "--token-file", str(token_file)]

        reg = subprocess.run(
            base_cmd + ["gray-layers", "register", str(so_path), "--commit", "1111aaaa",
                        "--note", "CLI 登记", "--evidence", "1234567890ab", "--default"],
            capture_output=True, text=True, check=True,
        )
        reg_json = json.loads(reg.stdout)
        self.assertTrue(reg_json["created"])
        self.assertTrue(reg_json["layer"]["is_default"])

        listed = subprocess.run(base_cmd + ["gray-layers", "list"], capture_output=True, text=True, check=True)
        self.assertEqual(json.loads(listed.stdout)["default_layer_id"], "1111aaaa")

        submit = subprocess.run(
            base_cmd + ["--detach", "--gray-layer", "1111aaaa", "phonefarm", "gray-layer", "probe", "com.example.game"],
            capture_output=True, text=True, check=True,
        )
        jid = submit.stdout.strip()
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            _, st = self.request_json("GET", f"/jobs/{jid}", headers=self.admin_headers)
            if st["state"] == "finished":
                self.assertEqual(st["gray_layer"]["layer_id"], "1111aaaa")
                self.assertEqual(st["gray_layer"]["selection"], "explicit")
                break
            time.sleep(0.05)
        else:
            self.fail("CLI submitted job did not finish")

    def test_multi_api_vulkan_and_gles_coexistence_and_isolation(self):
        so_vk = make_elf(b"vk-default-1111aaaa", 8192)
        sha_vk = hashlib.sha256(so_vk).hexdigest()
        so_gles = make_elf(b"gles-default-3333cccc", 10240)
        sha_gles = hashlib.sha256(so_gles).hexdigest()

        # 1. Register Vulkan default only
        code, reg_vk = self.register_binary(so_vk, {
            "source_commit": "1111aaaa",
            "api": "vulkan",
            "set_default": True,
        })
        self.assertEqual(code, 201, reg_vk)
        self.assertEqual(reg_vk["layer"]["api"], "vulkan")
        self.assertTrue(reg_vk["layer"]["is_default"])

        # 2. With NO GLES default configured (even if host env sets PF_GRAY_LAYER_SO
        # to a Vulkan library), --api gles and --api egl must NOT inherit PF_GRAY_LAYER_SO!
        host_vk_so = self.tmp / "host_vulkan_layer.so"
        host_vk_so.write_bytes(make_elf(b"host-vulkan-env-so", 4096))
        orig_pf_env = self.jobs.pf_env
        self.jobs.pf_env = {**os.environ, "PF_GRAY_LAYER_SO": str(host_vk_so)}
        try:
            for api_flag in ("gles", "egl"):
                code, st_gles_fb, obs_gles_fb = self.submit_and_wait({
                    "bin": "phonefarm",
                    "argv": ["gray-layer", "probe", "com.example.gles", "--api", api_flag],
                })
                self.assertEqual(code, 200, st_gles_fb)
                self.assertNotIn("gray_layer", st_gles_fb)
                self.assertIsNone(obs_gles_fb["pf_gray_layer_so"])
                self.assertIsNone(obs_gles_fb["pf_gles_layer_so"])
        finally:
            self.jobs.pf_env = orig_pf_env

        # 3. Register GLES layer via agent token (without touching Vulkan default)
        self.jobs.agents.create({"name": "neon-gles", "note": "gles line"})
        gles_tok = self.jobs.agents.issue_token("neon-gles")["token"]
        gles_headers = {"Authorization": f"Bearer {gles_tok}", "X-Expected-Node-ID": self.node_id}
        code, reg_gles = self.register_binary(so_gles, {
            "source_commit": "3333cccc",
            "layer_id": "gles-3333cccc",
            "api": "gles",
            "note": "GLES 4-tier native replay",
            "evidence_jobs": ["1234567890ef"],
        }, headers=gles_headers)
        self.assertEqual(code, 201, reg_gles)
        self.assertEqual(reg_gles["layer"]["api"], "gles")
        self.assertEqual(reg_gles["layer"]["filename"], "libGLES_layer_refknobs.so")
        self.assertEqual(reg_gles["layer"]["registered_by"], "agent:neon-gles")
        self.assertFalse(reg_gles["layer"]["is_default"])

        # 4. Admin sets GLES default; Vulkan default remains 1111aaaa
        code, bad_api = self.request_json("POST", "/gray-layers/default", {
            "layer_id": "gles-3333cccc", "api": "vulkan",
        }, headers=self.admin_headers)
        self.assertEqual(code, 400, bad_api)
        self.assertEqual(bad_api["code"], "api_mismatch")

        code, set_gles = self.request_json("POST", "/gray-layers/default", {
            "layer_id": "gles-3333cccc", "note": "启用 GLES 默认",
        }, headers=self.admin_headers)
        self.assertEqual(code, 200, set_gles)
        self.assertEqual(set_gles["api"], "gles")
        self.assertEqual(set_gles["default_layer_ids"], {"vulkan": "1111aaaa", "gles": "gles-3333cccc"})

        # GET /gray-layers?api=gles filters cleanly and reports phonefarm's gles_build fallback path
        code, listed_gles = self.request_json("GET", "/gray-layers?api=gles", headers=self.admin_headers)
        self.assertEqual(code, 200)
        self.assertEqual([i["layer_id"] for i in listed_gles["items"]], ["gles-3333cccc"])
        self.assertEqual(listed_gles["default_layer_id"], "gles-3333cccc")
        self.assertEqual(listed_gles["default_layer_ids"], {"vulkan": "1111aaaa", "gles": "gles-3333cccc"})
        self.assertEqual(listed_gles["fallback"], "knobs/gray/gles_build/out/libGLES_layer_refknobs.so")
        self.assertEqual(listed_gles["fallbacks"]["gles"], "knobs/gray/gles_build/out/libGLES_layer_refknobs.so")

        # 5. Default job resolution selects per-API default; Vulkan frozen spec keeps the
        # legacy 6-key shape (omitting "api") so pre-upgrade retries & older workers work seamlessly.
        legacy_vk_keys = {"layer_id", "source_commit", "sha256", "size_bytes", "filename", "selection"}
        code, st_vk, obs_vk = self.submit_and_wait({
            "bin": "phonefarm",
            "argv": ["gray-layer", "probe", "com.example.vk"],
        }, request_id="req-vk-default-compat")
        self.assertEqual(code, 200, st_vk)
        self.assertEqual(st_vk["gray_layer"]["layer_id"], "1111aaaa")
        self.assertEqual(set(st_vk["gray_layer"].keys()), legacy_vk_keys)
        self.assertEqual(obs_vk["pf_gray_layer_api"], "vulkan")
        self.assertEqual(obs_vk["so_sha256"], sha_vk)
        self.assertIsNone(obs_vk["pf_gles_layer_so"])

        # Idempotent retry of both default and explicit Vulkan jobs matches the 6-key fingerprint (200, not 409)
        code, st_vk_retry, _ = self.submit_and_wait({
            "bin": "phonefarm",
            "argv": ["gray-layer", "probe", "com.example.vk"],
        }, request_id="req-vk-default-compat")
        self.assertEqual(code, 200, st_vk_retry)
        self.assertEqual(st_vk_retry["id"], st_vk["id"])

        code, st_vk_exp, _ = self.submit_and_wait({
            "bin": "phonefarm",
            "argv": ["gray-layer", "probe", "com.example.vk"],
            "gray_layer": "1111aaaa",
        }, request_id="req-vk-explicit-compat")
        self.assertEqual(code, 200, st_vk_exp)
        self.assertEqual(set(st_vk_exp["gray_layer"].keys()), legacy_vk_keys)
        code, st_vk_exp_retry, _ = self.submit_and_wait({
            "bin": "phonefarm",
            "argv": ["gray-layer", "probe", "com.example.vk"],
            "gray_layer": "1111aaaa",
        }, request_id="req-vk-explicit-compat")
        self.assertEqual(code, 200, st_vk_exp_retry)
        self.assertEqual(st_vk_exp_retry["id"], st_vk_exp["id"])

        # GLES default works with --api gles, --api egl, and --api opengles (matching phonefarm LayerApi::parse)
        for alias in ("gles", "egl", "opengles"):
            code, st_gles, obs_gles = self.submit_and_wait({
                "bin": "phonefarm",
                "argv": ["gray-layer", "probe", "com.example.gles", "--api", alias],
            })
            self.assertEqual(code, 200, (alias, st_gles))
            self.assertEqual(st_gles["gray_layer"]["layer_id"], "gles-3333cccc")
            self.assertEqual(st_gles["gray_layer"]["api"], "gles")
            self.assertEqual(st_gles["gray_layer"]["selection"], "default")
            self.assertEqual(obs_gles["pf_gray_layer_api"], "gles")
            self.assertEqual(obs_gles["so_sha256"], sha_gles)
            self.assertEqual(obs_gles["pf_gles_layer_so"], obs_gles["pf_gray_layer_so"])
            self.assertIn("/in/.gray-layer/libGLES_layer_refknobs.so", obs_gles["pf_gray_layer_so"])

        # Unsupported --api=..., invalid --api values, and conflicting repeated --api flags are rejected (400)
        for bad_argv in (
            ["gray-layer", "probe", "com.example.gles", "--api=gles"],
            ["gray-layer", "probe", "com.example.gles", "--api", "metal"],
            ["gray-layer", "probe", "com.example.gles", "--api"],
            ["gray-layer", "probe", "com.example.gles", "--api", "vulkan", "--api", "gles"],
        ):
            code, err_bad_api, _ = self.submit_and_wait({"bin": "phonefarm", "argv": bad_argv})
            self.assertEqual(code, 400, (bad_argv, err_bad_api))

        # 6. Cross-API explicit selection is rejected (400), including aliases like --api egl / --api vk,
        # already-frozen gray_layer objects (both 6-key Vulkan and 7-key GLES dicts), and a legacy
        # 6-key dict (missing "api") produced during a rollback for a registered GLES version.
        rollback_6key_gles = {k: v for k, v in st_gles["gray_layer"].items() if k != "api"}
        tampered_vk_dict = {**st_vk["gray_layer"], "sha256": "0" * 64}
        tampered_vk_size = {**st_vk["gray_layer"], "size_bytes": st_vk["gray_layer"]["size_bytes"] + 1}
        tampered_vk_commit = {**st_vk["gray_layer"], "source_commit": "deadbeef"}
        # Unregistered layer_id whose sha256 blob IS already cached on this center (registered under gles-3333cccc)
        unregistered_cached_gles_6key = {**rollback_6key_gles, "layer_id": "gles-from-other-center"}
        unregistered_cached_gles_7key = {**st_gles["gray_layer"], "layer_id": "gles-from-other-center"}
        for argv_cross, lid_cross in (
            (["gray-layer", "probe", "com.example.gles", "--api", "gles"], "1111aaaa"),
            (["gray-layer", "probe", "com.example.gles", "--api", "egl"], "1111aaaa"),
            (["gray-layer", "probe", "com.example.gles", "--api", "egl"], st_vk["gray_layer"]),
            (["gray-layer", "probe", "com.example.vk"], "gles-3333cccc"),
            (["gray-layer", "probe", "com.example.vk", "--api", "vk"], "gles-3333cccc"),
            (["gray-layer", "probe", "com.example.vk"], st_gles["gray_layer"]),
            (["gray-layer", "probe", "com.example.vk"], rollback_6key_gles),
            (["gray-layer", "probe", "com.example.vk"], unregistered_cached_gles_6key),
            (["gray-layer", "probe", "com.example.gles", "--api", "gles"], unregistered_cached_gles_7key),
            (["gray-layer", "probe", "com.example.vk"], tampered_vk_dict),
            (["gray-layer", "probe", "com.example.vk"], tampered_vk_size),
            (["gray-layer", "probe", "com.example.vk"], tampered_vk_commit),
        ):
            code, err_cross, _ = self.submit_and_wait({
                "bin": "phonefarm",
                "argv": argv_cross,
                "gray_layer": lid_cross,
            })
            self.assertEqual(code, 400, (argv_cross, lid_cross, err_cross))

        # Direct Jobs.accept on an upgraded worker node also rejects an old center's
        # 6-key Vulkan gray_layer attached to a --api gles command, while accepting Vulkan.
        with self.assertRaises(ValueError):
            self.jobs.accept(
                {
                    "spec": {
                        "bin": "phonefarm",
                        "argv": ["gray-layer", "probe", "com.example.gles", "--api", "gles"],
                        "gray_layer": st_vk["gray_layer"],
                    },
                    "research_devices": [],
                },
                b"",
                "req-worker-reject-old-center-vk-on-gles",
            )
        code_ok_dict, st_ok_dict, _ = self.submit_and_wait({
            "bin": "phonefarm",
            "argv": ["gray-layer", "probe", "com.example.vk"],
            "gray_layer": st_vk["gray_layer"],
        })
        self.assertEqual(code_ok_dict, 200, st_ok_dict)
        self.assertEqual(set(st_ok_dict["gray_layer"].keys()), legacy_vk_keys)

        # 6b. Explicit gray_layer="default" remains idempotent across default switches (both Vulkan & GLES),
        # while reusing the same request_id with different argv still conflicts (409).
        code, st_vk_def_str, _ = self.submit_and_wait({
            "bin": "phonefarm",
            "argv": ["gray-layer", "probe", "com.example.vk"],
            "gray_layer": "default",
        }, request_id="req-explicit-default-vk")
        self.assertEqual(code, 200, st_vk_def_str)
        self.assertEqual(st_vk_def_str["gray_layer"]["layer_id"], "1111aaaa")

        code, st_gles_def_str, _ = self.submit_and_wait({
            "bin": "phonefarm",
            "argv": ["gray-layer", "probe", "com.example.gles", "--api", "gles"],
            "gray_layer": "default",
        }, request_id="req-explicit-default-gles")
        self.assertEqual(code, 200, st_gles_def_str)
        self.assertEqual(st_gles_def_str["gray_layer"]["layer_id"], "gles-3333cccc")

        # Register new Vulkan & GLES versions and switch both defaults
        self.assertEqual(self.register_binary(make_elf(b"vk-v2-5555eeee", 4096), {
            "source_commit": "5555eeee", "api": "vulkan", "set_default": True,
        })[0], 201)
        self.assertEqual(self.register_binary(make_elf(b"gles-v2-6666ffff", 4096), {
            "source_commit": "6666ffff", "layer_id": "gles-6666ffff", "api": "gles", "set_default": True,
        })[0], 201)

        code, st_vk_def_retry, _ = self.submit_and_wait({
            "bin": "phonefarm",
            "argv": ["gray-layer", "probe", "com.example.vk"],
            "gray_layer": "default",
        }, request_id="req-explicit-default-vk")
        self.assertEqual(code, 200, st_vk_def_retry)
        self.assertEqual(st_vk_def_retry["id"], st_vk_def_str["id"])
        self.assertEqual(st_vk_def_retry["gray_layer"]["layer_id"], "1111aaaa")

        code, st_gles_def_retry, _ = self.submit_and_wait({
            "bin": "phonefarm",
            "argv": ["gray-layer", "probe", "com.example.gles", "--api", "gles"],
            "gray_layer": "default",
        }, request_id="req-explicit-default-gles")
        self.assertEqual(code, 200, st_gles_def_retry)
        self.assertEqual(st_gles_def_retry["id"], st_gles_def_str["id"])
        self.assertEqual(st_gles_def_retry["gray_layer"]["layer_id"], "gles-3333cccc")

        # Altered argv on same request_id still returns 409 conflict
        code, err_conflict, _ = self.submit_and_wait({
            "bin": "phonefarm",
            "argv": ["gray-layer", "probe", "com.example.other"],
            "gray_layer": "default",
        }, request_id="req-explicit-default-vk")
        self.assertEqual(code, 409, err_conflict)

        # 6c. Rollback-era 6-field GLES jobs stored in the local queue (before the api field existed)
        # remain idempotent (200 + original job ID) after upgrade across explicit ID, auto-default,
        # and explicit "default", while command/input/layer changes still conflict (409).
        from job_dispatch import file_lock as _file_lock, request_fingerprint as _req_fp

        def _seed_legacy_6field_gles_job(req_id, selection, argv):
            legacy_gl = {
                "layer_id": "gles-3333cccc",
                "source_commit": "3333cccc",
                "sha256": sha_gles,
                "size_bytes": len(so_gles),
                "filename": "libGLES_layer_refknobs.so",
                "selection": selection,
            }
            stored_spec = {
                "bin": "phonefarm",
                "argv": list(argv),
                "label": None,
                "gray_layer": legacy_gl,
                "resources": ["legacy-device"],
            }
            req_key = self.jobs.dispatch.request_key(req_id)
            row, created = self.jobs.dispatch.queue.reserve(
                req_key, _req_fp(stored_spec, b""), stored_spec, stored_spec["resources"],
            )
            self.assertTrue(created)
            jid = row["job_id"]
            self.jobs._read_root.mkdir(jid)
            self.jobs._read_root.mkdir(jid + "/in")
            self.jobs._read_root.mkdir(jid + "/out")
            obs = {
                **self.jobs.dispatch.base_meta(row),
                "state": "finished",
                "phase": "finished",
                "outcome": "succeeded",
                "exit": 0,
                "ended": time.time(),
            }
            self.jobs._write_meta(jid, obs)
            self.jobs.dispatch.queue.set_state(
                jid, "done", None,
                host_capacity_release={"at": time.time(), "basis": "not_started"},
                observation=obs,
            )
            return jid

        gles_argv = ["gray-layer", "probe", "com.example.gles", "--api", "gles"]
        jid_legacy_exp = _seed_legacy_6field_gles_job("req-legacy-gles-explicit", "explicit", gles_argv)
        jid_legacy_auto = _seed_legacy_6field_gles_job("req-legacy-gles-auto", "default", gles_argv)
        jid_legacy_def = _seed_legacy_6field_gles_job("req-legacy-gles-default", "default", gles_argv)

        # Even while defaults are switched to gles-6666ffff, all three unchanged retries return 200 + original ID
        code, st_r1, _ = self.submit_and_wait({
            "bin": "phonefarm", "argv": gles_argv, "gray_layer": "gles-3333cccc",
        }, request_id="req-legacy-gles-explicit")
        self.assertEqual(code, 200, st_r1)
        self.assertEqual(st_r1["id"], jid_legacy_exp)

        code, st_r2, _ = self.submit_and_wait({
            "bin": "phonefarm", "argv": gles_argv,
        }, request_id="req-legacy-gles-auto")
        self.assertEqual(code, 200, st_r2)
        self.assertEqual(st_r2["id"], jid_legacy_auto)

        code, st_r3, _ = self.submit_and_wait({
            "bin": "phonefarm", "argv": gles_argv, "gray_layer": "default",
        }, request_id="req-legacy-gles-default")
        self.assertEqual(code, 200, st_r3)
        self.assertEqual(st_r3["id"], jid_legacy_def)

        # Conflict checks still trigger 409 when command, API, input body, or layer selection changes
        for req_id, conflict_spec, conflict_body in (
            ("req-legacy-gles-explicit",
             {"bin": "phonefarm", "argv": ["gray-layer", "probe", "com.example.other", "--api", "gles"], "gray_layer": "gles-3333cccc"},
             b""),
            ("req-legacy-gles-explicit",
             {"bin": "phonefarm", "argv": gles_argv, "gray_layer": "gles-6666ffff"},
             b""),
            ("req-legacy-gles-explicit",
             {"bin": "phonefarm", "argv": gles_argv},
             b""),
            ("req-legacy-gles-explicit",
             {"bin": "phonefarm", "argv": gles_argv, "gray_layer": "gles-3333cccc"},
             b"changed-input-bytes"),
            ("req-legacy-gles-auto",
             {"bin": "phonefarm", "argv": ["gray-layer", "probe", "com.example.vk"]},
             b""),
            ("req-legacy-gles-auto",
             {"bin": "phonefarm", "argv": gles_argv},
             b"changed-input-bytes"),
            ("req-legacy-gles-default",
             {"bin": "phonefarm", "argv": ["gray-layer", "probe", "com.example.vk"], "gray_layer": "default"},
             b""),
            ("req-legacy-gles-default",
             {"bin": "phonefarm", "argv": gles_argv, "gray_layer": "default"},
             b"changed-input-bytes"),
        ):
            code, err_c, _ = self.submit_and_wait(conflict_spec, request_id=req_id, body=conflict_body)
            self.assertEqual(code, 409, (req_id, conflict_spec, conflict_body, err_c))

        # 6d. Queued legacy 6-field jobs (enqueued before upgrade, launched after upgrade):
        # - --api gles with legacy Vulkan default -> fails unstarted BEFORE spawning subprocess
        # - --api gles with registered 6-field GLES layer -> runs with GLES binary AND GLES env
        # - --api vk with registered 6-field Vulkan layer -> runs with Vulkan binary AND Vulkan env
        def _seed_queued_legacy_job(req_id, argv, legacy_gl):
            stored_spec = {
                "bin": "phonefarm",
                "argv": list(argv),
                "label": None,
                "gray_layer": legacy_gl,
                "resources": ["legacy-device"],
            }
            req_key = self.jobs.dispatch.request_key(req_id)
            with _file_lock(self.jobs.dispatch.intake_path):
                row, created = self.jobs.dispatch.queue.reserve(
                    req_key, _req_fp(stored_spec, b""), stored_spec, stored_spec["resources"],
                )
                self.assertTrue(created)
                self.jobs._prepare(row, b"")
                self.jobs.dispatch.queue.ready(row["job_id"])
            return row["job_id"]

        def _wait_job_done(jid):
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                st_code, st = self.request_json("GET", f"/jobs/{jid}", headers=self.admin_headers)
                self.assertEqual(st_code, 200)
                if st.get("state") == "finished" and (st.get("queue") or {}).get("state") == "done":
                    obs_path = Path(self.jobs.dir) / jid / "out" / "observed.json"
                    obs = json.loads(obs_path.read_text(encoding="utf-8")) if obs_path.is_file() else None
                    return st, obs
                time.sleep(0.05)
            self.fail(f"queued legacy job {jid} did not finish in time")

        legacy_vk_default = {
            "layer_id": "1111aaaa",
            "source_commit": "1111aaaa",
            "sha256": sha_vk,
            "size_bytes": len(so_vk),
            "filename": "libVkLayer_refknobs.so",
            "selection": "default",
        }
        legacy_vk_explicit = {**legacy_vk_default, "selection": "explicit"}
        legacy_gles_explicit = {
            "layer_id": "gles-3333cccc",
            "source_commit": "3333cccc",
            "sha256": sha_gles,
            "size_bytes": len(so_gles),
            "filename": "libGLES_layer_refknobs.so",
            "selection": "explicit",
        }

        jid_q_bad_gles = _seed_queued_legacy_job(
            "req-queued-legacy-gles-with-vk",
            ["gray-layer", "probe", "com.example.gles", "--api", "gles"],
            legacy_vk_default,
        )
        jid_q_ok_gles = _seed_queued_legacy_job(
            "req-queued-legacy-gles-with-gles",
            ["gray-layer", "probe", "com.example.gles", "--api", "gles"],
            legacy_gles_explicit,
        )
        jid_q_ok_vk = _seed_queued_legacy_job(
            "req-queued-legacy-vk-with-vk",
            ["gray-layer", "probe", "com.example.vk", "--api", "vk"],
            legacy_vk_explicit,
        )
        self.jobs.dispatch.start()

        st_q_bad, obs_q_bad = _wait_job_done(jid_q_bad_gles)
        self.assertEqual(st_q_bad["outcome"], "failed", st_q_bad)
        self.assertIsNone(st_q_bad["exit"])
        self.assertIsNone(obs_q_bad)
        self.assertIn("api=vulkan", st_q_bad.get("note") or "")
        self.assertIn("api=gles", st_q_bad.get("note") or "")

        st_q_gles, obs_q_gles = _wait_job_done(jid_q_ok_gles)
        self.assertEqual(st_q_gles["outcome"], "succeeded", st_q_gles)
        self.assertEqual(st_q_gles["exit"], 0)
        self.assertIsNotNone(obs_q_gles)
        self.assertEqual(obs_q_gles["so_sha256"], sha_gles)
        self.assertEqual(obs_q_gles["pf_gray_layer_api"], "gles")
        self.assertEqual(obs_q_gles["pf_gles_layer_so"], obs_q_gles["pf_gray_layer_so"])

        st_q_vk, obs_q_vk = _wait_job_done(jid_q_ok_vk)
        self.assertEqual(st_q_vk["outcome"], "succeeded", st_q_vk)
        self.assertEqual(st_q_vk["exit"], 0)
        self.assertIsNotNone(obs_q_vk)
        self.assertEqual(obs_q_vk["so_sha256"], sha_vk)
        self.assertEqual(obs_q_vk["pf_gray_layer_api"], "vulkan")
        self.assertIsNone(obs_q_vk["pf_gles_layer_so"])

        # Worker without registry or center connection refuses queued 6-field layer before launch
        worker_stub = type("WorkerStub", (), {"gray_layers": None, "connection": None})()
        gles_prepared_path = str(Path(self.jobs.dir) / jid_q_ok_gles / "in" / ".gray-layer" / "libGLES_layer_refknobs.so")
        with self.assertRaises(ValueError):
            gray_layers.verify_prepared_for_launch(
                worker_stub,
                jid_q_ok_gles,
                {"bin": "phonefarm", "argv": ["gray-layer", "probe", "com.example.gles", "--api", "gles"], "gray_layer": legacy_gles_explicit},
                {"gray_layer_path": gles_prepared_path},
            )

        # 6e. Local device-bound target record interrupted before transfer (sent_at=None, local queue empty)
        # retries cleanly through POST /jobs after upgrade, preserves original ID/digest, and runs once;
        # a cross-API undelivered local record is rejected (400) before entering the local queue.
        local_dev_raw = {
            "bin": "phonefarm",
            "argv": ["gray-layer", "probe", "com.example.gles", "--api", "gles"],
            "gray_layer": "gles-3333cccc",
            "device_ref": f"{self.node_id}/LOCALDEV1",
            "device_access": "none",
        }
        local_dev_req_id = "req-local-target-undelivered-gles"
        local_dev_jid = "ab12cd34ef56"
        self.jobs.center.targets.reserve({
            "id": local_dev_jid,
            "request_id": self.jobs.dispatch.request_key(local_dev_req_id),
            "fingerprint": _req_fp(local_dev_raw, b""),
            "execution_node_id": self.node_id,
            "request": {
                "spec": {
                    "bin": "phonefarm",
                    "argv": ["gray-layer", "probe", "com.example.gles", "--api", "gles"],
                    "gray_layer": legacy_gles_explicit,
                    "device_access": "none",
                },
                "research_devices": [],
            },
            "submitted_at": time.time(),
            "device_selection": {
                "ref": f"{self.node_id}/LOCALDEV1",
                "node_id": self.node_id,
                "device_id": "LOCALDEV1",
                "serial": "LOCALDEV1",
                "model": None,
            },
            "sent_at": None,
            "stop": None,
            "observation": None,
        })
        self.assertIsNone(self.jobs.dispatch.queue.get(local_dev_jid))
        local_launches = []
        orig_local_launch = self.jobs.dispatch._launch_locked

        def _count_local_launch(row):
            if row["job_id"] == local_dev_jid:
                local_launches.append(row["job_id"])
            return orig_local_launch(row)

        with patch.object(self.jobs.dispatch, "_launch_locked", side_effect=_count_local_launch):
            code_l1, st_l1, obs_l1 = self.submit_and_wait(local_dev_raw, request_id=local_dev_req_id)
            self.assertEqual(code_l1, 200, st_l1)
            self.assertEqual(st_l1["id"], local_dev_jid)
            self.assertEqual(st_l1["outcome"], "succeeded", st_l1)
            self.assertIsNotNone(obs_l1)
            self.assertEqual(obs_l1["so_sha256"], sha_gles)
            self.assertEqual(obs_l1["pf_gray_layer_api"], "gles")
            self.assertEqual(obs_l1["pf_gles_layer_so"], obs_l1["pf_gray_layer_so"])

            code_l2, st_l2, _ = self.submit_and_wait(local_dev_raw, request_id=local_dev_req_id)
            self.assertEqual(code_l2, 200, st_l2)
            self.assertEqual(st_l2["id"], local_dev_jid)
            self.assertEqual(local_launches, [local_dev_jid])

        bad_local_raw = {
            "bin": "phonefarm",
            "argv": ["gray-layer", "probe", "com.example.gles", "--api", "gles"],
            "device_ref": f"{self.node_id}/LOCALDEV1",
            "device_access": "none",
        }
        bad_local_req_id = "req-local-target-undelivered-cross"
        bad_local_jid = "ab12cd34ef99"
        self.jobs.center.targets.reserve({
            "id": bad_local_jid,
            "request_id": self.jobs.dispatch.request_key(bad_local_req_id),
            "fingerprint": _req_fp(bad_local_raw, b""),
            "execution_node_id": self.node_id,
            "request": {
                "spec": {
                    "bin": "phonefarm",
                    "argv": ["gray-layer", "probe", "com.example.gles", "--api", "gles"],
                    "gray_layer": legacy_vk_default,
                    "device_access": "none",
                },
                "research_devices": [],
            },
            "submitted_at": time.time(),
            "device_selection": None,
            "sent_at": None,
            "stop": None,
            "observation": None,
        })
        code_bad_l, err_bad_l, _ = self.submit_and_wait(bad_local_raw, request_id=bad_local_req_id)
        self.assertEqual(code_bad_l, 400, err_bad_l)
        self.assertIsNone(self.jobs.dispatch.queue.get(bad_local_jid))

        # Restore original defaults before remaining steps
        self.assertEqual(self.request_json("POST", "/gray-layers/default", {"layer_id": "1111aaaa"}, headers=self.admin_headers)[0], 200)
        self.assertEqual(self.request_json("POST", "/gray-layers/default", {"layer_id": "gles-3333cccc"}, headers=self.admin_headers)[0], 200)

        # 7. Clearing GLES default leaves Vulkan default untouched
        code, clr_gles = self.request_json("POST", "/gray-layers/default", {
            "layer_id": None, "api": "gles", "note": "仅回退 GLES",
        }, headers=self.admin_headers)
        self.assertEqual(code, 200, clr_gles)
        self.assertEqual(clr_gles["api"], "gles")
        self.assertEqual(clr_gles["default_layer_ids"], {"vulkan": "1111aaaa", "gles": None})

        # 8. CLI --api gles register & list (with agent token file)
        so_path = self.tmp / "libGLES_layer_refknobs.so"
        so_path.write_bytes(make_elf(b"cli-gles-4444dddd", 6144))
        agent_tok_file = self.tmp / "gles-agent.token"
        agent_tok_file.write_text(gles_tok, encoding="utf-8")
        agent_tok_file.chmod(0o600)
        base_cmd = [sys.executable, str(core.NODE / "pf-node"), "--url", self.url,
                    "--node-id", self.node_id, "--token-file", str(agent_tok_file)]
        reg_cli = subprocess.run(
            base_cmd + ["gray-layers", "register", str(so_path), "--commit", "4444dddd",
                        "--api", "gles", "--id", "gles-4444dddd"],
            capture_output=True, text=True, check=True,
        )
        self.assertEqual(json.loads(reg_cli.stdout)["layer"]["api"], "gles")
        lst_cli = subprocess.run(
            base_cmd + ["gray-layers", "list", "--api", "gles"],
            capture_output=True, text=True, check=True,
        )
        self.assertEqual(
            {i["layer_id"] for i in json.loads(lst_cli.stdout)["items"]},
            {"gles-3333cccc", "gles-6666ffff", "gles-4444dddd"},
        )

        # 9. Legacy SQLite schema (without api column or gray_layer_defaults table) migrates cleanly
        import sqlite3
        mig_root = self.tmp / "mig-data"
        (mig_root / "_results").mkdir(parents=True)
        db_path = mig_root / "_results" / "dataset_ops.sqlite3"
        with sqlite3.connect(db_path) as conn:
            conn.executescript("""
                CREATE TABLE gray_layer_versions (
                    layer_id TEXT PRIMARY KEY,
                    source_commit TEXT NOT NULL,
                    sha256 TEXT NOT NULL,
                    size_bytes INTEGER NOT NULL,
                    filename TEXT NOT NULL,
                    note TEXT NOT NULL DEFAULT '',
                    evidence_jobs_json TEXT NOT NULL DEFAULT '[]',
                    registered_by TEXT NOT NULL,
                    registered_at REAL NOT NULL
                );
                CREATE TABLE gray_layer_default (
                    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                    layer_id TEXT,
                    updated_by TEXT NOT NULL,
                    updated_at REAL NOT NULL,
                    note TEXT NOT NULL DEFAULT ''
                );
                CREATE TABLE gray_layer_audit (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    action TEXT NOT NULL,
                    layer_id TEXT,
                    previous_layer_id TEXT,
                    source_commit TEXT,
                    sha256 TEXT,
                    actor TEXT NOT NULL,
                    note TEXT NOT NULL DEFAULT '',
                    at REAL NOT NULL
                );
            """)
            conn.execute(
                "INSERT INTO gray_layer_versions VALUES (?, ?, ?, ?, ?, '', '[]', 'admin', 1.0)",
                ("legacy-vk", "1111aaaa", sha_vk, len(so_vk), "libVkLayer_refknobs.so"),
            )
            conn.execute(
                "INSERT INTO gray_layer_default VALUES (1, 'legacy-vk', 'admin', 1.0, 'old default')"
            )
            conn.execute(
                "INSERT INTO gray_layer_audit (action, layer_id, previous_layer_id, source_commit, sha256, actor, note, at) "
                "VALUES ('register', 'legacy-vk', NULL, '1111aaaa', ?, 'admin', '', 1.0)",
                (sha_vk,),
            )
            conn.commit()
        fake_jobs = type("FakeJobs", (), {"data_root": str(mig_root), "node_id": "0" * 32})()
        migrated = gray_layers.GrayLayers(fake_jobs)
        mig_list = migrated.list()
        self.assertEqual(mig_list["default_layer_id"], "legacy-vk")
        self.assertEqual(mig_list["default_layer_ids"], {"vulkan": "legacy-vk", "gles": None})
        self.assertEqual(mig_list["items"][0]["api"], "vulkan")
        self.assertTrue(mig_list["items"][0]["is_default"])
        self.assertEqual(mig_list["audit"][0]["api"], "vulkan")

        # 10. Round-trip upgrade -> rollback modifies/clears legacy gray_layer_default -> re-upgrade preserves it
        so_vk2 = make_elf(b"vk-rollback-2222bbbb", 4096)
        migrated.register(so_vk2, source_commit="2222bbbb", layer_id="legacy-vk2")
        with sqlite3.connect(db_path) as conn:
            # Simulate baseline rollback changing Vulkan default to legacy-vk2 at a newer timestamp
            conn.execute(
                "UPDATE gray_layer_default SET layer_id = 'legacy-vk2', updated_by = 'admin', updated_at = 5000.0, note = 'rollback switch' WHERE singleton = 1"
            )
            conn.commit()
        reupgraded = gray_layers.GrayLayers(fake_jobs)
        self.assertEqual(reupgraded.list()["default_layer_ids"], {"vulkan": "legacy-vk2", "gles": None})

        with sqlite3.connect(db_path) as conn:
            # Simulate baseline rollback clearing Vulkan default to NULL at an even newer timestamp
            conn.execute(
                "UPDATE gray_layer_default SET layer_id = NULL, updated_by = 'admin', updated_at = 6000.0, note = 'rollback clear' WHERE singleton = 1"
            )
            conn.commit()
        reupgraded2 = gray_layers.GrayLayers(fake_jobs)
        self.assertEqual(reupgraded2.list()["default_layer_ids"], {"vulkan": None, "gles": None})

        # 11. Rollback pointing legacy gray_layer_default at a GLES layer must NOT make GLES the Vulkan default!
        reupgraded2.set_default("legacy-vk2")
        reupgraded2.register(so_gles, source_commit="3333cccc", layer_id="gles-rollback", api="gles")
        with sqlite3.connect(db_path) as conn:
            conn.execute(
                "UPDATE gray_layer_default SET layer_id = 'gles-rollback', updated_by = 'admin', updated_at = 9999999999.0, note = 'bad legacy pick' WHERE singleton = 1"
            )
            conn.commit()
        reupgraded3 = gray_layers.GrayLayers(fake_jobs)
        self.assertEqual(reupgraded3.list()["default_layer_ids"], {"vulkan": "legacy-vk2", "gles": None})
        self.assertEqual(reupgraded3.default("vulkan")["layer_id"], "legacy-vk2")
        self.assertEqual(reupgraded3.default("vulkan")["api"], "vulkan")

        # Defense-in-depth: even if gray_layer_defaults('vulkan') were corrupted to point at a GLES layer,
        # default('vulkan') refuses to return a non-Vulkan layer.
        with sqlite3.connect(db_path) as conn:
            conn.execute("UPDATE gray_layer_defaults SET layer_id = 'gles-rollback' WHERE api = 'vulkan'")
            conn.commit()
        self.assertIsNone(reupgraded3.default("vulkan"))

    def test_games_and_jobs_dashboard_ui(self):
        # Register one version first + run one job using it so we can test both /dash/games and /dash/jobs
        so_a = make_elf(b"ui-layer-1111aaaa", 8192)
        sha_a = hashlib.sha256(so_a).hexdigest()
        self.assertEqual(self.register_binary(so_a, {
            "source_commit": "1111aaaa",
            "note": "默认生产层",
            "evidence_jobs": ["abcdef123456"],
            "set_default": True,
        })[0], 201)
        code, st_job, _ = self.submit_and_wait({"bin": "phonefarm", "argv": ["gray-layer", "probe", "com.example.game"]})
        self.assertEqual(code, 200)
        jid = st_job["id"]

        so_b_path = self.tmp / "libVkLayer_2222bbbb.so"
        so_b_path.write_bytes(make_elf(b"ui-layer-2222bbbb", 9216))

        with self._browser_page() as page:
            page.context.add_cookies([
                {"name": dash.COOKIE, "value": self.board._cookie_val(core.VIEW), "url": self.url},
                {"name": dash.STEER_COOKIE, "value": self.board._cookie_val(core.STEER, b"hgamey-steer-v1"), "url": self.url},
            ])
            page.on("dialog", lambda dialog: dialog.accept())

            page.goto(f"{self.url}/dash/games", wait_until="networkidle")
            page.wait_for_selector("#gl-tbody tr")
            self.assertIn("1111aaaa", page.locator("#gl-default-summary").inner_text())
            self.assertIn("默认版本", page.locator("#gl-tbody").inner_text())
            ev_link = page.locator("#gl-tbody a.gl-job-link").first
            ev_href = ev_link.get_attribute("href")
            self.assertTrue(ev_href.startswith("/dash/jobs"), ev_href)
            self.assertTrue(ev_href.endswith("#job=abcdef123456"), ev_href)

            # Register a second version through the UI form
            page.locator("#gl-register-details summary").click()
            page.set_input_files("#gl-file", str(so_b_path))
            page.fill("#gl-commit", "2222bbbb")
            page.fill("#gl-note", "UI 上传测试层")
            page.fill("#gl-evidence", jid)
            page.click("#gl-register-submit")
            page.wait_for_function("() => document.querySelectorAll('#gl-tbody tr').length === 2")
            self.assertIn("2222bbbb", page.locator("#gl-tbody").inner_text())

            # Switch default to 2222bbbb via UI button
            page.locator("button.gl-set-default-btn[data-layer-id='2222bbbb']").click()
            page.wait_for_function("() => document.getElementById('gl-default-summary').textContent.includes('当前默认版本：2222bbbb')")
            page.locator("#gl-audit-details summary").click()
            self.assertIn("设为默认", page.locator("#gl-audit-list").inner_text())

            # Check /dash/jobs shows 灰层版本 for the job that ran with 1111aaaa
            page.goto(f"{self.url}/dash/jobs#job={jid}", wait_until="networkidle")
            page.wait_for_function(f"() => document.getElementById('job-info').textContent.includes('{sha_a[:12]}')")
            job_info_text = page.locator("#job-info").inner_text()
            self.assertIn("灰层版本", job_info_text)
            self.assertIn("1111aaaa", job_info_text)
            self.assertIn("默认版本", job_info_text)


class GrayLayerMultiNodeTests(unittest.TestCase):
    def setUp(self):
        class Executor(role.ExecutionNodeRoleTests):
            def execution_bins(self):
                helper = self.root / "fake-pf"
                helper.write_text("#!" + sys.executable + "\n" + FAKE_PF, encoding="utf-8")
                helper.chmod(0o700)
                return {**super().execution_bins(), "phonefarm": (str(helper), str(self.root))}

        self.flow = Executor()
        self.flow.setUp()
        self.addCleanup(self.flow.doCleanups)
        self.center, self.worker = self.flow.center, self.flow.jobs
        self.addCleanup(self.center.jobs.center.close)
        leases = patch.object(self.worker.leases, "snapshot", return_value={"status": "clear", "entries": []})
        leases.start()
        self.addCleanup(leases.stop)

    def _run_remote_job(self, spec):
        done = threading.Event()
        commit = self.worker.dispatch._commit_completion

        def committed(*args, **kwargs):
            value = commit(*args, **kwargs)
            done.set()
            return value

        with patch.object(self.worker.dispatch, "_commit_completion", side_effect=committed):
            code, job = self.center.call("POST", "/jobs", None, headers={"X-Job": json.dumps(spec)})
            self.assertEqual(code, 200, job)
            self.assertTrue(done.wait(20), job)
        code, st = self.center.call("GET", "/jobs/" + job["id"])
        self.assertEqual(code, 200)
        obs = json.loads((Path(self.worker.dir) / job["id"] / "out" / "observed.json").read_text(encoding="utf-8"))
        return st, obs

    def test_worker_fetches_verifies_caches_and_isolates_gray_layer_blob(self):
        # 2.5 MiB binary exercises multi-chunk (1 MiB) /node-connect/gray-layers transfer
        so_data = make_elf(b"multinode-1111aaaa", (2 << 20) + 512000)
        sha = hashlib.sha256(so_data).hexdigest()
        rec, created = self.center.jobs.gray_layers.register(
            so_data,
            source_commit="1111aaaa",
            note="remote worker test",
            evidence_jobs=["001122334455"],
            set_default=True,
            actor="admin",
        )
        self.assertTrue(created)
        self.assertEqual(rec["sha256"], sha)

        # Worker does not own a registry
        self.assertIsNone(self.worker.gray_layers)

        # 1. Submit gray-layer job routed to the remote worker
        spec = {
            "bin": "phonefarm",
            "argv": ["gray-layer", "probe", "com.example.game"],
            "execution_node_id": self.worker.node_id,
            "device_access": "none",
        }
        st1, obs1 = self._run_remote_job(spec)
        self.assertEqual(st1["execution_node_id"], self.worker.node_id)
        self.assertEqual(st1["gray_layer"]["layer_id"], "1111aaaa")
        self.assertEqual(st1["gray_layer"]["sha256"], sha)
        self.assertEqual(st1["gray_layer"]["selection"], "default")
        self.assertEqual(obs1["so_sha256"], sha)
        self.assertEqual(obs1["pf_gray_layer_commit"], "1111aaaa")

        # Blob is now cached on worker by sha256
        worker_blob = Path(self.worker.data_root) / "_gray_layers" / "blobs" / f"{sha}.so"
        self.assertTrue(worker_blob.is_file())
        self.assertEqual(worker_blob.stat().st_size, len(so_data))

        # 2. Second job hits local worker cache without calling _fetch_blob_from_center
        with patch.object(gray_layers, "_fetch_blob_from_center", side_effect=AssertionError("should use cache")):
            st2, obs2 = self._run_remote_job(spec)
        self.assertEqual(obs2["so_sha256"], sha)
        self.assertEqual(st2["gray_layer"]["sha256"], sha)

        # 3. Direct /node-connect/gray-layers fetch for wrong sha256 or unknown job is refused (404)
        cfg = self.worker.connection
        from node_connector import exchange
        bad_sha = exchange(
            cfg["url"], "GET", f"/node-connect/gray-layers/{st1['id']}/{'0' * 64}",
            headers={"Authorization": "Bearer " + cfg["token"], "X-Expected-Node-ID": cfg["center_id"]},
        )
        self.assertEqual(bad_sha["status"], 404)
        bad_job = exchange(
            cfg["url"], "GET", f"/node-connect/gray-layers/ffffffffffff/{sha}",
            headers={"Authorization": "Bearer " + cfg["token"], "X-Expected-Node-ID": cfg["center_id"]},
        )
        self.assertEqual(bad_job["status"], 404)
        bad_meta = exchange(
            cfg["url"], "GET", f"/node-connect/gray-layers/ffffffffffff/{sha}/meta",
            headers={"Authorization": "Bearer " + cfg["token"], "X-Expected-Node-ID": cfg["center_id"]},
        )
        self.assertEqual(bad_meta["status"], 404)

    def test_worker_blob_fetch_retries_transient_timeout_and_503(self):
        so_data = make_elf(b"retry-2222bbbb", (600 << 10))
        sha = hashlib.sha256(so_data).hexdigest()
        rec, created = self.center.jobs.gray_layers.register(
            so_data,
            source_commit="2222bbbb",
            note="retry chunk test",
            evidence_jobs=["001122334455"],
            set_default=True,
            actor="admin",
        )
        self.assertTrue(created)
        self.assertEqual(rec["sha256"], sha)

        import node_connector
        real_exchange = node_connector.exchange
        injected = {"meta": False, "chunk_timeout": False, "chunk_503": False}

        def flaky_exchange(url, method, path, *args, **kwargs):
            if "/node-connect/gray-layers/" in path:
                if path.endswith("/meta") and not injected["meta"]:
                    injected["meta"] = True
                    return {"status": 503, "headers": {}, "body": b"transient"}
                if "offset=0&" in path and not injected["chunk_timeout"]:
                    injected["chunk_timeout"] = True
                    raise TimeoutError("The read operation timed out")
                if f"offset={gray_layers.WORKER_CHUNK_BYTES}&" in path and not injected["chunk_503"]:
                    injected["chunk_503"] = True
                    return {"status": 503, "headers": {}, "body": b"transient"}
            return real_exchange(url, method, path, *args, **kwargs)

        spec = {
            "bin": "phonefarm",
            "argv": ["gray-layer", "probe", "com.example.game"],
            "execution_node_id": self.worker.node_id,
            "device_access": "none",
        }
        with patch.object(gray_layers, "WORKER_FETCH_BACKOFF_S", 0.0), \
             patch.object(node_connector, "exchange", side_effect=flaky_exchange):
            st, obs = self._run_remote_job(spec)
        self.assertTrue(all(injected.values()), injected)
        self.assertEqual(obs["so_sha256"], sha)
        self.assertEqual(st["gray_layer"]["sha256"], sha)

    def test_worker_verifies_legacy_queued_layer_api_against_center(self):
        from job_dispatch import file_lock as _file_lock, request_fingerprint as _req_fp

        so_vk = make_elf(b"worker-legacy-vk-1111aaaa", 8192)
        sha_vk = hashlib.sha256(so_vk).hexdigest()
        so_gles = make_elf(b"worker-legacy-gles-2222bbbb", 8192)
        sha_gles = hashlib.sha256(so_gles).hexdigest()

        self.center.jobs.gray_layers.register(
            so_vk, source_commit="1111aaaa", api="vulkan", set_default=True, actor="admin",
        )
        self.center.jobs.gray_layers.register(
            so_gles, source_commit="2222bbbb", layer_id="gles-2222bbbb", api="gles", set_default=True, actor="admin",
        )
        self.assertIsNone(self.worker.gray_layers)

        def _seed_legacy_remote_queued(jid, req_id, argv, legacy_gl, so_bytes, *, register_target=True):
            stored_spec = {
                "bin": "phonefarm",
                "argv": list(argv),
                "label": None,
                "gray_layer": legacy_gl,
                "resources": [],
                "device_access": "none",
            }
            if register_target:
                self.center.jobs.center.targets.reserve({
                    "id": jid,
                    "request_id": req_id,
                    "fingerprint": _req_fp(stored_spec, b""),
                    "execution_node_id": self.worker.node_id,
                    "request": {"spec": stored_spec, "research_devices": []},
                    "submitted_at": time.time(),
                    "device_selection": None,
                    "sent_at": time.time(),
                    "stop": None,
                    "observation": None,
                })
            # Materialize exactly what an older worker left on disk before upgrade:
            # 6-field gray_layer in queue, prepared.json WITHOUT gray_layer_verified.
            req_key = self.worker.dispatch.request_key("center:" + self.center.jobs.node_id + ":" + jid)
            with _file_lock(self.worker.dispatch.intake_path):
                row, created = self.worker.dispatch.queue.reserve(
                    req_key, _req_fp(stored_spec, b""), stored_spec, stored_spec["resources"], job_id=jid,
                )
                self.assertTrue(created)
                self.worker._read_root.mkdir(jid)
                self.worker._read_root.mkdir(jid + "/in")
                self.worker._read_root.mkdir(jid + "/out")
                self.worker._write_meta(jid, {**self.worker.dispatch.base_meta(row), "phase": "queued"})
                with self.worker._read_root.create_file(jid + "/log"):
                    pass
                gl_dir = Path(self.worker.path(jid, "in", ".gray-layer"))
                gl_dir.mkdir(parents=True, exist_ok=True)
                gl_path = gl_dir / legacy_gl["filename"]
                gl_path.write_bytes(so_bytes)
                exe, cwd = self.worker.bins["phonefarm"]
                self.worker._read_root.write_json(jid + "/prepared.json", {
                    "command": [exe, *argv],
                    "cwd": cwd,
                    "gray_layer_path": str(gl_path),
                })
                self.worker.dispatch.queue.ready(jid)

        def _wait_worker_job(jid):
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                st = self.worker.status(jid)
                if st.get("state") == "finished" and (st.get("queue") or {}).get("state") == "done":
                    obs_path = Path(self.worker.dir) / jid / "out" / "observed.json"
                    obs = json.loads(obs_path.read_text(encoding="utf-8")) if obs_path.is_file() else None
                    return st, obs
                time.sleep(0.05)
            self.fail(f"worker job {jid} did not finish in time")

        legacy_gles = {
            "layer_id": "gles-2222bbbb",
            "source_commit": "2222bbbb",
            "sha256": sha_gles,
            "size_bytes": len(so_gles),
            "filename": "libGLES_layer_refknobs.so",
            "selection": "default",
        }
        legacy_vk = {
            "layer_id": "1111aaaa",
            "source_commit": "1111aaaa",
            "sha256": sha_vk,
            "size_bytes": len(so_vk),
            "filename": "libVkLayer_refknobs.so",
            "selection": "default",
        }

        # 1. Reverse mismatch: baseline rollback attached registered GLES layer to --api vk
        _seed_legacy_remote_queued(
            "aa0011223344", "req-remote-vk-with-gles",
            ["gray-layer", "probe", "com.example.vk", "--api", "vk"],
            legacy_gles, so_gles,
        )
        # 2. Positive control: legacy queued Vulkan job whose identity center confirms as vulkan
        _seed_legacy_remote_queued(
            "bb0011223344", "req-remote-vk-with-vk",
            ["gray-layer", "probe", "com.example.vk", "--api", "vk"],
            legacy_vk, so_vk,
        )
        # 3. Legacy queued GLES job whose identity center confirms as gles -> gets GLES env
        _seed_legacy_remote_queued(
            "cc0011223344", "req-remote-gles-with-gles",
            ["gray-layer", "probe", "com.example.gles", "--api", "gles"],
            legacy_gles, so_gles,
        )
        # 4. Unconfirmable legacy record (not present in center targets -> /meta 404) -> refused unstarted
        _seed_legacy_remote_queued(
            "dd0011223344", "req-remote-unconfirmable",
            ["gray-layer", "probe", "com.example.vk", "--api", "vk"],
            legacy_vk, so_vk, register_target=False,
        )

        self.worker.dispatch.start()

        st_mismatch, obs_mismatch = _wait_worker_job("aa0011223344")
        self.assertEqual(st_mismatch["outcome"], "failed", st_mismatch)
        self.assertIsNone(st_mismatch["exit"])
        self.assertIsNone(obs_mismatch)
        self.assertIn("api=gles", st_mismatch.get("note") or "")
        self.assertIn("api=vulkan", st_mismatch.get("note") or "")

        st_vk, obs_vk = _wait_worker_job("bb0011223344")
        self.assertEqual(st_vk["outcome"], "succeeded", st_vk)
        self.assertEqual(st_vk["exit"], 0)
        self.assertIsNotNone(obs_vk)
        self.assertEqual(obs_vk["so_sha256"], sha_vk)
        self.assertEqual(obs_vk["pf_gray_layer_api"], "vulkan")
        self.assertIsNone(obs_vk["pf_gles_layer_so"])

        st_gles, obs_gles = _wait_worker_job("cc0011223344")
        self.assertEqual(st_gles["outcome"], "succeeded", st_gles)
        self.assertEqual(st_gles["exit"], 0)
        self.assertIsNotNone(obs_gles)
        self.assertEqual(obs_gles["so_sha256"], sha_gles)
        self.assertEqual(obs_gles["pf_gray_layer_api"], "gles")
        self.assertEqual(obs_gles["pf_gles_layer_so"], obs_gles["pf_gray_layer_so"])

        st_unconf, obs_unconf = _wait_worker_job("dd0011223344")
        self.assertEqual(st_unconf["outcome"], "failed", st_unconf)
        self.assertIsNone(st_unconf["exit"])
        self.assertIsNone(obs_unconf)
        self.assertIn("cannot verify gray layer", st_unconf.get("note") or "")

        # 5. Undelivered legacy 6-field GLES job saved on center (sent_at=None) -> upgraded retry
        # with identical request body and request_id reuses the original job ID and executes once.
        raw_gles_spec = {
            "bin": "phonefarm",
            "argv": ["gray-layer", "probe", "com.example.gles", "--api", "gles"],
            "gray_layer": "gles-2222bbbb",
            "execution_node_id": self.worker.node_id,
            "device_access": "none",
        }
        legacy_target_spec = {
            "bin": "phonefarm",
            "argv": ["gray-layer", "probe", "com.example.gles", "--api", "gles"],
            "gray_layer": {**legacy_gles, "selection": "explicit"},
            "device_access": "none",
        }
        req_undelivered = "req-undelivered-legacy-gles"
        self.center.jobs.center.targets.reserve({
            "id": "ee0011223344",
            "request_id": self.center.jobs.dispatch.request_key(req_undelivered),
            "fingerprint": _req_fp(raw_gles_spec, b""),
            "execution_node_id": self.worker.node_id,
            "request": {"spec": legacy_target_spec, "research_devices": []},
            "submitted_at": time.time(),
            "device_selection": None,
            "sent_at": None,
            "stop": None,
            "observation": None,
        })
        launches = []
        orig_launch = self.worker.dispatch._launch_locked

        def _counting_launch(row):
            if row["job_id"] == "ee0011223344":
                launches.append(row["job_id"])
            return orig_launch(row)

        with patch.object(self.worker.dispatch, "_launch_locked", side_effect=_counting_launch):
            code1, job1 = self.center.call(
                "POST", "/jobs", None,
                headers={"X-Job": json.dumps(raw_gles_spec), "X-Request-ID": req_undelivered},
            )
            self.assertEqual(code1, 200, job1)
            self.assertEqual(job1["id"], "ee0011223344")
            st_undel, obs_undel = _wait_worker_job("ee0011223344")
            self.assertEqual(st_undel["outcome"], "succeeded", st_undel)
            self.assertIsNotNone(obs_undel)
            self.assertEqual(obs_undel["so_sha256"], sha_gles)
            self.assertEqual(obs_undel["pf_gray_layer_api"], "gles")
            self.assertEqual(obs_undel["pf_gles_layer_so"], obs_undel["pf_gray_layer_so"])

            # Retrying again returns the same job ID and does not launch a second execution
            code2, job2 = self.center.call(
                "POST", "/jobs", None,
                headers={"X-Job": json.dumps(raw_gles_spec), "X-Request-ID": req_undelivered},
            )
            self.assertEqual(code2, 200, job2)
            self.assertEqual(job2["id"], "ee0011223344")
            self.assertEqual(launches, ["ee0011223344"])

        # 6. Undelivered legacy 6-field cross-API / unregistered records are still refused (400)
        # before delivery, leaving no job directory on the worker.
        for bad_jid, bad_req_id, bad_gl in (
            ("ff0011223344", "req-undelivered-cross-api", legacy_vk),
            ("ff0011223355", "req-undelivered-unregistered", {**legacy_gles, "layer_id": "gles-not-registered"}),
        ):
            bad_raw = {
                "bin": "phonefarm",
                "argv": ["gray-layer", "probe", "com.example.gles", "--api", "gles"],
                "execution_node_id": self.worker.node_id,
                "device_access": "none",
            }
            self.center.jobs.center.targets.reserve({
                "id": bad_jid,
                "request_id": self.center.jobs.dispatch.request_key(bad_req_id),
                "fingerprint": _req_fp(bad_raw, b""),
                "execution_node_id": self.worker.node_id,
                "request": {
                    "spec": {
                        "bin": "phonefarm",
                        "argv": ["gray-layer", "probe", "com.example.gles", "--api", "gles"],
                        "gray_layer": bad_gl,
                        "device_access": "none",
                    },
                    "research_devices": [],
                },
                "submitted_at": time.time(),
                "device_selection": None,
                "sent_at": None,
                "stop": None,
                "observation": None,
            })
            bad_code, bad_body = self.center.call(
                "POST", "/jobs", None,
                headers={"X-Job": json.dumps(bad_raw), "X-Request-ID": bad_req_id},
            )
            self.assertEqual(bad_code, 400, (bad_jid, bad_body))
            self.assertFalse((Path(self.worker.dir) / bad_jid).exists())


if __name__ == "__main__":
    unittest.main()
