"""The browse-and-play layer (library.py): SPEC §4.2, §4.3, §4.3.1, §5.3, §7, §8.5.

Synthetic SQLite fixture (tests/libfixture.py), fake audio bytes, no ffmpeg.
"""
import hashlib
import json
import logging
import os
import secrets
import shutil
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from http.server import ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)

import libfixture as fx  # noqa: E402
import library  # noqa: E402
import neon_core  # noqa: E402
from library import UNSATISFIABLE, parse_range  # noqa: E402

logging.getLogger().addHandler(logging.NullHandler())   # keep warnings off the test output


class TestRangeParsing(unittest.TestCase):
    SIZE = 1000

    def test_closed(self):
        self.assertEqual(parse_range("bytes=0-99", self.SIZE), (0, 99))

    def test_open_ended(self):
        self.assertEqual(parse_range("bytes=100-", self.SIZE), (100, 999))

    def test_suffix(self):
        self.assertEqual(parse_range("bytes=-50", self.SIZE), (950, 999))
        self.assertEqual(parse_range("bytes=-5000", self.SIZE), (0, 999))   # longer than the file

    def test_past_end_is_416(self):
        self.assertEqual(parse_range("bytes=999999-", self.SIZE), UNSATISFIABLE)
        self.assertEqual(parse_range("bytes=1000-", self.SIZE), UNSATISFIABLE)   # start == size

    def test_end_clamped(self):
        self.assertEqual(parse_range("bytes=900-5000", self.SIZE), (900, 999))

    def test_malformed_ignored(self):
        for h in ("bytes=abc", "bytes=", "bytes=-", "items=0-5", "bytes=9-3", "bytes=1-2-3", "0-99"):
            self.assertIsNone(parse_range(h, self.SIZE), h)

    def test_multiple_ranges_first_only(self):
        self.assertEqual(parse_range("bytes=0-9, 20-29, 50-", self.SIZE), (0, 9))

    def test_missing(self):
        self.assertIsNone(parse_range(None, self.SIZE))
        self.assertIsNone(parse_range("", self.SIZE))

    def test_if_range(self):
        self.assertTrue(library.if_range_ok(None, '"a"', "x"))
        self.assertTrue(library.if_range_ok('"a"', '"a"', "x"))
        self.assertFalse(library.if_range_ok('"stale"', '"a"', "x"))
        self.assertFalse(library.if_range_ok('W/"a"', '"a"', "x"))


class TestQueryHelpers(unittest.TestCase):
    def test_empty_query_forms(self):
        for q in (None, "", "  ", '""', "*", ' "" '):
            self.assertTrue(library.is_empty_query(q), repr(q))
        self.assertFalse(library.is_empty_query("a"))

    def test_prefix_match(self):
        self.assertTrue(library.text_matches(["come", "tog"], "come together abbey road the beatles"))
        self.assertFalse(library.text_matches(["ether"], "come together"))

    def test_cover_id_roundtrip(self):
        cid = library.cover_id("al", "al123_x", "deadbeefcafe")
        self.assertEqual(cid, "al-al123_x_deadbeef")
        self.assertEqual(library.parse_cover_id(cid), ("al", "al123_x", "deadbeef"))
        self.assertEqual(library.parse_cover_id("tr999"), (None, "tr999", None))


class LibBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="nc-lib-")
        self.lib = os.path.join(self.tmp, "music")
        self.data = os.path.join(self.tmp, "data")
        os.makedirs(self.lib)
        os.makedirs(self.data)
        os.environ.pop("NEON_CORE_PASSWORD_KEY", None)
        neon_core._fails.clear()
        self.app = neon_core.App(self.lib, self.data, 0)
        fx.build(self.app, self.lib)
        self.user = self.app.db.execute('SELECT * FROM "user" WHERE username = ?', (fx.USER,)).fetchone()

    def tearDown(self):
        self.app.db.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def call(self, ep, **p):
        return getattr(self.app, "ep_" + ep)(library.Params(p.items()), self.user)

    def set(self, k, v):
        with self.app.db_lock, self.app.db:
            self.app.db.execute("UPDATE settings SET v = ? WHERE k = ?", (json.dumps(v), k))

    def assertApiError(self, code, ep, **p):
        with self.assertRaises(library.ApiError) as cm:
            self.call(ep, **p)
        self.assertEqual(cm.exception.code, code)


