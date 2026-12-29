"""Tempo/style/embedding: the scanner's sidecar step (resumable, per-track commits, sidecar-down
behaviour), the HTTP client against a fake sidecar, and the song-object extension.
No Essentia and no ffmpeg: the sidecar is stubbed.

    python3 -m unittest discover -s tests -v        (from the repo root)
"""
import base64
import json
import math
import os
import random
import struct
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.dirname(HERE))

import neon_core  # noqa: E402
import scanner  # noqa: E402
from test_scanner import ScannerTestBase, mp3  # noqa: E402


def vec_for(name, dims=1280):
    """A deterministic embedding per file name: the first letter picks a 'style' direction."""
    rnd = random.Random(name)
    base = random.Random(name[0])
    return [abs(base.gauss(0, 1)) + 0.15 * abs(rnd.gauss(0, 1)) for _ in range(dims)]


def sidecar_reply(name, bpm=120.0):
    emb = struct.pack("<1280f", *vec_for(name))
    return {"bpm": bpm, "key": "A", "scale": "minor", "keyStrength": 0.7,
            "styles": [{"name": "Electronic---House", "p": 0.61}, {"name": "Electronic---Techno", "p": 0.2}],
            "danceability": 0.83, "embedding": base64.b64encode(emb).decode("ascii"), "dims": 1280,
            "model": "discogs-effnet-bs64-1", "version": 1}


class StubSonic:
    """Stands in for scanner.essentia_analyze: basename -> reply | Exception."""

    def __init__(self):
        self.table = {}
        self.calls = []

    def __call__(self, path):
        b = os.path.basename(path)
        self.calls.append(b)
        v = self.table.get(b, "default")
        if isinstance(v, Exception):
            raise v
        return scanner.parse_sonic(sidecar_reply(b) if v == "default" else v)


class SonicBase(ScannerTestBase):
    FILES = ("A - 1.mp3", "A - 2.mp3", "B - 1.mp3")

    def make_scanner(self):
        self.sonic = StubSonic()
        return scanner.Scanner(self.db_path, probe=self.tools.probe, extract_art=self.tools.extract_art,
                               decode_peaks=self.tools.decode_peaks, measure_loudness=lambda p: (-14.0, -1.0, 5.0),
                               analyze_sonic=self.sonic)

    def setUp(self):
        super().setUp()
        self.add("A - 1.mp3", mp3("One", album="Alb"))
        self.add("A - 2.mp3", mp3("Two", album="Alb"))
        self.add("B - 1.mp3", mp3("Bare", artist="Bee", album="Bare"))

    def analysis(self, path):
        with self.db() as c:
            return c.execute("SELECT a.* FROM track_analysis a JOIN track t ON t.id = a.track_id "
                             "WHERE t.path = ?", (path,)).fetchone()


class TestSonicPass(SonicBase):
    def test_stores_packed_embedding_and_descriptors(self):
        self.sc.run()
        a = self.analysis("A - 1.mp3")
        self.assertEqual(len(a["embedding"]), 1280 * 4)               # packed float32, not JSON
        self.assertIsInstance(a["embedding"], bytes)
        got = struct.unpack("<1280f", a["embedding"])
        self.assertAlmostEqual(got[7], vec_for("A - 1.mp3")[7], places=5)
        self.assertEqual((a["bpm"], a["musical_key"], a["danceability"]), (120.0, "A minor", 0.83))
        self.assertEqual(json.loads(a["style"])[0], {"name": "Electronic---House", "p": 0.61})
        self.assertIsNotNone(a["sonic_at"])
        self.assertIsNone(a["sonic_error"])
        self.assertIsNotNone(a["peaks"])                               # the rest of the pass still ran
        self.assertIsNotNone(a["loudness_at"])

    def test_resumable_never_remeasures_and_redoes_changed_file(self):
        self.sc.run()
        self.assertEqual(sorted(self.sonic.calls), sorted(self.FILES))
        self.sonic.calls.clear()
        self.sc.run()
        self.sc.run(full=True)
        self.assertEqual(self.sonic.calls, [])
        self.add("A - 2.mp3", mp3("Two", album="Alb"), content=b"y" * 20)
        self.sc.run()
        self.assertEqual(self.sonic.calls, ["A - 2.mp3"])

    def test_interrupted_pass_resumes_with_per_track_commits(self):
        real = self.sc._interrupt_requested
        self.sc._interrupt_requested = lambda: len(self.sonic.calls) >= 1 or real()
        self.sc.run()
        done = [p for p in self.FILES if self.analysis(p) and self.analysis(p)["sonic_at"]]
        self.assertEqual(len(done), 1)                                 # committed before the interrupt
        self.sc._interrupt_requested = real
        self.sonic.calls.clear()
        self.sc.run()
        self.assertEqual(sorted(self.sonic.calls), sorted(set(self.FILES) - set(done)))

    def test_track_failure_stored_retried_only_on_full(self):
        self.sonic.table["B - 1.mp3"] = ValueError("HTTP 422: analysis failed: cannot decode")
        self.sc.run()
        b = self.analysis("B - 1.mp3")
        self.assertIn("cannot decode", b["sonic_error"])
        self.assertIsNone(b["embedding"])
        self.assertIsNone(b["sonic_at"])
        self.sonic.calls.clear()
        self.sc.run()
        self.assertEqual(self.sonic.calls, [])
        del self.sonic.table["B - 1.mp3"]
        self.sc.run(full=True)
        self.assertEqual(self.sonic.calls, ["B - 1.mp3"])
        self.assertIsNotNone(self.analysis("B - 1.mp3")["embedding"])

    def test_sidecar_down_never_stops_the_scan_and_any_pass_retries(self):
        for f in self.FILES:
            self.sonic.table[f] = scanner.SonicUnavailable("connection refused")
        res = self.sc.run()
        self.assertIsNone(res["error"])
        self.assertEqual(len(self.sonic.calls), 1)                     # gave up on it for this pass
        for f in self.FILES:
            a = self.analysis(f)
            self.assertIsNotNone(a["peaks"])                           # peaks/loudness unaffected
            self.assertIsNone(a["embedding"])
        first = self.analysis(self.FILES[0])["sonic_error"]
        self.assertTrue(first.startswith(scanner.SONIC_UNREACHABLE), first)
        self.sonic.table.clear()
        self.sonic.calls.clear()
        self.sc.run()                                                  # a QUICK pass retries
        self.assertEqual(sorted(self.sonic.calls), sorted(self.FILES))
        self.assertTrue(all(self.analysis(f)["embedding"] for f in self.FILES))

    def test_setting_off_and_no_url_means_no_calls(self):
        with self.db() as c:
            c.execute("UPDATE settings SET v = 'false' WHERE k = 'analysis.sonic_enabled'")
        self.sc.run()
        self.assertEqual(self.sonic.calls, [])
        plain = scanner.Scanner(self.db_path, probe=self.tools.probe, extract_art=self.tools.extract_art,
                                decode_peaks=self.tools.decode_peaks)
        self.assertIsNone(plain.analyze_sonic)                         # NEON_CORE_ESSENTIA_URL unset


