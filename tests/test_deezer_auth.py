"""H-4: every deezer_api route except /health needs a valid Neon-Core session.

Runs the real Neon-Core (SessionBase from test_auth) and the real deezer_api Handler in-process;
only the Deezer catalogue calls, the extractor and the stores are stubbed (no network)."""
import json
import os
import sys
import threading
import unittest
import unittest.mock
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)

import deezer_api  # noqa: E402
from test_auth import SessionBase  # noqa: E402
from test_onboarding import token_cred  # noqa: E402


class _Store:
    def __init__(self):
        self.rows = []

    def list(self, limit=100, state=None):
        return list(self.rows)

    def find_active(self, url):
        return None

    def create(self, artist, title, url, state="queued", job_ref=None, error=None):
        row = {"id": len(self.rows) + 1, "artist": artist, "title": title, "deezer_url": url,
               "state": state, "job_ref": job_ref, "error": error}
        self.rows.append(row)
        return row


class _Extractor:
    def __init__(self):
        self.enqueued, self.logins = [], []

    def enqueue(self, url):
        self.enqueued.append(url)
        return "job-1"

    def login(self, value):
        self.logins.append(value)
        return True


class _Arl:
    def status(self, extractor):
        return "valid"

    def save(self, value):
        pass


_STUBS = {
    "search_deezer": lambda q: [{"artist": "A", "title": "T"}],
    "deezer_search_all": lambda q: {"tracks": [], "artists": [], "albums": []},
    "deezer_similar": lambda artist, limit: {"tracks": [], "seed": {"artist": artist, "artistId": 1},
                                             "reason": None},
    "deezer_genres": lambda: {"genres": []},
    "deezer_hot": lambda g, limit, index: {"tracks": [], "next": None, "genre": None},
    "deezer_genre_chart": lambda gid, kind, decades=None: {"items": []},
    "deezer_genre_curated": lambda gid, decades: {"items": []},
    "deezer_artist": lambda i: {"artist": {"id": i}},
    "deezer_album": lambda i: {"album": {"id": i}},
}

GETS = ["/api/deezer?q=ab", "/api/deezer/search?q=ab", "/api/deezer/similar?artist=Abba",
        "/api/deezer/genres", "/api/deezer/hot", "/api/deezer/genre/132/albums",
        "/api/deezer/genre/132/tracks", "/api/deezer/genre/132/curated?decades=1990",
        "/api/deezer/artist/27", "/api/deezer/album/302127", "/api/downloads", "/api/arl/status"]
REQ_BODY = {"artist": "A", "title": "T", "deezer_url": "https://www.deezer.com/track/1"}
ARL_BODY = {"arl": "a" * 192}


class DeezerAuthBase(SessionBase):
    def setUp(self):
        super().setUp()
        self.dad, _, _ = self.login("dad", "dad-password")
        self.kid, _, _ = self.login()
        self.store, self.extractor = _Store(), _Extractor()
        handler = type("DZ", (deezer_api.Handler,),
                       {"store": self.store, "extractor": self.extractor, "arl": _Arl()})
        self.patches = [unittest.mock.patch.object(deezer_api, "NAVIDROME_URL", self.base),
                        unittest.mock.patch.object(deezer_api, "log", self._log)]
        self.patches += [unittest.mock.patch.object(deezer_api, k, v) for k, v in _STUBS.items()]
        for p in self.patches:
            p.start()
        self.logs = []
        self.dz = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.dz_base = f"http://127.0.0.1:{self.dz.server_address[1]}"
        threading.Thread(target=self.dz.serve_forever, daemon=True).start()

    def tearDown(self):
        self.dz.shutdown()
        self.dz.server_close()
        for p in reversed(self.patches):
            p.stop()
        super().tearDown()

    def _log(self, msg):
        self.logs.append(msg)

    def dzreq(self, method, path, body=None, cookie=None, csrf=None, ctype=None, raw=None):
        """csrf/ctype default to what the real client sends on a POST."""
        h = {}
        if cookie:
            h["Cookie"] = f"neon_session={cookie}"
        data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
        if method == "POST":
            if csrf is None:
                csrf = True
            if ctype is None:
                ctype = "application/json"
            if data is None:
                data = b"{}"
        if csrf:
            h["X-Neon-Session"] = "1"
        if ctype:
            h["Content-Type"] = ctype
        r = urllib.request.Request(self.dz_base + path, data=data, method=method, headers=h)
        try:
            with urllib.request.urlopen(r, timeout=10) as resp:
                return resp.status, json.loads(resp.read() or b"null")
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"null")


