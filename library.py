"""Neon-Core library + streaming layer — the browse-and-play path (SPEC §4.2, §4.3, §5.3, §7).

A read layer over the tables the scanner fills (track, album, artist, album_artist, track_artist,
genre/track_genre, track_analysis, art_blob) plus the per-user state tables (annotation, scrobble,
playlist, bookmark). `LibraryMixin` is mixed into neon_core.App; it uses `self.db`, `self.db_lock`
and `self.setting()`.

Deliberate v1 choices (recorded in SPEC §5.2a / §7.4):
  * `stream` serves the ORIGINAL file only. `maxBitRate`, `format` and `timeOffset` are accepted
    and ignored (no transcoding yet), so a FLAC streams as FLAC. Range is fully honoured (§5.3).
  * `getCoverArt?square=true` is not cropped (crop-vs-pad is UNKNOWN, SPEC §7.4); `size` scales
    with ffmpeg when it is available and otherwise serves the original.
"""
import json
import math
import operator
import os
import re
import shutil
import struct
import subprocess
import sys
import threading
import time
import zlib
from array import array
from email.utils import formatdate

import scanner


class ApiError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code, self.message = code, message


def iso(epoch):
    return time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(epoch))


class Params(dict):
    """Request parameters: `p[k]` is the first value (as before); `p.getall(k)` keeps repeats in
    order (`id=a&id=b`). `headers` are the request headers, `method` the HTTP method."""

    def __init__(self, pairs=(), headers=None, method="GET"):
        super().__init__()
        self.multi = {}
        for k, v in pairs:
            self.setdefault(k, v)
            self.multi.setdefault(k, []).append(v)
        self.headers = headers or {}
        self.method = method

    def getall(self, k):
        return list(self.multi.get(k, []))


IGNORED_ARTICLES = "The El La Los Las Le Les Os As O A"
CHUNK = 500                     # ids per IN (...) batch
COPY_BUF = 64 * 1024            # SPEC §5.3: 64 KB buffered copy
COVERART_MAX_CONCURRENT = int(os.environ.get("COVERART_MAX_CONCURRENT", "8"))
ART_CACHE_CAP = 200 * 1024 * 1024
REPLAYGAIN_SEND_ALBUM = os.environ.get("REPLAYGAIN_SEND_ALBUM", "true").lower() != "false"
APPEND_SUBTITLE = True          # song title = "Title (Subtitle)" (SPEC §4.2)
MBID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)
CJK_RE = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af\uf900-\ufaff]")
UNSATISFIABLE = "unsatisfiable"


# ---------------------------------------------------------------------------
# Range — SPEC §5.3. Pure functions, unit-tested directly.
# ---------------------------------------------------------------------------
def parse_range(header, size):
    """`Range` header → None (send the whole file, 200), (start, end) inclusive (206), or
    UNSATISFIABLE (416). Only the first of several ranges is used; anything malformed → None."""
    if not header:
        return None
    h = header.strip()
    if h[:6].lower() != "bytes=":
        return None
    first = h[6:].split(",")[0].strip()
    m = re.fullmatch(r"(\d*)\s*-\s*(\d*)", first)
    if not m or (m.group(1) == "" and m.group(2) == ""):
        return None
    a, b = m.groups()
    if a == "":                                  # suffix: the last n bytes
        n = int(b)
        if n == 0 or size == 0:
            return UNSATISFIABLE
        return (max(0, size - n), size - 1)
    a = int(a)
    if b != "" and int(b) < a:
        return None                              # "bytes=9-3" is syntactically invalid → ignore
    if a >= size:
        return UNSATISFIABLE
    return (a, size - 1 if b == "" else min(int(b), size - 1))


def if_range_ok(if_range, etag, last_modified):
    """True when a Range may be honoured: no If-Range, or If-Range matches the current validator."""
    if not if_range:
        return True
    v = if_range.strip()
    if v.startswith('"') or v.startswith("W/"):
        return v == etag                         # strong comparison; a weak tag never matches
    return v == last_modified


# ---------------------------------------------------------------------------
# Cover art IDs — SPEC §7.2
# ---------------------------------------------------------------------------
def cover_id(kind, item_id, sha1):
    return f"{kind}-{item_id}_{sha1[:8]}" if sha1 else None


def parse_cover_id(cid):
    """→ (kind or None, item_id, hash suffix or None). Split at the LAST '_'."""
    base, suffix = cid, None
    if "_" in cid:
        base, suffix = cid.rsplit("_", 1)
    m = re.match(r"^(mf|al|ar|pl)-(.+)$", base)
    if m:
        return m.group(1), m.group(2), suffix
    return None, base, suffix


def _png(width, height, gray):
    raw = b"".join(b"\x00" + bytes([gray]) * width for _ in range(height))

    def chunk(t, d):
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xFFFFFFFF)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b""))


PLACEHOLDER_PNG = _png(600, 600, 0x22)   # SPEC §7.6: bundled 600×600 placeholder


def ffmpeg_resize(data, size, timeout=30):
    """Scale so the longer side is `size` (never called for images already ≤ size). JPEG out."""
    if not shutil.which("ffmpeg"):
        return None
    vf = f"scale={size}:{size}:force_original_aspect_ratio=decrease:flags=lanczos"
    r = subprocess.run(["ffmpeg", "-v", "error", "-i", "pipe:0", "-vf", vf, "-frames:v", "1",
                        "-f", "image2pipe", "-c:v", "mjpeg", "-q:v", "3", "pipe:1"],
                       input=data, capture_output=True, timeout=timeout)
    return r.stdout if r.returncode == 0 and r.stdout else None


def _int(p, k, default, lo=None, hi=None):
    v = p.get(k)
    if v is None or v == "":
        return default
    try:
        n = int(float(v))
    except ValueError:
        raise ApiError(0, f"Invalid parameter {k}: {v!r}")
    if lo is not None:
        n = max(lo, n)
    if hi is not None:
        n = min(hi, n)
    return n


def _bool(v):
    return str(v).lower() in ("true", "1", "yes")


def _date_obj(s):
    m = re.match(r"^(\d{4})(?:-(\d{2})(?:-(\d{2}))?)?", s or "")
    if not m:
        return {}
    out = {"year": int(m.group(1))}
    if m.group(2):
        out["month"] = int(m.group(2))
    if m.group(3):
        out["day"] = int(m.group(3))
    return out


def _chunks(seq, n=CHUNK):
    seq = list(seq)
    for i in range(0, len(seq), n):
        yield seq[i:i + n]


def _qmarks(n):
    return ",".join("?" * n)


def query_tokens(q):
    return scanner.search_tokens(q).split()


def text_matches(qtokens, text):
    """SPEC §4.3.1: every query token is a prefix of some token of the item's text. A token with
    CJK characters matches anywhere in the text."""
    toks = text.split()
    for q in qtokens:
        if CJK_RE.search(q):
            if q not in text:
                return False
        elif not any(t.startswith(q) for t in toks):
            return False
    return True


def is_empty_query(q):
    if q is None:
        return True
    q = q.strip()
    return q in ("", '""', "*")


# Song columns (no tags_json / lyrics: the fast-sync page must stay small).
_SONG_COLS = ("t.seq, t.id, t.folder_id, t.path, t.size, t.mtime_ns, t.birth, t.suffix, t.content_type, "
              "t.duration, t.bit_rate, t.sample_rate, t.bit_depth, t.channels, t.title, t.title_sort_tag, "
              "t.title_order_key, t.subtitle, t.album_id, t.album_name, t.artist_display, t.artist_id, t.album_artist_display, "
              "t.composer_display, t.track_no, t.disc_no, t.year, t.bpm, t.comment, t.isrc, "
              "t.explicit_status, t.mbz_recording_id, t.rg_track_gain, t.rg_track_peak, t.rg_album_gain, "
              "t.rg_album_peak, t.art_sha1, al.art_sha1 AS al_art, "
              "an.starred_at AS an_starred, an.rating AS an_rating, an.play_count AS an_plays, "
              "an.play_date AS an_pdate, ta.rg_track_gain_c, ta.rg_track_peak_c, ta.rg_album_gain_c, "
              "ta.rg_album_peak_c, b.position_ms AS bm_pos, ta.bpm AS ta_bpm, ta.musical_key AS ta_key, "
              "ta.style AS ta_style, ta.danceability AS ta_dance, ta.sonic_at AS ta_sonic_at")
