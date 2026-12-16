import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


NODE = Path(__file__).resolve().parents[1]
ID = "a" * 32
OTHER_ID = "b" * 32


class TargetClient(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.credential = self.root / "credential"
        self.credential.write_text("fixture-explicit-token")

    def server(self, route):
        calls = []

        class Handler(BaseHTTPRequestHandler):
            def handle_request(self):
                call = {"method": self.command, "path": self.path,
                        "authorization": self.headers.get("Authorization"),
                        "node_id": self.headers.get("X-Expected-Node-ID"),
                        "body": self.rfile.read(int(self.headers.get("Content-Length", "0")))}
                calls.append(call)
                status, headers, value = route(call)
                data = json.dumps(value).encode()
                self.send_response(status)
                for key, val in headers.items():
                    self.send_header(key, val)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            do_GET = do_POST = do_PUT = do_DELETE = handle_request

            def log_message(self, *_):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return f"http://127.0.0.1:{server.server_port}", calls

    @staticmethod
    def identity(identity=ID, capabilities=None):
        return {"node_id": identity, "capabilities": capabilities if capabilities is not None else
                ["node.target-v1", "jobs.idempotency-v1", "games.prepare-v1"],
                "host": {"hostname": "fixture-host"}, "storage": {"data_root": "/fixture/data"}}

    def cli(self, program, args, env=None):
        # No workstation URL, registry, credential or proxy configuration is inherited.
        environment = {"PATH": os.defpath, "NO_PROXY": "*", "no_proxy": "*", **(env or {})}
        return subprocess.run([sys.executable, str(NODE / program), *args], env=environment,
                              capture_output=True, text=True, timeout=5)

    def test_center_on_this_machine_ignores_http_proxy(self):
        # A workstation that sets http_proxy only to reach GitHub, without no_proxy, must still talk to its own center.
        # Port 9 (discard) has no listener: any request that goes through the proxy fails.
        endpoint, calls = self.server(lambda _: (200, {}, self.identity()))
        proxy = {"http_proxy": "http://127.0.0.1:9", "HTTP_PROXY": "http://127.0.0.1:9",
                 "https_proxy": "http://127.0.0.1:9", "HTTPS_PROXY": "http://127.0.0.1:9"}
        environment = {"PATH": os.defpath, "PF_NODE_URL": endpoint, "PF_NODE_ID": ID,
                       "PF_NODE_TOKEN_FILE": str(self.credential), **proxy}
        result = subprocess.run([sys.executable, str(NODE / "pf-node"), "node"], env=environment,
                                capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["node_id"], ID)
        self.assertTrue(calls)

    def test_loopback_detection(self):
        sys.path.insert(0, str(NODE))
        from target_client import is_loopback
        for host in ["127.0.0.1", "127.1.2.3", "::1", "[::1]", "localhost", "a.localhost"]:
            self.assertTrue(is_loopback(host), host)
        for host in ["", None, "10.0.0.5", "example.com", "127.0.0.1.example.com", "localhost.example.com"]:
            self.assertFalse(is_loopback(host), host)

    def test_help_and_explicit_credentials_never_fall_back(self):
        for program, args in [("pf-node", ["--help"]), ("pf-node", ["games", "--help"]),
                              ("pf-node", ["nodes", "--help"]), ("pf-remote", ["--help"])]:
            result = self.cli(program, args)
            self.assertEqual(result.returncode, 0, result.stderr)
        missing = self.cli("pf-node", ["node"], {"PF_NODE_TOKEN": "ambient-fixture-token"})
        self.assertNotEqual(missing.returncode, 0)
        self.assertIn("显式", missing.stderr)
        endpoint, calls = self.server(lambda _: (200, {}, self.identity()))
        env = {"PF_NODE_URL": endpoint, "PF_NODE_TOKEN": "ambient-fixture-token",
               "PF_NODE_TOKEN_FILE": str(self.root / "missing")}
        conflict = self.cli("pf-node", ["node"], env)
        missing_file = self.cli("pf-node", ["--token-file", str(self.root / "missing"), "node"], env)
        self.assertNotEqual(conflict.returncode, 0)
        self.assertNotEqual(missing_file.returncode, 0)
        self.assertEqual(calls, [])
        explicit = self.cli("pf-node", ["--token-file", str(self.credential), "node"], env)
        self.assertEqual(explicit.returncode, 0, explicit.stderr)
        self.assertEqual(calls[0]["authorization"], "Bearer fixture-explicit-token")
        self.assertNotIn("ambient-fixture-token", conflict.stderr + missing_file.stderr + explicit.stderr)

    def test_bound_writes_and_original_request_queries_reject_changed_identity_and_redirects(self):
        sink, leaked = self.server(lambda _: (200, {}, {"unexpected": True}))
        state = {"identity": self.identity(OTHER_ID)}

        def route(call):
            if call["path"] == "/node":
                return 200, {}, state["identity"]
            if call["path"] == "/requests/original":
                return 200, {}, {"request_id": "original", "node_id": ID}
            return 307, {"Location": sink + "/sink"}, {"error": "fixture-explicit-token"}

        endpoint, calls = self.server(route)
        env = {"PF_NODE_URL": endpoint, "PF_NODE_ID": ID, "PF_NODE_TOKEN_FILE": str(self.credential)}
        args = ["--detach", "--request-id", "original", "phonefarm", "fixture"]
        mismatched = self.cli("pf-node", args, env)
        lookup = self.cli("pf-node", ["request", "original"], env)
        self.assertNotEqual(mismatched.returncode, 0)
        self.assertNotEqual(lookup.returncode, 0)
        self.assertEqual([c["path"] for c in calls], ["/node", "/node"])
        state["identity"] = self.identity(capabilities=["jobs.idempotency-v1"])
        unsupported = self.cli("pf-node", args, env)
        self.assertIn("node.target-v1", unsupported.stderr)
        self.assertTrue(all(c["method"] == "GET" for c in calls))
        state["identity"] = self.identity()
        redirected = self.cli("pf-node", args, env)
        self.assertNotEqual(redirected.returncode, 0)
        self.assertEqual(leaked, [])
        self.assertEqual(sum(c["method"] == "POST" for c in calls), 1)
        self.assertTrue(all(c["node_id"] == ID for c in calls))
        self.assertIn("fixture-host", redirected.stderr)
        self.assertIn("/fixture/data", redirected.stderr)
        self.assertIn("--url " + endpoint, redirected.stderr)
        self.assertIn("--node-id " + ID, redirected.stderr)
        self.assertNotIn("fixture-explicit-token", redirected.stderr)
        found = self.cli("pf-node", ["request", "original"], env)
        self.assertEqual(found.returncode, 0, found.stderr)
        self.assertEqual(calls[-1]["path"], "/requests/original")
        self.assertEqual(calls[-1]["node_id"], ID)

    def test_game_and_operator_actions_require_the_same_binding(self):
        state = {"identity": self.identity(OTHER_ID)}
        endpoint, calls = self.server(lambda _: (200, {}, state["identity"]))
        env = {"PF_NODE_URL": endpoint, "PF_NODE_ID": ID, "PF_NODE_TOKEN_FILE": str(self.credential)}
        game = self.cli("pf-node", ["games", "register", str(self.root / "not-opened")], env)
        self.assertIn("身份", game.stderr)
        self.assertEqual([c["path"] for c in calls], ["/node"])
        self.credential.write_text("hgag_fixture-agent")
        discovery = self.cli("pf-remote", ["--url", endpoint, "--token-file", str(self.credential), "node"])
        self.assertEqual(discovery.returncode, 0, discovery.stderr)
        self.assertEqual(calls[-1]["path"], "/remote/node")
        action = self.cli("pf-remote", ["action", "fixture-device", "tap", "--session-id", "session",
                                       "--request-id", "tap-original", "--params", '{"x":1,"y":2}'], env)
        self.assertNotEqual(action.returncode, 0)
        self.assertEqual(calls[-1]["path"], "/remote/node")
        self.assertTrue(all(c["method"] == "GET" for c in calls))
        self.assertNotIn("hgag_fixture-agent", discovery.stderr + action.stderr)

    def test_identity_connection_failure_names_url_reason_and_no_write(self):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            endpoint = f"http://127.0.0.1:{sock.getsockname()[1]}"
        result = self.cli("pf-node", ["node"], {"PF_NODE_URL": endpoint,
                                               "PF_NODE_TOKEN_FILE": str(self.credential)})
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(endpoint, result.stderr)
        self.assertIn("连接被拒绝", result.stderr)
        self.assertIn("未写入", result.stderr)

    def test_export_caches_clear_posts_to_the_clear_route(self):
        def route(call):
            if call["path"] == "/node":
                return 200, {}, self.identity(capabilities=["node.target-v1", "jobs.export-cache-cleanup-v1"])
            return 200, {}, {"complete": True}

        endpoint, calls = self.server(route)
        env = {"PF_NODE_URL": endpoint, "PF_NODE_ID": ID, "PF_NODE_TOKEN_FILE": str(self.credential)}
        result = self.cli("pf-node", ["export-caches", "--clear"], env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(calls[-1]["method"], "POST")
        self.assertEqual(calls[-1]["path"], "/export-caches/clear")
        self.assertEqual(json.loads(calls[-1]["body"]), {})



if __name__ == "__main__":
    unittest.main()
