"""Synced lyrics (lyrics.py, GET /api/lyrics): LRC + lyricsfile parsing, LRCLIB matching, the DB
cache, auth, and failing soft when LRCLIB is down.

    python3 -m unittest discover -s tests -v        (from the repo root)

No test talks to the real LRCLIB: App.lyrics.fetch is replaced by a fake that records the URLs it
was asked for and answers from a table.
"""
import os
import sys
import unittest
from urllib.parse import parse_qs, urlsplit

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)

import libfixture as fx  # noqa: E402
import lyrics  # noqa: E402
from test_onboarding import HttpBase, cred  # noqa: E402

CREEP_YAML = """version: '1.0'
metadata:
  title: Creep
  artist: Radiohead
  album: Pablo Honey
  duration_ms: 239000
  instrumental: false
  language: en
lines:
- text: When you were here before
  start_ms: 19980
  end_ms: 22048
  words:
  - text: 'When '
    start_ms: 19980
  - text: 'you '
    start_ms: 20260
  - text: 'were '
    start_ms: 20600
  - text: 'here '
    start_ms: 21000
  - text: before
    start_ms: 21400
- text: Couldn't look you in the eye
  start_ms: 23000
  end_ms: 26000
  words:
  - text: 'Couldn''t '
    start_ms: 23000
  - text: 'look '
    start_ms: 23500
  - text: on
    start_ms: 24000
plain: |
  When you were here before
  Couldn't look you in the eye

  # not a comment
"""


class TestParseLrc(unittest.TestCase):
    def test_timestamps_and_ends(self):
        lines = lyrics.parse_lrc("[00:11.87] I ain't happy, I'm feeling glad\n[00:15.5]Second\n[01:02.345]Third",
                                 duration_ms=70_000)
        self.assertEqual([(ln["text"], ln["startMs"], ln["endMs"]) for ln in lines],
                         [("I ain't happy, I'm feeling glad", 11870, 15500),
                          ("Second", 15500, 62345), ("Third", 62345, 70_000)])
        self.assertTrue(all(ln["words"] == [] for ln in lines))

    def test_fraction_is_decimal_and_minutes_can_exceed_59(self):
        lines = lyrics.parse_lrc("[00:01.5]a\n[00:02.05]b\n[00:03.005]c\n[00:04]d\n[100:00.00]e\n[00:05:20]f")
        self.assertEqual([ln["startMs"] for ln in lines], [1500, 2050, 3005, 4000, 5200, 6_000_000])

    def test_multiple_stamps_metadata_offset_and_odd_lines(self):
        text = ("[ar:Someone]\n[ti:Song]\n[length: 03:20]\n[offset:+500]\n"
                "no stamp here\n\n[00:10.00][00:30.00]Chorus\n[00:20.00]\n[00:12.00]Verse <00:12.50>with <00:13.00>tags\n")
        lines = lyrics.parse_lrc(text)
        self.assertEqual([(ln["text"], ln["startMs"]) for ln in lines],
                         [("Chorus", 9500), ("Verse with tags", 11500), ("", 19500), ("Chorus", 29500)])
        # the last line without a known duration still gets an end after its start
        self.assertGreater(lines[-1]["endMs"], lines[-1]["startMs"])

    def test_empty_and_garbage(self):
        for t in ("", "   \n", None, 42, "just some words\nno timing at all", "[xx:yy]nope"):
            self.assertEqual(lyrics.parse_lrc(t), [], t)