PRESENT = [t for t in fx.TRACKS if not t[11]]


class TestSearchFastSync(LibBase):
    def ids(self, r, kind):
        return [x["id"] for x in r["searchResult3"].get(kind, [])]

    def test_empty_query_forms_return_everything(self):
        want_songs = [fx.tid(t[0]) for t in PRESENT]           # seq order
        for q in ("", '""', "*", None):
            p = {"songCount": "100000", "albumCount": "100000", "artistCount": "100000"}
            if q is not None:
                p["query"] = q
            r = self.call("search3", **p)
            self.assertEqual(self.ids(r, "song"), want_songs, repr(q))
            self.assertEqual(len(self.ids(r, "album")), 7, repr(q))        # Gone Album excluded
            self.assertNotIn(fx.aid("gone"), self.ids(r, "artist"))
            self.assertIn(fx.aid("composer"), self.ids(r, "artist"))        # contributors included

    def test_no_maximum_and_paging(self):
        r = self.call("search3", query="", songCount="100000", albumCount="0", artistCount="0")
        self.assertEqual(len(r["searchResult3"]["song"]), len(PRESENT))
        page = self.call("search3", query="", songCount="3", songOffset="2", albumCount="0", artistCount="0")
        self.assertEqual(self.ids(page, "song"), [fx.tid(t[0]) for t in PRESENT][2:5])

    def test_zero_count_skips_type(self):
        r = self.call("search3", query="", songCount="0", albumCount="0", artistCount="5")
        self.assertNotIn("song", r["searchResult3"])
        self.assertNotIn("album", r["searchResult3"])
        self.assertEqual(len(r["searchResult3"]["artist"]), 5)

    def test_default_counts_are_20(self):
        r = self.call("search3", query="")
        self.assertEqual(len(r["searchResult3"]["song"]), len(PRESENT))   # 9 < 20

    def test_album_and_artist_orders(self):
        r = self.call("search3", query="", songCount="0", albumCount="100", artistCount="100")
        created = [fx.ALBUMS[k][3] for k in fx.ALBUMS if not fx.ALBUMS[k][5]]
        got = [next(fx.ALBUMS[k][3] for k in fx.ALBUMS if fx.alid(k) == i) for i in self.ids(r, "album")]
        self.assertEqual(got, sorted(created))
        names = [a["name"] for a in r["searchResult3"]["artist"]]
        self.assertEqual(names, ["10cc", "ABBA", "The Beatles", "Carl Composer", "Empty Artist",
                                 "Ólafur Arnalds", "Zed"])

    def test_query_prefix_match_and_single_letter(self):
        r = self.call("search3", query="come tog")
        self.assertEqual(self.ids(r, "song"), [fx.tid("t_ct")])
        r = self.call("search3", query="beat")
        self.assertEqual(len(self.ids(r, "song")), 5)
        self.assertEqual([s["title"] for s in r["searchResult3"]["song"]],
                         sorted([s["title"] for s in r["searchResult3"]["song"]], key=lambda t: t.lower()))
        self.assertEqual(self.ids(r, "artist"), [fx.aid("beatles")])
        self.assertEqual(self.call("search3", query="a")["searchResult3"], {})
        self.assertEqual(self.call("search3", query="olaf")["searchResult3"]["artist"][0]["name"],
                         "Ólafur Arnalds")   # diacritics folded
        self.assertEqual(self.call("search3", query="ghost")["searchResult3"], {})   # missing never returned

    def test_search2_shapes(self):
        r = self.call("search2", query="", songCount="1", albumCount="1", artistCount="1")["searchResult2"]
        self.assertTrue(r["album"][0]["isDir"])
        self.assertNotIn("roles", r["artist"][0])


