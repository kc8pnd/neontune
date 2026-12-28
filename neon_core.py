#!/usr/bin/env python3
"""Neon-Core — bootable skeleton (cutover seam only).

This is NOT the full server described in /root/work/core-spec/SPEC.md. It proves
the Navidrome -> Neon-Core seam end to end:

  * boots, opens/creates neon-core.db (WAL, foreign_keys=ON, mode 0600) with the
    full SPEC §2 schema, so migrate_navidrome.py has somewhere to write;
  * logs the resolved music dir, data dir and port;
  * serves /rest/<endpoint>[.view] with the standard subsonic-response envelope:
      ping, getOpenSubsonicExtensions (no credentials), getScanStatus, startScan (stub);
  * every other known endpoint answers with its documented status (SPEC §4.4-§4.6)
    or HTTP 501 while it is not yet implemented here; unknown names get 404.

Stdlib only. Config by environment:
  NEON_CORE_MUSIC   library root           (default /music)
  NEON_CORE_DATA    data dir               (default /data)
  NEON_CORE_PORT    listen port            (default 4533 — the container port, always)
  NEONCORE_USERNAME first-start username   (default admin)
  NEONCORE_PASSWORD first-start password   (only used when the user table is empty)
"""
import hashlib
import hmac
import json
import logging
import os
import secrets
import sqlite3
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qsl, urlsplit
from xml.sax.saxutils import escape, quoteattr

SERVER_VERSION = "0.1.0-skeleton"
API_VERSION = "1.16.1"
SERVER_TYPE = os.environ.get("SERVER_TYPE", "neon-core")
SCHEMA_VERSION = 1

log = logging.getLogger("neon-core")