class TestParseLyricsfile(unittest.TestCase):
    def test_lines_words_start_end(self):
        lines = lyrics.parse_lyricsfile(CREEP_YAML)
        self.assertEqual(len(lines), 2)
        first = lines[0]
        self.assertEqual((first["text"], first["startMs"], first["endMs"]), ("When you were here before", 19980, 22048))
        self.assertEqual(first["words"][:2], [{"text": "When ", "startMs": 19980}, {"text": "you ", "startMs": 20260}])
        # trailing spaces live inside the word text, so joining the words gives the line back
        self.assertEqual("".join(w["text"] for w in first["words"]), first["text"])
        self.assertEqual(lines[1]["words"][0]["text"], "Couldn't ")
        self.assertEqual(lines[1]["endMs"], 26000)

    def test_real_lrclib_shape_block_scalar_tail_and_yaml12_words(self):
        # Real lyricsfiles end with a "plain: |" block scalar (seen live 2026-12-30), and a word
        # like "on" / "yes" / "no" is a string (YAML 1.2), never a boolean.
        doc = lyrics.parse_yaml(CREEP_YAML)
        self.assertEqual(doc["plain"], "When you were here before\nCouldn't look you in the eye\n\n# not a comment\n")
        lines = lyrics.parse_lyricsfile(CREEP_YAML)
        self.assertEqual(lines[1]["words"][-1], {"text": "on", "startMs": 24000})
        self.assertEqual(lyrics.parse_yaml("a: |-\n  x\n\nb: >\n  y\n  z\n"), {"a": "x", "b": "y z\n"})
        self.assertEqual(lyrics.parse_yaml("l:\n- p: |\n    one\n  q: 3\n"), {"l": [{"p": "one\n", "q": 3}]})

    def test_missing_end_ms_uses_next_start(self):
        lines = lyrics.parse_lyricsfile("lines:\n- text: a\n  start_ms: 100\n- text: b\n  start_ms: 900\n  end_ms: 1200\n")
        self.assertEqual([(ln["startMs"], ln["endMs"]) for ln in lines], [(100, 900), (900, 1200)])

    def test_malformed_fails_soft(self):
        bad = ["", None, "lines: 3", "not: [a, flow, list]", "lines:\n- text: x\n", "lines:\n- text: x\n  start_ms: -5\n",
               "lines:\n- text: 'unterminated\n  start_ms: 1\n", "lines:\n-\ttext: tab\n", ":::\n  - :",
               "lines:\n  - text: a\n    start_ms: 1\n   bad_indent: 2\n", "{lines: []}"]
        for doc in bad:
            self.assertIsNone(lyrics.parse_lyricsfile(doc), repr(doc))


def rec(**kw):
    base = {"id": 1, "trackName": "T", "artistName": "A", "albumName": "", "duration": 200,
            "instrumental": False, "hasWordSync": False, "plainLyrics": "la la",
            "syncedLyrics": "[00:01.00]la\n[00:02.00]la", "lyricsfile": None}
    base.update(kw)
    return base


class TestMatching(unittest.TestCase):
    def test_pick_closest_duration(self):
        res = [rec(id=1, duration=260), rec(id=2, duration=203), rec(id=3, duration=199.5), rec(id=4, duration=None)]
        self.assertEqual(lyrics.pick_closest(res, 200)["id"], 3)

    def test_pick_closest_rejects_far_and_empty(self):
        self.assertIsNone(lyrics.pick_closest([rec(duration=300)], 200))
        self.assertIsNone(lyrics.pick_closest([rec(plainLyrics=None, syncedLyrics=None)], 200))
        self.assertIsNone(lyrics.pick_closest([], 200))
        self.assertIsNone(lyrics.pick_closest(None, 200))

    def test_pick_prefers_timing_among_equals_and_any_when_duration_unknown(self):
        res = [rec(id=1, syncedLyrics=None), rec(id=2), rec(id=3, hasWordSync=True, lyricsfile=CREEP_YAML)]
        self.assertEqual(lyrics.pick_closest(res, 200)["id"], 3)
        self.assertEqual(lyrics.pick_closest(res, 0)["id"], 3)

    def test_build_doc_prefers_lyricsfile_then_lrc(self):
        d = lyrics.build_doc(rec(hasWordSync=True, lyricsfile=CREEP_YAML), 239)
        self.assertTrue(d["found"] and d["hasWordSync"])
        self.assertEqual(d["lines"][0]["startMs"], 19980)
        self.assertEqual(d["words"][0], {"text": "When ", "startMs": 19980})
        d = lyrics.build_doc(rec(hasWordSync=True, lyricsfile="lines: [broken"), 200)
        self.assertFalse(d["hasWordSync"])
        self.assertEqual([ln["startMs"] for ln in d["lines"]], [1000, 2000])
        self.assertEqual(d["lines"][-1]["endMs"], 200_000)
        d = lyrics.build_doc(rec(instrumental=True, plainLyrics=None, syncedLyrics=None), 200)
        self.assertEqual((d["found"], d["instrumental"], d["lines"]), (True, True, []))
        d = lyrics.build_doc(rec(syncedLyrics=None), 200)
        self.assertEqual((d["found"], d["plainLyrics"], d["lines"]), (True, "la la", []))

    def test_clean_path(self):
        self.assertEqual(lyrics.clean_path("flat/a b.mp3"), "flat/a b.mp3")
        for bad in (None, "", "/etc/passwd", "../x.mp3", "flat/../../x", "a\x00b", "a\\b", "x" * 5000):
            with self.assertRaises(ValueError, msg=repr(bad)):
                lyrics.clean_path(bad)


