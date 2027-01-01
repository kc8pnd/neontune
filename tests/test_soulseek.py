"""Soulseek settings and the Core's slskd broker: secrets are write-only, everything is off/empty by
default, the proxy stays inside slskd's /api/v0/ and fails cleanly when unconfigured.

    python3 -m unittest discover -s tests -v        (from the repo root)

No real host or credential appears here: the "slskd" is a stub on 127.0.0.1 and every
credential is a random value made at run time.
"""
import json
import logging
import os
import secrets
import sys
import threading
import unittest
from unittest import mock
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)

import neon_core  # noqa: E402
import soulseek  # noqa: E402
from neon_core import ApiError  # noqa: E402
from test_auth import SessionBase  # noqa: E402

logging.getLogger().addHandler(logging.NullHandler())


def rnd():
    return "t-" + secrets.token_hex(12)


class TestSettings(SessionBase):
    def admin_cookie(self):
        return self.login("dad", "dad-password")[0]

    def put(self, cookie, body):
        st, _, raw = self.req("PUT", "/api/settings", body, cookie=cookie, csrf=True)
        return st, json.loads(raw)

    def test_defaults_are_empty_or_off(self):
        for k in neon_core.SOULSEEK_KEYS:
            self.assertIn(neon_core.SETTINGS_SCHEMA[k]["default"], ("", False), k)
            self.assertIn(self.app.setting(k), ("", False), k)

    def test_secret_never_returned_on_read(self):
        cookie = self.admin_cookie()
        pw, key = rnd(), rnd()
        st, doc = self.put(cookie, {"soulseek.password": pw, "soulseek.api_key": key,
                                    "soulseek.username": "someone", "soulseek.server": "http://127.0.0.1:9"})
        self.assertEqual(st, 200, doc)
        self.assertEqual(self.app.setting("soulseek.password"), pw)     # stored for the Core's own use
        st, _, raw = self.req("GET", "/api/settings", cookie=cookie)
        self.assertEqual(st, 200)
        for blob in (raw.decode(), json.dumps(doc)):                    # GET and the PUT reply alike
            self.assertNotIn(pw, blob)
            self.assertNotIn(key, blob)
        s = json.loads(raw)["settings"]
        self.assertEqual(s["soulseek.password"], {"set": True})
        self.assertEqual(s["soulseek.api_key"], {"set": True})
        self.assertEqual(s["soulseek.username"], "someone")
        st, doc = self.put(cookie, {"soulseek.api_key": ""})             # clearing
        self.assertEqual(doc["settings"]["soulseek.api_key"], {"set": False})

    def test_secret_not_in_logs_or_errors(self):
        cookie = self.admin_cookie()
        pw = rnd()
        with self.assertLogs(level="DEBUG") as cm:
            logging.getLogger("neon-core").info("marker")
            self.put(cookie, {"soulseek.password": pw})
            st, doc = self.put(cookie, {"soulseek.password": pw + "\n"})   # refused
        self.assertEqual(st, 400)
        self.assertNotIn(pw, json.dumps(doc))
        self.assertNotIn(pw, "\n".join(cm.output))

    def test_admin_only(self):
        kid = self.login()[0]
        st, _, raw = self.req("GET", "/api/settings", cookie=kid)
        self.assertEqual(st, 403)
        st, _, _ = self.req("PUT", "/api/settings", {"soulseek.server": "http://127.0.0.1:9"},
                            cookie=kid, csrf=True)
        self.assertEqual(st, 403)
        self.assertEqual(self.app.setting("soulseek.server"), "")
        for path in ("/api/soulseek", "/api/soulseek/v0/searches"):
            self.assertEqual(self.req("GET", path, cookie=kid)[0], 403, path)

    def test_validation(self):
        cookie = self.admin_cookie()
        for bad in ({"soulseek.server": "not a url"}, {"soulseek.server": "http://u:p@127.0.0.1:9"},
                    {"soulseek.username": 5}, {"soulseek.api_key": "x" * 2000}):
            self.assertEqual(self.put(cookie, bad)[0], 400, bad)
        st, doc = self.put(cookie, {"soulseek.enabled": True})
        self.assertEqual(st, 400)
        self.assertIn("soulseek.server", doc["error"]["message"])
        st, doc = self.put(cookie, {"soulseek.enabled": True, "soulseek.server": "http://127.0.0.1:9"})
        self.assertEqual(st, 400)
        self.assertIn("credential", doc["error"]["message"])
        self.assertFalse(self.app.setting("soulseek.enabled"))
        st, _ = self.put(cookie, {"soulseek.enabled": True, "soulseek.server": "http://127.0.0.1:9",
                                  "soulseek.api_key": rnd()})
        self.assertEqual(st, 200)
        st, doc = self.put(cookie, {"soulseek.api_key": ""})             # would leave it on with none
        self.assertEqual(st, 400)


