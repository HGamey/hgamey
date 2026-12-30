"""Read-only /dash/meeting/ static bundle serving, auth redirect, and path-traversal protection."""
import collections
import http.client
from http.server import ThreadingHTTPServer
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import dash
from node_service import Jobs, make_handler

ADMIN = "meeting-admin-token"
VIEW = "meeting-view-password"
STEER = "meeting-steer-password"
BROWSER_ACCEPT = "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"


class NoDevices:
    def snapshot(self):
        return {"devices": [], "deferred": False}

    def request(self, *a, **kw):
        return self.snapshot()

    def history(self):
        return {}


class DashMeetingTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.jobs = Jobs(str(self.root / "node"), {"fixture": (sys.executable, str(self.root))})
        self.addCleanup(self.jobs._read_root.close)
        self.jobs.leases.snapshot = lambda **kw: {"status": "clear", "error": None}

        self.meeting_dir = self.root / "_dash" / "meeting"
        (self.meeting_dir / "sub").mkdir(parents=True)
        (self.meeting_dir / "MEETING.html").write_text(
            '<!doctype html><script src="meeting.js"></script><img src="sub/pic.png">',
            encoding="utf-8",
        )
        (self.meeting_dir / "meeting.js").write_text("console.log('ok');", encoding="utf-8")
        (self.meeting_dir / "sub" / "pic.png").write_bytes(b"\x89PNG\r\n\x1a\nfake")
        (self.meeting_dir / "disallowed.py").write_text("secret = 1\n", encoding="utf-8")
        self.secret = self.root / "secret.txt"
        self.secret.write_text("TOP_SECRET", encoding="utf-8")
        os.symlink(str(self.secret), str(self.meeting_dir / "escape.txt"))

        board = dash.Dash.__new__(dash.Dash)
        board._pass = lambda: VIEW
        board._steer_pass = lambda: STEER
        board.job_service = self.jobs
        board.last_view, board.wake, board.monitor = 0, threading.Event(), NoDevices()
        board.fails = collections.defaultdict(list)
        board._lan_plain = True
        board.showcase_dir = str(self.root / "showcase")
        board.meeting_dir = str(self.meeting_dir)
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

    def test_unauthed_redirects_to_login_and_returns_to_meeting(self):
        for path in ("/dash/meeting/", "/dash/meeting"):
            with self.subTest(path=path):
                st, hdrs, _ = self.req("GET", path, headers={"Accept": BROWSER_ACCEPT})
                self.assertEqual(st, 303)
                parsed = urlparse(hdrs.get("Location", ""))
                self.assertEqual(parsed.path, "/dash/login")
                self.assertEqual(parse_qs(parsed.query).get("next"), ["/dash/meeting"])

        st, loc, cookie = self._login("/dash/meeting")
        self.assertEqual((st, loc), (303, "/dash/meeting"))
        self.assertTrue(cookie.startswith(f"{dash.COOKIE}="))

        # Trailing-slash normalization 302
        st2, hdrs2, _ = self.req("GET", loc, headers={"Cookie": cookie})
        self.assertEqual(st2, 302)
        self.assertEqual(hdrs2.get("Location"), "/dash/meeting/")

        # Authenticated index returns MEETING.html
        st3, hdrs3, body3 = self.req("GET", "/dash/meeting/", headers={"Cookie": cookie})
        self.assertEqual(st3, 200)
        self.assertIn("text/html", hdrs3.get("Content-Type", ""))
        self.assertEqual(hdrs3.get("Cache-Control"), "no-store")
        self.assertIn(b"meeting.js", body3)

    def test_tuesday_login_returns_to_builtin_review_even_with_custom_index(self):
        path = "/dash/meeting/tuesday"
        status, headers, _ = self.req("GET", path, headers={"Accept": BROWSER_ACCEPT})
        self.assertEqual(status, 303)
        self.assertEqual(parse_qs(urlparse(headers["Location"]).query)["next"], [path])
        status, location, cookie = self._login(path)
        self.assertEqual((status, location), (303, path))
        status, _, body = self.req("GET", location, headers={"Cookie": cookie})
        self.assertEqual(status, 200)
        self.assertIn(b"meeting-tuesday.js", body)
        self.assertNotIn(b"meeting.js", body)

    def test_assets_and_traversal_protection(self):
        _, _, cookie = self._login("/dash/meeting")
        hdrs_auth = {"Cookie": cookie}

        # Redirect preserves query string
        st_q, h_q, _ = self.req("GET", "/dash/meeting?view=compact", headers=hdrs_auth)
        self.assertEqual(st_q, 302)
        self.assertEqual(h_q.get("Location"), "/dash/meeting/?view=compact")

        # JS asset served with no-store
        st_js, h_js, body_js = self.req("GET", "/dash/meeting/meeting.js", headers=hdrs_auth)
        self.assertEqual(st_js, 200)
        self.assertIn("text/javascript", h_js.get("Content-Type", ""))
        self.assertEqual(h_js.get("Cache-Control"), "no-store")
        self.assertEqual(body_js, b"console.log('ok');")

        # PNG asset served with private cache
        st_png, h_png, body_png = self.req("GET", "/dash/meeting/sub/pic.png", headers=hdrs_auth)
        self.assertEqual(st_png, 200)
        self.assertEqual(h_png.get("Content-Type"), "image/png")
        self.assertEqual(h_png.get("Cache-Control"), "private, max-age=3600")
        self.assertEqual(body_png, b"\x89PNG\r\n\x1a\nfake")

        # Requirements, home, and datasets pages expose evergreen entry links to /dash/meeting/
        st_req, _, body_req = self.req("GET", "/dash/requirements", headers=hdrs_auth)
        self.assertEqual(st_req, 200)
        self.assertIn(b'href="/dash/meeting/"', body_req)

        st_home, _, body_home = self.req("GET", "/dash", headers=hdrs_auth)
        self.assertEqual(st_home, 200)
        self.assertIn('<a href="/dash/meeting/">出厂评审 ↗</a>'.encode("utf-8"), body_home)
        self.assertNotIn("周二".encode("utf-8"), body_home)
        self.assertNotIn(b"/dash/meeting/tuesday", body_home)

        st_ds, _, body_ds = self.req("GET", "/dash/datasets", headers=hdrs_auth)
        self.assertEqual(st_ds, 200)
        self.assertIn('<a href="/dash/meeting/">出厂评审</a>'.encode("utf-8"), body_ds)
        self.assertNotIn("周二".encode("utf-8"), body_ds)
        self.assertNotIn(b"/dash/meeting/tuesday", body_ds)

        # Static HTML/JS under dash_static must contain no stale weekday meeting copy
        static_dir = Path(__file__).resolve().parents[1] / "dash_static"
        for asset in sorted(static_dir.iterdir()):
            if asset.suffix not in (".html", ".js"):
                continue
            text = asset.read_text(encoding="utf-8")
            for forbidden in ("周二", "审评", "/dash/meeting/tuesday"):
                self.assertNotIn(forbidden, text, f"stale wording {forbidden!r} in {asset.name}")

        # Traversal, symlink escape, disallowed extension, and missing files all fail closed with 404
        bad_paths = [
            "/dash/meeting/../secret.txt",
            "/dash/meeting/%2e%2e/secret.txt",
            "/dash/meeting/sub/%2e%2e/%2e%2e/secret.txt",
            "/dash/meeting/sub/..%2f..%2fsecret.txt",
            "/dash/meeting/escape.txt",
            "/dash/meeting/disallowed.py",
            "/dash/meeting/missing.png",
            "/dash/meeting//MEETING.html",
            "/dash/meeting/sub/",
        ]
        for bad in bad_paths:
            with self.subTest(bad=bad):
                st, _, body = self.req("GET", bad, headers=hdrs_auth)
                self.assertEqual(st, 404)
                self.assertNotIn(b"TOP_SECRET", body)


if __name__ == "__main__":
    unittest.main()
