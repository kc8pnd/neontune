"""Computed ReplayGain from an ebur128 measurement, and the two settings additions
(api.subsonic_enabled, ui.client_url). SPEC §8.5, §6.10. No ffmpeg: the measurement is stubbed,
the parser runs on captured ffmpeg stderr.

    python3 -m unittest discover -s tests -v        (from the repo root)
"""
import json
import math
import os
import sys
import unittest
import urllib.parse
import urllib.request
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.dirname(HERE))

import neon_core  # noqa: E402
import scanner  # noqa: E402
from test_scanner import ScannerTestBase, mp3  # noqa: E402
from test_onboarding import HttpBase, cred  # noqa: E402

# Captured shape of `ffmpeg -hide_banner -nostats -v info -i x.mp3 -af ebur128=peak=true -f null -`:
# per-frame progress lines first (I: stuck at the -70 LUFS floor at the start), then the Summary.
EBUR128_STDERR = """\
Input #0, mp3, from 'sombr - Homewrecker.mp3':
  Duration: 00:03:12.05, start: 0.025057, bitrate: 320 kb/s
  Stream #0:0: Audio: mp3, 44100 Hz, stereo, fltp, 320 kb/s
Stream mapping:
  Stream #0:0 -> #0:0 (mp3 (mp3float) -> pcm_s16le (native))
[Parsed_ebur128_0 @ 0x5581c3a2c0] t: 0.0999773  TARGET:-23 LUFS    M:-120.7 S:-120.7     I: -70.0 LUFS       LRA:   0.0 LU  FTPK: -inf dBFS  TPK: -inf dBFS
[Parsed_ebur128_0 @ 0x5581c3a2c0] t: 0.199977   TARGET:-23 LUFS    M:-120.7 S:-120.7     I: -70.0 LUFS       LRA:   0.0 LU  FTPK: -inf dBFS  TPK: -inf dBFS
[Parsed_ebur128_0 @ 0x5581c3a2c0] t: 0.499977   TARGET:-23 LUFS    M: -9.8 S:-120.7     I:  -9.8 LUFS       LRA:   0.0 LU  FTPK:  0.4 dBFS  TPK:  0.4 dBFS
[Parsed_ebur128_0 @ 0x5581c3a2c0] t: 191.999977 TARGET:-23 LUFS    M: -5.1 S: -4.8     I:  -4.5 LUFS       LRA:   3.9 LU  FTPK:  1.1 dBFS  TPK:  1.2 dBFS
size=N/A time=00:03:12.05 bitrate=N/A speed= 145x
video:0kB audio:33088kB subtitle:0kB other streams:0kB global headers:0kB muxing overhead: unknown
[Parsed_ebur128_0 @ 0x5581c3a2c0] Summary:

  Integrated loudness:
    I:          -4.5 LUFS
    Threshold: -14.6 LUFS

  Loudness range:
    LRA:         3.9 LU
    Threshold: -24.6 LUFS
    LRA low:    -6.9 LUFS
    LRA high:   -3.0 LUFS

  True peak:
    Peak:        1.2 dBFS
"""


class TestEbur128Parser(unittest.TestCase):
    def test_summary_wins_over_progress_lines(self):
        lufs, tp, lra = scanner.parse_ebur128(EBUR128_STDERR)
        self.assertEqual((lufs, tp, lra), (-4.5, 1.2, 3.9))
        # the trap: the FIRST I: in the output is the -70 floor
        import re
        self.assertEqual(float(re.search(r"I:\s*(-?[\d.]+)", EBUR128_STDERR).group(1)), -70.0)
        self.assertEqual(scanner.track_gain_from_lufs(lufs), -13.5)   # = sombr's embedded tag

    def test_bytes_input_and_silence(self):
        silent = EBUR128_STDERR.replace("I:          -4.5", "I:         -70.0").replace(
            "Peak:        1.2", "Peak:       -inf")
        lufs, tp, lra = scanner.parse_ebur128(silent.encode())
        self.assertEqual((lufs, tp), (-70.0, None))
        self.assertIsNone(scanner.track_gain_from_lufs(lufs))          # silence → no gain

    def test_no_summary_is_an_error(self):
        cut = EBUR128_STDERR[:EBUR128_STDERR.index("Summary:")]
        with self.assertRaises(ValueError):
            scanner.parse_ebur128(cut)
        with self.assertRaises(ValueError):
            scanner.parse_ebur128("Summary:\n  Loudness range:\n    LRA: 2.0 LU\n")


