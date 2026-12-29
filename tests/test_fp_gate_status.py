"""fp-gate: GET /api/status and the scheduled re-crawl (fp_gate.Crawler over fp_crawl.crawl).
No ffmpeg / chromaprint: fp_lib.analyze and read_tags are stubbed; the sqlite index is real.

    python3 -m unittest discover -s tests -v        (from the repo root)
"""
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
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.dirname(HERE))

import fp_crawl  # noqa: E402
import fp_gate  # noqa: E402
import fp_lib  # noqa: E402

COOKIE = "neon_session=" + "a" * 32


def fake_info(_path=None):
    return {"peaks": bytes(range(200)) * 5, "fingerprint": [1, 2, 3, 4], "duration": 180.0}


class GateStatusBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="fp-status-")
        self.lib = os.path.join(self.tmp, "music")
        self.staging = os.path.join(self.tmp, "staging")
        os.makedirs(self.lib)
        os.makedirs(self.staging)
        self.db = os.path.join(self.tmp, "fingerprints.db")
        os.environ["FP_LIBRARY"] = self.lib
        os.environ["FP_STAGING"] = self.staging
        os.environ["FP_DB"] = self.db
        os.environ["FP_HTTP_PORT"] = "0"
        self.cfg = fp_gate.Config()
        self._saved = (fp_lib.analyze, fp_lib.read_tags, fp_gate.valid_user)
        fp_lib.analyze = lambda path, buckets=fp_lib.PEAK_BUCKETS: fake_info(path)
        fp_lib.read_tags = lambda path: ("Artist", os.path.basename(path))
        # session check: a cookie means signed in (the real one asks the music server)
        fp_gate.valid_user = lambda base, u, t, s, cookie=None: bool(cookie)
        self.server = None

    def tearDown(self):
        fp_lib.analyze, fp_lib.read_tags, fp_gate.valid_user = self._saved
        if self.server:
            self.server.shutdown()
            self.server.server_close()
        for k in ("FP_LIBRARY", "FP_STAGING", "FP_DB", "FP_HTTP_PORT"):
            os.environ.pop(k, None)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def add(self, name):
        p = os.path.join(self.lib, name)
        with open(p, "wb") as f:
            f.write(b"x" * 64)
        return p

    def serve(self, crawler=None):
        handler = type("H", (fp_gate.QuarantineHandler,), {"cfg": self.cfg, "crawler": crawler})
        self.server = fp_gate.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        return "http://127.0.0.1:%d" % self.server.server_address[1]

    def get(self, url, cookie=COOKIE):
        req = urllib.request.Request(url, headers={"Cookie": cookie} if cookie else {})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())


class TestStatus(GateStatusBase):
    def test_shape_counts_and_paths_with_peaks_only(self):
        for n in ("A - 1.mp3", "B - 2.mp3"):
            self.add(n)
        fp_crawl.crawl(self.lib, self.db, out=lambda line: None)
        conn = fp_lib.open_db(self.db)       # a row the waveform route cannot serve
        conn.execute("INSERT INTO track(path, peaks) VALUES (?, NULL)", (self.lib + "/C - 3.mp3",))
        conn.commit()
        conn.close()
        base = self.serve(fp_gate.Crawler(self.cfg))
        code, doc = self.get(base + "/api/status")
        self.assertEqual(code, 200)
        self.assertEqual(doc["indexed"], 3)
        self.assertEqual(doc["withoutPeaks"], 1)
        self.assertEqual(doc["paths"], [self.lib + "/A - 1.mp3", self.lib + "/B - 2.mp3"])
        self.assertEqual(doc["library"], self.lib)
        self.assertEqual(doc["db"], self.db)
        self.assertEqual(set(doc["crawl"]) >= {"running", "lastStart", "lastEnd", "added", "removed"}, True)
        self.assertFalse(doc["crawl"]["running"])

    def test_requires_a_session(self):
        fp_lib.open_db(self.db).close()
        base = self.serve()
        code, doc = self.get(base + "/api/status", cookie=None)
        self.assertEqual(code, 403)
        self.assertNotIn("paths", doc)