class FakeLrclib:
    """Stands in for http_get_json: answers by endpoint, records every URL."""

    def __init__(self, get=None, search=None, q_search=None, fail=None):
        self.calls = []
        self.get, self.search, self.q_search, self.fail = get, search, q_search, fail

    def __call__(self, url):
        u = urlsplit(url)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        self.calls.append((u.path, q))
        if self.fail:
            raise lyrics.FetchError(self.fail)
        if u.path == "/api/get":
            return (200, self.get) if self.get is not None else (404, None)
        if u.path == "/api/search":
            return 200, (self.q_search if "q" in q else self.search) or []
        return 404, None


class LyricsHttpBase(HttpBase):
    def setUp(self):
        super().setUp()
        fx.build(self.app, self.lib)
        self.track = self.app.db.execute(
            "SELECT path, title, artist_display, album_name, duration, id FROM track WHERE missing = 0 "
            "ORDER BY seq LIMIT 1").fetchone()
        self.fake = FakeLrclib()
        self.app.lyrics.fetch = self.fake

    def lyr(self, path=None, creds=True):
        q = {"path": self.track["path"] if path is None else path}
        if creds:
            q.update(cred(fx.OTHER, fx.PASSWORD))
        return self.jcall("GET", "/api/lyrics", q=q)