class TestGainMaths(unittest.TestCase):
    def test_track_gain(self):
        self.assertEqual(scanner.track_gain_from_lufs(-9.3), -8.7)
        self.assertEqual(scanner.track_gain_from_lufs(-20.6), 2.6)
        self.assertIsNone(scanner.track_gain_from_lufs(None))

    def test_linear_peak(self):
        self.assertAlmostEqual(scanner.linear_peak(2.1), 1.27, places=2)
        self.assertAlmostEqual(scanner.linear_peak(2.1), 1.273503, places=5)
        self.assertEqual(scanner.linear_peak(0.0), 1.0)
        self.assertIsNone(scanner.linear_peak(None))

    def test_album_gain_is_duration_weighted_energy_not_mean_db(self):
        tracks = [(-6.0, 300.0), (-16.0, 100.0)]
        got = scanner.album_lufs(tracks)
        want = 10 * math.log10((10 ** -0.6 * 300 + 10 ** -1.6 * 100) / 400)
        self.assertAlmostEqual(got, want, places=9)
        self.assertAlmostEqual(got, -7.107, places=3)
        self.assertNotAlmostEqual(got, (-6.0 + -16.0) / 2, places=1)   # plain mean = -11
        self.assertNotAlmostEqual(got, (-6.0 * 300 + -16.0 * 100) / 400, places=1)  # dB-weighted = -8.5
        # duration matters: swap the durations, the album gets quieter
        self.assertLess(scanner.album_lufs([(-6.0, 100.0), (-16.0, 300.0)]), got)
        # unmeasured, silent and zero-length tracks are left out
        self.assertAlmostEqual(scanner.album_lufs([(-6.0, 300.0), (None, 50), (-70.0, 80), (-30.0, 0)]), -6.0)
        self.assertIsNone(scanner.album_lufs([(None, 10)]))


class TestReplayGainObject(unittest.TestCase):
    TAGS = {"rg_track_gain": -8.75, "rg_track_peak": 1.215662, "rg_album_gain": -9.07, "rg_album_peak": 1.244484}
    COMP = {"rg_track_gain_c": -8.7, "rg_track_peak_c": 1.2735, "rg_album_gain_c": -9.1, "rg_album_peak_c": 1.3}
    NONE = {"rg_track_gain": None, "rg_track_peak": None, "rg_album_gain": None, "rg_album_peak": None}

    def test_tags_source_serves_tags(self):
        self.assertEqual(neon_core.replay_gain_object(self.TAGS, self.COMP, "tags"),
                         {"trackGain": -8.75, "trackPeak": 1.215662, "albumGain": -9.07, "albumPeak": 1.244484})

    def test_computed_source_serves_measured(self):
        self.assertEqual(neon_core.replay_gain_object(self.TAGS, self.COMP, "computed"),
                         {"trackGain": -8.7, "trackPeak": 1.2735, "albumGain": -9.1, "albumPeak": 1.3})

    def test_untagged_measured_track(self):
        self.assertEqual(neon_core.replay_gain_object(self.NONE, self.COMP, "computed")["trackGain"], -8.7)
        self.assertEqual(neon_core.replay_gain_object(self.NONE, self.COMP, "tags"), {})

    def test_computed_falls_back_to_tags_and_disabled_is_empty(self):
        self.assertEqual(neon_core.replay_gain_object(self.TAGS, None, "computed")["trackGain"], -8.75)
        half = dict(self.COMP, rg_album_gain_c=None, rg_album_peak_c=None)
        rg = neon_core.replay_gain_object(self.TAGS, half, "computed")
        self.assertEqual((rg["trackGain"], rg["albumGain"], rg["albumPeak"]), (-8.7, -9.07, 1.244484))
        self.assertEqual(neon_core.replay_gain_object(self.TAGS, self.COMP, "computed", enabled=False), {})


