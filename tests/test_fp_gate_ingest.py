"""fp-gate: POST /api/analyze and POST /api/index (Neon-Core's ingest calls) and their auth.
No ffmpeg / chromaprint: fp_lib.analyze is stubbed; the sqlite index is real.

    python3 -m unittest discover -s tests -v        (from the repo root)
"""
import base64
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

import fp_crawl  # noqa: E402
import fp_gate  # noqa: E402
import fp_lib  # noqa: E402

TOKEN = "t" * 40
COOKIE = "neon_session=" + "a" * 32
FP = [1, 2, 3, 4, 5, 6, 7, 8, 0xFFFFFFF0]
PEAKS = bytes(range(200)) * 5


class GateIngestBase(unittest.TestCase):
    token = TOKEN

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="fp-ingest-")
        self.lib = os.path.join(self.tmp, "music")
        self.inc = os.path.join(self.tmp, "incoming")
        self.outside = os.path.join(self.tmp, "secret")
        for d in (self.lib, self.inc, self.outside):
            os.makedirs(d)
        self.db = os.path.join(self.tmp, "fingerprints.db")
        fp_lib.open_db(self.db).close()
        env = {"FP_LIBRARY": self.lib, "FP_STAGING": os.path.join(self.tmp, "staging"),
               "FP_DB": self.db, "FP_HTTP_PORT": "0", "FP_ANALYZE_ROOTS": self.inc,
               "NEON_INTERNAL_TOKEN": self.token}
        self._env = {k: os.environ.get(k) for k in env}
        os.environ.update(env)
        self.cfg = fp_gate.Config()
        self._saved = (fp_lib.analyze, fp_gate.is_admin, fp_gate.valid_user)
        self.analyzed = []

        def fake_analyze(path, buckets=fp_lib.PEAK_BUCKETS):
            self.analyzed.append(path)
            return {"peaks": PEAKS, "fingerprint": list(FP), "duration": 231.0}
        fp_lib.analyze = fake_analyze
        # a cookie of "admin" length means an admin; the real check asks the music server
        fp_gate.is_admin = lambda base, u, t, s, cookie=None: cookie == "a" * 32
        fp_gate.valid_user = lambda base, u, t, s, cookie=None: bool(cookie)
        handler = type("H", (fp_gate.QuarantineHandler,),
                       {"cfg": self.cfg, "crawler": None, "matcher": fp_gate.Matcher()})
        self.server = fp_gate.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = "http://127.0.0.1:%d" % self.server.server_address[1]

    def tearDown(self):
        fp_lib.analyze, fp_gate.is_admin, fp_gate.valid_user = self._saved
        self.server.shutdown()
        self.server.server_close()
        for k, v in self._env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.tmp, ignore_errors=True)

    def post(self, route, body, headers=None):
        h = {"Content-Type": "application/json"}
        h.update({fp_gate.INTERNAL_HEADER: TOKEN} if headers is None else headers)
        req = urllib.request.Request(self.base + route, data=json.dumps(body).encode(), headers=h,
                                     method="POST")
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def get(self, url):
        req = urllib.request.Request(self.base + url, headers={"Cookie": COOKIE})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def incoming(self, name="Artist - Song.mp3"):
        p = os.path.join(self.inc, name)
        with open(p, "wb") as f:
            f.write(b"x" * 64)
        return p

    def rows(self):
        conn = fp_lib.open_db(self.db)
        try:
            return conn.execute("SELECT path FROM track").fetchall()
        finally:
            conn.close()

    def index_body(self, path):
        return {"path": path, "peaks": base64.b64encode(PEAKS).decode(),
                "fingerprint": fp_gate.fp_encode(FP), "duration": 231, "size": 64,
                "mtime": time.time()}