# ---------------------------------------------------------------------------
# Schema — SPEC §2. Created in full so the migration and the future scanner
# share one definition. Forward-only; this is schema_version 1.
# ---------------------------------------------------------------------------
SCHEMA = r"""
CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT NOT NULL);

CREATE TABLE IF NOT EXISTS music_folder (
  id INTEGER PRIMARY KEY, name TEXT NOT NULL, path TEXT NOT NULL);

CREATE TABLE IF NOT EXISTS art_blob (
  sha1 TEXT PRIMARY KEY, mime TEXT NOT NULL, width INTEGER, height INTEGER,
  bytes INTEGER NOT NULL, data BLOB NOT NULL, ref_count INTEGER NOT NULL DEFAULT 0);

CREATE TABLE IF NOT EXISTS artist (
  id TEXT PRIMARY KEY, artist_key TEXT NOT NULL UNIQUE, name TEXT NOT NULL,
  sort_tag TEXT NOT NULL DEFAULT '', order_key TEXT NOT NULL, index_letter TEXT NOT NULL,
  mbz_artist_id TEXT NOT NULL DEFAULT '', album_count INTEGER NOT NULL DEFAULT 0,
  song_count INTEGER NOT NULL DEFAULT 0, roles TEXT NOT NULL DEFAULT '[]',
  art_sha1 TEXT REFERENCES art_blob(sha1) ON DELETE SET NULL,
  missing INTEGER NOT NULL DEFAULT 0, created INTEGER NOT NULL, updated INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS artist_order ON artist(order_key);
CREATE INDEX IF NOT EXISTS artist_missing ON artist(missing);

CREATE TABLE IF NOT EXISTS album (
  id TEXT PRIMARY KEY, album_key TEXT NOT NULL UNIQUE, group_key TEXT NOT NULL,
  name TEXT NOT NULL, sort_tag TEXT NOT NULL DEFAULT '', order_key TEXT NOT NULL,
  album_artist TEXT NOT NULL, album_artist_id TEXT NOT NULL REFERENCES artist(id),
  album_artist_order_key TEXT NOT NULL, compilation INTEGER NOT NULL DEFAULT 0,
  min_year INTEGER NOT NULL DEFAULT 0, max_year INTEGER NOT NULL DEFAULT 0,
  release_date TEXT NOT NULL DEFAULT '', original_date TEXT NOT NULL DEFAULT '',
  genre TEXT NOT NULL DEFAULT '', song_count INTEGER NOT NULL DEFAULT 0,
  duration REAL NOT NULL DEFAULT 0, size INTEGER NOT NULL DEFAULT 0,
  disc_titles TEXT NOT NULL DEFAULT '[]', mbz_album_id TEXT NOT NULL DEFAULT '',
  release_types TEXT NOT NULL DEFAULT '[]', record_labels TEXT NOT NULL DEFAULT '[]',
  cover_track_id TEXT, art_sha1 TEXT REFERENCES art_blob(sha1) ON DELETE SET NULL,
  created INTEGER NOT NULL, updated INTEGER NOT NULL, missing INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS album_group ON album(group_key);
CREATE INDEX IF NOT EXISTS album_order ON album(order_key);
CREATE INDEX IF NOT EXISTS album_artist_idx ON album(album_artist_id);
CREATE INDEX IF NOT EXISTS album_created ON album(created);
CREATE INDEX IF NOT EXISTS album_year ON album(max_year);
CREATE INDEX IF NOT EXISTS album_missing ON album(missing);

CREATE TABLE IF NOT EXISTS track (
  seq INTEGER PRIMARY KEY, id TEXT NOT NULL UNIQUE,
  folder_id INTEGER NOT NULL DEFAULT 1 REFERENCES music_folder(id),
  path TEXT NOT NULL UNIQUE, size INTEGER NOT NULL, mtime_ns INTEGER NOT NULL,
  birth INTEGER NOT NULL, updated INTEGER NOT NULL, missing INTEGER NOT NULL DEFAULT 0,
  missing_since INTEGER, suffix TEXT NOT NULL, content_type TEXT NOT NULL,
  codec TEXT NOT NULL DEFAULT '', duration REAL NOT NULL DEFAULT 0,
  bit_rate INTEGER NOT NULL DEFAULT 0, sample_rate INTEGER NOT NULL DEFAULT 0,
  bit_depth INTEGER NOT NULL DEFAULT 0, channels INTEGER NOT NULL DEFAULT 0,
  title TEXT NOT NULL, title_sort_tag TEXT NOT NULL DEFAULT '', title_order_key TEXT NOT NULL,
  subtitle TEXT NOT NULL DEFAULT '', album_id TEXT NOT NULL REFERENCES album(id),
  group_key TEXT NOT NULL, date_key TEXT NOT NULL DEFAULT '', album_name TEXT NOT NULL,
  artist_display TEXT NOT NULL, artist_id TEXT NOT NULL REFERENCES artist(id),
  album_artist_display TEXT NOT NULL, composer_display TEXT NOT NULL DEFAULT '',
  track_no INTEGER NOT NULL DEFAULT 0, disc_no INTEGER NOT NULL DEFAULT 0,
  disc_subtitle TEXT NOT NULL DEFAULT '', year INTEGER NOT NULL DEFAULT 0,
  release_date TEXT NOT NULL DEFAULT '', original_date TEXT NOT NULL DEFAULT '',
  compilation INTEGER NOT NULL DEFAULT 0, bpm INTEGER NOT NULL DEFAULT 0,
  comment TEXT NOT NULL DEFAULT '', isrc TEXT NOT NULL DEFAULT '[]',
  explicit_status TEXT NOT NULL DEFAULT '', lyrics_embedded TEXT NOT NULL DEFAULT '',
  mbz_recording_id TEXT NOT NULL DEFAULT '', mbz_release_track_id TEXT NOT NULL DEFAULT '',
  mbz_album_id TEXT NOT NULL DEFAULT '', rg_track_gain REAL, rg_track_peak REAL,
  rg_album_gain REAL, rg_album_peak REAL, has_embedded_art INTEGER NOT NULL DEFAULT 0,
  art_sha1 TEXT REFERENCES art_blob(sha1) ON DELETE SET NULL,
  tags_json TEXT NOT NULL DEFAULT '{}', search_text TEXT NOT NULL DEFAULT '');
CREATE INDEX IF NOT EXISTS track_album ON track(album_id, disc_no, track_no);
CREATE INDEX IF NOT EXISTS track_artist_id ON track(artist_id);
CREATE INDEX IF NOT EXISTS track_missing ON track(missing);
CREATE INDEX IF NOT EXISTS track_birth ON track(birth);
CREATE INDEX IF NOT EXISTS track_year ON track(year);
CREATE INDEX IF NOT EXISTS track_group ON track(group_key);

CREATE TABLE IF NOT EXISTS track_artist (
  track_id TEXT NOT NULL REFERENCES track(id) ON DELETE CASCADE ON UPDATE CASCADE,
  artist_id TEXT NOT NULL REFERENCES artist(id), role TEXT NOT NULL,
  sub_role TEXT NOT NULL DEFAULT '', position INTEGER NOT NULL,
  PRIMARY KEY (track_id, role, sub_role, artist_id));
CREATE INDEX IF NOT EXISTS ta_artist ON track_artist(artist_id, role);

CREATE TABLE IF NOT EXISTS album_artist (
  album_id TEXT NOT NULL REFERENCES album(id) ON DELETE CASCADE,
  artist_id TEXT NOT NULL REFERENCES artist(id), position INTEGER NOT NULL,
  PRIMARY KEY (album_id, artist_id));
CREATE INDEX IF NOT EXISTS aa_artist ON album_artist(artist_id);

CREATE TABLE IF NOT EXISTS genre (id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE);
CREATE TABLE IF NOT EXISTS track_genre (
  track_id TEXT NOT NULL REFERENCES track(id) ON DELETE CASCADE ON UPDATE CASCADE,
  genre_id INTEGER NOT NULL REFERENCES genre(id), position INTEGER NOT NULL,
  PRIMARY KEY (track_id, genre_id));
CREATE INDEX IF NOT EXISTS tg_genre ON track_genre(genre_id);

CREATE TABLE IF NOT EXISTS track_analysis (
  track_id TEXT PRIMARY KEY REFERENCES track(id) ON DELETE CASCADE ON UPDATE CASCADE,
  peaks BLOB, buckets INTEGER NOT NULL DEFAULT 1000, fingerprint TEXT, fp_duration REAL,
  sonic_code BLOB, analyzed_size INTEGER, analyzed_mtime_ns INTEGER, analyzed_at INTEGER,
  error TEXT);

CREATE TABLE IF NOT EXISTS "user" (
  id INTEGER PRIMARY KEY, username TEXT NOT NULL UNIQUE, password TEXT NOT NULL,
  email TEXT NOT NULL DEFAULT '', is_admin INTEGER NOT NULL DEFAULT 1, created INTEGER NOT NULL);

CREATE TABLE IF NOT EXISTS player (
  id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES "user"(id),
  client TEXT NOT NULL, ua_name TEXT NOT NULL DEFAULT '', name TEXT NOT NULL,
  transcode_format TEXT NOT NULL DEFAULT '', max_bit_rate INTEGER NOT NULL DEFAULT 0,
  last_seen INTEGER NOT NULL, last_ip TEXT NOT NULL DEFAULT '',
  UNIQUE (user_id, client, ua_name));

CREATE TABLE IF NOT EXISTS api_key (
  id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES "user"(id) ON DELETE CASCADE,
  key_sha256 TEXT NOT NULL UNIQUE, prefix TEXT NOT NULL,
  player_id INTEGER REFERENCES player(id) ON DELETE SET NULL,
  name TEXT NOT NULL DEFAULT '', created INTEGER NOT NULL, revoked INTEGER);

CREATE TABLE IF NOT EXISTS annotation (
  user_id INTEGER NOT NULL REFERENCES "user"(id), item_type TEXT NOT NULL,
  item_id TEXT NOT NULL, starred_at INTEGER, rating INTEGER NOT NULL DEFAULT 0,
  play_count INTEGER NOT NULL DEFAULT 0, play_date INTEGER, rated_at INTEGER,
  PRIMARY KEY (user_id, item_type, item_id));
CREATE INDEX IF NOT EXISTS ann_starred ON annotation(user_id, item_type, starred_at);
CREATE INDEX IF NOT EXISTS ann_plays ON annotation(user_id, item_type, play_count);
CREATE INDEX IF NOT EXISTS ann_playdate ON annotation(user_id, item_type, play_date);

CREATE TABLE IF NOT EXISTS scrobble (
  id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES "user"(id), track_id TEXT,
  submitted_at INTEGER NOT NULL, source TEXT NOT NULL,
  snap_title TEXT NOT NULL DEFAULT '', snap_artist TEXT NOT NULL DEFAULT '',
  snap_album TEXT NOT NULL DEFAULT '');
CREATE INDEX IF NOT EXISTS scrobble_user_time ON scrobble(user_id, submitted_at);
CREATE INDEX IF NOT EXISTS scrobble_track ON scrobble(track_id);

CREATE TABLE IF NOT EXISTS playlist (
  id TEXT PRIMARY KEY, owner_id INTEGER NOT NULL REFERENCES "user"(id), name TEXT NOT NULL,
  comment TEXT NOT NULL DEFAULT '', public INTEGER NOT NULL DEFAULT 0,
  created INTEGER NOT NULL, changed INTEGER NOT NULL, art_sha1 TEXT);

CREATE TABLE IF NOT EXISTS playlist_entry (
  playlist_id TEXT NOT NULL REFERENCES playlist(id) ON DELETE CASCADE,
  position INTEGER NOT NULL, track_id TEXT NOT NULL,
  PRIMARY KEY (playlist_id, position));
CREATE INDEX IF NOT EXISTS pe_track ON playlist_entry(track_id);

CREATE TABLE IF NOT EXISTS play_queue (
  user_id INTEGER PRIMARY KEY REFERENCES "user"(id), current_index INTEGER NOT NULL DEFAULT 0,
  position_ms INTEGER NOT NULL DEFAULT 0, changed INTEGER NOT NULL,
  changed_by TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS play_queue_entry (
  user_id INTEGER NOT NULL, idx INTEGER NOT NULL, track_id TEXT NOT NULL,
  PRIMARY KEY (user_id, idx));

CREATE TABLE IF NOT EXISTS bookmark (
  user_id INTEGER NOT NULL, track_id TEXT NOT NULL, position_ms INTEGER NOT NULL,
  comment TEXT NOT NULL DEFAULT '', created INTEGER NOT NULL, changed INTEGER NOT NULL,
  PRIMARY KEY (user_id, track_id));

CREATE TABLE IF NOT EXISTS radio_station (
  id TEXT PRIMARY KEY, name TEXT NOT NULL, stream_url TEXT NOT NULL,
  homepage_url TEXT NOT NULL DEFAULT '');

CREATE TABLE IF NOT EXISTS scan_run (
  id INTEGER PRIMARY KEY, started INTEGER NOT NULL, finished INTEGER, type TEXT NOT NULL,
  files_seen INTEGER, added INTEGER, updated INTEGER, renamed INTEGER, missing INTEGER,
  analysed INTEGER, error TEXT);

CREATE TABLE IF NOT EXISTS gate_decision (
  id INTEGER PRIMARY KEY, path TEXT, action TEXT, reason TEXT, score REAL,
  matched_path TEXT, dest TEXT, message TEXT, decided_at REAL);
CREATE INDEX IF NOT EXISTS gd_time ON gate_decision(decided_at);

CREATE TABLE IF NOT EXISTS download_job (
  id INTEGER PRIMARY KEY AUTOINCREMENT, artist TEXT NOT NULL DEFAULT '',
  title TEXT NOT NULL DEFAULT '', deezer_url TEXT NOT NULL,
  state TEXT NOT NULL CHECK (state IN ('queued','downloading','done','failed')),
  progress REAL NOT NULL DEFAULT 0, error TEXT, job_ref TEXT,
  created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS dj_state ON download_job(state);
CREATE INDEX IF NOT EXISTS dj_url ON download_job(deezer_url);
"""