class StubLoudness:
    def __init__(self, table):
        self.table = table              # basename -> (lufs, tp, lra) or Exception
        self.calls = []

    def __call__(self, path):
        b = os.path.basename(path)
        self.calls.append(b)
        v = self.table[b]
        if isinstance(v, Exception):
            raise v
        return v


class TestAnalysisPass(ScannerTestBase):
    def make_scanner(self):
        self.loud = StubLoudness({})
        return scanner.Scanner(self.db_path, probe=self.tools.probe, extract_art=self.tools.extract_art,
                               decode_peaks=self.tools.decode_peaks, measure_loudness=self.loud)

    def analysis(self, path):
        with self.db() as c:
            return c.execute("SELECT a.* FROM track_analysis a JOIN track t ON t.id = a.track_id "
                             "WHERE t.path = ?", (path,)).fetchone()

    def setUp(self):
        super().setUp()
        # an album of two tagged tracks, plus one track with no ReplayGain tags at all
        self.add("A - 1.mp3", mp3("One", album="Alb"))
        self.add("A - 2.mp3", mp3("Two", album="Alb"))
        self.add("B - 1.mp3", mp3("Bare", artist="Bee", album="Bare",
                                  drop=("REPLAYGAIN_TRACK_GAIN", "REPLAYGAIN_TRACK_PEAK",
                                        "REPLAYGAIN_ALBUM_GAIN", "REPLAYGAIN_ALBUM_PEAK")))
        self.loud.table.update({"A - 1.mp3": (-9.3, 2.1, 4.0), "A - 2.mp3": (-12.0, 0.5, 3.0),
                                "B - 1.mp3": (-20.6, -1.0, 6.0)})

    def test_measures_stores_and_keeps_tags(self):
        self.sc.run()
        a1, t1 = self.analysis("A - 1.mp3"), self.track("A - 1.mp3")
        self.assertEqual((a1["loudness_lufs"], a1["true_peak_dbfs"], a1["loudness_range"]), (-9.3, 2.1, 4.0))
        self.assertIsNotNone(a1["loudness_at"])
        self.assertEqual(a1["rg_track_gain_c"], -8.7)
        self.assertAlmostEqual(a1["rg_track_peak_c"], 1.2735, places=3)
        self.assertEqual(t1["rg_track_gain"], -8.75)                   # tag column untouched
        self.assertEqual(t1["rg_track_peak"], 1.215662)
        self.assertIsNotNone(a1["peaks"])                              # peaks pass still ran
        # album gain: energy mean of the two Alb tracks (equal durations from the stub)
        want = round(-18.0 - 10 * math.log10((10 ** -0.93 + 10 ** -1.2) / 2), 2)
        self.assertEqual(a1["rg_album_gain_c"], want)
        self.assertEqual(self.analysis("A - 2.mp3")["rg_album_gain_c"], want)
        self.assertAlmostEqual(a1["rg_album_peak_c"], scanner.linear_peak(2.1), places=6)
        b = self.analysis("B - 1.mp3")
        self.assertIsNone(self.track("B - 1.mp3")["rg_track_gain"])    # untagged…
        self.assertEqual(b["rg_track_gain_c"], 2.6)                    # …but measured

    def test_resumable_and_never_remeasures(self):
        self.sc.run()
        self.assertEqual(sorted(self.loud.calls), ["A - 1.mp3", "A - 2.mp3", "B - 1.mp3"])
        self.loud.calls.clear()
        self.tools.peaks_calls.clear()
        self.sc.run()
        self.sc.run(full=True)
        self.assertEqual(self.loud.calls, [])                          # measured once, never again
        self.assertEqual(self.tools.peaks_calls, [])
        self.add("A - 2.mp3", mp3("Two", album="Alb"), content=b"y" * 20)   # the file changed
        self.sc.run()
        self.assertEqual(self.loud.calls, ["A - 2.mp3"])
        self.assertEqual(self.tools.peaks_calls, ["A - 2.mp3"])

    def test_loudness_added_later_does_not_redecode_peaks(self):
        self.set_setting("analysis.loudness_enabled", False)
        self.sc.run()
        self.assertEqual(self.loud.calls, [])
        self.assertIsNone(self.analysis("A - 1.mp3")["loudness_at"])
        self.tools.peaks_calls.clear()
        self.set_setting("analysis.loudness_enabled", True)
        self.sc.run()
        self.assertEqual(len(self.loud.calls), 3)
        self.assertEqual(self.tools.peaks_calls, [])                   # peaks kept, not redone
        self.assertIsNotNone(self.analysis("A - 1.mp3")["peaks"])

    def test_interrupted_pass_resumes(self):
        calls = {"n": 0}
        real = self.sc._interrupt_requested

        def interrupt_after_one():
            return calls["n"] >= 1 or real()
        orig = self.loud.__call__

        def counting(path):
            calls["n"] += 1
            return orig(path)
        self.sc.measure_loudness = counting
        self.sc._interrupt_requested = interrupt_after_one
        self.sc.run()
        measured = [p for p in ("A - 1.mp3", "A - 2.mp3", "B - 1.mp3") if self.analysis(p)
                    and self.analysis(p)["loudness_at"]]
        self.assertEqual(len(measured), 1)
        self.sc._interrupt_requested = real
        self.loud.calls.clear()
        self.sc.run()
        self.assertEqual(sorted(self.loud.calls),
                         sorted(set(["A - 1.mp3", "A - 2.mp3", "B - 1.mp3"]) - set(measured)))

    def test_failure_is_stored_and_retried_only_on_full(self):
        self.loud.table["B - 1.mp3"] = RuntimeError("ffmpeg died")
        self.sc.run()
        b = self.analysis("B - 1.mp3")
        self.assertIn("ffmpeg died", b["loudness_error"])
        self.assertIsNone(b["rg_track_gain_c"])
        self.loud.calls.clear()
        self.sc.run()
        self.assertEqual(self.loud.calls, [])
        self.loud.table["B - 1.mp3"] = (-20.6, -1.0, 6.0)
        self.sc.run(full=True)
        self.assertEqual(self.loud.calls, ["B - 1.mp3"])
        self.assertEqual(self.analysis("B - 1.mp3")["rg_track_gain_c"], 2.6)

    def test_served_by_source_setting(self):
        self.sc.run()
        app = neon_core.App(self.lib, self.tmp, 0)
        try:
            ida, idb = self.track("A - 1.mp3")["id"], self.track("B - 1.mp3")["id"]
            self.assertEqual(app.replay_gain_for(ida)["trackGain"], -8.7)          # computed (default)
            self.assertEqual(app.replay_gain_for(idb)["trackGain"], 2.6)
            self.set_setting("replaygain.source", "tags")
            self.assertEqual(app.replay_gain_for(ida)["trackGain"], -8.75)
            self.assertEqual(app.replay_gain_for(idb), {})
        finally:
            app.db.close()

    def test_schema_upgrade_adds_columns(self):
        with self.db() as c:
            c.execute("ALTER TABLE track_analysis DROP COLUMN rg_album_peak_c")
            c.execute("ALTER TABLE track_analysis DROP COLUMN loudness_lufs")
        neon_core.init_db(self.db_path, self.lib).close()
        with self.db() as c:
            cols = {r[1] for r in c.execute("PRAGMA table_info(track_analysis)")}
        self.assertTrue({"loudness_lufs", "true_peak_dbfs", "loudness_range", "loudness_at",
                         "rg_track_gain_c", "rg_album_gain_c", "rg_album_peak_c"} <= cols)