class TestAuth(GateIngestBase):
    def test_token_accepted(self):
        code, doc = self.post("/api/analyze", {"path": self.incoming()})
        self.assertEqual(code, 200, doc)

    def test_wrong_token_refused_without_cookie_fallthrough(self):
        p = self.incoming()
        code, doc = self.post("/api/analyze", {"path": p},
                              {fp_gate.INTERNAL_HEADER: "x" * 40, "Cookie": COOKIE, "X-Neon-Session": "1"})
        self.assertEqual(code, 403)
        self.assertEqual(self.analyzed, [])

    def test_no_credentials_refused(self):
        for route in ("/api/analyze", "/api/index"):
            code, doc = self.post(route, {"path": self.incoming()}, {})
            self.assertEqual(code, 403, route)
        self.assertEqual(self.analyzed, [])

    def test_admin_session_needs_csrf_header(self):
        p = self.incoming()
        code, _ = self.post("/api/analyze", {"path": p}, {"Cookie": COOKIE})
        self.assertEqual(code, 403)
        code, doc = self.post("/api/analyze", {"path": p}, {"Cookie": COOKIE, "X-Neon-Session": "1"})
        self.assertEqual(code, 200, doc)

    def test_non_admin_session_refused(self):
        code, _ = self.post("/api/analyze", {"path": self.incoming()},
                            {"Cookie": "neon_session=" + "b" * 20, "X-Neon-Session": "1"})
        self.assertEqual(code, 403)


class TestTokenUnset(GateIngestBase):
    token = ""

    def test_both_routes_refuse_even_with_a_session(self):
        p = self.incoming()
        for route, body in (("/api/analyze", {"path": p}),
                            ("/api/index", self.index_body(os.path.join(self.lib, "a.mp3")))):
            for hdrs in ({fp_gate.INTERNAL_HEADER: TOKEN}, {fp_gate.INTERNAL_HEADER: ""},
                         {"Cookie": COOKIE, "X-Neon-Session": "1"}, {}):
                code, doc = self.post(route, body, hdrs)
                self.assertEqual(code, 503, (route, hdrs))
                self.assertIn("NEON_INTERNAL_TOKEN", doc["error"])
        self.assertEqual(self.analyzed, [])
        self.assertEqual(self.rows(), [])

    def test_no_default_token_in_source(self):
        with open(fp_gate.__file__, encoding="utf-8") as f:
            src = f.read()
        self.assertIn('e("NEON_INTERNAL_TOKEN") or ""', src)


class TestShortToken(GateIngestBase):
    token = "short"

    def test_short_token_disables(self):
        code, _ = self.post("/api/analyze", {"path": self.incoming()}, {fp_gate.INTERNAL_HEADER: "short"})
        self.assertEqual(code, 503)


class TestAnalyze(GateIngestBase):
    def test_empty_index_allows_and_writes_nothing(self):
        p = self.incoming()
        before = os.stat(self.db).st_mtime_ns
        code, doc = self.post("/api/analyze", {"path": p})
        self.assertEqual(code, 200, doc)
        self.assertEqual(doc["verdict"], "ALLOW")
        self.assertIsNone(doc["bestMatch"])
        self.assertEqual(doc["duration"], 231.0)
        self.assertEqual(base64.b64decode(doc["peaks"]), PEAKS)
        self.assertEqual(fp_gate.fp_decode(doc["fingerprint"]), FP)
        self.assertEqual(self.rows(), [])
        self.assertEqual(os.stat(self.db).st_mtime_ns, before)
        self.assertTrue(os.path.exists(p), "analyze must not move the file")

    def test_outside_roots_refused(self):
        secret = os.path.join(self.outside, "x.mp3")
        with open(secret, "wb") as f:
            f.write(b"x")
        for path in (secret, os.path.join(self.inc, "..", "secret", "x.mp3"),
                     os.path.join(self.lib, "x.mp3"), "/etc/passwd", self.inc):
            code, doc = self.post("/api/analyze", {"path": path})
            self.assertEqual(code, 403, (path, doc))
            self.assertIn("outside the configured roots", doc["error"])
        self.assertEqual(self.analyzed, [])

    def test_symlink_out_of_root_refused(self):
        secret = os.path.join(self.outside, "x.mp3")
        with open(secret, "wb") as f:
            f.write(b"x")
        link = os.path.join(self.inc, "link.mp3")
        os.symlink(secret, link)
        code, _ = self.post("/api/analyze", {"path": link})
        self.assertEqual(code, 403)
        self.assertEqual(self.analyzed, [])

    def test_bad_paths(self):
        cases = [({"path": "rel.mp3"}, 400), ({"path": ""}, 400), ({}, 400), ({"path": 5}, 400),
                 ({"path": self.inc + "/a\x00.mp3"}, 400),
                 ({"path": os.path.join(self.inc, "notes.txt")}, 400),
                 ({"path": os.path.join(self.inc, "missing.mp3")}, 404)]
        with open(os.path.join(self.inc, "notes.txt"), "w") as f:
            f.write("x")
        for body, want in cases:
            code, _ = self.post("/api/analyze", body)
            self.assertEqual(code, want, body)
        self.assertEqual(self.analyzed, [])

    def test_decode_failure_is_422(self):
        def boom(path, buckets=0):
            raise ValueError("empty fingerprint")
        fp_lib.analyze = boom
        code, doc = self.post("/api/analyze", {"path": self.incoming()})
        self.assertEqual(code, 422)
        self.assertIn("empty fingerprint", doc["error"])

    def test_missing_index_is_not_empty(self):
        os.remove(self.db)
        code, _ = self.post("/api/analyze", {"path": self.incoming()})
        self.assertEqual(code, 503)