class TestLyricsRoute(LyricsHttpBase):
    KEYS = {"found", "instrumental", "hasWordSync", "plainLyrics", "syncedLyrics", "words", "lines", "cached",
            "unavailable"}

    def test_needs_a_session(self):
        st, doc = self.lyr(creds=False)
        self.assertEqual((st, doc["error"]["code"]), (401, 10))
        st, doc = self.jcall("GET", "/api/lyrics", q={"path": self.track["path"], **cred(fx.OTHER, "wrong")})
        self.assertEqual(st, 401)
        self.assertEqual(self.fake.calls, [])

    def test_bad_and_unknown_paths(self):
        for bad in ("../etc/passwd", "/etc/passwd", "", "a\\b"):
            st, doc = self.lyr(bad)
            self.assertEqual(st, 400, bad)
        st, doc = self.lyr("flat/not a track.mp3")
        self.assertEqual((st, doc["error"]["code"]), (404, 70))
        st, _ = self.lyr("flat/ghost.mp3")     # in the DB but missing on disk
        self.assertEqual(st, 404)
        self.assertEqual(self.fake.calls, [])

    def test_exact_hit_with_query_fields(self):
        self.fake.get = rec(hasWordSync=True, lyricsfile=CREEP_YAML)
        st, doc = self.lyr()
        self.assertEqual(st, 200)
        self.assertEqual(set(doc), self.KEYS)
        self.assertTrue(doc["found"] and doc["hasWordSync"])
        self.assertFalse(doc["cached"])
        self.assertEqual(doc["lines"][0]["words"][0], {"text": "When ", "startMs": 19980})
        path, q = self.fake.calls[0]
        self.assertEqual(path, "/api/get")
        self.assertEqual(q, {"artist_name": self.track["artist_display"], "track_name": self.track["title"],
                             "album_name": self.track["album_name"],
                             "duration": str(int(round(self.track["duration"])))})
        self.assertEqual(len(self.fake.calls), 1)

    def test_exact_404_falls_back_to_closest_duration(self):
        dur = int(round(self.track["duration"]))
        self.fake.search = [rec(id=1, duration=dur + 40, syncedLyrics="[00:01.00]far"),
                            rec(id=2, duration=dur + 2, syncedLyrics="[00:01.00]near"),
                            rec(id=3, duration=dur - 6, syncedLyrics="[00:01.00]meh")]
        st, doc = self.lyr()
        self.assertEqual((st, doc["found"]), (200, True))
        self.assertEqual(doc["lines"][0]["text"], "near")
        self.assertEqual([c[0] for c in self.fake.calls], ["/api/get", "/api/search"])

    def test_q_search_when_field_search_is_empty(self):
        self.fake.q_search = [rec(syncedLyrics="[00:03.00]via q", duration=self.track["duration"])]
        st, doc = self.lyr()
        self.assertEqual(doc["lines"][0]["text"], "via q")
        self.assertEqual(len(self.fake.calls), 3)
        self.assertIn("q", self.fake.calls[2][1])

    def test_nothing_found_is_cached_negative(self):
        st, doc = self.lyr()
        self.assertEqual((st, doc["found"], doc["unavailable"], doc["cached"]), (200, False, False, False))
        n = len(self.fake.calls)
        st, doc = self.lyr()
        self.assertEqual((st, doc["found"], doc["cached"]), (200, False, True))
        self.assertEqual(len(self.fake.calls), n)       # not asked again
        exp = self.app.db.execute("SELECT expires - fetched FROM lyrics_cache WHERE path = ?",
                                  (self.track["path"],)).fetchone()[0]
        self.assertEqual(exp, lyrics.NOT_FOUND_TTL_S)
        self.assertLess(lyrics.NOT_FOUND_TTL_S, lyrics.FOUND_TTL_S)

    def test_second_request_uses_cache_until_expiry(self):
        now = [1_000_000]
        self.app.lyrics.clock = lambda: now[0]
        self.fake.get = rec()
        self.assertFalse(self.lyr()[1]["cached"])
        st, doc = self.lyr()
        self.assertTrue(doc["cached"] and doc["found"])
        self.assertEqual(len(self.fake.calls), 1)
        now[0] += lyrics.FOUND_TTL_S + 1
        self.assertFalse(self.lyr()[1]["cached"])
        self.assertEqual(len(self.fake.calls), 2)

    def test_retagged_track_is_a_cache_miss(self):
        self.fake.get = rec()
        self.lyr()
        with self.app.db_lock, self.app.db:
            self.app.db.execute("UPDATE track SET title = 'Renamed' WHERE path = ?", (self.track["path"],))
        self.assertFalse(self.lyr()[1]["cached"])
        self.assertEqual(self.fake.calls[-1][1]["track_name"], "Renamed")

    def test_lrclib_failure_is_200_found_false_and_playback_unaffected(self):
        for why in ("LRCLIB answered HTTP 503", "LRCLIB unreachable: timed out"):
            with self.app.db_lock, self.app.db:
                self.app.db.execute("DELETE FROM lyrics_cache")
            self.fake.fail = why
            with self.assertLogs("neon-core.lyrics", "WARNING"):
                st, doc = self.lyr()
            self.assertEqual((st, doc["found"], doc["unavailable"]), (200, False, True))
            self.assertEqual(set(doc), self.KEYS)
        exp = self.app.db.execute("SELECT expires - fetched FROM lyrics_cache").fetchone()[0]
        self.assertEqual(exp, lyrics.FAILED_TTL_S)
        st, h, raw = self.call("GET", "/rest/stream", q={**cred(fx.OTHER, fx.PASSWORD), "id": self.track["id"]})
        self.assertEqual(st, 200)
        self.assertGreater(len(raw), 0)

    def test_real_fetcher_maps_timeout_and_5xx_to_fetch_error(self):
        import http.server
        import threading

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                if self.path.startswith("/slow"):
                    import time
                    time.sleep(1.5)
                code = 503 if self.path.startswith("/down") else 404 if self.path.startswith("/miss") else 200
                body = b'{"ok": 1}' if code == 200 else b"{}"
                try:
                    self.send_response(code)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                except OSError:
                    pass          # /slow: the client has already given up

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        try:
            self.assertEqual(lyrics.http_get_json(base + "/ok"), (200, {"ok": 1}))
            self.assertEqual(lyrics.http_get_json(base + "/miss"), (404, None))
            with self.assertRaises(lyrics.FetchError):
                lyrics.http_get_json(base + "/down")
            with self.assertRaises(lyrics.FetchError):
                lyrics.http_get_json(base + "/slow", timeout=0.3)
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