class TestSongFields(LibBase):
    def all_songs(self):
        return self.call("search3", query="", songCount="100000")["searchResult3"]["song"]

    def test_path_is_real_relative_path(self):
        want = {fx.tid(t[0]): t[6] for t in PRESENT}
        songs = self.all_songs()
        self.assertEqual(len(songs), len(want))
        for s in songs:
            self.assertEqual(s["path"], want[s["id"]])
            self.assertFalse(s["path"].startswith("/"))
        self.assertEqual(self.call("getSong", id=fx.tid("t_rar"))["song"]["path"], "deep/nested/dir/rare one.m4a")

    def rg(self, key):
        return self.call("getSong", id=fx.tid(key))["song"]["replayGain"]

    def test_replaygain_computed_default(self):
        self.assertEqual(self.rg("t_ct"), {"trackGain": -8.70, "trackPeak": 1.30,
                                           "albumGain": -9.70, "albumPeak": 1.30})
        self.assertEqual(self.rg("t_sun"), {"trackGain": -6.0, "trackPeak": 0.9,
                                            "albumGain": -6.5, "albumPeak": 0.9})   # no measurement → tags
        # a measurement but no tag still gets a gain
        self.assertEqual(self.rg("t_some")["trackGain"], -3.21)
        self.assertEqual(self.rg("t_help"), {})

    def test_replaygain_tags_source(self):
        self.set("replaygain.source", "tags")
        self.assertEqual(self.rg("t_ct")["trackGain"], -8.75)
        self.assertEqual(self.rg("t_ct")["trackPeak"], 1.21566)
        self.assertEqual(self.rg("t_some"), {})
        self.set("replaygain.enabled", False)
        self.assertEqual(self.rg("t_ct"), {})

    def test_child_fields(self):
        s = self.call("getSong", id=fx.tid("t_ct"))["song"]
        self.assertEqual((s["title"], s["album"], s["artist"], s["track"], s["discNumber"], s["year"]),
                         ("Come Together", "Abbey Road", "The Beatles", 1, 1, 1969))
        self.assertEqual(s["coverArt"], f"mf-{fx.tid('t_ct')}_{fx.ART_SHA[:8]}")
        self.assertEqual((s["suffix"], s["contentType"], s["size"], s["bitRate"]), ("mp3", "audio/mpeg", 100000, 320))
        self.assertEqual(s["genres"], [{"name": "Rock"}])
        self.assertEqual(s["artists"], [{"id": fx.aid("beatles"), "name": "The Beatles"}])
        # a track without its own art inherits the album's coverArt
        sun = self.call("getSong", id=fx.tid("t_sun"))["song"]
        self.assertEqual(sun["coverArt"], f"al-{fx.alid('abbey')}_{fx.ART_SHA[:8]}")
        # no art anywhere → no coverArt field
        self.assertNotIn("coverArt", self.call("getSong", id=fx.tid("t_zeb"))["song"])
        some = self.call("getSong", id=fx.tid("t_some"))["song"]
        self.assertEqual(some["contributors"][0]["role"], "composer")