class TestIndex(GateIngestBase):
    def test_index_then_waveform_then_duplicate(self):
        future = os.path.join(self.lib, "Artist - Song.mp3")
        self.assertFalse(os.path.exists(future))
        code, doc = self.post("/api/index", self.index_body(future))
        self.assertEqual(code, 200, doc)
        self.assertEqual(doc["path"], future)
        # the waveform is served before the file even exists
        code, wf = self.get("/api/waveform?path=" + urllib.request.quote("Artist - Song.mp3"))
        self.assertEqual(code, 200, wf)
        self.assertEqual(base64.b64decode(wf["peaks"]), PEAKS)
        # a second copy with the same fingerprint is now a DUPLICATE of the indexed path
        code, doc = self.post("/api/analyze", {"path": self.incoming("Copy.mp3")})
        self.assertEqual(code, 200, doc)
        self.assertEqual(doc["verdict"], "DUPLICATE")
        self.assertEqual(doc["bestMatch"]["path"], future)
        self.assertEqual(doc["bestMatch"]["score"], 1.0)
        self.assertEqual(doc["bestMatch"]["title"], "Song")

    def test_index_row_matches_arrival_shape(self):
        future = os.path.join(self.lib, "Artist - Song.mp3")
        body = self.index_body(future)
        body.update(artist="Real Artist", title="Real Title")
        self.post("/api/index", body)
        conn = fp_lib.open_db(self.db)
        r = conn.execute("SELECT artist, title, duration, size, mtime, peaks, fingerprint FROM track "
                         "WHERE path=?", (future,)).fetchone()
        conn.close()
        self.assertEqual(r[:4], ("Real Artist", "Real Title", 231.0, 64))
        self.assertAlmostEqual(r[4], body["mtime"])
        self.assertEqual(bytes(r[5]), PEAKS)
        self.assertEqual(json.loads(r[6]), FP)

    def test_index_path_must_be_in_library(self):
        for path in (os.path.join(self.inc, "a.mp3"), "/etc/x.mp3", self.lib + "/../x.mp3", ""):
            code, _ = self.post("/api/index", self.index_body(path))
            self.assertEqual(code, 400, path)
        self.assertEqual(self.rows(), [])

    def test_index_validates_payload(self):
        future = os.path.join(self.lib, "a.mp3")
        for patch in ({"peaks": "!!"}, {"peaks": ""}, {"fingerprint": "AAA="},
                      {"fingerprint": "!!"}, {"duration": -1}, {"duration": "x"},
                      {"size": -3}, {"mtime": "x"}):
            body = dict(self.index_body(future), **patch)
            code, _ = self.post("/api/index", body)
            self.assertEqual(code, 400, patch)
        self.assertEqual(self.rows(), [])

    def test_crawl_keeps_a_fresh_row_for_a_file_not_moved_yet(self):
        future = os.path.join(self.lib, "Artist - Song.mp3")
        self.post("/api/index", self.index_body(future))
        st = fp_crawl.crawl(self.lib, self.db, out=lambda line: None)
        self.assertEqual(st["removed"], 0)
        self.assertEqual(self.rows(), [(future,)])


class TestFingerprintCodec(unittest.TestCase):
    def test_roundtrip(self):
        self.assertEqual(fp_gate.fp_decode(fp_gate.fp_encode(FP)), FP)


if __name__ == "__main__":
    unittest.main()