SONG_FROM = ("FROM track t LEFT JOIN album al ON al.id = t.album_id "
             "LEFT JOIN annotation an ON an.user_id = :uid AND an.item_type = 'track' AND an.item_id = t.id "
             "LEFT JOIN track_analysis ta ON ta.track_id = t.id "
             "LEFT JOIN bookmark b ON b.user_id = :uid AND b.track_id = t.id")
SONG_ORDER_ALBUM = "t.disc_no, t.track_no, t.title_order_key, t.path"

_ALBUM_COLS = ("a.*, an.starred_at AS an_starred, an.rating AS an_rating, an.play_count AS an_plays, "
               "an.play_date AS an_pdate")
ALBUM_FROM = ("FROM album a LEFT JOIN annotation an ON an.user_id = :uid AND an.item_type = 'album' "
              "AND an.item_id = a.id")
_ARTIST_COLS = "r.*, an.starred_at AS an_starred, an.rating AS an_rating"
ARTIST_FROM = ("FROM artist r LEFT JOIN annotation an ON an.user_id = :uid AND an.item_type = 'artist' "
               "AND an.item_id = r.id")
ARTIST_ORDER = "r.order_key, r.id"
ALBUMS_OF_ARTIST_ORDER = "a.max_year = 0, a.max_year, a.order_key, a.id"

ALBUM_LIST_TYPES = ("random", "newest", "highest", "frequent", "recent", "alphabeticalByName",
                    "alphabeticalByArtist", "starred", "byYear", "byGenre")


def neon_analysis(r):
    """Neon-Core extension on a song (Child): the measured tempo/key/style, only once the track has
    been through the essentia sidecar. Its own namespaced object, so no documented field changes
    meaning; clients that do not know it ignore it."""
    if not r["ta_sonic_at"]:
        return None
    try:
        styles = json.loads(r["ta_style"] or "[]")
    except ValueError:
        styles = []
    out = {"styles": [{"name": x.get("name"), "p": x.get("p")} for x in styles if isinstance(x, dict)]}
    if r["ta_bpm"]:
        out["bpm"] = r["ta_bpm"]
    if r["ta_key"]:
        key, _, scale = r["ta_key"].partition(" ")
        out["key"] = key
        if scale:
            out["scale"] = scale
    if r["ta_dance"] is not None:
        out["danceability"] = r["ta_dance"]
    return out


# ---------------------------------------------------------------------------
# Similarity — cosine over the mean discogs-effnet embeddings (track_analysis.embedding, SPEC §9.2).
# Brute force: ~1000 tracks x 1280 floats. Unit vectors are cached in memory and rebuilt only when
# the set of embedded present tracks changes (count / sum(sonic_at) / sum(seq) fingerprint).
# ---------------------------------------------------------------------------
SIMILAR_MAX = 500
_dot = getattr(math, "sumprod", None) or (lambda a, b: sum(map(operator.mul, a, b)))   # 3.12+: C speed


def unit_vector(blob):
    """Packed little-endian float32 → unit-length array('f'), or None (wrong size, zero, non-finite)."""
    if not blob or len(blob) % 4:
        return None
    v = array("f")
    v.frombytes(bytes(blob))
    if sys.byteorder == "big":
        v.byteswap()
    n = math.sqrt(_dot(v, v))
    if not n or not math.isfinite(n):
        return None
    return array("f", [x / n for x in v])


def centroid(vectors):
    """Unit-length mean of unit vectors (an album's / artist's 'sound'), or None."""
    vectors = [v for v in vectors if v is not None]
    if not vectors:
        return None
    return _unit_sum(vectors, [1.0] * len(vectors))


def _unit_sum(vectors, weights):
    """Unit-length weighted sum of same-length vectors, or None when it is the zero vector."""
    dims = len(vectors[0])
    acc = [0.0] * dims
    for v, w in zip(vectors, weights):
        if len(v) == dims and w:
            for i, x in enumerate(v):
                acc[i] += w * x
    n = math.sqrt(_dot(acc, acc))
    return array("f", [x / n for x in acc]) if n and math.isfinite(n) else None


def rank_similar(query, candidates, exclude, count):
    """candidates: [(track_id, seq, unit_vector)]. Top `count` (id, similarity) by cosine DESC then seq,
    never an excluded id; similarity clamped to 0..1 and rounded to 4 decimals."""
    dims = len(query)
    scored = [(-_dot(query, v), seq, tid) for tid, seq, v in candidates
              if tid not in exclude and len(v) == dims]
    scored.sort()
    return [(tid, round(min(1.0, max(0.0, -neg)), 4)) for neg, seq, tid in scored[:count]]