class TestSettingsAdditions(HttpBase):
    def setUp(self):
        super().setUp()
        self.app.onboard({"username": "admin", "password": "longenough"})
        self.q = cred("admin", "longenough")

    def put(self, k, v):
        st, r = self.jcall("PUT", "/api/settings", {k: v}, q=cred("admin", "longenough"))
        self.assertEqual(st, 200, r)

    def test_subsonic_off_refuses_rest_but_not_api_or_ui(self):
        st, _, raw = self.call("GET", "/rest/ping", q={**self.q, "f": "json"})
        self.assertEqual(json.loads(raw)["subsonic-response"]["status"], "ok")
        self.put("api.subsonic_enabled", False)
        for ep, q in (("/rest/ping", {**self.q, "f": "json"}),
                      ("/rest/getOpenSubsonicExtensions.view", {"f": "json"}),
                      ("/rest/getScanStatus", {**self.q, "f": "json"})):
            st, _, raw = self.call("GET", ep, q=q)
            sr = json.loads(raw)["subsonic-response"]
            self.assertEqual((st, sr["status"], sr["error"]["code"]), (200, "failed", 0), ep)
            self.assertIn("disabled", sr["error"]["message"])
        self.assertEqual(self.call("GET", "/")[0], 200)
        self.assertEqual(self.jcall("GET", "/api/settings", q=cred("admin", "longenough"))[0], 200)
        self.assertEqual(self.jcall("GET", "/api/scan", q=cred("admin", "longenough"))[0], 200)
        self.put("api.subsonic_enabled", True)                          # an admin can turn it back on
        st, _, raw = self.call("GET", "/rest/ping", q={**cred("admin", "longenough"), "f": "json"})
        self.assertEqual(json.loads(raw)["subsonic-response"]["status"], "ok")

    def page_with_host(self, host, headers=None):
        req = urllib.request.Request(self.base + "/", headers={"Host": host, **(headers or {})})
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.read().decode()

    def test_off_client_url_renders_no_link(self):
        self.put("ui.client_url", "off")
        html = self.call("GET", "/")[2].decode()
        self.assertNotIn('id="clientLink"', html)
        self.assertNotIn("Open the music client", html)
        self.assertNotIn("<!--client-link-->", html)

    def test_unset_client_url_is_derived_from_host(self):
        self.put("ui.client_url", "")
        for host, want in (("music.example:4533", "http://music.example:8082/"),
                           ("10.1.2.3:4533", "http://10.1.2.3:8082/"),
                           ("[fd00::1]:4533", "http://[fd00::1]:8082/"),
                           ("nas.local", "http://nas.local:8082/")):
            html = self.page_with_host(host)
            got = html.split('id="clientLink"><a href="', 1)[1].split('"', 1)[0]
            print(f"\n  Host {host!r} -> rendered link {got}", end="")
            self.assertIn(f'<a href="{want}" rel="noopener noreferrer">', html, host)
            self.assertEqual(html.count('id="clientLink"'), 2, host)
        html = self.page_with_host("music.example:4533", {"X-Forwarded-Proto": "https"})
        self.assertIn('<a href="https://music.example:8082/"', html)

    def test_never_set_client_url_is_automatic(self):
        html = self.call("GET", "/")[2].decode()                         # fresh install: nothing typed
        host = urllib.parse.urlsplit(self.base).hostname
        self.assertIn(f'<a href="http://{host}:8082/"', html)
        self.assertNotIn("172.16.", html)

    def test_client_port_env_and_default_ports(self):
        d = neon_core.derived_client_url
        with mock.patch.dict(os.environ, {"NEON_CORE_CLIENT_PORT": "80"}):
            self.assertEqual(d("http", "h.example:4533"), "http://h.example/")
            self.assertEqual(d("https", "h.example:4533"), "https://h.example:80/")
        with mock.patch.dict(os.environ, {"NEON_CORE_CLIENT_PORT": "443"}):
            self.assertEqual(d("https", "h.example"), "https://h.example/")
        with mock.patch.dict(os.environ, {"NEON_CORE_CLIENT_PORT": "9000"}):
            self.assertEqual(d("http", "[::1]:4533"), "http://[::1]:9000/")
        for bad in ("", None, 'evil"><script>', "a b", "user@host", "host/path", "-x.example"):
            self.assertEqual(d("http", bad), "", bad)

    def test_hostile_host_renders_no_link(self):
        self.put("ui.client_url", "")
        html = self.page_with_host("x\"><script>alert(1)</script>")
        self.assertNotIn('id="clientLink"', html)
        self.assertNotIn("<script>alert", html)

    def test_settings_doc_reports_auto_value(self):
        st, d = self.jcall("GET", "/api/settings", q=cred("admin", "longenough"))
        host = urllib.parse.urlsplit(self.base).hostname
        self.assertEqual(d["auto"], {"ui.client_url": f"http://{host}:8082/"})
        self.assertEqual(d["settings"]["ui.client_url"], "")              # empty on disk: tracks the host
        st, d = self.jcall("PUT", "/api/settings", {"ui.client_url": ""}, q=cred("admin", "longenough"))
        self.assertEqual((d["settings"]["ui.client_url"], d["auto"]["ui.client_url"]),
                         ("", f"http://{host}:8082/"))

    def test_old_seeded_client_url_becomes_automatic(self):
        with self.app.db_lock, self.app.db:                              # an old install's seed row
            self.app.db.execute("UPDATE settings SET v=?, updated_by='' WHERE k='ui.client_url'",
                                (json.dumps("http://192.0.2.7:8082/"),))
            path = self.app.db.execute("PRAGMA database_list").fetchone()[2]
        neon_core.init_db(path, self.lib).close()
        self.assertEqual(self.app.setting("ui.client_url"), "")
        self.put("ui.client_url", "https://pinned.example/")             # an admin's pin survives
        neon_core.init_db(path, self.lib).close()
        self.assertEqual(self.app.setting("ui.client_url"), "https://pinned.example/")

    def test_explicit_client_url_wins_over_host(self):
        self.put("ui.client_url", "https://pinned.example/")
        html = self.page_with_host("music.example:4533")
        self.assertIn('<a href="https://pinned.example/"', html)
        self.assertNotIn("music.example:8082", html)

    def test_client_url_renders_a_link(self):
        self.put("ui.client_url", "https://music.example/player?a=1&b=2")
        html = self.call("GET", "/")[2].decode()
        self.assertEqual(html.count('id="clientLink"'), 2)               # status page and settings page
        self.assertIn('href="https://music.example/player?a=1&amp;b=2"', html)

    def test_no_link_before_onboarding(self):
        with self.app.db_lock, self.app.db:
            self.app.db.execute('DELETE FROM "user"')
        self.assertNotIn('id="clientLink"', self.call("GET", "/")[2].decode())

    def test_client_url_validation(self):
        for bad in ("javascript:alert(1)", "ftp://x/", "http://", "http://a b/", 'http://x/"><script>', 5):
            with self.assertRaises(ValueError, msg=bad):
                neon_core.validate_setting("ui.client_url", bad)
        self.assertEqual(neon_core.validate_setting("ui.client_url", "  http://h:8082/ "), "http://h:8082/")
        self.assertEqual(neon_core.validate_setting("ui.client_url", ""), "")
        self.assertEqual(neon_core.validate_setting("ui.client_url", " OFF "), "off")
        with self.assertRaises(ValueError):               # "off" is a literal for this key only
            neon_core.validate_setting("soulseek.server", "off")

    def test_new_settings_defaults(self):
        st, d = self.jcall("GET", "/api/settings", q=cred("admin", "longenough"))
        s = d["settings"]
        self.assertEqual((s["analysis.loudness_enabled"], s["replaygain.source"], s["api.subsonic_enabled"]),
                         (True, "computed", True))
        self.assertEqual(s["ui.client_url"], "")                         # seeded empty: automatic
        self.assertEqual(neon_core.DEFAULT_CLIENT_URL, "")
        with self.assertRaises(ValueError):
            neon_core.validate_setting("replaygain.source", "median")


if __name__ == "__main__":
    unittest.main()