def connect(db_path):
    """Open neon-core.db with the SPEC §2.1 pragmas on this connection."""
    conn = sqlite3.connect(db_path, timeout=30, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


def init_db(db_path, music_dir="/music"):
    """Create neon-core.db (mode 0600) and the schema if needed. Returns a connection."""
    if not os.path.exists(db_path):
        fd = os.open(db_path, os.O_CREAT | os.O_WRONLY, 0o600)
        os.close(fd)
    try:
        os.chmod(db_path, 0o600)
    except OSError:
        pass
    conn = connect(db_path)
    with conn:
        conn.executescript(SCHEMA)
        defaults = {
            "schema_version": str(SCHEMA_VERSION),
            "hmac_secret": secrets.token_hex(32),
            "library_last_modified_ms": "0",
            "last_scan_started": "",
            "last_scan_finished": "",
            "last_scan_type": "",
            "last_scan_error": "",
        }
        for k, v in defaults.items():
            conn.execute("INSERT OR IGNORE INTO meta(k, v) VALUES (?, ?)", (k, v))
        conn.execute("INSERT OR IGNORE INTO music_folder(id, name, path) VALUES (1, 'Music', ?)",
                     (music_dir,))
    return conn


# ---------------------------------------------------------------------------
# Extensions — SPEC §4.7. The skeleton advertises exactly Navidrome 0.65.0's 8
# (the ADVERTISE_SONIC_SIMILARITY=false list): sonicSimilarity is not built yet,
# and an advertised extension with a stub endpoint breaks clients.
# ---------------------------------------------------------------------------
EXTENSIONS = [
    ("transcodeOffset", [1]),
    ("formPost", [1]),
    ("songLyrics", [1, 2]),
    ("indexBasedQueue", [1]),
    ("transcoding", [1]),
    ("playbackReport", [1]),
    ("topSongsByArtistId", [1]),
    ("apiKeyAuthentication", [1]),
]

# Tier C (SPEC §4.6): fixed HTTP status, empty body, credentials not checked.
TIER_C = {}
for _n in ("getPodcasts", "getNewestPodcasts", "refreshPodcasts", "createPodcastChannel",
           "deletePodcastChannel", "deletePodcastEpisode", "downloadPodcastEpisode",
           "createUser", "updateUser", "deleteUser", "changePassword"):
    TIER_C[_n] = 501
TIER_C["getPodcastEpisode"] = 404
for _n in ("search", "getVideos", "getVideoInfo", "getCaptions", "hls",
           "getChatMessages", "addChatMessage"):
    TIER_C[_n] = 410

# Disabled features (SPEC §4.4/§4.5): HTTP 501, empty body, after auth.
DISABLED = {"getShares", "createShare", "updateShare", "deleteShare", "jukeboxControl"}

# Known Tier A/B endpoints the skeleton does not implement yet: HTTP 501 after auth.
NOT_YET = {
    "getLicense", "tokenInfo", "getMusicFolders", "getIndexes", "getMusicDirectory",
    "getGenres", "getArtists", "getArtist", "getAlbum", "getSong", "getArtistInfo2",
    "getAlbumInfo2", "getTopSongs", "getAlbumList", "getAlbumList2", "getRandomSongs",
    "getSongsByGenre", "getNowPlaying", "getStarred", "getStarred2", "search3", "search2",
    "getPlaylists", "getPlaylist", "createPlaylist", "updatePlaylist", "deletePlaylist",
    "stream", "download", "getCoverArt", "getLyrics", "getLyricsBySongId",
    "getTranscodeDecision", "getTranscodeStream", "star", "unstar", "setRating", "scrobble",
    "reportPlayback", "getPlayQueue", "savePlayQueue", "getPlayQueueByIndex",
    "savePlayQueueByIndex", "getUser", "getSonicSimilarTracks", "findSonicPath",
    "getWaveform", "getAvatar", "getArtistInfo", "getAlbumInfo", "getSimilarSongs",
    "getSimilarSongs2", "getBookmarks", "createBookmark", "deleteBookmark",
    "getInternetRadioStations", "createInternetRadioStation", "updateInternetRadioStation",
    "deleteInternetRadioStation", "getUsers",
}


class ApiError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code, self.message = code, message


# ---------------------------------------------------------------------------
# Failed-login throttle — SPEC §6.5 (in memory).
# ---------------------------------------------------------------------------
AUTH_FAIL_LIMIT = int(os.environ.get("AUTH_FAIL_LIMIT", "5"))
AUTH_FAIL_WINDOW_S = float(os.environ.get("AUTH_FAIL_WINDOW_S", "20"))
_fail_lock = threading.Lock()
_fails = {}


def _throttled(key):
    now = time.monotonic()
    with _fail_lock:
        lst = [t for t in _fails.get(key, []) if now - t < AUTH_FAIL_WINDOW_S]
        if len(lst) >= AUTH_FAIL_LIMIT:
            if now - lst[AUTH_FAIL_LIMIT - 1] < AUTH_FAIL_WINDOW_S:
                _fails[key] = lst
                return True
            lst = []
        _fails[key] = lst
        return False


def _record_fail(key):
    with _fail_lock:
        _fails.setdefault(key, []).append(time.monotonic())


# ---------------------------------------------------------------------------
# Scan state — SPEC §2.15. startScan is a stub: it records a run and finishes.
# ---------------------------------------------------------------------------
_scan = {"scanning": False, "count": 0}


class App:
    def __init__(self, music_dir, data_dir, port):
        self.music_dir, self.data_dir, self.port = music_dir, data_dir, port
        self.db_path = os.path.join(data_dir, "neon-core.db")
        self.db = init_db(self.db_path, music_dir)
        self.db_lock = threading.Lock()
        self._bootstrap_user()

    def _bootstrap_user(self):
        with self.db_lock, self.db:
            if self.db.execute('SELECT 1 FROM "user" LIMIT 1').fetchone():
                return
            pw = os.environ.get("NEONCORE_PASSWORD", "")
            if not pw:
                log.warning("no user in neon-core.db and NEONCORE_PASSWORD is unset: every "
                            "authenticated call will fail until migrate_navidrome.py runs")
                return
            name = os.environ.get("NEONCORE_USERNAME", "admin")
            self.db.execute('INSERT INTO "user"(id, username, password, is_admin, created) '
                            'VALUES (1, ?, ?, 1, ?)', (name, pw, int(time.time())))
            log.info("created user %r from NEONCORE_PASSWORD", name)

    def meta(self, k, default=""):
        r = self.db.execute("SELECT v FROM meta WHERE k=?", (k,)).fetchone()
        return r[0] if r else default

    # --- auth (SPEC §6.2) ------------------------------------------------
    def authenticate(self, p, ip):
        api_key = p.get("apiKey")
        u = p.get("u")
        if api_key is not None:
            if any(k in p for k in ("u", "p", "t", "s")):
                raise ApiError(43, "Multiple conflicting authentication mechanisms provided")
            h = hashlib.sha256(api_key.encode()).hexdigest()
            key = (ip, "k:" + h)
            if _throttled(key):
                raise ApiError(44, "Invalid API key")
            with self.db_lock:
                r = self.db.execute(
                    'SELECT u.* FROM api_key k JOIN "user" u ON u.id=k.user_id '
                    'WHERE k.key_sha256=? AND k.revoked IS NULL', (h,)).fetchone()
            if not r:
                _record_fail(key)
                raise ApiError(44, "Invalid API key")
            return r
        if not u:
            raise ApiError(10, "Required parameter is missing: u")
        t, s, pw = p.get("t"), p.get("s"), p.get("p")
        if t is not None and s is None:
            raise ApiError(10, "Required parameter is missing: s")
        if t is None and pw is None:
            raise ApiError(10, "Required parameter is missing: p")
        key = (ip, "u:" + u)
        if _throttled(key):
            raise ApiError(40, "Wrong username or password")
        with self.db_lock:
            row = self.db.execute('SELECT * FROM "user" WHERE username=?', (u,)).fetchone()
        ok = False
        if row is not None:
            if t is not None:
                want = hashlib.md5((row["password"] + s).encode()).hexdigest()
                ok = hmac.compare_digest(want, t.lower())
            else:
                if pw.startswith("enc:"):
                    try:
                        pw = bytes.fromhex(pw[4:]).decode("utf-8")
                    except ValueError:
                        pw = None
                if pw is not None:
                    ok = hmac.compare_digest(row["password"].encode(), pw.encode())
                    if not ok:  # API key as password
                        h = hashlib.sha256(pw.encode()).hexdigest()
                        with self.db_lock:
                            ok = self.db.execute(
                                "SELECT 1 FROM api_key WHERE key_sha256=? AND user_id=? "
                                "AND revoked IS NULL", (h, row["id"])).fetchone() is not None
        if not ok:
            _record_fail(key)
            raise ApiError(40, "Wrong username or password")
        return row

    # --- endpoints -------------------------------------------------------
    def scan_status(self):
        with self.db_lock:
            count = self.db.execute("SELECT count(*) FROM track WHERE missing=0").fetchone()[0]
            started = self.meta("last_scan_started")
            finished = self.meta("last_scan_finished")
            stype = self.meta("last_scan_type") or "quick"
            err = self.meta("last_scan_error")
        st = {"scanning": _scan["scanning"],
              "count": _scan["count"] if _scan["scanning"] else count,
              "folderCount": 1, "scanType": stype}
        if finished:
            st["lastScan"] = iso(int(finished))
            if started:
                st["elapsedTime"] = max(0, int(finished) - int(started)) * 1_000_000_000
        if err:
            st["error"] = err
        return {"scanStatus": st}

    def ep_ping(self, p, user):
        return {}

    def ep_getOpenSubsonicExtensions(self, p, user):
        return {"openSubsonicExtensions": [{"name": n, "versions": v} for n, v in EXTENSIONS]}

    def ep_getScanStatus(self, p, user):
        if not user["is_admin"]:
            raise ApiError(50, "User not authorized")
        return self.scan_status()

    def ep_startScan(self, p, user):
        if not user["is_admin"]:
            raise ApiError(50, "User not authorized")
        full = str(p.get("fullScan", "false")).lower() == "true"
        now = int(time.time())
        # Stub: no scanner yet. Record an empty run so the status is coherent.
        with self.db_lock, self.db:
            self.db.execute("INSERT INTO scan_run(started, finished, type, files_seen, added, "
                            "updated, renamed, missing, analysed, error) "
                            "VALUES (?, ?, ?, 0, 0, 0, 0, 0, 0, NULL)",
                            (now, now, "full" if full else "quick"))
            for k, v in (("last_scan_started", str(now)), ("last_scan_finished", str(now)),
                         ("last_scan_type", "full" if full else "quick"),
                         ("last_scan_error", "")):
                self.db.execute("INSERT OR REPLACE INTO meta(k, v) VALUES (?, ?)", (k, v))
        log.info("startScan (stub, fullScan=%s): no scanner in the skeleton", full)
        return self.scan_status()


NO_AUTH = {"getOpenSubsonicExtensions"}


def iso(epoch):
    return time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(epoch))