class TestCrawler(GateStatusBase):
    def test_reports_added_removed_and_last_times(self):
        self.add("A - 1.mp3")
        gone = self.add("B - 2.mp3")
        cr = fp_gate.Crawler(self.cfg)
        st = cr.run_now()
        self.assertEqual((st["added"], st["removed"]), (2, 0))
        os.unlink(gone)
        self.add("C - 3.mp3")
        st = cr.run_now()
        self.assertEqual((st["added"], st["removed"], st["unchanged"]), (1, 1, 1))
        snap = cr.snapshot()
        self.assertFalse(snap["running"])
        self.assertEqual((snap["added"], snap["removed"]), (1, 1))
        self.assertIsNotNone(snap["lastStart"])
        self.assertGreaterEqual(snap["lastEnd"], snap["lastStart"])

    def test_never_two_crawls_at_once(self):
        gate, entered = threading.Event(), threading.Event()
        calls = []

        def slow_crawl(root, db, out=None):
            calls.append(root)
            entered.set()
            gate.wait(10)
            return {"files": 0, "added": 0, "unchanged": 0, "failed": 0, "removed": 0,
                    "indexed": 0, "seconds": 0.0}

        cr = fp_gate.Crawler(self.cfg, crawl=slow_crawl)
        t = threading.Thread(target=cr.run_now)
        t.start()
        self.assertTrue(entered.wait(5))
        self.assertTrue(cr.snapshot()["running"])
        self.assertIsNone(cr.run_now())          # skipped, not queued
        gate.set()
        t.join(5)
        self.assertEqual(len(calls), 1)
        self.assertFalse(cr.snapshot()["running"])

    def test_failure_is_recorded_and_the_lock_released(self):
        def boom(root, db, out=None):
            raise RuntimeError("disk gone")
        cr = fp_gate.Crawler(self.cfg, crawl=boom)
        self.assertIsNone(cr.run_now())
        self.assertIn("disk gone", cr.snapshot()["error"])
        self.assertFalse(cr.snapshot()["running"])
        self.assertTrue(cr._busy.acquire(blocking=False))

    def test_interval_zero_disables_the_thread(self):
        self.cfg.crawl_interval = 0
        self.assertIsNone(fp_gate.Crawler(self.cfg).start())

    def test_waveform_stays_responsive_while_a_crawl_runs(self):
        self.add("A - 1.mp3")
        fp_crawl.crawl(self.lib, self.db, out=lambda line: None)   # A is indexed
        for i in range(6):
            self.add("New %d.mp3" % i)

        def slow_analyze(path, buckets=fp_lib.PEAK_BUCKETS):
            time.sleep(0.4)                       # a decode: no DB lock may be held here
            return fake_info(path)
        fp_lib.analyze = slow_analyze
        cr = fp_gate.Crawler(self.cfg)
        base = self.serve(cr)
        t = threading.Thread(target=cr.run_now)
        t.start()
        time.sleep(0.2)
        worst = 0.0
        seen_running = False
        while t.is_alive():
            t0 = time.monotonic()
            code, doc = self.get(base + "/api/waveform?path=" + urllib.request.quote("A - 1.mp3"))
            worst = max(worst, time.monotonic() - t0)
            self.assertEqual(code, 200)
            self.assertEqual(doc["buckets"], 1000)
            code, st = self.get(base + "/api/status")
            self.assertEqual(code, 200)
            seen_running = seen_running or st["crawl"]["running"]
            time.sleep(0.05)
        t.join()
        self.assertTrue(seen_running)
        self.assertLess(worst, 0.3, "waveform blocked behind the crawl for %.2fs" % worst)
        self.assertEqual(cr.snapshot()["added"], 6)


if __name__ == "__main__":
    unittest.main()