class TestDeezerAuth(DeezerAuthBase):
    def test_health_is_open(self):
        self.assertEqual(self.dzreq("GET", "/health"), (200, {"status": "ok"}))

    def test_no_session_is_401_everywhere(self):
        for path in GETS:
            st, body = self.dzreq("GET", path)
            self.assertEqual(st, 401, path)
            self.assertEqual(body, {"status": "error", "error": "authentication required"}, path)
        for path, body in (("/api/deezer-request", REQ_BODY), ("/api/arl", ARL_BODY)):
            st, b = self.dzreq("POST", path, body)
            self.assertEqual((st, b["status"]), (401, "error"), path)
        self.assertEqual(self.store.rows, [])
        self.assertEqual(self.extractor.enqueued + self.extractor.logins, [])
        self.assertTrue(any(m.startswith("DENY") and "no credentials" in m for m in self.logs))

    def test_bogus_or_ended_session_is_401(self):
        for c in ("x" * 43, "not a cookie!"):
            self.assertEqual(self.dzreq("GET", "/api/downloads", cookie=c)[0], 401, c)
        self.assertEqual(self.dzreq("POST", "/api/deezer-request", REQ_BODY, cookie="y" * 43)[0], 401)
        self.assertEqual(self.store.rows, [])

    def test_legacy_token_auth_is_refused_by_neon_core(self):
        # u/t/s are forwarded (the legacy fallback) but Neon-Core refuses token auth (error 41)
        t = token_cred("dad", "dad-password")
        q = "?u=%s&t=%s&s=%s" % (t["u"], t["t"], t["s"])
        self.assertEqual(self.dzreq("GET", "/api/downloads" + q)[0], 401)
        self.assertEqual(self.dzreq("POST", "/api/arl", dict(ARL_BODY, **t))[0], 401)
        self.assertEqual(self.extractor.logins, [])

    def test_post_without_csrf_header_is_403(self):
        for path, body in (("/api/deezer-request", REQ_BODY), ("/api/arl", ARL_BODY)):
            st, b = self.dzreq("POST", path, body, cookie=self.dad, csrf=False)
            self.assertEqual((st, b["status"]), (403, "error"), path)
        self.assertEqual(self.store.rows, [])
        self.assertEqual(self.extractor.logins, [])

    def test_post_wrong_content_type_is_415(self):
        raw = json.dumps(REQ_BODY).encode()
        for ct in ("text/plain", "application/x-www-form-urlencoded", "multipart/form-data; boundary=x",
                   "", "application/jsonx"):
            for path in ("/api/deezer-request", "/api/arl"):
                st, b = self.dzreq("POST", path, raw=raw, cookie=self.dad, ctype=ct or False)
                self.assertEqual((st, b["status"]), (415, "error"), (path, ct))
        self.assertEqual(self.store.rows, [])
        # parameters on the JSON media type are fine
        st, _ = self.dzreq("POST", "/api/deezer-request", REQ_BODY, cookie=self.kid,
                           ctype="application/json; charset=utf-8")
        self.assertEqual(st, 200)

    def test_non_admin_session_reads_and_requests_but_not_arl(self):
        for path in GETS:
            st, body = self.dzreq("GET", path, cookie=self.kid)
            self.assertEqual(st, 200, (path, body))
        self.assertEqual(self.dzreq("GET", "/api/arl/status", cookie=self.kid)[1], {"status": "valid"})
        st, body = self.dzreq("POST", "/api/deezer-request", REQ_BODY, cookie=self.kid)
        self.assertEqual((st, body["status"]), (200, "downloading"))
        self.assertEqual(self.extractor.enqueued, [REQ_BODY["deezer_url"]])
        st, body = self.dzreq("POST", "/api/arl", ARL_BODY, cookie=self.kid)
        self.assertEqual((st, body), (403, {"status": "error", "error": "admin required"}))
        self.assertEqual(self.extractor.logins, [])
        self.assertTrue(any(m.startswith("DENY") and "admin required" in m for m in self.logs))

    def test_admin_can_set_arl(self):
        self.assertEqual(self.dzreq("POST", "/api/arl", ARL_BODY, cookie=self.dad), (200, {"status": "ok"}))
        self.assertEqual(self.extractor.logins, [ARL_BODY["arl"]])

    def test_core_unreachable_fails_closed(self):
        with unittest.mock.patch.object(deezer_api, "NAVIDROME_URL", "http://127.0.0.1:9"):
            self.assertEqual(self.dzreq("GET", "/api/downloads", cookie=self.kid)[0], 503)
            self.assertEqual(self.dzreq("POST", "/api/deezer-request", REQ_BODY, cookie=self.kid)[0], 503)
        self.assertEqual(self.store.rows, [])