class StubSlskd:
    """A fake slskd on 127.0.0.1 that records what reached it."""

    def __init__(self, user, password, api_key=None):
        self.user, self.password, self.api_key = user, password, api_key
        self.tokens, self.seen, self.expire_next = set(), [], False
        stub = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _reply(self, st, obj=None):
                data = json.dumps(obj).encode() if obj is not None else b""
                self.send_response(st)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def _authed(self):
                if stub.api_key and self.headers.get("X-API-Key") == stub.api_key:
                    return True
                a = self.headers.get("Authorization") or ""
                return a.startswith("Bearer ") and a[7:] in stub.tokens

            def handle_one(self):
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n)) if n else None
                stub.seen.append((self.command, self.path, dict(self.headers)))
                if self.path == "/api/v0/session" and self.command == "POST":
                    if body == {"username": stub.user, "password": stub.password}:
                        t = rnd()
                        stub.tokens.add(t)
                        return self._reply(200, {"token": t, "name": stub.user})
                    return self._reply(401, {"error": "bad login for " + stub.password})
                if not self._authed():
                    return self._reply(401, {"secret-echo": stub.password})
                if stub.expire_next:
                    stub.expire_next = False
                    stub.tokens.clear()
                    return self._reply(401)
                if self.path == "/api/v0/session":
                    return self._reply(200)
                if self.path == "/api/v0/searches" and self.command == "POST":
                    return self._reply(200, {"id": "00000000-0000-0000-0000-000000000001", "q": body})
                if self.path.startswith("/api/v0/transfers/downloads"):
                    return self._reply(200, [])
                return self._reply(500, {"trace": stub.password})

            do_GET = do_POST = do_PUT = do_DELETE = handle_one

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