class TestOrdering(LibBase):
    def test_album_track_order(self):
        al = self.call("getAlbum", id=fx.alid("abbey"))["album"]
        # disc 1 track 1, disc 1 track 2, disc 2 track 1
        self.assertEqual([s["title"] for s in al["song"]], ["Come Together", "Something", "Here Comes the Sun"])
        self.assertEqual(al["songCount"], 3)

    def test_artist_albums_order_year_zero_last(self):
        ar = self.call("getArtist", id=fx.aid("beatles"))["artist"]
        self.assertEqual([a["name"] for a in ar["album"]], ["Help!", "Abbey Road", "Rarities"])

    def test_artists_index(self):
        idx = self.call("getArtists")["artists"]
        self.assertEqual(idx["ignoredArticles"], "The El La Los Las Le Les Os As O A")
        self.assertEqual([(g["name"], [a["name"] for a in g["artist"]]) for g in idx["index"]],
                         [("#", ["10cc"]), ("A", ["ABBA"]), ("B", ["The Beatles"]), ("O", ["Ólafur Arnalds"]),
                          ("X-Z", ["Zed"])])   # album artists only; missing artist excluded

    def test_get_indexes_if_modified_since(self):
        r = self.call("getIndexes", ifModifiedSince="1700000000000")["indexes"]
        self.assertNotIn("index", r)
        r = self.call("getIndexes", ifModifiedSince="1")["indexes"]
        self.assertIn("index", r)

    def test_album_lists(self):
        names = lambda r: [a["name"] for a in r["albumList2"].get("album", [])]   # noqa: E731
        r = self.call("getAlbumList2", type="alphabeticalByName", size="100")
        self.assertEqual(names(r), ["Abbey Road", "Arrival", "Bloody Tourist", "Été", "Help!", "Rarities",
                                    "The Zebra"])
        self.assertEqual(r["__headers__"]["X-Total-Count"], "7")
        r = self.call("getAlbumList2", type="alphabeticalByArtist", size="100")
        self.assertEqual(names(r), ["Bloody Tourist", "Arrival", "Rarities", "Help!", "Abbey Road", "Été",
                                    "The Zebra"])
        r = self.call("getAlbumList2", type="newest", size="2")
        self.assertEqual(names(r), ["Bloody Tourist", "Help!"])
        self.assertEqual(r["__headers__"]["X-Total-Count"], "7")
        r = self.call("getAlbumList2", type="byYear", fromYear="1970", toYear="1960", size="10")
        self.assertEqual(names(r), ["Abbey Road", "Help!"])
        self.assertEqual(names(self.call("getAlbumList2", type="byGenre", genre="Pop")), ["Arrival"])
        self.assertEqual(len(self.call("getAlbumList2", type="random", size="100")["albumList2"]["album"]), 7)
        self.assertEqual(self.call("getAlbumList", type="newest", size="1")["albumList"]["album"][0]["isDir"], True)

    def test_album_list_errors_and_empty(self):
        self.assertApiError(10, "getAlbumList2", type="byYear")
        self.assertApiError(10, "getAlbumList2", type="byGenre")
        self.assertApiError(0, "getAlbumList2", type="bogus")
        self.assertEqual(self.call("getAlbumList2", type="starred")["albumList2"], {})   # empty, not an error


class TestErrorsAndEmpty(LibBase):
    def test_unknown_ids_are_70(self):
        for ep in ("getAlbum", "getSong", "getArtist", "getMusicDirectory", "getPlaylist"):
            self.assertApiError(70, ep, id="nope")
        self.assertApiError(70, "getSong", id=fx.tid("t_gone"))          # missing = not found
        self.assertApiError(70, "getAlbum", id=fx.alid("goneal"))

    def test_missing_id_is_10(self):
        self.assertApiError(10, "getAlbum")

    def test_empty_results_are_not_errors(self):
        r = self.call("getArtist", id=fx.aid("emptyar"))["artist"]
        self.assertNotIn("album", r)
        self.assertEqual(r["albumCount"], 0)
        self.assertEqual(self.call("getStarred2")["starred2"], {})        # the missing track's star is hidden
        self.assertEqual(self.call("getTopSongs", artist="Nobody")["topSongs"], {})
        self.assertEqual(self.call("getSongsByGenre", genre="Jazz")["songsByGenre"], {})

    def test_music_directory(self):
        d = self.call("getMusicDirectory", id=fx.aid("beatles"))["directory"]
        self.assertEqual([c["title"] for c in d["child"]], ["Help!", "Abbey Road", "Rarities"])
        self.assertTrue(all(c["isDir"] and c["parent"] == fx.aid("beatles") for c in d["child"]))
        d = self.call("getMusicDirectory", id=fx.alid("abbey"))["directory"]
        self.assertEqual(d["parent"], fx.aid("beatles"))
        self.assertEqual(len(d["child"]), 3)

    def test_genres_and_folders(self):
        g = self.call("getGenres")["genres"]["genre"]
        self.assertEqual([(x["value"], x["songCount"], x["albumCount"]) for x in g], [("Pop", 1, 1), ("Rock", 2, 1)])
        self.assertEqual(self.call("getMusicFolders")["musicFolders"]["musicFolder"], [{"id": 1, "name": "Music"}])
        self.assertApiError(70, "getAlbumList2", type="newest", musicFolderId="99")