class TestFailClosed(DeezerAuthBase):
    def test_unlisted_route_is_denied(self):
        for m, path in (("GET", "/api/secret"), ("GET", "/api/deezer/artist/x"), ("POST", "/api/secret"),
                        ("POST", "/api/downloads"), ("GET", "/api/deezer-request")):
            self.assertEqual(self.dzreq(m, path)[0], 401, (m, path))
            self.assertEqual(self.dzreq(m, path, cookie=self.kid)[0], 404, (m, path))

    def test_handler_not_in_table_is_unreachable(self):
        # A handler method that was written but never registered can't be reached by any path.
        called = []
        sub = type("DZ2", (self.dz.RequestHandlerClass,),
                   {"_get_secret": lambda self, parsed, match: called.append(1) or self._send(200, {})})
        self.dz.RequestHandlerClass = sub
        for c in (None, self.kid, self.dad):
            self.assertIn(self.dzreq("GET", "/api/secret", cookie=c)[0], (401, 404))
        self.assertEqual(called, [])

    def test_route_with_missing_or_unknown_guard_is_denied(self):
        called = []
        routes = deezer_api.Handler._ROUTES + (("GET", "/api/new", None, "_get_new"),
                                               ("GET", "/api/typo", "sesion", "_get_new"))
        sub = type("DZ3", (self.dz.RequestHandlerClass,),
                   {"_ROUTES": routes,
                    "_get_new": lambda self, parsed, match: called.append(1) or self._send(200, {})})
        self.dz.RequestHandlerClass = sub
        for path in ("/api/new", "/api/typo"):
            for c in (None, self.kid, self.dad):
                st, body = self.dzreq("GET", path, cookie=c)
                self.assertEqual((st, body["status"]), (403, "error"), (path, c))
        self.assertEqual(called, [])

    def test_route_table_guards(self):
        guards = {(m, getattr(p, "pattern", p)): g for m, p, g, _ in deezer_api.Handler._ROUTES}
        open_routes = [k for k, g in guards.items() if g == deezer_api.OPEN]
        self.assertEqual(open_routes, [("GET", "/health")])
        self.assertEqual([k for k, g in guards.items() if g == deezer_api.ADMIN], [("POST", "/api/arl")])
        self.assertTrue(all(g in (deezer_api.OPEN, deezer_api.SESSION, deezer_api.ADMIN)
                            for g in guards.values()))
        for _, _, _, name in deezer_api.Handler._ROUTES:
            self.assertTrue(callable(getattr(deezer_api.Handler, name)), name)


if __name__ == "__main__":
    unittest.main()