# ---------------------------------------------------------------------------
# Serialisation — SPEC §4.1
# ---------------------------------------------------------------------------
def _xml_scalar(v):
    if isinstance(v, bool):
        return "true" if v else "false"
    return str(v)


def _xml_elem(name, value):
    if isinstance(value, dict):
        attrs = "".join(f" {k}={quoteattr(_xml_scalar(v))}" for k, v in value.items()
                        if not isinstance(v, (dict, list)))
        kids = "".join(_xml_node(k, v) for k, v in value.items() if isinstance(v, (dict, list)))
        return f"<{name}{attrs}>{kids}</{name}>" if kids else f"<{name}{attrs}/>"
    return f"<{name}>{escape(_xml_scalar(value))}</{name}>"


def _xml_node(name, value):
    if isinstance(value, list):
        return "".join(_xml_elem(name, item) for item in value)
    return _xml_elem(name, value)


def envelope(payload=None, error=None):
    body = {"status": "failed" if error else "ok", "version": API_VERSION,
            "type": SERVER_TYPE, "serverVersion": SERVER_VERSION, "openSubsonic": True}
    if error:
        body["error"] = {"code": error.code, "message": error.message}
    elif payload:
        body.update(payload)
    return body


def render(body, fmt, callback):
    if fmt == "json":
        return "application/json", json.dumps({"subsonic-response": body}).encode()
    if fmt == "jsonp":
        js = json.dumps({"subsonic-response": body})
        return "application/javascript", f"{callback or 'callback'}({js});".encode()
    attrs = "".join(f" {k}={quoteattr(_xml_scalar(v))}" for k, v in body.items()
                    if not isinstance(v, (dict, list)))
    kids = "".join(_xml_node(k, v) for k, v in body.items() if isinstance(v, (dict, list)))
    xml = (f'<?xml version="1.0" encoding="UTF-8"?>\n<subsonic-response '
           f'xmlns="http://subsonic.org/restapi"{attrs}>{kids}</subsonic-response>')
    return "text/xml; charset=utf-8", xml.encode()