class LibraryMixin:
    # ------------------------------------------------------------------ db helpers
    def _q(self, sql, params=()):
        with self.db_lock:
            return self.db.execute(sql, params).fetchall()

    def _q1(self, sql, params=()):
        with self.db_lock:
            return self.db.execute(sql, params).fetchone()

    def _w(self, fn):
        """Run fn(conn) in one write transaction under the lock."""
        with self.db_lock, self.db:
            return fn(self.db)

    def _folder_filter(self, p, alias="t"):
        """musicFolderId → (sql fragment over track alias, params). Unknown folder → 70."""
        fid = p.get("musicFolderId")
        if fid in (None, ""):
            return "", {}
        try:
            fid = int(fid)
        except ValueError:
            raise ApiError(70, "Music folder not found")
        if not self._q1("SELECT 1 FROM music_folder WHERE id = ?", (fid,)):
            raise ApiError(70, "Music folder not found")
        return f" AND {alias}.folder_id = :fid", {"fid": fid}

    def _album_folder_filter(self, p):
        frag, prm = self._folder_filter(p, "tf")
        if not frag:
            return "", {}
        return (" AND EXISTS (SELECT 1 FROM track tf WHERE tf.album_id = a.id AND tf.missing = 0"
                + frag + ")"), prm

    def _artist_folder_filter(self, p):
        frag, prm = self._folder_filter(p, "tf")
        if not frag:
            return "", {}
        return (" AND EXISTS (SELECT 1 FROM track_artist tx JOIN track tf ON tf.id = tx.track_id "
                "WHERE tx.artist_id = r.id AND tf.missing = 0" + frag + ")"), prm

    def _rg_settings(self):
        return self.setting("replaygain.source"), self.setting("replaygain.enabled")

    def _avg_ratings(self, item_type, ids):
        out = {}
        for ch in _chunks(ids):
            for r in self._q(f"SELECT item_id, avg(rating) FROM annotation WHERE item_type = ? AND rating > 0 "
                             f"AND item_id IN ({_qmarks(len(ch))}) GROUP BY item_id", [item_type, *ch]):
                out[r[0]] = round(r[1], 1)
        return out

    # ------------------------------------------------------------------ Child (song)
    def song_rows(self, user, where="1", params=None, order="t.seq", limit=None, offset=0):
        prm = {"uid": user["id"], **(params or {})}
        sql = f"SELECT {_SONG_COLS} {SONG_FROM} WHERE t.missing = 0 AND ({where}) ORDER BY {order}"
        if limit is not None:
            sql += " LIMIT :lim OFFSET :off"
            prm.update(lim=limit, off=offset)
        return self._q(sql, prm)

    def songs(self, user, rows):
        """Build `Child` objects for track rows in one pass (SPEC §4.2, §4.3.1 step 5)."""
        rows = list(rows)
        if not rows:
            return []
        ids = list(dict.fromkeys(r["id"] for r in rows))
        genres, parts = {}, {}
        for ch in _chunks(ids):
            qm = _qmarks(len(ch))
            for g in self._q(f"SELECT tg.track_id, g.name FROM track_genre tg JOIN genre g ON g.id = tg.genre_id "
                             f"WHERE tg.track_id IN ({qm}) ORDER BY tg.track_id, tg.position", ch):
                genres.setdefault(g[0], []).append(g[1])
            for a in self._q(f"SELECT ta.track_id, ta.role, ta.sub_role, ta.artist_id, r.name FROM track_artist ta "
                             f"JOIN artist r ON r.id = ta.artist_id WHERE ta.track_id IN ({qm}) "
                             f"ORDER BY ta.track_id, ta.role, ta.position", ch):
                parts.setdefault(a[0], []).append(a)
        avg = self._avg_ratings("track", ids)
        source, enabled = self._rg_settings()
        from neon_core import replay_gain_object   # one definition of the §8.5 selection rule
        out = []
        for r in rows:
            tid = r["id"]
            title = r["title"]
            if APPEND_SUBTITLE and r["subtitle"]:
                title = f"{title} ({r['subtitle']})"
            cov = cover_id("mf", tid, r["art_sha1"]) or cover_id("al", r["album_id"], r["al_art"])
            gl = genres.get(tid, [])
            ps = parts.get(tid, [])
            rg = replay_gain_object(
                {k: r[k] for k in ("rg_track_gain", "rg_track_peak", "rg_album_gain", "rg_album_peak")},
                {k: r[k] for k in ("rg_track_gain_c", "rg_track_peak_c", "rg_album_gain_c", "rg_album_peak_c")},
                source=source, enabled=enabled)
            if not REPLAYGAIN_SEND_ALBUM:
                rg.pop("albumGain", None)
                rg.pop("albumPeak", None)
            try:
                isrc = json.loads(r["isrc"] or "[]")
            except ValueError:
                isrc = []
            c = {"id": tid, "parent": r["album_id"], "isDir": False, "title": title,
                 "album": r["album_name"], "artist": r["artist_display"]}
            if r["track_no"]:
                c["track"] = r["track_no"]
            if r["year"]:
                c["year"] = r["year"]
            if gl:
                c["genre"] = gl[0]
            if cov:
                c["coverArt"] = cov
            c.update({"size": r["size"], "contentType": r["content_type"], "suffix": r["suffix"],
                      "duration": int(round(r["duration"] or 0)), "bitRate": r["bit_rate"],
                      "path": r["path"]})        # the REAL library-relative path, always (§9.1a)
            if r["an_plays"]:
                c["playCount"] = r["an_plays"]
            if r["disc_no"]:
                c["discNumber"] = r["disc_no"]
            c["created"] = iso(r["birth"])
            if r["an_starred"]:
                c["starred"] = iso(r["an_starred"])
            c.update({"albumId": r["album_id"], "artistId": r["artist_id"], "type": "music", "isVideo": False})
            if r["an_rating"]:
                c["userRating"] = r["an_rating"]
            if tid in avg:
                c["averageRating"] = avg[tid]
            if r["bm_pos"] is not None:
                c["bookmarkPosition"] = r["bm_pos"]
            if r["an_pdate"]:
                c["played"] = iso(r["an_pdate"])
            c.update({
                # documented OpenSubsonic `bpm` (integer): the tag's value; when the file has no BPM
                # tag, the measured tempo rounded (neonAnalysis.bpm keeps the exact figure)
                "bpm": r["bpm"] or (int(round(r["ta_bpm"])) if r["ta_bpm"] else 0), "comment": r["comment"], "sortName": r["title_sort_tag"] or "",
                "mediaType": "song", "musicBrainzId": r["mbz_recording_id"], "isrc": isrc,
                "genres": [{"name": g} for g in gl], "replayGain": rg,
                "channelCount": r["channels"], "samplingRate": r["sample_rate"], "bitDepth": r["bit_depth"],
                "artists": [{"id": a[3], "name": a[4]} for a in ps if a[1] == "artist"],
                "displayArtist": r["artist_display"],
                "albumArtists": [{"id": a[3], "name": a[4]} for a in ps if a[1] == "albumartist"],
                "displayAlbumArtist": r["album_artist_display"],
                "contributors": [dict({"role": a[1]}, **({"subRole": a[2]} if a[2] else {}),
                                      artist={"id": a[3], "name": a[4]})
                                 for a in ps if a[1] not in ("artist", "albumartist")],
                "displayComposer": r["composer_display"], "moods": [], "groupings": [],
                "explicitStatus": r["explicit_status"], "works": [], "movements": [],
            })
            na = neon_analysis(r)
            if na:
                c["neonAnalysis"] = na
            out.append(c)
        return out

    def song_list(self, user, **kw):
        return self.songs(user, self.song_rows(user, **kw))

    # ------------------------------------------------------------------ AlbumID3 / album Child
    def album_rows(self, user, where="1", params=None, order="a.order_key, a.id", limit=None, offset=0,
                   extra_from=""):
        prm = {"uid": user["id"], **(params or {})}
        sql = (f"SELECT {_ALBUM_COLS} {ALBUM_FROM} {extra_from} WHERE a.missing = 0 AND ({where}) "
               f"ORDER BY {order}")
        if limit is not None:
            sql += " LIMIT :lim OFFSET :off"
            prm.update(lim=limit, off=offset)
        return self._q(sql, prm)

    def _album_extras(self, ids):
        extra, aas = {}, {}
        for ch in _chunks(ids):
            qm = _qmarks(len(ch))
            for r in self._q(f"SELECT album_id, max(json_extract(tags_json, '$.albumversion[0]')), "
                             f"max(explicit_status = 'explicit'), max(explicit_status = 'clean') FROM track "
                             f"WHERE missing = 0 AND album_id IN ({qm}) GROUP BY album_id", ch):
                extra[r[0]] = (r[1] or "", r[2], r[3])
            for r in self._q(f"SELECT aa.album_id, r.id, r.name FROM album_artist aa JOIN artist r "
                             f"ON r.id = aa.artist_id WHERE aa.album_id IN ({qm}) "
                             f"ORDER BY aa.album_id, aa.position", ch):
                aas.setdefault(r[0], []).append({"id": r[1], "name": r[2]})
        return extra, aas

    def albums_id3(self, user, rows):
        rows = list(rows)
        ids = [r["id"] for r in rows]
        extra, aas = self._album_extras(ids)
        avg = self._avg_ratings("album", ids)
        out = []
        for r in rows:
            version, has_explicit, has_clean = extra.get(r["id"], ("", 0, 0))
            name = f"{r['name']} ({version})" if version else r["name"]
            a = {"id": r["id"], "name": name, "artist": r["album_artist"], "artistId": r["album_artist_id"]}
            cov = cover_id("al", r["id"], r["art_sha1"])
            if cov:
                a["coverArt"] = cov
            a.update({"songCount": r["song_count"], "duration": int(round(r["duration"] or 0))})
            if r["an_plays"]:
                a["playCount"] = r["an_plays"]
            a["created"] = iso(r["created"])
            if r["an_starred"]:
                a["starred"] = iso(r["an_starred"])
            if r["max_year"]:
                a["year"] = r["max_year"]
            if r["genre"]:
                a["genre"] = r["genre"]
            if r["an_rating"]:
                a["userRating"] = r["an_rating"]
            if r["id"] in avg:
                a["averageRating"] = avg[r["id"]]
            if r["an_pdate"]:
                a["played"] = iso(r["an_pdate"])
            try:
                discs = json.loads(r["disc_titles"] or "[]")
                rtypes = json.loads(r["release_types"] or "[]")
                labels = json.loads(r["record_labels"] or "[]")
            except ValueError:
                discs, rtypes, labels = [], [], []
            a.update({
                "genres": [{"name": r["genre"]}] if r["genre"] else [],
                "musicBrainzId": r["mbz_album_id"], "isCompilation": bool(r["compilation"]),
                "sortName": r["sort_tag"] or "", "discTitles": discs,
                "originalReleaseDate": _date_obj(r["original_date"]), "releaseDate": _date_obj(r["release_date"]),
                "releaseTypes": rtypes, "recordLabels": [{"name": n} for n in labels], "moods": [],
                "artists": aas.get(r["id"]) or [{"id": r["album_artist_id"], "name": r["album_artist"]}],
                "displayArtist": r["album_artist"],
                "explicitStatus": "explicit" if has_explicit else ("clean" if has_clean else ""),
                "version": version,
            })
            out.append(a)
        return out

    def albums_child(self, user, rows):
        """Albums as directory `Child` objects (getAlbumList, getStarred, search2, getMusicDirectory)."""
        rows = list(rows)
        avg = self._avg_ratings("album", [r["id"] for r in rows])
        out = []
        for r in rows:
            c = {"id": r["id"], "parent": r["album_artist_id"], "isDir": True, "title": r["name"],
                 "name": r["name"], "album": r["name"], "artist": r["album_artist"]}
            if r["max_year"]:
                c["year"] = r["max_year"]
            if r["genre"]:
                c["genre"] = r["genre"]
            cov = cover_id("al", r["id"], r["art_sha1"])
            if cov:
                c["coverArt"] = cov
            c["duration"] = int(round(r["duration"] or 0))
            if r["an_plays"]:
                c["playCount"] = r["an_plays"]
            c["created"] = iso(r["created"])
            if r["an_starred"]:
                c["starred"] = iso(r["an_starred"])
            if r["an_rating"]:
                c["userRating"] = r["an_rating"]
            if r["id"] in avg:
                c["averageRating"] = avg[r["id"]]
            c.update({"songCount": r["song_count"], "albumId": r["id"], "artistId": r["album_artist_id"],
                      "mediaType": "album"})
            out.append(c)
        return out

    # ------------------------------------------------------------------ ArtistID3 / Artist
    def artist_rows(self, user, where="1", params=None, order=ARTIST_ORDER, limit=None, offset=0):
        prm = {"uid": user["id"], **(params or {})}
        sql = f"SELECT {_ARTIST_COLS} {ARTIST_FROM} WHERE r.missing = 0 AND ({where}) ORDER BY {order}"
        if limit is not None:
            sql += " LIMIT :lim OFFSET :off"
            prm.update(lim=limit, off=offset)
        return self._q(sql, prm)

    def artists_id3(self, user, rows):
        rows = list(rows)
        avg = self._avg_ratings("artist", [r["id"] for r in rows])
        out = []
        for r in rows:
            a = {"id": r["id"], "name": r["name"]}
            cov = cover_id("ar", r["id"], r["art_sha1"])
            if cov:
                a["coverArt"] = cov
            a["albumCount"] = r["album_count"]
            if r["an_starred"]:
                a["starred"] = iso(r["an_starred"])
            if r["an_rating"]:
                a["userRating"] = r["an_rating"]
            if r["id"] in avg:
                a["averageRating"] = avg[r["id"]]
            try:
                roles = json.loads(r["roles"] or "[]")
            except ValueError:
                roles = []
            a.update({"musicBrainzId": r["mbz_artist_id"], "sortName": r["sort_tag"] or "", "roles": roles})
            out.append(a)
        return out

    def artists_plain(self, user, rows):
        """The original Subsonic `Artist` (getIndexes, getStarred, search2)."""
        out = []
        for a in self.artists_id3(user, rows):
            out.append({k: a[k] for k in ("id", "name", "starred", "userRating", "coverArt", "albumCount")
                        if k in a})
        return out

    # ------------------------------------------------------------------ System
    def ep_getLicense(self, p, user):
        return {"license": {"valid": True}}

    def ep_tokenInfo(self, p, user):
        return {"tokenInfo": {"username": user["username"]}}

    # ------------------------------------------------------------------ Browsing
    def ep_getMusicFolders(self, p, user):
        rows = self._q("SELECT id, name FROM music_folder ORDER BY id")
        return {"musicFolders": {"musicFolder": [{"id": r[0], "name": r[1]} for r in rows]}}

    def _index_groups(self, p, user, plain):
        last = int(self.meta("library_last_modified_ms") or 0)
        frag, prm = self._artist_folder_filter(p)
        doc = {"lastModified": last, "ignoredArticles": IGNORED_ARTICLES}
        ims = p.get("ifModifiedSince")
        if plain and ims not in (None, "") and _int(p, "ifModifiedSince", 0) >= last:
            return doc
        rows = self.artist_rows(user, "r.album_count > 0" + frag, prm,
                                order="r.index_letter <> '#', r.index_letter, r.order_key, r.id")
        items = self.artists_plain(user, rows) if plain else self.artists_id3(user, rows)
        groups = []
        for r, item in zip(rows, items):
            letter = r["index_letter"] or "#"
            if not groups or groups[-1]["name"] != letter:
                groups.append({"name": letter, "artist": []})
            groups[-1]["artist"].append(item)
        if groups:
            doc["index"] = groups
        return doc

    def ep_getIndexes(self, p, user):
        return {"indexes": self._index_groups(p, user, plain=True)}

    def ep_getArtists(self, p, user):
        return {"artists": self._index_groups(p, user, plain=False)}

    def _need(self, p, k):
        v = p.get(k)
        if v in (None, ""):
            raise ApiError(10, f"Required parameter is missing: {k}")
        return v

    def ep_getArtist(self, p, user):
        aid = self._need(p, "id")
        rows = self.artist_rows(user, "r.id = :id", {"id": aid})
        if not rows:
            raise ApiError(70, "Artist not found")
        art = self.artists_id3(user, rows)[0]
        albums = self.album_rows(user, "a.id IN (SELECT album_id FROM album_artist WHERE artist_id = :id)",
                                 {"id": aid}, order=ALBUMS_OF_ARTIST_ORDER)
        al = self.albums_id3(user, albums)
        if al:
            art["album"] = al
        return {"artist": art}

    def ep_getAlbum(self, p, user):
        alid = self._need(p, "id")
        rows = self.album_rows(user, "a.id = :id", {"id": alid})
        if not rows:
            raise ApiError(70, "Album not found")
        album = self.albums_id3(user, rows)[0]
        songs = self.song_list(user, where="t.album_id = :id", params={"id": alid}, order=SONG_ORDER_ALBUM)
        if songs:
            album["song"] = songs
        return {"album": album}

    def ep_getSong(self, p, user):
        tid = self._need(p, "id")
        s = self.song_list(user, where="t.id = :id", params={"id": tid})
        if not s:
            raise ApiError(70, "Song not found")
        return {"song": s[0]}

    def ep_getMusicDirectory(self, p, user):
        did = self._need(p, "id")
        al = self.album_rows(user, "a.id = :id", {"id": did})
        if al:
            a = al[0]
            d = {"id": a["id"], "name": a["name"], "parent": a["album_artist_id"]}
            if a["an_starred"]:
                d["starred"] = iso(a["an_starred"])
            if a["an_plays"]:
                d["playCount"] = a["an_plays"]
            if a["an_rating"]:
                d["userRating"] = a["an_rating"]
            kids = self.song_list(user, where="t.album_id = :id", params={"id": did}, order=SONG_ORDER_ALBUM)
        else:
            ar = self.artist_rows(user, "r.id = :id", {"id": did})
            if not ar:
                raise ApiError(70, "Directory not found")
            a = ar[0]
            d = {"id": a["id"], "name": a["name"]}
            if a["an_starred"]:
                d["starred"] = iso(a["an_starred"])
            if a["an_rating"]:
                d["userRating"] = a["an_rating"]
            kids = self.albums_child(user, self.album_rows(
                user, "a.id IN (SELECT album_id FROM album_artist WHERE artist_id = :id)", {"id": did},
                order=ALBUMS_OF_ARTIST_ORDER))
            for k in kids:
                k["parent"] = did
        if kids:
            d["child"] = kids
        return {"directory": d}

    def ep_getGenres(self, p, user):
        rows = self._q("SELECT g.name, count(DISTINCT t.id), count(DISTINCT t.album_id) FROM genre g "
                       "JOIN track_genre tg ON tg.genre_id = g.id JOIN track t ON t.id = tg.track_id "
                       "AND t.missing = 0 GROUP BY g.id ORDER BY g.name")
        out = {}
        if rows:
            out["genre"] = [{"value": r[0], "songCount": r[1], "albumCount": r[2]} for r in rows]
        return {"genres": out}

    # ------------------------------------------------------------------ Album lists
    def _album_list(self, p, user):
        ltype = self._need(p, "type")
        size = _int(p, "size", 10, 0, 500)
        offset = _int(p, "offset", 0, 0)
        frag, prm = self._album_folder_filter(p)
        where, order, extra = "1" + frag, "a.order_key, a.id", ""
        if ltype == "random":
            order = "random()"
        elif ltype == "newest":
            order = "a.created DESC, a.id"
        elif ltype == "alphabeticalByName":
            order = "a.order_key, a.album_artist_order_key, a.id"
        elif ltype == "alphabeticalByArtist":
            order = "a.album_artist_order_key, a.max_year, a.order_key, a.id"
        elif ltype == "recent":
            where += " AND an.play_date IS NOT NULL"
            order = "an.play_date DESC, a.id"
        elif ltype == "frequent":
            where += " AND an.play_count > 0"
            order = "an.play_count DESC, an.play_date DESC, a.id"
        elif ltype == "highest":
            where += " AND an.rating > 0"
            order = "an.rating DESC, a.id"
        elif ltype == "starred":
            where += " AND an.starred_at IS NOT NULL"
            order = "an.starred_at DESC, a.id"
        elif ltype == "byYear":
            if p.get("fromYear") in (None, "") or p.get("toYear") in (None, ""):
                raise ApiError(10, "Required parameter is missing: fromYear/toYear")
            fy, ty = _int(p, "fromYear", 0), _int(p, "toYear", 0)
            where += " AND a.max_year BETWEEN :lo AND :hi"
            prm.update(lo=min(fy, ty), hi=max(fy, ty))
            order = ("a.max_year, a.order_key, a.id" if fy <= ty else "a.max_year DESC, a.order_key, a.id")
        elif ltype == "byGenre":
            g = self._need(p, "genre")
            where += (" AND EXISTS (SELECT 1 FROM track tg0 JOIN track_genre tgg ON tgg.track_id = tg0.id "
                      "JOIN genre gg ON gg.id = tgg.genre_id WHERE tg0.album_id = a.id AND tg0.missing = 0 "
                      "AND gg.name = :genre)")
            prm["genre"] = g
        else:
            raise ApiError(0, f"Unknown album list type: {ltype}")
        total = self._q1(f"SELECT count(*) {ALBUM_FROM} WHERE a.missing = 0 AND ({where})",
                         {"uid": user["id"], **prm})[0]
        rows = self.album_rows(user, where, prm, order=order, limit=size, offset=offset)
        return rows, total

    def ep_getAlbumList2(self, p, user):
        rows, total = self._album_list(p, user)
        al = self.albums_id3(user, rows)
        return {"albumList2": {"album": al} if al else {}, "__headers__": {"X-Total-Count": str(total)}}

    def ep_getAlbumList(self, p, user):
        rows, total = self._album_list(p, user)
        al = self.albums_child(user, rows)
        return {"albumList": {"album": al} if al else {}, "__headers__": {"X-Total-Count": str(total)}}

    def ep_getRandomSongs(self, p, user):
        size = _int(p, "size", 10, 0, 500)
        frag, prm = self._folder_filter(p)
        where = "1" + frag
        if p.get("genre"):
            where += (" AND EXISTS (SELECT 1 FROM track_genre tgg JOIN genre gg ON gg.id = tgg.genre_id "
                      "WHERE tgg.track_id = t.id AND gg.name = :genre)")
            prm["genre"] = p["genre"]
        if p.get("fromYear"):
            where += " AND t.year >= :fy"
            prm["fy"] = _int(p, "fromYear", 0)
        if p.get("toYear"):
            where += " AND t.year <= :ty"
            prm["ty"] = _int(p, "toYear", 0)
        s = self.song_list(user, where=where, params=prm, order="random()", limit=size)
        return {"randomSongs": {"song": s} if s else {}}

    def ep_getSongsByGenre(self, p, user):
        g = self._need(p, "genre")
        count = _int(p, "count", 10, 0, 500)
        offset = _int(p, "offset", 0, 0)
        frag, prm = self._folder_filter(p)
        prm["genre"] = g
        s = self.song_list(
            user, where="EXISTS (SELECT 1 FROM track_genre tgg JOIN genre gg ON gg.id = tgg.genre_id "
                        "WHERE tgg.track_id = t.id AND gg.name = :genre)" + frag, params=prm,
            order="al.order_key, t.album_id, " + SONG_ORDER_ALBUM, limit=count, offset=offset)
        return {"songsByGenre": {"song": s} if s else {}}

    def ep_getTopSongs(self, p, user):
        count = _int(p, "count", 50, 0, 500)
        aid = p.get("id")
        if not aid:
            name = p.get("artist")
            if not name:
                raise ApiError(10, "Required parameter is missing: artist")
            r = self._q1("SELECT id FROM artist WHERE artist_key = ?", (scanner.NK(name),))
            if not r:
                return {"topSongs": {}}
            aid = r[0]
        s = self.song_list(
            user, where="(an.starred_at IS NOT NULL OR an.rating = 5) AND t.id IN (SELECT track_id FROM "
                        "track_artist WHERE artist_id = :aid AND role IN ('artist', 'albumartist'))",
            params={"aid": aid}, order="coalesce(an.play_count, 0) DESC, t.title_order_key, t.id", limit=count)
        return {"topSongs": {"song": s} if s else {}}

    # ------------------------------------------------------------------ Search — SPEC §4.3.1
    def _search(self, p, user):
        counts = {k: _int(p, k + "Count", 20, 0) for k in ("artist", "album", "song")}
        offs = {k: _int(p, k + "Offset", 0, 0) for k in ("artist", "album", "song")}
        q = p.get("query")
        sfrag, sprm = self._folder_filter(p)
        afrag, aprm = self._album_folder_filter(p)
        rfrag, rprm = self._artist_folder_filter(p)
        res = {"artist": [], "album": [], "song": []}
        if is_empty_query(q):
            # the fast-sync path: the whole library, no maximum count
            if counts["song"]:
                res["song"] = self.song_rows(user, "1" + sfrag, sprm, order="t.seq",
                                             limit=counts["song"], offset=offs["song"])
            if counts["album"]:
                res["album"] = self.album_rows(user, "1" + afrag, aprm, order="a.created, a.id",
                                               limit=counts["album"], offset=offs["album"])
            if counts["artist"]:
                res["artist"] = self.artist_rows(user, "1" + rfrag, rprm, order=ARTIST_ORDER,
                                                 limit=counts["artist"], offset=offs["artist"])
            return res
        q = q.strip()
        if MBID_RE.match(q):
            m = q.lower()
            if counts["song"]:
                res["song"] = self.song_rows(user, "(lower(t.mbz_recording_id) = :m OR "
                                             "lower(t.mbz_release_track_id) = :m)" + sfrag, {"m": m, **sprm},
                                             order="t.title_order_key, t.id",
                                             limit=counts["song"], offset=offs["song"])
            if counts["album"]:
                res["album"] = self.album_rows(user, "lower(a.mbz_album_id) = :m" + afrag, {"m": m, **aprm},
                                               limit=counts["album"], offset=offs["album"])
            if counts["artist"]:
                res["artist"] = self.artist_rows(user, "lower(r.mbz_artist_id) = :m" + rfrag, {"m": m, **rprm},
                                                 limit=counts["artist"], offset=offs["artist"])
            return res
        qt = query_tokens(q)
        if not qt or (len(qt) == 1 and len(qt[0]) == 1 and not CJK_RE.search(qt[0])):
            return res                                   # a single letter or digit → nothing
        if counts["song"]:
            ids = [r[0] for r in self._q("SELECT id, search_text FROM track WHERE missing = 0")
                   if text_matches(qt, r[1])]
            res["song"] = self._page_by_ids(ids, offs["song"], counts["song"], lambda ch: self.song_rows(
                user, f"t.id IN ({_qmarks_named(len(ch))})" + sfrag, {**_named(ch), **sprm},
                order="t.title_order_key, t.id"), lambda r: (r["title_order_key"], r["id"]))
        if counts["album"]:
            ids = [r[0] for r in self._q("SELECT id, name, album_artist FROM album WHERE missing = 0")
                   if text_matches(qt, scanner.search_tokens(r[1], r[2]))]
            res["album"] = self._page_by_ids(ids, offs["album"], counts["album"], lambda ch: self.album_rows(
                user, f"a.id IN ({_qmarks_named(len(ch))})" + afrag, {**_named(ch), **aprm}),
                lambda r: (r["order_key"], r["id"]))
        if counts["artist"]:
            ids = [r[0] for r in self._q("SELECT id, name FROM artist WHERE missing = 0")
                   if text_matches(qt, scanner.search_tokens(r[1]))]
            res["artist"] = self._page_by_ids(ids, offs["artist"], counts["artist"], lambda ch: self.artist_rows(
                user, f"r.id IN ({_qmarks_named(len(ch))})" + rfrag, {**_named(ch), **rprm}),
                lambda r: (r["order_key"], r["id"]))
        return res

    @staticmethod
    def _page_by_ids(ids, offset, count, fetch, key):
        rows = []
        for ch in _chunks(ids):
            rows.extend(fetch(ch))
        rows.sort(key=key)
        return rows[offset:offset + count]

    def ep_search3(self, p, user):
        r = self._search(p, user)
        out = {}
        if r["artist"]:
            out["artist"] = self.artists_id3(user, r["artist"])
        if r["album"]:
            out["album"] = self.albums_id3(user, r["album"])
        if r["song"]:
            out["song"] = self.songs(user, r["song"])
        return {"searchResult3": out}

    def ep_search2(self, p, user):
        r = self._search(p, user)
        out = {}
        if r["artist"]:
            out["artist"] = self.artists_plain(user, r["artist"])
        if r["album"]:
            out["album"] = self.albums_child(user, r["album"])
        if r["song"]:
            out["song"] = self.songs(user, r["song"])
        return {"searchResult2": out}

    # ------------------------------------------------------------------ Annotation
    def _item_type(self, item_id):
        """Resolve an ID to (item_type, exists). Prefix first, then a playlist lookup."""
        for prefix, typ, table in (("tr", "track", "track"), ("al", "album", "album"), ("ar", "artist", "artist")):
            if item_id.startswith(prefix):
                if self._q1(f"SELECT 1 FROM {table} WHERE id = ?", (item_id,)):
                    return typ
        if self._q1("SELECT 1 FROM playlist WHERE id = ?", (item_id,)):
            return "playlist"
        for typ, table in (("track", "track"), ("album", "album"), ("artist", "artist")):
            if self._q1(f"SELECT 1 FROM {table} WHERE id = ?", (item_id,)):
                return typ
        return None

    def _star(self, p, user, on):
        items = []
        for k, forced in (("id", None), ("albumId", "album"), ("artistId", "artist")):
            for v in p.getall(k) if hasattr(p, "getall") else ([p[k]] if k in p else []):
                typ = self._item_type(v)
                if typ and (forced is None or typ == forced):
                    items.append((typ, v))           # unknown IDs are ignored (ND-doc)
        now = int(time.time())

        def write(conn):
            for typ, iid in items:
                if on:
                    conn.execute("INSERT INTO annotation(user_id, item_type, item_id, starred_at) VALUES (?, ?, ?, ?) "
                                 "ON CONFLICT(user_id, item_type, item_id) DO UPDATE SET "
                                 "starred_at = coalesce(starred_at, excluded.starred_at)",
                                 (user["id"], typ, iid, now))
                else:
                    conn.execute("UPDATE annotation SET starred_at = NULL WHERE user_id = ? AND item_type = ? "
                                 "AND item_id = ?", (user["id"], typ, iid))
        self._w(write)
        return {}

    def ep_star(self, p, user):
        return self._star(p, user, True)

    def ep_unstar(self, p, user):
        return self._star(p, user, False)

    def _starred(self, p, user):
        sfrag, sprm = self._folder_filter(p)
        afrag, aprm = self._album_folder_filter(p)
        rfrag, rprm = self._artist_folder_filter(p)
        songs = self.song_rows(user, "an.starred_at IS NOT NULL" + sfrag, sprm, order="an.starred_at DESC, t.id")
        albums = self.album_rows(user, "an.starred_at IS NOT NULL" + afrag, aprm, order="an.starred_at DESC, a.id")
        artists = self.artist_rows(user, "an.starred_at IS NOT NULL" + rfrag, rprm,
                                   order="an.starred_at DESC, r.id")
        return songs, albums, artists

    def ep_getStarred2(self, p, user):
        s, al, ar = self._starred(p, user)
        out = {}
        if ar:
            out["artist"] = self.artists_id3(user, ar)
        if al:
            out["album"] = self.albums_id3(user, al)
        if s:
            out["song"] = self.songs(user, s)
        return {"starred2": out}

    def ep_getStarred(self, p, user):
        s, al, ar = self._starred(p, user)
        out = {}
        if ar:
            out["artist"] = self.artists_plain(user, ar)
        if al:
            out["album"] = self.albums_child(user, al)
        if s:
            out["song"] = self.songs(user, s)
        return {"starred": out}

    # ------------------------------------------------------------------ Scrobble / now playing (§4.3.3)
    def _player_id(self, p, user):
        client = p.get("c") or ""
        ua = (getattr(p, "headers", {}) or {}).get("User-Agent") or ""
        ua_name = ua.split("/", 1)[0].strip()
        now = int(time.time())

        def write(conn):
            conn.execute("INSERT INTO player(user_id, client, ua_name, name, last_seen) VALUES (?, ?, ?, ?, ?) "
                         "ON CONFLICT(user_id, client, ua_name) DO UPDATE SET last_seen = excluded.last_seen",
                         (user["id"], client, ua_name, f"{client} [{ua_name}]", now))
            r = conn.execute("SELECT id, name FROM player WHERE user_id = ? AND client = ? AND ua_name = ?",
                             (user["id"], client, ua_name)).fetchone()
            return r[0], r[1]
        return self._w(write)

    def _now_playing_state(self):
        if not hasattr(self, "_np"):
            self._np, self._np_lock = {}, threading.Lock()
        return self._np, self._np_lock

    def ep_scrobble(self, p, user):
        ids = p.getall("id") if hasattr(p, "getall") else [p.get("id")]
        ids = [i for i in ids if i]
        if not ids:
            raise ApiError(10, "Required parameter is missing: id")
        times = p.getall("time") if hasattr(p, "getall") else []
        submission = _bool(p.get("submission", "true"))
        if not submission:
            r = self._q1("SELECT id, duration FROM track WHERE id = ? AND missing = 0", (ids[0],))
            if r:
                pid, pname = self._player_id(p, user)
                pos = 0.0
                try:
                    pos = float(p.get("position") or 0)
                except ValueError:
                    pass
                np, lock = self._now_playing_state()
                with lock:
                    np[pid] = {"user_id": user["id"], "username": user["username"], "track_id": r[0],
                               "state": "playing", "position_ms": int(pos * 1000), "playback_rate": 1.0,
                               "updated_at": time.time(), "duration": r[1] or 0, "player_name": pname}
            return {}
        now = int(time.time())

        def write(conn):
            for i, tid in enumerate(ids):
                t = conn.execute("SELECT id, album_id, title, artist_display, album_name FROM track "
                                 "WHERE id = ? AND missing = 0", (tid,)).fetchone()
                if not t:
                    continue                          # ok even if the song does not exist (ND-doc)
                at = now
                if i < len(times):
                    try:
                        at = int(int(float(times[i])) / 1000)
                    except ValueError:
                        pass
                conn.execute("INSERT INTO scrobble(user_id, track_id, submitted_at, source, snap_title, "
                             "snap_artist, snap_album) VALUES (?, ?, ?, 'scrobble', ?, ?, ?)",
                             (user["id"], t[0], at, t[2], t[3], t[4]))
                targets = [("track", t[0]), ("album", t[1])]
                targets += [("artist", a[0]) for a in conn.execute(
                    "SELECT DISTINCT artist_id FROM track_artist WHERE track_id = ? AND role IN "
                    "('artist', 'albumartist')", (t[0],))]
                for typ, iid in targets:
                    conn.execute("INSERT INTO annotation(user_id, item_type, item_id, play_count, play_date) "
                                 "VALUES (?, ?, ?, 1, ?) ON CONFLICT(user_id, item_type, item_id) DO UPDATE SET "
                                 "play_count = play_count + 1, play_date = max(coalesce(play_date, 0), "
                                 "excluded.play_date)", (user["id"], typ, iid, at))
        self._w(write)
        return {}

    def ep_getNowPlaying(self, p, user):
        np, lock = self._now_playing_state()
        now = time.time()
        live = []
        with lock:
            for pid, e in list(np.items()):
                if e["state"] == "playing":
                    exp = e["updated_at"] + max(0.0, (e["duration"] * 1000 - e["position_ms"])
                                                / max(e["playback_rate"], 0.01)) / 1000 + 5
                else:
                    exp = e["updated_at"] + 1800
                if now > exp:
                    del np[pid]
                else:
                    live.append((pid, dict(e)))
        entries = []
        prefs_of = getattr(self, "user_prefs_by_id", None)
        private = {}
        for pid, e in sorted(live, key=lambda x: -x[1]["updated_at"]):
            uid = e["user_id"]
            if uid != user["id"] and prefs_of is not None:
                if uid not in private:     # the private_listening preference hides a user from others
                    private[uid] = bool(prefs_of(uid).get("private_listening"))
                if private[uid]:
                    continue
            s = self.song_list(user, where="t.id = :id", params={"id": e["track_id"]})
            if not s:
                continue
            c = s[0]
            elapsed = (now - e["updated_at"]) * 1000 * e["playback_rate"] if e["state"] == "playing" else 0
            c.update({"username": e["username"], "minutesAgo": int((now - e["updated_at"]) // 60),
                      "playerId": pid, "playerName": e["player_name"],
                      "positionMs": int(e["position_ms"] + elapsed), "state": e["state"],
                      "playbackRate": e["playback_rate"]})
            entries.append(c)
        return {"nowPlaying": {"entry": entries} if entries else {}}

    # ------------------------------------------------------------------ Playlists
    def _playlist_rows(self, user, where, params):
        return self._q(
            "SELECT pl.*, u.username AS owner, "
            "(SELECT count(*) FROM playlist_entry e JOIN track t ON t.id = e.track_id AND t.missing = 0 "
            " WHERE e.playlist_id = pl.id) AS n, "
            "(SELECT coalesce(sum(t.duration), 0) FROM playlist_entry e JOIN track t ON t.id = e.track_id "
            " AND t.missing = 0 WHERE e.playlist_id = pl.id) AS dur, "
            "(SELECT coalesce(t.art_sha1, al.art_sha1) FROM playlist_entry e JOIN track t ON t.id = e.track_id "
            " AND t.missing = 0 LEFT JOIN album al ON al.id = t.album_id WHERE e.playlist_id = pl.id "
            " AND coalesce(t.art_sha1, al.art_sha1) IS NOT NULL ORDER BY e.position LIMIT 1) AS art "
            'FROM playlist pl JOIN "user" u ON u.id = pl.owner_id '
            f"WHERE (pl.owner_id = :uid OR pl.public = 1) AND ({where}) ORDER BY pl.name, pl.id",
            {"uid": user["id"], **params})

    def _playlist_obj(self, user, r):
        d = {"id": r["id"], "name": r["name"]}
        if r["comment"]:
            d["comment"] = r["comment"]
        d.update({"owner": r["owner"], "public": bool(r["public"]), "songCount": r["n"],
                  "duration": int(round(r["dur"] or 0)), "created": iso(r["created"]),
                  "changed": iso(r["changed"])})
        cov = cover_id("pl", r["id"], r["art"])
        if cov:
            d["coverArt"] = cov
        d["readonly"] = r["owner_id"] != user["id"]
        return d

    def ep_getPlaylists(self, p, user):
        rows = self._playlist_rows(user, "1", {})
        pls = [self._playlist_obj(user, r) for r in rows]
        return {"playlists": {"playlist": pls} if pls else {}}

    def ep_getPlaylist(self, p, user):
        pid = self._need(p, "id")
        rows = self._playlist_rows(user, "pl.id = :pid", {"pid": pid})
        if not rows:
            raise ApiError(70, "Playlist not found")
        d = self._playlist_obj(user, rows[0])
        trows = self.song_rows(user, "t.id IN (SELECT track_id FROM playlist_entry WHERE playlist_id = :pid)",
                               {"pid": pid})
        by_id = {r["id"]: r for r in trows}
        order = [r[0] for r in self._q("SELECT track_id FROM playlist_entry WHERE playlist_id = ? "
                                       "ORDER BY position", (pid,))]
        entries = self.songs(user, [by_id[t] for t in order if t in by_id])   # missing/purged hidden
        if entries:
            d["entry"] = entries
        return {"playlist": d}

    # ------------------------------------------------------------------ similarity — SPEC §9.2
    def embedding_index(self):
        """[(track_id, seq, unit_vector)] for every PRESENT track with an embedding; tracks without
        one are simply not in it. Cached until that set changes."""
        sig_sql = ("SELECT count(*), coalesce(sum(a.sonic_at), 0), coalesce(sum(t.seq), 0) FROM track_analysis a "
                   "JOIN track t ON t.id = a.track_id WHERE t.missing = 0 AND a.embedding IS NOT NULL")
        sig = tuple(self._q1(sig_sql))
        cache = getattr(self, "_emb_cache", None)
        if cache and cache[0] == sig:
            return cache[1]
        rows = self._q("SELECT t.id, t.seq, a.embedding FROM track_analysis a JOIN track t ON t.id = a.track_id "
                       "WHERE t.missing = 0 AND a.embedding IS NOT NULL ORDER BY t.seq")
        index = []
        for tid, seq, blob in rows:
            v = unit_vector(blob)
            if v is not None:
                index.append((tid, seq, v))
        self._emb_cache = (sig, index)
        return index

    def _similar_seed(self, seed_id):
        """id (song, album or artist) → (query unit vector or None, ids to exclude). Unknown → 70.
        A song seeds with its own embedding; an album/artist with the centroid of its embedded tracks
        (and their tracks are excluded, so the answer is OTHER music)."""
        index = self.embedding_index()
        by_id = {tid: v for tid, _, v in index}
        kind = self._item_type(seed_id)
        if kind == "track":
            if not self._q1("SELECT 1 FROM track WHERE id = ? AND missing = 0", (seed_id,)):
                raise ApiError(70, "Song not found")
            return by_id.get(seed_id), {seed_id}
        if kind == "album":
            ids = [r[0] for r in self._q("SELECT id FROM track WHERE album_id = ? AND missing = 0", (seed_id,))]
        elif kind == "artist":
            ids = [r[0] for r in self._q("SELECT DISTINCT tx.track_id FROM track_artist tx JOIN track t ON "
                                         "t.id = tx.track_id WHERE tx.artist_id = ? AND t.missing = 0 AND "
                                         "tx.role IN ('artist', 'albumartist')", (seed_id,))]
        else:
            raise ApiError(70, "Item not found")
        return centroid([by_id.get(t) for t in ids]), set(ids)

    def similar_tracks(self, user, seed_id, count):
        """(songs [Child], similarities [float], seed_analyzed bool), most similar first."""
        query, exclude = self._similar_seed(seed_id)
        if query is None:
            return [], [], False
        ranked = rank_similar(query, self.embedding_index(), exclude, count)
        if not ranked:
            return [], [], True
        ids = [t for t, _ in ranked]
        rows = {}
        for ch in _chunks(ids):
            for r in self.song_rows(user, f"t.id IN ({_qmarks_named(len(ch))})", _named(ch)):
                rows[r["id"]] = r
        keep = [(t, s) for t, s in ranked if t in rows]
        return self.songs(user, [rows[t] for t, _ in keep]), [s for _, s in keep], True

    def _similar_songs(self, p, user, key):
        sid = self._need(p, "id")
        count = _int(p, "count", 50, 0, SIMILAR_MAX)
        songs, _, analyzed = self.similar_tracks(user, sid, count)
        out = {"song": songs} if songs else {}
        out["seedAnalyzed"] = analyzed        # Neon-Core extra: false = the seed has no embedding yet
        return {key: out}

    def ep_getSimilarSongs(self, p, user):
        return self._similar_songs(p, user, "similarSongs")

    def ep_getSimilarSongs2(self, p, user):
        return self._similar_songs(p, user, "similarSongs2")

    def ep_getSonicSimilarTracks(self, p, user):
        """OpenSubsonic sonicSimilarity: top-level `sonicMatch` [{entry, similarity}]."""
        sid = self._need(p, "id")
        count = _int(p, "count", 10, 0, SIMILAR_MAX)
        if self._item_type(sid) != "track":
            raise ApiError(70, "Song not found")
        songs, sims, analyzed = self.similar_tracks(user, sid, count)
        if not analyzed:
            raise ApiError(70, "Song not analysed yet (no sonic embedding)")
        return {"sonicMatch": [{"entry": s, "similarity": v} for s, v in zip(songs, sims)]}

    def ep_findSonicPath(self, p, user):
        """OpenSubsonic sonicSimilarity (SPEC §9.4, over embeddings): a path that starts with the start
        song and ends with the end song. Step i targets the normalised linear interpolation between the
        two embeddings at i/(count-1) and takes the most similar unused embedded track. `similarity` of
        each entry = cosine to the previous entry (the first is 1.0)."""
        start, end = self._need(p, "startSongId"), self._need(p, "endSongId")
        count = _int(p, "count", 25, 2, 100)
        index = self.embedding_index()
        by_id = {tid: v for tid, _, v in index}
        for sid in (start, end):
            if sid not in by_id:
                raise ApiError(70, "Song not found or not analysed yet (no sonic embedding)")
        a, b = by_id[start], by_id[end]
        path, used = [start], {start, end}
        for i in range(1, count - 1):
            t = i / (count - 1)
            target = _unit_sum([a, b], [1.0 - t, t])
            if target is None:
                continue
            best = rank_similar(target, index, used, 1)
            if not best:
                break
            path.append(best[0][0])
            used.add(best[0][0])
        if end != start:
            path.append(end)
        rows = {}
        for ch in _chunks(path):
            for r in self.song_rows(user, f"t.id IN ({_qmarks_named(len(ch))})", _named(ch)):
                rows[r["id"]] = r
        path = [t for t in path if t in rows]
        songs = self.songs(user, [rows[t] for t in path])
        sims = [1.0] + [round(min(1.0, max(0.0, _dot(by_id[path[k - 1]], by_id[path[k]]))), 4)
                        for k in range(1, len(path))]
        return {"sonicMatch": [{"entry": s, "similarity": v} for s, v in zip(songs, sims)]}

    # ------------------------------------------------------------------ stream — SPEC §5.3 (ORIGINAL only)
    def track_file(self, tid):
        r = self._q1("SELECT t.id, t.path, t.size, t.mtime_ns, t.duration, t.content_type, t.suffix, t.missing, "
                     "f.path AS root FROM track t JOIN music_folder f ON f.id = t.folder_id WHERE t.id = ?", (tid,))
        if r is None or r["missing"]:
            raise ApiError(70, "Song not found")
        root = os.path.normpath(r["root"])
        full = os.path.normpath(os.path.join(root, r["path"]))
        if os.path.commonpath([root, full]) != root:
            raise ApiError(70, "Song not found")
        return r, full

    def bin_stream(self, p, user, h):
        """ORIGINAL only (SPEC §5.2a): maxBitRate/format/timeOffset are accepted and ignored."""
        tid = self._need(p, "id")
        r, full = self.track_file(tid)
        try:
            f = open(full, "rb")
        except OSError:
            raise ApiError(70, "Song file not found on disk")
        with f:
            st = os.fstat(f.fileno())
            size = st.st_size
            etag = f'"{r["id"]}-{size}-{st.st_mtime_ns}"'
            last_mod = formatdate(st.st_mtime_ns / 1e9, usegmt=True)
            rng = None
            if if_range_ok(h.headers.get("If-Range"), etag, last_mod):
                rng = parse_range(h.headers.get("Range"), size)
            base = {"Content-Type": r["content_type"] or scanner.CONTENT_TYPES.get(r["suffix"],
                                                                                    "application/octet-stream"),
                    "Accept-Ranges": "bytes", "X-Content-Duration": f"{(r['duration'] or 0):.2f}",
                    "Last-Modified": last_mod, "ETag": etag, "Cache-Control": "private, max-age=0"}
            if rng == UNSATISFIABLE:
                h.send_response(416)
                h._cors()
                for k, v in base.items():
                    h.send_header(k, v)
                h.send_header("Content-Range", f"bytes */{size}")
                h.send_header("Content-Length", "0")
                h.end_headers()
                return
            if rng is None:
                start, end, status = 0, size - 1, 200
            else:
                (start, end), status = rng, 206
            length = max(0, end - start + 1)
            h.send_response(status)
            h._cors()
            for k, v in base.items():
                h.send_header(k, v)
            if status == 206:
                h.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            h.send_header("Content-Length", str(length))
            h.end_headers()
            if h.command == "HEAD" or length == 0:
                return
            f.seek(start)
            remaining = length
            try:
                while remaining > 0:
                    buf = f.read(min(COPY_BUF, remaining))
                    if not buf:
                        break                         # file shrank under us: stop, the client sees a short body
                    h.wfile.write(buf)
                    remaining -= len(buf)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError):
                h.close_connection = True             # client went away: stop silently
                return
            if remaining:
                h.close_connection = True

    # ------------------------------------------------------------------ getCoverArt — SPEC §7
    def art_sha_for(self, cid):
        """coverArt ID → current art sha1 (or None), tolerant of bare item IDs (§7.2)."""
        kind, iid, _ = parse_cover_id(cid)
        kinds = [kind] if kind else ["mf", "al", "ar", "pl"]
        for k in kinds:
            if k == "mf":
                r = self._q1("SELECT coalesce(t.art_sha1, al.art_sha1) FROM track t LEFT JOIN album al "
                             "ON al.id = t.album_id WHERE t.id = ?", (iid,))
            elif k == "al":
                r = self._q1("SELECT art_sha1 FROM album WHERE id = ?", (iid,))
            elif k == "ar":
                r = self._q1("SELECT art_sha1 FROM artist WHERE id = ?", (iid,))
            else:
                r = self._q1("SELECT coalesce(t.art_sha1, al.art_sha1) FROM playlist_entry e JOIN track t "
                             "ON t.id = e.track_id AND t.missing = 0 LEFT JOIN album al ON al.id = t.album_id "
                             "WHERE e.playlist_id = ? AND coalesce(t.art_sha1, al.art_sha1) IS NOT NULL "
                             "ORDER BY e.position LIMIT 1", (iid,))
            if r is not None:
                return r[0]
        return None

    def _art_cache_dir(self):
        d = os.path.join(getattr(self, "data_dir", "/tmp"), "cache", "art")
        os.makedirs(d, exist_ok=True)
        return d

    def _resized(self, blob, size):
        """(bytes, mime) for `size`, or the original when no resize is needed or possible."""
        sha, mime, w, hgt, data = blob
        if not size or (w and hgt and max(w, hgt) <= size):
            return data, mime
        path = os.path.join(self._art_cache_dir(), f"{sha}_{size}_false.jpg")
        try:
            with open(path, "rb") as f:
                return f.read(), "image/jpeg"
        except OSError:
            pass
        if not hasattr(self, "_art_sem"):
            self._art_sem = threading.BoundedSemaphore(COVERART_MAX_CONCURRENT)
        if not self._art_sem.acquire(blocking=False):
            raise _TooMany()
        try:
            out = getattr(self, "resize_image", ffmpeg_resize)(data, size)
        except Exception:
            out = None
        finally:
            self._art_sem.release()
        if not out:
            return data, mime                     # no ffmpeg / failed: best effort, the original
        try:
            tmp = path + ".tmp"
            with open(tmp, "wb") as f:
                f.write(out)
            os.replace(tmp, path)
            self._trim_art_cache()
        except OSError:
            pass
        return out, "image/jpeg"

    def _trim_art_cache(self):
        d = self._art_cache_dir()
        files = [(e.stat().st_mtime, e.stat().st_size, e.path) for e in os.scandir(d) if e.is_file()]
        total = sum(s for _, s, _ in files)
        for _, s, path in sorted(files):
            if total <= ART_CACHE_CAP:
                break
            try:
                os.remove(path)
                total -= s
            except OSError:
                pass

    def bin_getCoverArt(self, p, user, h):
        cid = self._need(p, "id")
        size = _int(p, "size", 0, 0)
        square = _bool(p.get("square", "false"))   # UNKNOWN crop-vs-pad (§7.4): not applied
        sha = self.art_sha_for(cid)
        blob = self._q1("SELECT sha1, mime, width, height, data FROM art_blob WHERE sha1 = ?", (sha,)) if sha else None

        def send(status, ctype, data, headers):
            h.send_response(status)
            h._cors()
            for k, v in headers.items():
                h.send_header(k, v)
            if status != 304:
                h.send_header("Content-Type", ctype)
            h.send_header("Content-Length", str(len(data)))
            h.end_headers()
            if h.command != "HEAD" and data:
                try:
                    h.wfile.write(data)
                except (BrokenPipeError, ConnectionResetError):
                    h.close_connection = True

        if blob is None:
            return send(200, "image/png", PLACEHOLDER_PNG, {"Cache-Control": "no-store"})
        _, _, suffix = parse_cover_id(cid)
        cc = ("public, max-age=31536000, immutable" if suffix and blob[0].startswith(suffix)
              else "public, max-age=86400")
        etag = f'"{blob[0]}-{size}-{str(square).lower()}"'
        hdr = {"Cache-Control": cc, "ETag": etag}
        inm = h.headers.get("If-None-Match")
        if inm and (inm.strip() == "*" or etag in [t.strip() for t in inm.split(",")]):
            return send(304, None, b"", hdr)
        try:
            data, mime = self._resized(tuple(blob), size)
        except _TooMany:
            h.send_response(429)
            h._cors()
            h.send_header("Content-Length", "0")
            h.end_headers()
            return
        return send(200, mime, data, hdr)


class _TooMany(Exception):
    pass


def _qmarks_named(n):
    return ",".join(f":i{k}" for k in range(n))


def _named(ids):
    return {f"i{k}": v for k, v in enumerate(ids)}


IMPLEMENTED = {
    "getLicense", "tokenInfo", "getMusicFolders", "getIndexes", "getArtists", "getArtist", "getAlbum",
    "getSong", "getMusicDirectory", "getGenres", "getAlbumList", "getAlbumList2", "search3", "search2",
    "stream", "getCoverArt", "star", "unstar", "getStarred", "getStarred2", "scrobble", "getNowPlaying",
    "getPlaylists", "getPlaylist", "getRandomSongs", "getSongsByGenre", "getTopSongs",
    "getSimilarSongs", "getSimilarSongs2", "getSonicSimilarTracks", "findSonicPath",
}
BINARY = {"stream", "getCoverArt"}