class TestParseAndClient(unittest.TestCase):
    def test_parse_rejects_bad_embeddings(self):
        good = sidecar_reply("A")
        self.assertEqual(len(scanner.parse_sonic(good)["embedding"]), 5120)
        for bad in ({**good, "embedding": "!!"}, {**good, "embedding": base64.b64encode(b"\0" * 16).decode()},
                    {**good, "embedding": base64.b64encode(struct.pack("<1280f", *([0.0] * 1280))).decode()},
                    {**good, "embedding": base64.b64encode(struct.pack("<1280f", *([math.nan] * 1280))).decode()},
                    [], None):
            with self.assertRaises(ValueError):
                scanner.parse_sonic(bad)

    def test_http_client(self):
        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                code, doc = {"/m/ok.mp3": (200, sidecar_reply("ok")),
                             "/m/bad.mp3": (422, {"status": "error", "error": "analysis failed: x"}),
                             "/m/busy.mp3": (503, {"status": "error", "error": "models not loaded"})}[body["path"]]
                data = json.dumps(doc).encode()
                self.send_response(code)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
        srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        url = "http://127.0.0.1:%d" % srv.server_address[1]
        try:
            self.assertEqual(scanner.essentia_analyze("/m/ok.mp3", url=url)["musical_key"], "A minor")
            with self.assertRaises(ValueError):
                scanner.essentia_analyze("/m/bad.mp3", url=url)
            with self.assertRaises(scanner.SonicUnavailable):
                scanner.essentia_analyze("/m/busy.mp3", url=url)
        finally:
            srv.shutdown()
            srv.server_close()
        with self.assertRaises(scanner.SonicUnavailable):            # nothing listening
            scanner.essentia_analyze("/m/ok.mp3", url=url, timeout=2)
        with self.assertRaises(scanner.SonicUnavailable):
            scanner.essentia_analyze("/m/ok.mp3", url="")


class TestSongExtension(SonicBase):
    def test_song_carries_bpm_and_styles(self):
        self.sonic.table["B - 1.mp3"] = ValueError("nope")
        self.sc.run()
        app = neon_core.App(self.lib, self.tmp, 0)
        try:
            user = app.db.execute('SELECT * FROM "user" LIMIT 1').fetchone()
            if user is None:
                app.db.execute('INSERT INTO "user"(username, is_admin, created) VALUES (\'t\', 1, 0)')
                user = app.db.execute('SELECT * FROM "user" LIMIT 1').fetchone()
            songs = {s["path"]: s for s in app.song_list(dict(user))}
        finally:
            app.db.close()
        a = songs["A - 1.mp3"]
        self.assertEqual(a["neonAnalysis"]["bpm"], 120.0)
        self.assertEqual((a["neonAnalysis"]["key"], a["neonAnalysis"]["scale"]), ("A", "minor"))
        self.assertEqual(a["neonAnalysis"]["styles"][0]["name"], "Electronic---House")
        self.assertEqual(a["bpm"], 120)                                # no BPM tag → measured, rounded
        self.assertNotIn("neonAnalysis", songs["B - 1.mp3"])           # not measured → no extension


if __name__ == "__main__":
    unittest.main()
