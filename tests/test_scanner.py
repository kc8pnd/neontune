"""Scanner tests with a STUBBED ffprobe (no ffmpeg, no audio needed).

    python3 -m unittest discover -s tests -v        (from the repo root)

Every audio file in the temp library is a few bytes of junk; the stub returns canned
ffprobe JSON keyed by file name. The two base documents are the real abridged ffprobe
outputs from the library (MP3 with lower-case keys, FLAC with `GENRE` upper-case).
"""
import copy
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

import neon_core  # noqa: E402
import scanner  # noqa: E402

REAL_MP3 = {
    "streams": [
        {"index": 0, "codec_name": "mp3", "codec_type": "audio", "sample_rate": "44100",
         "channels": 2, "bit_rate": "128000", "side_data_list": [{"side_data_type": "Replay Gain"}]},
        {"index": 1, "codec_name": "mjpeg", "codec_type": "video", "bits_per_raw_sample": "8"}],
    "format": {"nb_streams": 2, "format_name": "mp3", "duration": "232.066667", "size": "3807581",
               "bit_rate": "131258",
               "tags": {"title": "Away From The Sun", "artist": "3 Doors Down", "album": "Away From The Sun",
                        "album_artist": "3 Doors Down", "track": "2", "disc": "1", "genre": "Rock",
                        "date": "2002-01-01", "TLEN": "231000", "REPLAYGAIN_TRACK_GAIN": "-8.75 dB",
                        "REPLAYGAIN_TRACK_PEAK": "1.215662", "REPLAYGAIN_ALBUM_GAIN": "-9.07 dB",
                        "REPLAYGAIN_ALBUM_PEAK": "1.244484"}}}

REAL_FLAC = {
    "streams": [
        {"index": 0, "codec_name": "flac", "codec_type": "audio", "sample_rate": "44100", "channels": 2,
         "bits_per_raw_sample": "16"},
        {"index": 1, "codec_name": "mjpeg", "codec_type": "video"}],
    "format": {"format_name": "flac", "duration": "198.840227", "size": "24742097", "bit_rate": "995456",
               "tags": {"GENRE": "Pop", "title": "Stop The Wedding!", "artist": "ASHE", "album_artist": "Ashe",
                        "album": "Stop The Wedding!", "date": "2026", "track": "1", "disc": "1",
                        "musicbrainz_trackid": "07556217-3316-4554-909b-843431b94b6f",
                        "musicbrainz_albumid": "f6828d2c-872d-40ef-bd33-35edeb4b7e97",
                        "musicbrainz_releasegroupid": "3cc13b17-4440-471c-90db-cd589676d07b"}}}

JPEG_A = b"\xff\xd8\xff\xe0" + b"A" * 60
JPEG_B = b"\xff\xd8\xff\xe0" + b"B" * 60


def mp3(title, artist="Ella Langley", album="Dandelion", album_artist=None, releasedate=None,
        date="2026", art=True, extra=None, drop=()):
    d = copy.deepcopy(REAL_MP3)
    t = d["format"]["tags"]
    t.update(title=title, artist=artist, album=album, album_artist=album_artist or artist, date=date)
    if releasedate is not None:
        t["releasedate"] = releasedate
    t.update(extra or {})
    for k in drop:
        t.pop(k, None)
    if not art:
        d["streams"] = d["streams"][:1]
    return d


class StubTools:
    """ffprobe / art / peaks stand-ins with call counters."""

    def __init__(self):
        self.docs = {}            # basename -> ffprobe JSON
        self.art = {}             # basename -> bytes
        self.fail_peaks = set()
        self.probe_calls = []
        self.peaks_calls = []
        self.delay = 0.0
        self._lock = threading.Lock()

    def probe(self, path):
        with self._lock:
            self.probe_calls.append(os.path.basename(path))
        if self.delay:
            time.sleep(self.delay)
        return copy.deepcopy(self.docs[os.path.basename(path)])

    def extract_art(self, path, idx):
        return self.art.get(os.path.basename(path), JPEG_A)

    def decode_peaks(self, path):
        self.peaks_calls.append(os.path.basename(path))
        if os.path.basename(path) in self.fail_peaks:
            raise RuntimeError("decode failed")
        return bytes(range(256)) * 3 + bytes(232), 1000


class ScannerTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="nc-scan-")
        self.lib = os.path.join(self.tmp, "music")
        os.makedirs(self.lib)
        self.db_path = os.path.join(self.tmp, "neon-core.db")
        neon_core.init_db(self.db_path, self.lib).close()
        self.tools = StubTools()
        self.sc = self.make_scanner()
        self._t = 1_700_000_000

    def make_scanner(self):
        return scanner.Scanner(self.db_path, probe=self.tools.probe, extract_art=self.tools.extract_art,
                               decode_peaks=self.tools.decode_peaks)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def add(self, name, doc, art=None, root=None, content=b"x" * 16):
        path = os.path.join(root or self.lib, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.write(content)
        self._t += 10
        os.utime(path, ns=(self._t * 10**9, self._t * 10**9))
        self.tools.docs[os.path.basename(name)] = doc
        if art is not None:
            self.tools.art[os.path.basename(name)] = art
        return path

    def db(self):
        c = sqlite3.connect(self.db_path)
        c.row_factory = sqlite3.Row
        return c

    def set_setting(self, k, v):
        with self.db() as c:
            c.execute("UPDATE settings SET v = ? WHERE k = ?", (json.dumps(v), k))

    def track(self, path):
        with self.db() as c:
            return c.execute("SELECT * FROM track WHERE path = ?", (path,)).fetchone()

    def snapshot(self):
        with self.db() as c:
            return (c.execute("SELECT seq, id, album_id, artist_id, birth FROM track ORDER BY seq").fetchall(),
                    c.execute("SELECT id, album_key, song_count FROM album ORDER BY id").fetchall(),
                    c.execute("SELECT id, artist_key FROM artist ORDER BY id").fetchall())


class TestTagParsing(unittest.TestCase):
    """Pure parse_probe checks on the two real ffprobe documents."""

    def test_tag_lookup_is_case_insensitive(self):
        m = scanner.parse_probe(REAL_MP3, "3 Doors Down - Away From The Sun.mp3")
        f = scanner.parse_probe(REAL_FLAC, "ASHE - Stop The Wedding!.flac")
        self.assertEqual(m["genres"], ["Rock"])          # lower-case `genre`
        self.assertEqual(f["genres"], ["Pop"])           # upper-case `GENRE`
        self.assertEqual(m["rg_track_gain"], -8.75)      # upper-case REPLAYGAIN_*
        self.assertEqual(m["rg_album_peak"], 1.244484)

    def test_date_is_year_not_releasedate(self):
        m = scanner.parse_probe(REAL_MP3, "a.mp3")
        f = scanner.parse_probe(REAL_FLAC, "b.flac")
        self.assertEqual((m["year"], m["release_date"]), (2002, ""))
        self.assertEqual((f["year"], f["release_date"]), (2026, ""))
        with_rd = mp3("x", releasedate="2026-02-13", date="2025")
        p = scanner.parse_probe(with_rd, "x.mp3")
        self.assertEqual((p["year"], p["release_date"]), (2025, "2026-02-13"))

    def test_m4a_year_feeds_release_date_documented_exception(self):
        # Navidrome's documented M4A/WMA behaviour (RELEASEDATE_FROM_DATE); MP3/FLAC stay separate.
        p = scanner.parse_probe(mp3("x", date="2019-05-01"), "x.m4a")
        self.assertEqual((p["year"], p["release_date"]), (2019, "2019-05-01"))

    def test_stream_info(self):
        m = scanner.parse_probe(REAL_MP3, "a.mp3")
        f = scanner.parse_probe(REAL_FLAC, "b.flac")
        self.assertEqual((m["bit_rate"], m["bit_depth"], m["sample_rate"], m["channels"]), (128, 0, 44100, 2))
        self.assertEqual((f["bit_rate"], f["bit_depth"]), (995, 16))      # FLAC: format.bit_rate fallback
        self.assertEqual(m["art_stream_index"], 1)
        self.assertEqual(f["mbz_album_id"], "f6828d2c-872d-40ef-bd33-35edeb4b7e97")
        self.assertEqual(f["album_artist_display"], "Ashe")
        self.assertEqual(f["artist_display"], "ASHE")

    def test_art_stream_not_assumed_at_index_1(self):
        d = copy.deepcopy(REAL_MP3)
        d["streams"] = [{"index": 0, "codec_name": "png", "codec_type": "video",
                         "disposition": {"attached_pic": 1}}] + [dict(REAL_MP3["streams"][0], index=1)]
        self.assertEqual(scanner.parse_probe(d, "a.mp3")["art_stream_index"], 0)

    def test_featuring_split_and_ampersand_kept(self):
        p = scanner.parse_probe(mp3("x", artist="Daft Punk feat. Pharrell Williams"), "x.mp3")
        self.assertEqual(p["artists"], ["Daft Punk", "Pharrell Williams"])
        self.assertEqual(p["album_artist_display"], "Daft Punk feat. Pharrell Williams")
        p = scanner.parse_probe(mp3("x", artist="Simon & Garfunkel"), "x.mp3")
        self.assertEqual(p["artists"], ["Simon & Garfunkel"])


class TestScan(ScannerTestBase):
    def test_genre_upper_and_lower_case_both_stored(self):
        self.add("3 Doors Down - Away From The Sun.mp3", copy.deepcopy(REAL_MP3))
        self.add("ASHE - Stop The Wedding!.flac", copy.deepcopy(REAL_FLAC))
        self.sc.run()
        with self.db() as c:
            g = dict(c.execute("SELECT t.path, g.name FROM track t JOIN track_genre tg ON tg.track_id = t.id "
                               "JOIN genre g ON g.id = tg.genre_id").fetchall())
            self.assertEqual(g, {"3 Doors Down - Away From The Sun.mp3": "Rock",
                                 "ASHE - Stop The Wedding!.flac": "Pop"})
            self.assertEqual(c.execute("SELECT genre FROM album WHERE name='Stop The Wedding!'").fetchone()[0],
                             "Pop")

    def test_date_fills_year_not_releasedate_in_db(self):
        self.add("3 Doors Down - Away From The Sun.mp3", copy.deepcopy(REAL_MP3))
        self.sc.run()
        t = self.track("3 Doors Down - Away From The Sun.mp3")
        self.assertEqual((t["year"], t["release_date"], t["date_key"]), (2002, "", ""))
        self.assertEqual(t["path"], "3 Doors Down - Away From The Sun.mp3")    # library-relative
        self.assertFalse(os.path.isabs(t["path"]))

    def test_legacy_pid_splits_on_releasedate_and_0_65_merges(self):
        self.add("Ella Langley - A.mp3", mp3("A"))                              # no releasedate
        self.add("Ella Langley - B.mp3", mp3("B", releasedate="2026-02-13"))
        self.add("Ella Langley - C.mp3", mp3("C", releasedate="2026-02-13"))
        self.add("Ella Langley - D.mp3", mp3("D", releasedate="2026-04-10"))
        self.add("Ella Langley - E.mp3", mp3("E", extra={"MUSICBRAINZ_ALBUMID": "4B772303-93F4-4779-94E4-5014995D6FEB"}))
        self.sc.run()
        al = {t: self.track(f"Ella Langley - {t}.mp3")["album_id"] for t in "ABCDE"}
        self.assertEqual(al["B"], al["C"])                     # same releasedate → one album
        self.assertEqual(len({al["A"], al["B"], al["D"], al["E"]}), 4)   # '' / 02-13 / 04-10 / MBID
        with self.db() as c:
            self.assertEqual(c.execute("SELECT song_count FROM album WHERE id = ?", (al["B"],)).fetchone()[0], 2)
            self.assertEqual(c.execute("SELECT count(*) FROM album WHERE missing = 0").fetchone()[0], 4)
        # the IDs are exactly the migration's: shared album_key_from
        self.assertEqual(al["A"], scanner.make_id("al", scanner.album_key_from(
            "", "Ella Langley", "Dandelion", "", "", "legacy")))
        # 0.65.0 PID: releasedate dropped → A, B, C, D merge; the MBID track stays apart
        self.set_setting("album.pid", "0.65")
        self.sc.run(full=True)
        al2 = {t: self.track(f"Ella Langley - {t}.mp3")["album_id"] for t in "ABCDE"}
        self.assertEqual(len({al2["A"], al2["B"], al2["C"], al2["D"]}), 1)
        self.assertNotEqual(al2["A"], al2["E"])
        with self.db() as c:
            self.assertEqual(c.execute("SELECT count(*) FROM album WHERE missing = 0").fetchone()[0], 2)

    def test_file_without_album_tag_lands_in_unknown_album_of_its_artist(self):
        self.add("Somebody - Loose Track.mp3", mp3("Loose Track", artist="Somebody", album_artist=None,
                                                    drop=("album", "album_artist")))
        self.sc.run()
        t = self.track("Somebody - Loose Track.mp3")
        self.assertEqual((t["album_name"], t["album_artist_display"]), ("[Unknown Album]", "Somebody"))
        with self.db() as c:
            a = c.execute("SELECT * FROM album WHERE id = ?", (t["album_id"],)).fetchone()
            self.assertEqual((a["name"], a["album_artist"], a["song_count"], a["missing"]),
                             ("[Unknown Album]", "Somebody", 1, 0))
            self.assertEqual(c.execute("SELECT name FROM artist WHERE id = ?", (a["album_artist_id"],))
                             .fetchone()[0], "Somebody")

    def test_undecodable_and_mojibake_names_are_skipped_and_counted(self):
        self.add("Good - Song.mp3", mp3("Song", artist="Good"))
        bad = os.path.join(os.fsencode(self.lib), b"Bad \xff\xfe name.mp3")       # not valid UTF-8
        with open(bad, "wb") as f:
            f.write(b"x")
        moji = os.path.join(self.lib, "Taylor Swift - All Too Well\ufeffChapter.mp3")
        with open(moji, "wb") as f:
            f.write(b"x")
        res = self.sc.run()
        self.assertIsNone(res["error"])
        self.assertEqual(len(res["skipped_names"]), 2, res["skipped_names"])
        self.assertEqual(sorted(self.tools.probe_calls), ["Good - Song.mp3"])
        with self.db() as c:
            self.assertEqual(c.execute("SELECT count(*) FROM track").fetchone()[0], 1)

    def test_second_scan_rereads_nothing_and_keeps_ids(self):
        self.add("3 Doors Down - Away From The Sun.mp3", copy.deepcopy(REAL_MP3))
        self.add("ASHE - Stop The Wedding!.flac", copy.deepcopy(REAL_FLAC))
        self.add("Ella Langley - A.mp3", mp3("A"))
        self.sc.run()
        before = self.snapshot()
        with self.db() as c:
            lm = c.execute("SELECT v FROM meta WHERE k='library_last_modified_ms'").fetchone()[0]
        self.tools.probe_calls.clear()
        res = self.sc.run()
        self.assertEqual(self.tools.probe_calls, [])
        self.assertEqual((res["added"], res["updated"], res["missing"]), (0, 0, 0))
        self.assertEqual(self.snapshot(), before)
        with self.db() as c:
            self.assertEqual(c.execute("SELECT v FROM meta WHERE k='library_last_modified_ms'").fetchone()[0], lm)
        # a full scan re-reads everything but still changes no ID
        self.sc.run(full=True)
        self.assertEqual(len(self.tools.probe_calls), 3)
        self.assertEqual([r[:4] for r in self.snapshot()[0]], [r[:4] for r in before[0]])

    def test_changed_file_is_reread(self):
        p = self.add("Ella Langley - A.mp3", mp3("A"))
        self.sc.run()
        self.tools.probe_calls.clear()
        os.utime(p, ns=(2 * 10**18, 2 * 10**18))
        self.tools.docs["Ella Langley - A.mp3"] = mp3("A (edited)")
        res = self.sc.run()
        self.assertEqual(self.tools.probe_calls, ["Ella Langley - A.mp3"])
        self.assertEqual(res["updated"], 1)
        self.assertEqual(self.track("Ella Langley - A.mp3")["title"], "A (edited)")

    def test_removed_file_is_marked_missing_not_deleted(self):
        keep = [self.add(f"Ella Langley - {t}.mp3", mp3(t)) for t in "AB"]
        gone = self.add("Solo - Only Track.mp3", mp3("Only Track", artist="Solo", album="Solo Album"))
        self.sc.run()
        tid = self.track("Solo - Only Track.mp3")["id"]
        alid = self.track("Solo - Only Track.mp3")["album_id"]
        with self.db() as c:   # a star on the track must survive
            c.execute('INSERT INTO "user"(username, is_admin, created) VALUES (\'u\', 1, 0)')
            c.execute("INSERT INTO annotation(user_id, item_type, item_id, starred_at) VALUES (1,'track',?,1)",
                      (tid,))
        os.remove(gone)
        res = self.sc.run()
        self.assertEqual(res["missing"], 1)
        t = self.track("Solo - Only Track.mp3")
        self.assertIsNotNone(t)
        self.assertEqual((t["missing"], t["id"]), (1, tid))
        self.assertIsNotNone(t["missing_since"])
        with self.db() as c:
            a = c.execute("SELECT missing, song_count FROM album WHERE id = ?", (alid,)).fetchone()
            self.assertEqual(tuple(a), (1, 0))
            self.assertEqual(c.execute("SELECT missing FROM artist WHERE name = 'Solo'").fetchone()[0], 1)
            self.assertEqual(c.execute("SELECT count(*) FROM annotation").fetchone()[0], 1)
        # it comes back with the same ID
        self.add("Solo - Only Track.mp3", mp3("Only Track", artist="Solo", album="Solo Album"))
        self.sc.run()
        self.assertEqual((self.track("Solo - Only Track.mp3")["missing"],
                          self.track("Solo - Only Track.mp3")["id"]), (0, tid))
        self.assertTrue(all(os.path.exists(k) for k in keep))

    def test_safety_valve_on_vanished_library(self):
        paths = [self.add(f"Ella Langley - {i}.mp3", mp3(str(i))) for i in range(6)]
        self.sc.run()
        for p in paths[:4]:
            os.remove(p)
        res = self.sc.run()
        self.assertEqual(res["missing"], 0)
        self.assertIn("safety valve", res["error"])

    def test_embedded_art_is_deduplicated(self):
        self.add("Ella Langley - A.mp3", mp3("A"), art=JPEG_A)
        self.add("Ella Langley - B.mp3", mp3("B"), art=JPEG_A)
        self.add("Other - C.mp3", mp3("C", artist="Other", album="Other"), art=JPEG_B)
        self.add("Other - D.mp3", mp3("D", artist="Other", album="Plain", art=False))
        self.sc.run()
        with self.db() as c:
            blobs = c.execute("SELECT sha1, mime, ref_count FROM art_blob ORDER BY ref_count DESC").fetchall()
            self.assertEqual(len(blobs), 2)
            self.assertEqual(blobs[0]["mime"], "image/jpeg")
            self.assertIsNone(self.track("Other - D.mp3")["art_sha1"])
            # A and B share one blob; it is also their album's and artist's art
            self.assertEqual(blobs[0]["ref_count"], 4)

    def test_multiple_roots_and_removing_a_root(self):
        second = os.path.join(self.tmp, "music2")
        os.makedirs(second)
        self.add("Same - Name.mp3", mp3("One", artist="Same"))
        self.add("Same - Name.mp3", mp3("Two", artist="Same"), root=second)
        self.set_setting("library.paths", [self.lib, second])
        self.sc.run()
        with self.db() as c:
            rows = c.execute("SELECT folder_id, path, id, missing FROM track ORDER BY folder_id").fetchall()
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["id"], scanner.make_id("tr", "Same - Name.mp3"))      # root 1: migration ID
        self.assertNotEqual(rows[0]["id"], rows[1]["id"])
        self.set_setting("library.paths", [self.lib])
        self.sc.run()
        with self.db() as c:
            self.assertEqual([tuple(r) for r in c.execute("SELECT folder_id, missing FROM track ORDER BY folder_id")],
                             [(1, 0), (2, 1)])

    def test_ignore_dot_folders_setting(self):
        self.add(".hidden/Ella Langley - H.mp3", mp3("H"))
        self.add("Ella Langley - A.mp3", mp3("A"))
        self.sc.run()
        self.assertIsNone(self.track(".hidden/Ella Langley - H.mp3"))
        self.set_setting("library.ignore_dot_folders", False)
        self.sc.run()
        self.assertIsNotNone(self.track(".hidden/Ella Langley - H.mp3"))

    def test_peaks_pass_resumable_and_errors_retried_on_full(self):
        self.add("Ella Langley - A.mp3", mp3("A"))
        self.add("Ella Langley - B.mp3", mp3("B"))
        self.tools.fail_peaks.add("Ella Langley - B.mp3")
        self.sc.run()
        with self.db() as c:
            rows = {r["path"]: r for r in c.execute(
                "SELECT t.path, length(a.peaks) n, a.error FROM track t JOIN track_analysis a ON a.track_id = t.id")}
        self.assertEqual(rows["Ella Langley - A.mp3"]["n"], 1000)
        self.assertIn("decode failed", rows["Ella Langley - B.mp3"]["error"])
        self.tools.peaks_calls.clear()
        self.sc.run()                     # quick: nothing to redo, the failure waits for a full scan
        self.assertEqual(self.tools.peaks_calls, [])
        self.tools.fail_peaks.clear()
        self.sc.run(full=True)
        self.assertEqual(self.tools.peaks_calls, ["Ella Langley - B.mp3"])
        self.set_setting("analysis.peaks_enabled", False)
        self.add("Ella Langley - C.mp3", mp3("C"))
        self.tools.peaks_calls.clear()
        self.sc.run()
        self.assertEqual(self.tools.peaks_calls, [])


