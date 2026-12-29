"""Browser unauthenticated navigation to non-/dash and HTML pages redirects 303 to /dash/login?next=...,
while CLI/API clients keep JSON 401/403 and open redirects are rejected."""
import collections
import http.client
from http.server import ThreadingHTTPServer
import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import dash
import node_service
from node_service import Jobs, make_handler

ADMIN = "browser-login-admin-token"
VIEW = "browser-login-view-pass"
STEER = "browser-login-steer-pass"
BROWSER_ACCEPT = "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"


class NoDevices:
    def snapshot(self):
        return {"devices": [], "deferred": False}

    def request(self, *a, **kw):
        return self.snapshot()

    def history(self):
        return {}


class BrowserLoginRedirectTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        self.jobs = Jobs(str(root / "node"), {"fixture": (sys.executable, str(root))})
        self.addCleanup(self.jobs._read_root.close)
        self.jobs.leases.snapshot = lambda **kw: {"status": "clear", "error": None}

        board = dash.Dash.__new__(dash.Dash)
        board._pass = lambda: VIEW
        board._steer_pass = lambda: STEER
        board.job_service = self.jobs
        board.last_view, board.wake, board.monitor = 0, threading.Event(), NoDevices()
        board.fails = collections.defaultdict(list)
        board._lan_plain = True
        board.showcase_dir = str(root / "showcase")
        self.board = board

        handler = make_handler(None, self.jobs, ADMIN, board)
        self.addCleanup(self.jobs.directory.close)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.address = self.server.server_address

    def req(self, method, path, headers=None, body=None):
        conn = http.client.HTTPConnection(*self.address, timeout=10)
        try:
            conn.request(method, path, body=body, headers=headers or {})
            resp = conn.getresponse()
            raw = resp.read()
            return resp.status, dict(resp.getheaders()), raw
        finally:
            conn.close()

    def _login(self, next_param=None):
        path = "/dash/login" + (("?" + urlencode({"next": next_param})) if next_param is not None else "")
        status, headers, _ = self.req(
            "POST", path,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            body=f"pw={VIEW}".encode(),
        )
        cookie = headers.get("Set-Cookie", "").split(";", 1)[0]
        return status, headers.get("Location"), cookie

    def test_unauthed_browser_nav_redirects_303_to_login_with_next(self):
        # Root `/` always redirects directly to `/dash` (avoiding infinite login loops with `Cookie Path=/dash`).
        nid = self.jobs.node_id
        for path, headers, expected_loc in (
            ("/", {"Accept": BROWSER_ACCEPT}, "/dash"),
            ("/", {}, "/dash"),
            (f"/?expected_node_id={nid}", {"Accept": BROWSER_ACCEPT}, f"/dash?expected_node_id={nid}"),
        ):
            with self.subTest(root_path=path, headers=headers):
                status, resp_headers, _ = self.req("GET", path, headers=headers)
                self.assertEqual(status, 303)
                self.assertEqual(resp_headers.get("Location"), expected_loc)

        cases = [
            ("/dash/api/datasets/catalog.html", {"Accept": BROWSER_ACCEPT}, "/dash/api/datasets/catalog.html"),
            ("/dash/api/datasets/catalog.html", {}, "/dash/api/datasets/catalog.html"),
            ("/datasets/catalog.html", {"Accept": BROWSER_ACCEPT}, "/datasets/catalog.html"),
            ("/datasets/catalog", {"Accept": BROWSER_ACCEPT}, "/datasets/catalog"),
            ("/requirements?group=cg", {"Accept": BROWSER_ACCEPT}, "/requirements?group=cg"),
            ("/results/missing-rid", {"Accept": BROWSER_ACCEPT}, "/results/missing-rid"),
            ("/jobs", {"Accept": BROWSER_ACCEPT}, "/jobs"),
            ("/dash/requirements", {"Accept": BROWSER_ACCEPT}, "/dash/requirements"),
        ]
        for path, headers, expected_next in cases:
            with self.subTest(path=path, headers=headers):
                status, resp_headers, _ = self.req("GET", path, headers=headers)
                self.assertEqual(status, 303)
                loc = resp_headers.get("Location", "")
                parsed = urlparse(loc)
                self.assertEqual(parsed.path, "/dash/login")
                self.assertEqual(parse_qs(parsed.query).get("next"), [expected_next])

    def test_unauthed_browser_unknown_non_dash_path_redirects_to_login_without_unsafe_next(self):
        status, headers, _ = self.req("GET", "/nonexistent-page", headers={"Accept": BROWSER_ACCEPT})
        self.assertEqual(status, 303)
        self.assertEqual(headers.get("Location"), "/dash/login")

    def test_cli_api_and_non_get_keep_json_401(self):
        api_cases = [
            ("GET", "/datasets/catalog", {}),
            ("GET", "/datasets/catalog", {"Accept": "application/json"}),
            ("GET", "/datasets/catalog", {"Accept": "*/*"}),
            ("GET", "/datasets/catalog", {"Accept": "text/html;q=0, application/json"}),
            ("GET", "/requirements", {}),
            ("GET", "/results/foo", {}),
            ("GET", "/jobs", {}),
            ("GET", "/dash/api/jobs", {}),
            ("GET", "/dash/api/jobs", {"Accept": "*/*"}),
            ("GET", "/dash/api/home", {}),
            ("GET", "/dash/api/datasets/catalog", {"Accept": "application/json"}),
            # Any Authorization header keeps JSON 401 even on / or *.html or Accept: text/html.
            ("GET", "/", {"Authorization": "Bearer wrong-token", "Accept": BROWSER_ACCEPT}),
            ("GET", "/dash/api/datasets/catalog.html", {"Authorization": "Bearer wrong-token", "Accept": BROWSER_ACCEPT}),
            ("GET", "/datasets/catalog", {"Authorization": "Bearer wrong-token", "Accept": BROWSER_ACCEPT}),
            # X-HG header (dashboard XHR) keeps JSON 401.
            ("GET", "/dash/api/datasets/catalog.html", {"X-HG": "1", "Accept": BROWSER_ACCEPT}),
            # Non-GET methods never redirect even with Accept: text/html.
            ("POST", "/results", {"Accept": BROWSER_ACCEPT, "Content-Type": "application/json"}),
            ("POST", "/dash/api/jobs", {"Accept": BROWSER_ACCEPT, "Content-Type": "application/json"}),
            ("DELETE", "/results/foo", {"Accept": BROWSER_ACCEPT}),
        ]
        for method, path, headers in api_cases:
            with self.subTest(method=method, path=path, headers=headers):
                body = b"{}" if method == "POST" else None
                status, resp_headers, raw = self.req(method, path, headers=headers, body=body)
                self.assertEqual(status, 401)
                self.assertIn("application/json", resp_headers.get("Content-Type", ""))
                data = json.loads(raw)
                self.assertIn("error", data)

    def test_login_returns_to_next_and_serves_content_without_redirect_loop(self):
        # 1) Real-browser Path=/dash flow:
        #    GET / (no cookie) -> 303 /dash -> 303 /dash/login -> POST login?next=/ -> 303 /dash -> 200 HTML.
        #    And revisiting GET / WITHOUT sending Path=/dash cookie still redirects 303 /dash -> 200 HTML (zero loop!).
        st0, h0, _ = self.req("GET", "/", headers={"Accept": BROWSER_ACCEPT})
        self.assertEqual((st0, h0.get("Location")), (303, "/dash"))
        st0b, h0b, _ = self.req("GET", "/dash", headers={"Accept": BROWSER_ACCEPT})
        self.assertEqual((st0b, h0b.get("Location")), (303, "/dash/login"))

        st, loc, cookie = self._login("/")
        self.assertEqual((st, loc), (303, "/dash"))
        self.assertTrue(cookie.startswith(f"{dash.COOKIE}="))
        # Also normalize empty next="" and root with query `/?expected_node_id=...`
        st_empty, loc_empty, _ = self._login("")
        self.assertEqual((st_empty, loc_empty), (303, "/dash"))
        st_q, loc_q, _ = self._login("/?expected_node_id=0123456789abcdef0123456789abcdef")
        self.assertEqual((st_q, loc_q), (303, "/dash?expected_node_id=0123456789abcdef0123456789abcdef"))

        # Browser hitting GET / after login does NOT attach Path=/dash cookie -> must redirect to /dash, not /dash/login!
        st2, h2, _ = self.req("GET", "/", headers={"Accept": BROWSER_ACCEPT})
        self.assertEqual((st2, h2.get("Location")), (303, "/dash"))
        st3, h3, body3 = self.req("GET", "/dash", headers={"Cookie": cookie, "Accept": BROWSER_ACCEPT})
        self.assertEqual(st3, 200)
        self.assertIn("text/html", h3.get("Content-Type", ""))
        self.assertTrue(len(body3) > 0)

        # 2) /dash/api/datasets/catalog.html -> login -> 200 HTML directly
        st, loc, cookie = self._login("/dash/api/datasets/catalog.html")
        self.assertEqual((st, loc), (303, "/dash/api/datasets/catalog.html"))
        st2, h2, body2 = self.req("GET", loc, headers={"Cookie": cookie, "Accept": BROWSER_ACCEPT})
        self.assertEqual(st2, 200)
        self.assertIn("text/html", h2.get("Content-Type", ""))
        self.assertIn(b"<html", body2.lower())

        # 3) /datasets/catalog and /requirements -> login -> 200 JSON (no redirect loop!)
        for target in ("/datasets/catalog", "/requirements"):
            with self.subTest(target=target):
                st, loc, cookie = self._login(target)
                self.assertEqual((st, loc), (303, target))
                st2, h2, body2 = self.req("GET", loc, headers={"Cookie": cookie, "Accept": BROWSER_ACCEPT})
                self.assertEqual(st2, 200)
                self.assertIn("application/json", h2.get("Content-Type", ""))
                json.loads(body2)

        # 4) Logged-in browser hitting non-allowlisted /whoami does NOT loop to /dash/login
        st2, h2, _ = self.req("GET", "/whoami", headers={"Cookie": cookie, "Accept": BROWSER_ACCEPT})
        self.assertEqual(st2, 401)
        self.assertIsNone(h2.get("Location"))

    def test_open_redirects_and_traversal_next_rejected(self):
        bad_nexts = [
            "//evil.example/dash",
            "https://evil.example/dash/jobs",
            "http://evil.example/",
            "/\\evil.example",
            "/dash/../evil",
            "/datasets/catalog/../../etc/passwd",
            "/results/%2e%2e/evil",
            "/results/%2f/evil",
            "/datasets/%2e%2e/evil",
            "/datasets/%252e%252e/evil",
            "/elsewhere",
            "/dash/login",
            "/dash/logout",
            "/datasets/catalog\r\nX-Injected: 1",
        ]
        for nxt in bad_nexts:
            with self.subTest(nxt=nxt):
                st, loc, _ = self._login(nxt)
                self.assertEqual((st, loc), (303, "/dash"))

    def test_valid_bearer_token_still_works_on_non_dash_paths(self):
        st, _, raw = self.req("GET", "/datasets/catalog", headers={"Authorization": f"Bearer {ADMIN}"})
        self.assertEqual(st, 200)
        self.assertIsInstance(json.loads(raw), dict)

    def test_headless_node_without_board_keeps_json_401(self):
        handler = make_handler(None, self.jobs, ADMIN, board=None)
        srv = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            conn = http.client.HTTPConnection(*srv.server_address, timeout=10)
            try:
                conn.request("GET", "/", headers={"Accept": BROWSER_ACCEPT})
                resp = conn.getresponse()
                body = json.loads(resp.read())
                self.assertEqual(resp.status, 401)
                self.assertIn("error", body)
            finally:
                conn.close()
        finally:
            srv.shutdown()
            srv.server_close()
            th.join(5)


if __name__ == "__main__":
    unittest.main()
