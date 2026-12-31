"""GET /api/track?id=<track id>: one track's details for the client's info panel.

    python3 -m unittest discover -s tests -v        (from the repo root)

Session-gated like /api/lyrics (any signed-in user), 404 for an unknown id, and never a blob,
the embedded lyrics text, or the absolute server path.
"""
import json
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)

import libfixture as fx  # noqa: E402
from test_onboarding import HttpBase, cred  # noqa: E402

PEAKS = bytes(range(200)) * 5           # 1000 bytes
EMBED = b"\x00\x00\x80\x3f" * 1280      # 5120 bytes
LYRICS = "secret embedded lyric line"


class TrackInfoBase(HttpBase):
    def setUp(self):
        super().setUp()
        fx.build(self.app, self.lib)
        self.ct = fx.tid("t_ct")
        uid = self.app.db.execute('SELECT id FROM "user" WHERE username = ?', (fx.OTHER,)).fetchone()[0]
        with self.app.db_lock, self.app.db:
            self.app.db.execute(
                "UPDATE track SET lyrics_embedded = ?, isrc = '[\"GBAYE0601690\"]', composer_display = 'Lennon', "
                "mbz_recording_id = 'rec-1', subtitle = 'Remastered' WHERE id = ?", (LYRICS, self.ct))
            self.app.db.execute(
                "UPDATE track_analysis SET peaks = ?, buckets = 1000, fingerprint = 'AQAAfp', fp_duration = 120, "
                "loudness_lufs = -9.5, true_peak_dbfs = -0.3, loudness_range = 6.2, bpm = 82.4, "
                "musical_key = 'D minor', danceability = 0.61, style = ?, embedding = ?, sonic_at = 20000, "
                "analyzed_at = 15000 WHERE track_id = ?",
                (PEAKS, json.dumps([{"name": "Rock---Blues Rock", "p": 0.7}]), EMBED, self.ct))
            self.app.db.execute("INSERT INTO annotation(user_id, item_type, item_id, starred_at, rating, play_count) "
                                "VALUES (?, 'track', ?, 12000, 4, 7)", (uid, self.ct))

    def get(self, tid, creds=True, password=fx.PASSWORD):
        q = {"id": tid}
        if creds:
            q.update(cred(fx.OTHER, password))
        return self.call("GET", "/api/track", q=q)


class TestTrackRoute(TrackInfoBase):
    def test_needs_a_session(self):
        st, _, raw = self.get(self.ct, creds=False)
        self.assertEqual((st, json.loads(raw)["error"]["code"]), (401, 10))
        st, _, _ = self.get(self.ct, password="wrong")
        self.assertEqual(st, 401)

    def test_unknown_id_is_404_and_missing_id_400(self):
        st, _, raw = self.get("tr-does-not-exist")
        self.assertEqual((st, json.loads(raw)["error"]["code"]), (404, 70))
        self.assertEqual(json.loads(raw)["error"]["message"], "Track not found")
        st, _, _ = self.get("")
        self.assertEqual(st, 400)

    def test_document_for_a_known_track(self):
        st, hdr, raw = self.get(self.ct)       # a non-admin user: any signed-in user may read it
        self.assertEqual(st, 200)
        self.assertIn("no-store", hdr["Cache-Control"])
        doc = json.loads(raw)
        self.assertEqual(set(doc) >= {"id", "coverArt", "identity", "file", "replayGain", "analysis", "library"},
                         True, doc.keys())
        self.assertEqual(doc["id"], self.ct)
        self.assertEqual(doc["coverArt"], f"mf-{self.ct}_{fx.ART_SHA[:8]}")
        idn = doc["identity"]
        self.assertEqual((idn["title"], idn["subtitle"], idn["artist"], idn["album"], idn["composer"]),
                         ("Come Together", "Remastered", "The Beatles", "Abbey Road", "Lennon"))
        self.assertEqual((idn["artistId"], idn["albumId"]), (fx.aid("beatles"), fx.alid("abbey")))
        self.assertEqual((idn["track"], idn["disc"], idn["year"]), (1, 1, 1969))
        self.assertEqual(idn["isrc"], ["GBAYE0601690"])
        self.assertEqual(idn["musicBrainzRecordingId"], "rec-1")
        self.assertEqual(idn["genres"], ["Rock"])
        self.assertTrue(idn["hasEmbeddedLyrics"])
        f = doc["file"]
        self.assertEqual(f["path"], "flat/Beatles - Come Together.mp3")
        self.assertEqual((f["suffix"], f["size"], f["sampleRate"], f["channels"], f["missing"]),
                         ("mp3", 100_000, 44100, 2, False))
        self.assertTrue(f["added"].endswith("Z"))
        rg = doc["replayGain"]
        self.assertEqual((rg["tag"]["trackGain"], rg["tag"]["trackPeak"]), (-8.75, 1.21566))
        self.assertEqual((rg["computed"]["trackGain"], rg["computed"]["trackPeak"]), (-8.70, 1.30))
        an = doc["analysis"]
        self.assertEqual((an["loudnessLufs"], an["truePeakDbfs"], an["loudnessRange"]), (-9.5, -0.3, 6.2))
        self.assertEqual((an["bpm"], an["key"], an["danceability"]), (82.4, "D minor", 0.61))
        self.assertEqual(an["styles"], [{"name": "Rock---Blues Rock", "p": 0.7}])
        self.assertEqual((an["hasWaveform"], an["waveformBytes"]), (True, len(PEAKS)))
        self.assertEqual((an["hasEmbedding"], an["embeddingBytes"]), (True, len(EMBED)))
        self.assertTrue(an["hasFingerprint"])
        self.assertTrue(an["sonicAt"] and an["analyzedAt"])
        lib = doc["library"]
        self.assertEqual((lib["playCount"], lib["rating"]), (7, 4))
        self.assertTrue(lib["starred"])

    def test_never_a_blob_lyrics_or_server_path(self):
        st, _, raw = self.get(self.ct)
        text = raw.decode()
        self.assertEqual(st, 200)
        self.assertNotIn(LYRICS, text)
        self.assertNotIn("AQAAfp", text)               # fingerprint text
        self.assertNotIn(self.lib, text)               # absolute library root
        for key in ("peaks", "embedding", "fingerprint", "sonic_code", "lyrics_embedded", "tags_json"):
            self.assertNotIn(f'"{key}"', text, key)

    def test_track_without_analysis_and_annotation(self):
        st, _, raw = self.get(fx.tid("t_help"))
        doc = json.loads(raw)
        self.assertEqual(st, 200)
        self.assertIsNone(doc["analysis"])
        self.assertIsNone(doc["coverArt"])
        self.assertEqual(doc["replayGain"]["computed"], {"trackGain": None, "trackPeak": None,
                                                        "albumGain": None, "albumPeak": None})
        self.assertEqual((doc["library"]["playCount"], doc["library"]["starred"]), (0, None))

    def test_missing_track_is_described_as_missing(self):
        st, _, raw = self.get(fx.tid("t_gone"))
        self.assertEqual(st, 200)
        self.assertTrue(json.loads(raw)["file"]["missing"])


if __name__ == "__main__":
    unittest.main()