class TestPathsValidation(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="nc-paths-")
        self.a = os.path.join(self.tmp, "a")
        self.b = os.path.join(self.tmp, "b")
        os.makedirs(os.path.join(self.a, "inner"))
        os.makedirs(self.b)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def bad(self, value, needle):
        with self.assertRaises(ValueError) as cm:
            neon_core.validate_setting("library.paths", value)
        self.assertIn(needle, str(cm.exception))

    def test_rules(self):
        self.assertEqual(neon_core.validate_setting("library.paths", [self.a, self.b + "/"]), [self.a, self.b])
        self.bad(["music"], "not an absolute path")
        self.bad([os.path.join(self.tmp, "nope")], "does not exist")
        self.bad([self.a, self.a + "/"], "duplicates")
        self.bad([self.a, os.path.join(self.a, "inner")], "nested inside")
        self.bad([os.path.join(self.a, "inner"), self.a], "nested inside")
        self.bad([], "non-empty")
        f = os.path.join(self.tmp, "file")
        open(f, "w").close()
        self.bad([f], "not a directory")


class TestAppWiring(ScannerTestBase):
    """startScan / getScanStatus / settings → scanner, through the App object."""

    def setUp(self):
        super().setUp()
        os.environ.pop("NEON_CORE_PASSWORD_KEY", None)
        self.app = neon_core.App(self.lib, self.tmp, 0)
        self.app.scanner = self.make_scanner()
        self.admin = {"is_admin": 1, "username": "admin"}
        self.user = {"is_admin": 0, "username": "bob"}

    def test_admin_only(self):
        for ep in (self.app.ep_startScan, self.app.ep_getScanStatus):
            with self.assertRaises(neon_core.ApiError) as cm:
                ep({}, self.user)
            self.assertEqual(cm.exception.code, 50)

    def test_start_scan_runs_in_background_and_reports_progress(self):
        for i in range(8):
            self.add(f"Ella Langley - {i}.mp3", mp3(str(i)))
        self.tools.delay = 0.05
        st = self.app.ep_startScan({"fullScan": "true"}, self.admin)["scanStatus"]
        self.assertTrue(st["scanning"])
        self.assertEqual(st["scanType"], "full")
        seen_mid = None
        for _ in range(200):
            s = self.app.ep_getScanStatus({}, self.admin)["scanStatus"]
            if s["scanning"] and s["count"] > 0:
                seen_mid = s
                break
            time.sleep(0.01)
        self.assertIsNotNone(seen_mid, "never observed a running scan")
        self.assertIn("elapsedTime", seen_mid)
        self.assertTrue(self.app.scanner.wait_idle(30))
        done = self.app.ep_getScanStatus({}, self.admin)["scanStatus"]
        self.assertFalse(done["scanning"])
        self.assertEqual(done["count"], 8)
        self.assertIn("lastScan", done)
        self.assertNotIn("error", done)

    def test_changing_library_paths_schedules_a_rescan(self):
        second = os.path.join(self.tmp, "music2")
        os.makedirs(second)
        self.add("X - One.mp3", mp3("One", artist="X"), root=second)
        doc = self.app.put_settings({"library.paths": [self.lib, second]}, self.admin)
        self.assertEqual(doc["settings"]["library.paths"], [self.lib, second])
        self.assertTrue(self.app.scanner.wait_idle(30))
        st = self.app.ep_getScanStatus({}, self.admin)["scanStatus"]
        self.assertEqual(st["scanReason"], "settings: library.paths")
        self.assertEqual(st["count"], 1)
        with self.assertRaises(neon_core.ApiError) as cm:
            self.app.put_settings({"library.paths": ["relative/path"]}, self.admin)
        self.assertEqual(cm.exception.code, 0)

    def test_get_waveform(self):
        self.add("Ella Langley - A.mp3", mp3("A"))
        self.app.scanner.run()
        tid = self.track("Ella Langley - A.mp3")["id"]
        r = self.app.ep_getWaveform({"id": tid}, self.user)
        self.assertEqual(r["waveform"]["buckets"], 1000)
        self.assertEqual(len(__import__("base64").b64decode(r["waveform"]["peaks"])), 1000)
        with self.assertRaises(neon_core.ApiError) as cm:
            self.app.ep_getWaveform({"id": "trnope"}, self.user)
        self.assertEqual(cm.exception.code, 70)


if __name__ == "__main__":
    unittest.main(verbosity=2)