class TestState(LibBase):
    def test_star_unstar_starred2(self):
        self.call("star", id=fx.tid("t_ct"), albumId=fx.alid("help"), artistId=fx.aid("abba"))
        p = library.Params([("id", fx.tid("t_sun")), ("id", "unknown-id")])
        self.app.ep_star(p, self.user)                                    # unknown ignored, repeat kept
        s = self.call("getStarred2")["starred2"]
        self.assertEqual({x["id"] for x in s["song"]}, {fx.tid("t_ct"), fx.tid("t_sun")})
        self.assertEqual([x["id"] for x in s["album"]], [fx.alid("help")])
        self.assertEqual([x["id"] for x in s["artist"]], [fx.aid("abba")])
        self.assertIn("starred", self.call("getSong", id=fx.tid("t_ct"))["song"])
        self.call("unstar", id=fx.tid("t_ct"))
        s = self.call("getStarred")["starred"]
        self.assertEqual([x["id"] for x in s["song"]], [fx.tid("t_sun")])
        self.assertTrue(s["album"][0]["isDir"])
        # the missing track's star row is still there
        n = self.app.db.execute("SELECT count(*) FROM annotation WHERE item_id = ? AND starred_at IS NOT NULL",
                                (fx.tid("t_gone"),)).fetchone()[0]
        self.assertEqual(n, 1)

    def test_scrobble_counts_and_now_playing(self):
        p = library.Params([("id", fx.tid("t_ct")), ("time", "1700000000000"), ("c", "test")])
        self.app.ep_scrobble(p, self.user)
        self.app.ep_scrobble(library.Params([("id", "nope"), ("c", "test")]), self.user)   # ok, ignored
        s = self.call("getSong", id=fx.tid("t_ct"))["song"]
        self.assertEqual(s["playCount"], 1)
        self.assertEqual(s["played"], "2023-11-14T22:13:20.000Z")
        al = self.call("getAlbum", id=fx.alid("abbey"))["album"]
        self.assertEqual(al["playCount"], 1)
        self.assertEqual(self.call("getAlbumList2", type="recent")["albumList2"]["album"][0]["id"], fx.alid("abbey"))
        self.assertEqual(self.call("getNowPlaying")["nowPlaying"], {})
        self.app.ep_scrobble(library.Params([("id", fx.tid("t_sun")), ("submission", "false"), ("c", "symfonium")],
                                            {"User-Agent": "Symfonium/12"}), self.user)
        e = self.call("getNowPlaying")["nowPlaying"]["entry"]
        self.assertEqual((e[0]["id"], e[0]["username"], e[0]["playerName"]),
                         (fx.tid("t_sun"), fx.USER, "symfonium [Symfonium]"))

    def test_top_songs(self):
        self.call("star", id=fx.tid("t_sun"))
        r = self.call("getTopSongs", artist="the beatles")["topSongs"]["song"]
        self.assertEqual([s["id"] for s in r], [fx.tid("t_sun")])
        r = self.call("getTopSongs", id=fx.aid("beatles"))["topSongs"]["song"]
        self.assertEqual(len(r), 1)

    def test_random_and_genre_songs(self):
        self.assertEqual(len(self.call("getRandomSongs", size="100")["randomSongs"]["song"]), len(PRESENT))
        r = self.call("getSongsByGenre", genre="Rock")["songsByGenre"]["song"]
        self.assertEqual([s["title"] for s in r], ["Come Together", "Here Comes the Sun"])

    def test_playlists(self):
        pls = self.call("getPlaylists")["playlists"]["playlist"]
        self.assertEqual([(x["name"], x["readonly"]) for x in pls], [("Road Trip", False), ("Shared", True)])
        pl = self.call("getPlaylist", id="pl_dad")["playlist"]
        self.assertEqual([e["id"] for e in pl["entry"]], [fx.tid("t_help"), fx.tid("t_ct"), fx.tid("t_help")])
        self.assertEqual(pl["songCount"], 3)                               # the missing entry is hidden
        self.assertEqual(pl["coverArt"], f"pl-pl_dad_{fx.ART_SHA[:8]}")
        self.assertApiError(70, "getPlaylist", id="pl_kid")                # another user's private list

    def test_system(self):
        self.assertEqual(self.call("getLicense"), {"license": {"valid": True}})
        self.assertEqual(self.call("tokenInfo"), {"tokenInfo": {"username": fx.USER}})