class Handler(BaseHTTPRequestHandler):
    server_version = "neon-core/" + SERVER_VERSION
    protocol_version = "HTTP/1.1"
    app = None  # set in main()

    def log_message(self, fmt, *args):
        log.info("%s %s", self.address_string(), fmt % args)

    def _cors(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Expose-Headers",
                         "X-Content-Duration, X-Total-Count, Content-Range, Accept-Ranges")

    def _status_only(self, code):
        self.send_response(code)
        self._cors()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _send(self, body, p):
        ctype, data = render(body, p.get("f", "xml"), p.get("callback"))
        self.send_response(200)
        self._cors()
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        self.send_header("Access-Control-Allow-Methods", "GET, POST, HEAD, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "*")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_HEAD(self):
        self.do_GET()

    def do_POST(self):
        self.do_GET()

    def do_GET(self):
        url = urlsplit(self.path)
        parts = url.path.rstrip("/").split("/")
        if len(parts) < 3 or parts[-2] != "rest":
            return self._status_only(404)
        name = parts[-1]
        if name.endswith(".view"):
            name = name[:-5]
        pairs = parse_qsl(url.query, keep_blank_values=True)
        if self.command == "POST":
            n = int(self.headers.get("Content-Length") or 0)
            if n > 10 * 1024 * 1024:
                return self._status_only(413)
            raw = self.rfile.read(n) if n else b""
            if "application/x-www-form-urlencoded" in (self.headers.get("Content-Type") or ""):
                pairs += parse_qsl(raw.decode("utf-8", "replace"), keep_blank_values=True)
        p = {}
        for k, v in pairs:
            p.setdefault(k, v)  # first value wins; skeleton endpoints take no repeats

        handler = getattr(self.app, "ep_" + name, None)
        known = handler is not None or name in TIER_C or name in DISABLED or name in NOT_YET
        if not known:
            return self._status_only(404)
        if name in NO_AUTH:
            return self._send(envelope(handler(p, None)), p)
        try:
            for req in ("v", "c"):
                if not p.get(req):
                    raise ApiError(10, f"Required parameter is missing: {req}")
            if name in TIER_C:  # status before credentials (SPEC §4.6)
                return self._status_only(TIER_C[name])
            user = self.app.authenticate(p, self.client_address[0])
            if name in DISABLED or name in NOT_YET:
                return self._status_only(501)
            return self._send(envelope(handler(p, user)), p)
        except ApiError as e:
            return self._send(envelope(error=e), p)
        except Exception as e:  # internal error → code 0, still HTTP 200
            log.exception("error in %s", name)
            return self._send(envelope(error=ApiError(0, f"internal error: {e}")), p)


def main():
    logging.basicConfig(level=os.environ.get("NEON_CORE_LOGLEVEL", "INFO").upper(),
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    music = os.path.abspath(os.environ.get("NEON_CORE_MUSIC", "/music"))
    data = os.path.abspath(os.environ.get("NEON_CORE_DATA", "/data"))
    port = int(os.environ.get("NEON_CORE_PORT", "4533"))
    os.makedirs(data, exist_ok=True)
    log.info("neon-core %s starting", SERVER_VERSION)
    log.info("music dir: %s (%s)", music, "exists" if os.path.isdir(music) else "MISSING")
    log.info("data dir:  %s", data)
    log.info("port:      %d (container side; the host port is set by NEON_CORE_PORT in compose)",
             port)
    app = App(music, data, port)
    log.info("database:  %s (schema_version %s)", app.db_path, app.meta("schema_version"))
    Handler.app = app
    srv = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    srv.daemon_threads = True
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    sys.exit(main())
