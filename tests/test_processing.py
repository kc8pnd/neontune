"""GET /api/processing: per-pass coverage. A real Neon-Core over HTTP and a real fp-gate HTTP
handler in front of a real sqlite index; the gate checks the forwarded neon_session cookie
against this Core (no shared secret). Synthetic library (tests/libfixture.py), no ffmpeg.

    python3 -m unittest discover -s tests -v        (from the repo root)
"""
import json
import logging
import os
import socket
import sys
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from http.server import ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)

import fp_gate  # noqa: E402
import fp_lib  # noqa: E402
import libfixture as fx  # noqa: E402
import neon_core  # noqa: E402
from test_onboarding import HttpBase  # noqa: E402

logging.getLogger().addHandler(logging.NullHandler())

PRESENT = [t for t in fx.TRACKS if not t[11]]


def closed_port_url():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return f"http://127.0.0.1:{port}"


class ProcessingBase(HttpBase):
    def setUp(self):
        super().setUp()
        fx.build(self.app, self.lib)
        self.paths = [t[6] for t in PRESENT]
        # analysis state: track 0 fully done, track 1 loudness error, the rest untouched
        ids = [fx.tid(t[0]) for t in PRESENT]
        self.ids = ids
        with self.app.db_lock, self.app.db:
            self.app.db.execute("DELETE FROM track_analysis")     # the fixture seeds some peaks
            self.app.db.execute("INSERT INTO track_analysis(track_id, analyzed_size, analyzed_mtime_ns, "
                                "loudness_at, sonic_at) VALUES (?, 1, 1, 100, 100)", (ids[0],))
            self.app.db.execute("INSERT INTO track_analysis(track_id, analyzed_size, analyzed_mtime_ns, "
                                "loudness_error, sonic_error) VALUES (?, 1, 1, 'ffmpeg: invalid data', "
                                "'unreachable: connection refused')", (ids[1],))
        # the fp-gate's index: every present track but the last has peaks
        self.fpdb = os.path.join(self.tmp, "fingerprints.db")
        conn = fp_lib.open_db(self.fpdb)
        for rel in self.paths[:-1]:
            conn.execute("INSERT INTO track(path, peaks) VALUES (?, ?)",
                         (os.path.join(self.lib, rel), b"\x01" * 1000))
        conn.commit()
        conn.close()
        os.environ.update(FP_LIBRARY=self.lib, FP_DB=self.fpdb, FP_STAGING=os.path.join(self.tmp, "st"),
                          NAVIDROME_URL=self.base)
        cfg = fp_gate.Config()
        handler = type("G", (fp_gate.QuarantineHandler,), {"cfg": cfg, "crawler": fp_gate.Crawler(cfg)})
        self.gate_hits = []
        orig = handler.do_GET

        def counting(h):
            self.gate_hits.append(h.headers.get("Cookie"))
            return orig(h)
        handler.do_GET = counting
        self.gate = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.gate.daemon_threads = True
        threading.Thread(target=self.gate.serve_forever, daemon=True).start()
        self.app.remote = neon_core.RemoteStatus(
            gate_url=f"http://127.0.0.1:{self.gate.server_address[1]}", essentia_url="")
        self.dad = self.login(fx.USER, fx.PASSWORD)

    def tearDown(self):
        for k in ("FP_LIBRARY", "FP_DB", "FP_STAGING", "NAVIDROME_URL"):
            os.environ.pop(k, None)
        if self.gate:
            self.gate.shutdown()
            self.gate.server_close()
        super().tearDown()

    def login(self, user, pw):
        st, h, raw = self.call("POST", "/api/login", {"username": user, "password": pw})
        self.assertEqual(st, 200, raw)
        return h["Set-Cookie"].split(";")[0].split("=", 1)[1]

    def get(self, q=None, cookie=None):
        url = self.base + "/api/processing" + ("?" + urllib.parse.urlencode(q) if q else "")
        req = urllib.request.Request(url, headers={"Cookie": f"neon_session={cookie or self.dad}"})
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                return r.status, r.headers, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, e.headers, json.loads(e.read())

    def row(self, doc, tid):
        return next(t for t in doc["tracks"] if t["id"] == tid)