def tok(u, pw):
    s = secrets.token_hex(8)
    return {"u": u, "t": hashlib.md5((pw + s).encode()).hexdigest(), "s": s, "v": "1.16.1", "c": "test", "f": "json"}


class TestHttp(LibBase):
    def setUp(self):
        super().setUp()
        handler = type("H", (neon_core.Handler,), {"app": self.app})
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.srv.daemon_threads = True
        self.base = f"http://127.0.0.1:{self.srv.server_address[1]}"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        super().tearDown()

    def get(self, ep, headers=None, method="GET", **q):
        url = f"{self.base}/rest/{ep}?" + urllib.parse.urlencode({**tok(fx.USER, fx.PASSWORD), **q})
        req = urllib.request.Request(url, headers=headers or {}, method=method)
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, r.headers, r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.headers, e.read()

    def test_cover_art_stored_mime_and_bytes(self):
        cid = f"al-{fx.alid('abbey')}_{fx.ART_SHA[:8]}"
        st, h, body = self.get("getCoverArt", id=cid)
        self.assertEqual((st, h["Content-Type"], body), (200, "image/png", fx.ART))
        self.assertEqual(h["Cache-Control"], "public, max-age=31536000, immutable")
        st, h, body = self.get("getCoverArt", id=f"al-{fx.alid('abbey')}_00000000")      # stale hash
        self.assertEqual((st, body, h["Cache-Control"]), (200, fx.ART, "public, max-age=86400"))
        st, h, body = self.get("getCoverArt", id=fx.alid("abbey"))                        # bare ID tolerated
        self.assertEqual(body, fx.ART)
        st, h, _ = self.get("getCoverArt", id=cid, size="2")    # 4×4 > 2: no ffmpeg here → original
        self.assertEqual(st, 200)
        st, h, _ = self.get("getCoverArt", id=cid, size="600")  # never upscale
        self.assertEqual(h["Content-Type"], "image/png")
        etag = self.get("getCoverArt", id=cid)[1]["ETag"]
        st, _, body = self.get("getCoverArt", headers={"If-None-Match": etag}, id=cid)
        self.assertEqual((st, body), (304, b""))
        st, h, body = self.get("getCoverArt", id=f"al-{fx.alid('zebra')}")               # no art → placeholder
        self.assertEqual((st, h["Content-Type"], h["Cache-Control"]), (200, "image/png", "no-store"))
        self.assertEqual(body, library.PLACEHOLDER_PNG)
        st, h, _ = self.get("getCoverArt", id="garbage")
        self.assertEqual(h["Cache-Control"], "no-store")

    def test_resize_uses_injected_resizer_and_caches(self):
        calls = []
        self.app.resize_image = lambda data, size: calls.append(size) or b"\xff\xd8\xffJPEG"
        cid = f"mf-{fx.tid('t_ct')}_{fx.ART_SHA[:8]}"
        for _ in range(2):
            st, h, body = self.get("getCoverArt", id=cid, size="2")
            self.assertEqual((st, h["Content-Type"], body), (200, "image/jpeg", b"\xff\xd8\xffJPEG"))
        self.assertEqual(calls, [2])                                       # second hit from the disk cache

    def test_stream_head_and_ranges(self):
        sid = fx.tid("t_sun")
        full = fx.file_bytes(4096)
        st, h, body = self.get("stream", id=sid, maxBitRate="128", format="opus", timeOffset="30")
        self.assertEqual((st, body), (200, full))           # ORIGINAL only; offset/format ignored
        self.assertEqual(h["Accept-Ranges"], "bytes")
        self.assertEqual(h["Content-Length"], "4096")
        self.assertEqual(h["Content-Type"], "audio/mpeg")
        self.assertEqual(h["ETag"], f'"{sid}-4096-1700000000000000000"')
        self.assertEqual(h["Cache-Control"], "private, max-age=0")
        self.assertEqual(h["X-Content-Duration"], "201.00")
        self.assertEqual(h["Last-Modified"], "Tue, 14 Nov 2023 22:13:20 GMT")
        st, h, body = self.get("stream", method="HEAD", id=sid)
        self.assertEqual((st, h["Content-Length"], body), (200, "4096", b""))
        st, h, body = self.get("stream", headers={"Range": "bytes=10-19"}, id=sid)
        self.assertEqual((st, h["Content-Range"], h["Content-Length"], body),
                         (206, "bytes 10-19/4096", "10", full[10:20]))
        st, h, body = self.get("stream", headers={"Range": "bytes=-5"}, id=sid)
        self.assertEqual((st, body), (206, full[-5:]))
        st, h, body = self.get("stream", headers={"Range": "bytes=4096-"}, id=sid)
        self.assertEqual((st, h["Content-Range"], body), (416, "bytes */4096", b""))
        st, h, body = self.get("stream", headers={"Range": "bytes=abc"}, id=sid)
        self.assertEqual((st, body), (200, full))
        st, h, body = self.get("stream", headers={"Range": "bytes=0-1,5-6"}, id=sid)
        self.assertEqual((st, body), (206, full[:2]))
        st, h, body = self.get("stream", headers={"Range": "bytes=0-1", "If-Range": '"stale"'}, id=sid)
        self.assertEqual((st, len(body)), (200, 4096))
        etag = h["ETag"]
        st, _, body = self.get("stream", headers={"Range": "bytes=0-1", "If-Range": etag}, id=sid)
        self.assertEqual((st, body), (206, full[:2]))
        st, _, body = self.get("stream", id="nope")
        self.assertEqual(json.loads(body)["subsonic-response"]["error"]["code"], 70)

    def test_remaining_endpoints_still_501(self):
        for ep in ("download", "getLyricsBySongId", "createPlaylist", "getPlayQueue"):
            self.assertEqual(self.get(ep, id="x")[0], 501, ep)

    def test_xml_and_repeated_ids(self):
        st, h, body = self.get("getAlbum", id=fx.alid("abbey"), f="xml")
        self.assertIn(b"<song ", body)
        self.assertIn(b'path="flat/Beatles - Come Together.mp3"', body)



class TestSmokeHttp(unittest.TestCase):
    """Boots the real server process against the fixture (tests/smoke_library_http.py)."""

    def test_smoke(self):
        import smoke_library_http
        lines = []
        ok = smoke_library_http.Smoke(out=lines.append).run()
        self.assertTrue(ok, "\n".join(lines))


if __name__ == "__main__":
    unittest.main()