class TestBroker(SessionBase):
    def setUp(self):
        super().setUp()
        # The stub can only listen on loopback here, which soulseek._base refuses in production
        # (TestBaseUrl covers that rule unpatched); these tests exercise everything after it.
        patcher = mock.patch.object(soulseek, "_local_host", lambda host: False)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.user, self.pw = "u-" + secrets.token_hex(4), rnd()
        self.slskd = StubSlskd(self.user, self.pw)
        self.cookie = self.login("dad", "dad-password")[0]

    def tearDown(self):
        self.slskd.close()
        super().tearDown()

    def api(self, method, path, body=None):
        st, _, raw = self.req(method, path, body, cookie=self.cookie, csrf=method != "GET")
        return st, raw

    def configure(self, **extra):
        body = {"soulseek.server": self.slskd.url, "soulseek.username": self.user,
                "soulseek.password": self.pw, "soulseek.enabled": True}
        body.update(extra)
        st, raw = self.api("PUT", "/api/settings", body)
        self.assertEqual(st, 200, raw)

    def test_unconfigured_and_disabled_are_clear_errors(self):
        st, raw = self.api("GET", "/api/soulseek")
        self.assertEqual(st, 200)
        s = json.loads(raw)
        self.assertEqual((s["enabled"], s["configured"], s["connected"]), (False, False, False))
        self.assertIn("Neon-Core settings", s["message"])
        for m, p in (("POST", "/api/soulseek/connect"), ("GET", "/api/soulseek/v0/transfers/downloads"),
                     ("POST", "/api/soulseek/v0/searches")):
            st, raw = self.api(m, p, {} if m == "POST" else None)
            self.assertEqual(st, 503, p)
            self.assertIn("Neon-Core settings", json.loads(raw)["error"]["message"])
        # configured but switched off: still a clean 503, and slskd is never contacted
        self.configure()
        self.api("PUT", "/api/settings", {"soulseek.enabled": False})
        st, raw = self.api("POST", "/api/soulseek/connect", {})
        self.assertEqual(st, 503)
        self.assertIn("turned off", json.loads(raw)["error"]["message"])
        self.assertEqual(self.slskd.seen, [])

    def test_connect_and_forward_never_expose_token_or_password(self):
        self.configure()
        st, raw = self.api("GET", "/api/soulseek/v0/transfers/downloads")
        self.assertEqual(st, 409)                                  # not connected yet
        st, raw = self.api("POST", "/api/soulseek/connect", {})
        self.assertEqual(st, 200, raw)
        self.assertTrue(json.loads(raw)["connected"])
        token = next(iter(self.slskd.tokens))
        for b in (raw, self.api("GET", "/api/soulseek")[1]):
            self.assertNotIn(token.encode(), b)
            self.assertNotIn(self.pw.encode(), b)
        st, raw = self.api("POST", "/api/soulseek/v0/searches", {"searchText": "x", "limit": 5})
        self.assertEqual(st, 200)
        self.assertEqual(json.loads(raw)["q"], {"searchText": "x", "limit": 5})
        self.assertNotIn(token.encode(), raw)
        # the user's own cookie is never forwarded to slskd
        for _, _, h in self.slskd.seen:
            self.assertNotIn("Cookie", h)

    def test_expired_token_is_refreshed_once(self):
        self.configure()
        self.api("POST", "/api/soulseek/connect", {})
        self.slskd.expire_next = True
        st, raw = self.api("GET", "/api/soulseek/v0/transfers/downloads")
        self.assertEqual((st, json.loads(raw)), (200, []))
        logins = [s for s in self.slskd.seen if s[:2] == ("POST", "/api/v0/session")]
        self.assertEqual(len(logins), 2)

    def test_api_key_preferred_over_login(self):
        key = rnd()
        self.slskd.api_key = key
        self.configure(**{"soulseek.api_key": key, "soulseek.password": rnd()})   # wrong login
        st, raw = self.api("POST", "/api/soulseek/connect", {})
        self.assertEqual(st, 200, raw)
        self.assertEqual(json.loads(raw)["auth"], "api_key")
        self.assertEqual(self.api("GET", "/api/soulseek/v0/transfers/downloads")[0], 200)
        self.assertFalse([s for s in self.slskd.seen if s[0] == "POST" and s[1] == "/api/v0/session"])

    def test_slskd_error_bodies_are_not_echoed(self):
        self.configure(**{"soulseek.password": rnd()})             # slskd will refuse it
        st, raw = self.api("POST", "/api/soulseek/connect", {})
        self.assertEqual(st, 502)
        self.assertIn("refused the login", json.loads(raw)["error"]["message"])
        self.assertNotIn(self.pw.encode(), raw)
        self.configure()
        self.api("POST", "/api/soulseek/connect", {})
        st, raw = self.api("DELETE", "/api/soulseek/v0/searches/abc")   # stub answers 500 + a secret
        self.assertEqual(st, 502)
        self.assertNotIn(self.pw.encode(), raw)

    def test_paths_outside_api_v0_are_refused(self):
        self.configure()
        self.api("POST", "/api/soulseek/connect", {})
        self.slskd.seen.clear()
        bad = ["session", "options", "shares", "application", "files/downloads/directories",
               "searches/../options", "searches/..", "searches/%2e%2e/options", "searches%2F..%2Foptions",
               "searches//x", "transfers/uploads", "transfers", "searches/a:b", "searches/a@b",
               "searches/%40evil.example", "..", ""]
        for sub in bad:
            st, raw = self.api("GET", "/api/soulseek/v0/" + sub)
            self.assertIn(st, (400, 404), sub)
        # another host can not be named at all: a full URL in the path is just a refused segment
        for sub in ("http://evil.example/x", "//evil.example/api/v0/searches"):
            st, _ = self.api("GET", "/api/soulseek/v0/" + sub)
            self.assertNotEqual(st, 200, sub)
        self.assertEqual(self.slskd.seen, [], "a refused path must never reach slskd")
        # a URL in the query string goes nowhere: the query is dropped, the call stays on slskd
        self.api("GET", "/api/soulseek/v0/searches?x=http://evil.example")
        self.assertEqual([s[1] for s in self.slskd.seen], ["/api/v0/searches"])

    def test_query_string_is_not_forwarded(self):
        self.configure()
        self.api("POST", "/api/soulseek/connect", {})
        self.slskd.seen.clear()
        st, _ = self.api("GET", "/api/soulseek/v0/transfers/downloads?u=dad&p=dad-password")
        self.assertEqual(st, 200)
        self.assertEqual(self.slskd.seen[0][1], "/api/v0/transfers/downloads")

    def test_settings_change_drops_the_token(self):
        self.configure()
        self.api("POST", "/api/soulseek/connect", {})
        # a new address needs its credential again in the same save (TestSecretFollowsAddress)
        st, raw = self.api("PUT", "/api/settings", {"soulseek.server": self.slskd.url + "/",
                                                    "soulseek.password": self.pw})
        self.assertEqual(st, 200, raw)
        self.assertFalse(json.loads(self.api("GET", "/api/soulseek")[1])["connected"])

    def test_unreachable_slskd_is_a_clean_502(self):
        self.configure(**{"soulseek.server": "http://127.0.0.1:1"})
        st, raw = self.api("POST", "/api/soulseek/connect", {})
        self.assertIn(st, (502, 504))
        self.assertNotIn("Traceback", raw.decode())


class TestCleanPath(unittest.TestCase):
    def test_whitelist(self):
        import soulseek
        for ok in ("searches", "searches/00000000-0000-0000-0000-000000000001/responses",
                   "transfers/downloads", "transfers/downloads/batches"):
            self.assertEqual(soulseek.clean_path(ok), ok)
        for bad in ("searches/../x", "/searches", "searches/", "searches\\x", "searches/%2e",
                    "transfers/downloadsx", None):
            with self.assertRaises(soulseek.SoulseekError):
                soulseek.clean_path(bad)


if __name__ == "__main__":
    unittest.main()