class TestProcessing(ProcessingBase):
    def test_shape_summary_and_per_row_flags(self):
        st, h, doc = self.get()
        self.assertEqual(st, 200, doc)
        self.assertEqual(h["Cache-Control"], "no-store")
        self.assertEqual(set(doc), {"summary", "running", "essentia", "crawl", "tracks", "total",
                                    "offset", "limit", "ingest"})
        n = len(PRESENT)
        s = doc["summary"]
        self.assertEqual((s["tracks"], s["waveform"], s["loudness"], s["sonic"]), (n, n - 1, 1, 1))
        self.assertEqual((s["loudnessErrors"], s["sonicErrors"]), (1, 1))
        self.assertEqual((s["waveformIndexed"], s["waveformWithoutPeaks"]), (n - 1, 0))
        self.assertEqual((doc["total"], doc["offset"], doc["limit"]), (n, 0, 200))
        r0 = self.row(doc, self.ids[0])
        self.assertEqual((r0["waveform"], r0["loudness"], r0["sonic"]), (True, True, True))
        self.assertEqual(set(r0), {"id", "title", "artist", "album", "waveform", "loudness", "sonic",
                                   "loudnessError", "sonicError"})
        r1 = self.row(doc, self.ids[1])
        self.assertEqual((r1["loudness"], r1["loudnessError"]), (False, "ffmpeg: invalid data"))
        self.assertTrue(r1["sonicError"].startswith("unreachable"))
        self.assertIs(self.row(doc, self.ids[-1])["waveform"], False)
        self.assertEqual(doc["running"], {"pass": None, "current": None, "done": 0, "total": 0,
                                          "startedAt": None, "etaSeconds": None, "ratePerMinute": None})
        self.assertTrue(doc["crawl"]["reachable"])
        self.assertFalse(doc["crawl"]["running"])
        self.assertEqual(doc["essentia"]["configured"], False)

    def test_cookie_is_forwarded_and_the_path_set_is_cached(self):
        self.get()
        self.get({"offset": 2})
        self.get({"incomplete": 1})
        status_hits = [c for c in self.gate_hits if c]
        self.assertEqual(len(status_hits), 1, "a second request within the TTL refetched")
        self.assertEqual(status_hits[0], f"neon_session={self.dad}")

    def test_gate_stopped_means_unknown_not_missing(self):
        self.gate.shutdown()
        self.gate.server_close()
        self.gate = None
        st, _, doc = self.get()
        self.assertEqual(st, 200)
        self.assertIsNone(doc["summary"]["waveform"])
        self.assertIsNone(doc["summary"]["waveformIndexed"])
        self.assertTrue(all(t["waveform"] is None for t in doc["tracks"]))
        self.assertFalse(doc["crawl"]["reachable"])
        self.assertIsNone(doc["crawl"]["running"])
        # an outage must not make complete tracks look incomplete
        _, _, inc = self.get({"incomplete": 1})
        self.assertNotIn(self.ids[0], [t["id"] for t in inc["tracks"]])

    def test_gate_up_then_down_after_the_cache_expires(self):
        _, _, doc = self.get()
        self.assertIs(self.row(doc, self.ids[0])["waveform"], True)
        self.gate.shutdown()
        self.gate.server_close()
        self.gate = None
        self.app.remote._gate = (0.0, None)              # the 60 s TTL has run out
        _, _, doc = self.get()
        self.assertIsNone(self.row(doc, self.ids[0])["waveform"])

    def test_admin_only(self):
        kid = self.login(fx.OTHER, fx.PASSWORD)
        st, _, doc = self.get(cookie=kid)
        self.assertEqual(st, 403)
        self.assertNotIn("tracks", doc)

    def test_incomplete_paging_and_search(self):
        _, _, doc = self.get({"incomplete": "1"})
        self.assertNotIn(self.ids[0], [t["id"] for t in doc["tracks"]])
        self.assertEqual(doc["total"], len(PRESENT) - 1)
        _, _, p1 = self.get({"limit": 2})
        _, _, p2 = self.get({"limit": 2, "offset": 2})
        self.assertEqual(len(p1["tracks"]), 2)
        self.assertFalse({t["id"] for t in p1["tracks"]} & {t["id"] for t in p2["tracks"]})
        _, _, big = self.get({"limit": 100000})
        self.assertEqual(big["limit"], 500)
        title = PRESENT[0][1]
        _, _, found = self.get({"q": title[:4].upper()})
        self.assertIn(self.ids[0], [t["id"] for t in found["tracks"]])
        self.assertTrue(all(title[:4].lower() in (t["title"] + t["artist"]).lower() for t in found["tracks"]))
        st, _, bad = self.get({"limit": "x"})
        self.assertEqual(st, 400)

    def test_running_names_the_current_track_and_extrapolates(self):
        sc = self.app.scanner
        sc._set(phase="peaks", analysisDone=10, analysisPending=30, analysisCurrent=self.ids[2],
                analysisStarted=int(time.time()) - 20, analysisStartedMono=time.monotonic() - 20)
        try:
            _, _, doc = self.get()
        finally:
            sc._set(phase="idle", analysisCurrent=None)
        r = doc["running"]
        self.assertEqual(r["pass"], "analysis")
        self.assertEqual((r["done"], r["total"]), (10, 40))
        self.assertEqual(r["current"], {"id": self.ids[2], "title": PRESENT[2][1],
                                        "artist": self.row(doc, self.ids[2])["artist"]})
        self.assertAlmostEqual(r["etaSeconds"], 60, delta=3)     # 10 per 20 s, 30 left
        self.assertAlmostEqual(r["ratePerMinute"], 30, delta=2)

    def test_no_rate_no_eta(self):
        sc = self.app.scanner
        sc._set(phase="peaks", analysisDone=0, analysisPending=30, analysisCurrent=None,
                analysisStarted=int(time.time()), analysisStartedMono=time.monotonic())
        try:
            _, _, doc = self.get()
        finally:
            sc._set(phase="idle")
        self.assertEqual(doc["running"]["pass"], "analysis")
        self.assertIsNone(doc["running"]["etaSeconds"])
        self.assertIsNone(doc["running"]["current"])

    def test_essentia_block(self):
        self.app.remote = neon_core.RemoteStatus(gate_url=self.app.remote.gate_url,
                                                 essentia_url=closed_port_url())
        _, _, doc = self.get()
        self.assertEqual(doc["essentia"], {"configured": True, "reachable": False, "queue": None,
                                           "busy": None})
        self.app.remote.fetch = lambda url, headers=None: (
            {"analysed": 5, "errors": 0, "queue": 2, "busy": True} if url.endswith("/status") else None)
        self.app.remote._ess = (0.0, None)
        _, _, doc = self.get()
        self.assertEqual((doc["essentia"]["reachable"], doc["essentia"]["queue"], doc["essentia"]["busy"]),
                         (True, 2, True))


from test_sonic import SonicBase  # noqa: E402


class TestScannerExposesCurrentTrack(SonicBase):
    def test_analysis_current_set_during_and_cleared_after(self):
        seen = []
        stub = self.sonic

        def watching(path):
            st = self.sc.snapshot()
            seen.append((st["analysisCurrent"], st["analysisStarted"] is not None))
            return stub(path)
        self.sc.analyze_sonic = watching
        self.sc.run(full=False)
        with self.db() as c:
            ids = {r[0] for r in c.execute("SELECT id FROM track WHERE missing = 0")}
        self.assertEqual({tid for tid, _ in seen}, ids)
        self.assertTrue(all(started for _, started in seen))
        self.assertIsNone(self.sc.snapshot()["analysisCurrent"])


if __name__ == "__main__":
    unittest.main()
