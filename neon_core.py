#!/usr/bin/env python3
"""Neon-Core — the music server (Subsonic/OpenSubsonic API, SPEC: /root/work/core-spec/SPEC.md).

What is built so far:

  * boots, opens/creates neon-core.db (WAL, foreign_keys=ON, mode 0600) with the
    full SPEC §2 schema, so migrate_navidrome.py has somewhere to write;
  * logs the resolved music dir, data dir and port;
  * serves /rest/<endpoint>[.view] with the standard subsonic-response envelope:
      ping, getOpenSubsonicExtensions (no credentials), getScanStatus, startScan (stub);
  * every other known endpoint answers with its documented status (SPEC §4.4-§4.6)
    or HTTP 501 while it is not yet implemented here; unknown names get 404;
  * multi-user: passwords are stored AES-256-GCM encrypted (SPEC §6.4) under
    NEON_CORE_PASSWORD_KEY (base64 of nonce + AES-256-GCM);
  * admin JSON API (SPEC §6.7): GET/PUT /api/settings, POST /api/scan,
    GET /api/users, PUT /api/users/<username>;
  * self-service JSON API for any signed-in user (SPEC §6.7): GET/PUT /api/profile (name, email,
    prefs), POST /api/profile/password, POST/DELETE /api/profile/avatar, GET /api/avatar/<user>;
    Subsonic getAvatar and changePassword;
  * the browse-and-play layer (library.py): browsing, search3/search2 (empty-query fast sync),
    stream (ORIGINAL only, full Range support — SPEC §5.2a), getCoverArt, stars, scrobble,
    now playing, playlists (read), album/song lists — SPEC §4.3.4 lists what is live;
  * the library scanner (scanner.py, SPEC §3) in a background thread: startScan /
    getScanStatus report real progress; getWaveform serves the peaks pass's output;
  * its own web UI at / (neon_ui.html): first-run onboarding (SPEC §6.8), status,
    settings, a confined directory browser (GET /api/browse), and the folder watcher;
  * password reset (SPEC §6.9), console-only, no login needed:
    `python3 neon_core.py --reset-password [username]`. There is deliberately no HTTP
    reset endpoint (resetting a locked-out admin cannot require an admin login). The new password is
    printed ONLY to stdout (docker logs), never logged or returned.

Stdlib only (plus the vendored aes_gcm.py). Config by environment:
  NEON_CORE_MUSIC         library root           (default /music)
  NEON_CORE_DATA          data dir               (default /data)
  NEON_CORE_PORT          listen port            (default 4533 — the container port, always)
  NEON_CORE_PASSWORD_KEY  password encryption key (else $NEON_CORE_DATA/password.key, created once)
  NEONCORE_USERNAME       first-start admin name (default admin)
  NEONCORE_PASSWORD       first-start admin password (only used when the user table is empty)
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

import aes_gcm
import library
import scanner
from library import ApiError, LibraryMixin, Params

SERVER_VERSION = "0.1.0-skeleton"
API_VERSION = "1.16.1"
SERVER_TYPE = os.environ.get("SERVER_TYPE", "neon-core")
SCHEMA_VERSION = 5

log = logging.getLogger("neon-core")

# ---------------------------------------------------------------------------
# Schema — SPEC §2. Created in full so the migration and the future scanner
# share one definition. Forward-only; upgrades are additive (_upgrade_v*).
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
  path TEXT NOT NULL, size INTEGER NOT NULL, mtime_ns INTEGER NOT NULL,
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
  tags_json TEXT NOT NULL DEFAULT '{}', search_text TEXT NOT NULL DEFAULT '',
  UNIQUE (folder_id, path));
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
  error TEXT,
  -- loudness measurement (SPEC §8.5): ebur128 over the decoded audio. The tag-derived
  -- track.rg_* columns are never overwritten; the computed gains sit here beside them.
  loudness_lufs REAL, true_peak_dbfs REAL, loudness_range REAL, loudness_at INTEGER,
  loudness_error TEXT, rg_track_gain_c REAL, rg_track_peak_c REAL, rg_album_gain_c REAL,
  rg_album_peak_c REAL);

CREATE TABLE IF NOT EXISTS "user" (
  id INTEGER PRIMARY KEY, username TEXT NOT NULL UNIQUE, name TEXT NOT NULL DEFAULT '',
  password_enc TEXT, email TEXT NOT NULL DEFAULT '', is_admin INTEGER NOT NULL DEFAULT 0,
  nd_user_id TEXT UNIQUE, created INTEGER NOT NULL,
  avatar_sha1 TEXT, prefs_json TEXT NOT NULL DEFAULT '{}');

CREATE TABLE IF NOT EXISTS user_avatar (
  username TEXT PRIMARY KEY REFERENCES "user"(username) ON DELETE CASCADE,
  mime TEXT NOT NULL, bytes INTEGER NOT NULL, sha1 TEXT NOT NULL, data BLOB NOT NULL,
  updated INTEGER NOT NULL);

CREATE TABLE IF NOT EXISTS settings (
  k TEXT PRIMARY KEY, v TEXT NOT NULL, updated INTEGER NOT NULL,
  updated_by TEXT NOT NULL DEFAULT '');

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
    _upgrade_v2_track_unique(conn)
    with conn:
        _upgrade_v1_user_table(conn)
        conn.executescript(SCHEMA)
        _upgrade_v3_loudness(conn)
        _upgrade_v4_profile(conn)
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
        conn.execute("UPDATE meta SET v=? WHERE k='schema_version' AND CAST(v AS INTEGER) < ?",
                     (str(SCHEMA_VERSION), SCHEMA_VERSION))
        now = int(time.time())
        for k, spec in SETTINGS_SCHEMA.items():
            default = [os.path.normpath(music_dir)] if k == "library.paths" else spec["default"]
            conn.execute("INSERT OR IGNORE INTO settings(k, v, updated, updated_by) VALUES (?, ?, ?, '')",
                         (k, json.dumps(default), now))
    return conn


LOUDNESS_COLUMNS = (("loudness_lufs", "REAL"), ("true_peak_dbfs", "REAL"), ("loudness_range", "REAL"),
                    ("loudness_at", "INTEGER"), ("loudness_error", "TEXT"), ("rg_track_gain_c", "REAL"),
                    ("rg_track_peak_c", "REAL"), ("rg_album_gain_c", "REAL"), ("rg_album_peak_c", "REAL"))


def _upgrade_v3_loudness(conn):
    """schema v4: the loudness measurement columns on track_analysis (additive)."""
    have = {r[1] for r in conn.execute("PRAGMA table_info(track_analysis)")}
    for col, typ in LOUDNESS_COLUMNS:
        if col not in have:
            conn.execute(f"ALTER TABLE track_analysis ADD COLUMN {col} {typ}")


PROFILE_COLUMNS = (("avatar_sha1", "TEXT"), ("prefs_json", "TEXT NOT NULL DEFAULT '{}'"))


def _upgrade_v4_profile(conn):
    """schema v5: per-user profile (avatar_sha1, prefs_json) on "user" (additive). The
    user_avatar table itself comes from SCHEMA (CREATE TABLE IF NOT EXISTS)."""
    have = {r[1] for r in conn.execute('PRAGMA table_info("user")')}
    for col, typ in PROFILE_COLUMNS:
        if col not in have:
            conn.execute(f'ALTER TABLE "user" ADD COLUMN {col} {typ}')


def _upgrade_v2_track_unique(conn):
    """schema v3: track.path is unique per library root (folder_id, path), not globally,
    so several library.paths can hold the same relative path. Rebuild the table once."""
    row = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='track'").fetchone()
    if not row or "path TEXT NOT NULL UNIQUE" not in row[0]:
        return
    conn.execute("PRAGMA foreign_keys=OFF")
    conn.execute("PRAGMA legacy_alter_table=ON")
    for (idx,) in conn.execute("SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='track' "
                               "AND sql IS NOT NULL").fetchall():
        conn.execute(f'DROP INDEX "{idx}"')
    conn.execute("ALTER TABLE track RENAME TO track_v2")
    conn.executescript(SCHEMA)
    conn.execute("INSERT INTO track SELECT * FROM track_v2")
    conn.execute("DROP TABLE track_v2")
    conn.execute("PRAGMA legacy_alter_table=OFF")
    conn.execute("PRAGMA foreign_keys=ON")


def _upgrade_v1_user_table(conn):
    """schema v1 kept a clear-text `password` column on a single-user table. Rename it so
    SCHEMA recreates the v2 table; the rows are re-encrypted by load_password_key()."""
    cols = [r[1] for r in conn.execute('PRAGMA table_info("user")')]
    if "password" in cols and "password_enc" not in cols:
        # Keep other tables' REFERENCES "user" pointing at the (new) "user" table: SQLite
        # rewrites them on RENAME unless foreign_keys is OFF and legacy_alter_table is ON.
        conn.execute("PRAGMA foreign_keys=OFF")
        conn.execute("PRAGMA legacy_alter_table=ON")
        conn.execute('ALTER TABLE "user" RENAME TO user_v1')
        conn.execute("PRAGMA legacy_alter_table=OFF")
        conn.execute("PRAGMA foreign_keys=ON")


# ---------------------------------------------------------------------------
# Password encryption — SPEC §6.4
# ---------------------------------------------------------------------------
_KEY_CHECK_MSG = b"neon-core password key check"


class PasswordKey:
    """The derived AES-256 key plus open/seal helpers and a small plaintext cache."""

    def __init__(self, passphrase, source):
        self.key = aes_gcm.derive_key(passphrase)
        self.source = source
        self.check = hmac.new(self.key, _KEY_CHECK_MSG, hashlib.sha256).hexdigest()
        self._cache = {}
        self._lock = threading.Lock()

    def seal(self, plaintext):
        return aes_gcm.encrypt_password(self.key, plaintext)

    def open(self, password_enc):
        with self._lock:
            hit = self._cache.get(password_enc)
        if hit is not None:
            return hit
        pw = aes_gcm.decrypt_password(self.key, password_enc)
        with self._lock:
            if len(self._cache) > 1024:
                self._cache.clear()
            self._cache[password_enc] = pw
        return pw


def load_password_key(data_dir, conn=None, create=True):
    """NEON_CORE_PASSWORD_KEY, else <data_dir>/password.key (created once, mode 0600).
    With `conn`: verify against meta.password_key_check (set it on first use) and refuse
    a changed key, because a changed key locks every user out (SPEC §6.4)."""
    env = os.environ.get("NEON_CORE_PASSWORD_KEY", "")
    if env:
        if env == aes_gcm.NAVIDROME_DEFAULT_KEY:
            raise SystemExit("NEON_CORE_PASSWORD_KEY must not be Navidrome's public default key")
        pk = PasswordKey(env, "env NEON_CORE_PASSWORD_KEY")
    else:
        path = os.path.join(data_dir, "password.key")
        if not os.path.exists(path):
            if not create:
                return None
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            with os.fdopen(fd, "w") as f:
                f.write(secrets.token_hex(32) + "\n")
        with open(path) as f:
            pk = PasswordKey(f.read().strip(), path)
    if conn is not None:
        with conn:
            row = conn.execute("SELECT v FROM meta WHERE k='password_key_check'").fetchone()
            if row is None:
                conn.execute("INSERT INTO meta(k, v) VALUES ('password_key_check', ?)", (pk.check,))
            elif not hmac.compare_digest(row[0], pk.check):
                raise SystemExit(
                    "NEON_CORE_PASSWORD_KEY does not match the key this database was created with "
                    "(meta.password_key_check). Starting would lock every user out; restore the "
                    "original key or re-key offline (SPEC §6.4).")
            # finish a v1 -> v2 upgrade: encrypt the old clear-text password
            if conn.execute("SELECT 1 FROM sqlite_master WHERE name='user_v1'").fetchone():
                for r in conn.execute("SELECT * FROM user_v1").fetchall():
                    conn.execute('INSERT OR IGNORE INTO "user"(id, username, password_enc, email, '
                                 'is_admin, created) VALUES (?, ?, ?, ?, ?, ?)',
                                 (r["id"], r["username"], pk.seal(r["password"]), r["email"],
                                  r["is_admin"], r["created"]))
                conn.execute("DROP TABLE user_v1")
    return pk


# ---------------------------------------------------------------------------
# Password reset — SPEC §6.9
# ---------------------------------------------------------------------------
_PW_CLASSES = ("ABCDEFGHJKLMNPQRSTUVWXYZ", "abcdefghijkmnopqrstuvwxyz", "23456789", "#%+=@*-_")


def generate_password(length=20):
    """A random password from a mixed alphabet (secrets), with every class present.
    Look-alike characters (0/O, 1/l/I) are left out because it is read off a console."""
    if length < 16:
        raise ValueError("generated passwords are at least 16 characters")
    alphabet = "".join(_PW_CLASSES)
    while True:
        pw = "".join(secrets.choice(alphabet) for _ in range(length))
        if all(any(c in cls for c in pw) for cls in _PW_CLASSES):
            return pw


def print_reset_block(username, password, stream=None):
    """The ONE place a reset password is shown: stdout (docker logs), flushed."""
    bar = "=" * 64
    text = (f"{bar}\n  PASSWORD RESET — user: {username}\n  New password:  {password}\n"
            f"  Shown ONCE. Change it after signing in.\n{bar}\n")
    out = stream or sys.stdout
    out.write(text)
    out.flush()
    return text


def reset_password(conn, pwkey, username=None):
    """Set a fresh random password for `username` (default: the first admin by id).
    Returns (username, password). Stores it only encrypted, the same PasswordKey.seal path
    the migration uses. Raises LookupError when there is no such user."""
    with conn:
        if username:
            row = conn.execute('SELECT id, username FROM "user" WHERE username = ?', (username,)).fetchone()
        else:
            row = conn.execute('SELECT id, username FROM "user" WHERE is_admin = 1 ORDER BY id LIMIT 1'
                               ).fetchone()
        if row is None:
            raise LookupError(f"no user {username!r}" if username else "no admin user exists")
        pw = generate_password()
        conn.execute('UPDATE "user" SET password_enc = ? WHERE id = ?', (pwkey.seal(pw), row[0]))
    clear_throttle(row[1])   # a locked-out user must be able to sign in right away
    return row[1], pw


# ---------------------------------------------------------------------------
# Settings — SPEC §2.16 / §6.7
# ---------------------------------------------------------------------------
_DURATION_RE = __import__("re").compile(r"^(\d+[smhd])+$")

# The neontune web client as served by its nginx (cyberpunk.conf, host port 8082). An admin can
# change or clear it in the settings page; "" hides the link.
DEFAULT_CLIENT_URL = "http://172.16.16.246:8082/"

SETTINGS_SCHEMA = {
    "scan.schedule": {"type": "duration", "default": "1h"},
    "scan.watch": {"type": "bool", "default": False},
    "transcoding.enabled": {"type": "bool", "default": True},
    "transcoding.default_downsampling_format": {"type": "enum", "default": "opus",
                                                "allowed": ["opus", "mp3", "aac"]},
    "transcoding.bitrates": {"type": "bitrates",
                             "default": {"mp3": 192, "opus": 128, "aac": 256, "flac": 0},
                             "min": 32, "max": 512},
    "transcoding.max_concurrent": {"type": "int", "default": 0, "min": 0, "max": 64},
    "replaygain.enabled": {"type": "bool", "default": True},
    "downloads.enabled": {"type": "bool", "default": True},
    # library and scanner (SPEC §2.16, §3)
    "library.paths": {"type": "paths", "default": ["/music"]},
    "library.follow_symlinks": {"type": "bool", "default": False},
    "library.ignore_dot_folders": {"type": "bool", "default": True},
    "scanner.workers": {"type": "int", "default": 4, "min": 1, "max": 16},
    "album.pid": {"type": "enum", "default": "legacy", "allowed": ["legacy", "0.65"]},
    "analysis.peaks_enabled": {"type": "bool", "default": True},
    "analysis.loudness_enabled": {"type": "bool", "default": True},
    "replaygain.source": {"type": "enum", "default": "computed", "allowed": ["computed", "tags"]},
    "api.subsonic_enabled": {"type": "bool", "default": True},
    "ui.client_url": {"type": "url", "default": DEFAULT_CLIENT_URL},
    "scan.watch_interval": {"type": "int", "default": 60, "min": 10, "max": 3600},
    "library.browse_root": {"type": "abspath", "default": "/"},
}
# Changing these re-keys or re-roots the library: the change schedules a scan.
RESCAN_ON_CHANGE = {"library.paths": False, "library.follow_symlinks": False,
                    "library.ignore_dot_folders": False, "album.pid": True,
                    "analysis.loudness_enabled": False}   # True = full scan


def validate_setting(key, value):
    """Return the normalised value or raise ValueError with a human message."""
    spec = SETTINGS_SCHEMA.get(key)
    if spec is None:
        raise ValueError(f"unknown setting {key!r}")
    t = spec["type"]
    if t == "bool":
        if not isinstance(value, bool):
            raise ValueError(f"{key} must be true or false")
        return value
    if t == "int":
        if not isinstance(value, int) or isinstance(value, bool) or \
                not spec["min"] <= value <= spec["max"]:
            raise ValueError(f"{key} must be an integer in {spec['min']}..{spec['max']}")
        return value
    if t == "enum":
        if value not in spec["allowed"]:
            raise ValueError(f"{key} must be one of {spec['allowed']}")
        return value
    if t == "duration":
        if not isinstance(value, str) or (value and not _DURATION_RE.match(value)):
            raise ValueError(f'{key} must be "" (off) or a duration such as "30m", "1h", "24h"')
        return value
    if t == "bitrates":
        if not isinstance(value, dict):
            raise ValueError(f"{key} must be an object {{format: kbps}}")
        out = dict(spec["default"])
        for fmt, br in value.items():
            if fmt not in out:
                raise ValueError(f"{key}: unknown format {fmt!r}")
            if not isinstance(br, int) or isinstance(br, bool):
                raise ValueError(f"{key}.{fmt} must be an integer")
            if fmt == "flac":
                if br != 0:
                    raise ValueError(f"{key}.flac must be 0 (lossless)")
            elif not spec["min"] <= br <= spec["max"]:
                raise ValueError(f"{key}.{fmt} must be in {spec['min']}..{spec['max']} kbps")
            out[fmt] = br
        return out
    if t == "url":
        if not isinstance(value, str):
            raise ValueError(f"{key} must be a string")
        value = value.strip()
        if value == "":
            return ""
        u = urlsplit(value)
        if u.scheme not in ("http", "https") or not u.netloc or any(c in value for c in "\x00\r\n<>\"'` "):
            raise ValueError(f'{key} must be "" or an http(s) URL such as "http://host:8082/"')
        return value
    if t == "abspath":
        if not isinstance(value, str) or not os.path.isabs(value) or "\x00" in value:
            raise ValueError(f"{key} must be an absolute path")
        if not os.path.isdir(value):
            raise ValueError(f"{key}: {value!r} is not an existing directory")
        return os.path.normpath(value)
    if t == "paths":
        return scanner.validate_library_paths(value)
    raise ValueError(f"{key}: unsupported type")


# ---------------------------------------------------------------------------
# Extensions — SPEC §4.7. sonicSimilarity is not advertised: it is not built yet,
# and an advertised extension with a stub endpoint breaks clients.
# ---------------------------------------------------------------------------
EXTENSIONS = [
    ("transcodeOffset", [1]),
    ("formPost", [1]),
    ("songLyrics", [1, 2]),
    ("indexBasedQueue", [1]),
    # ("transcoding", [1]) — NOT advertised while getTranscodeDecision/getTranscodeStream are 501
    # (SPEC §5.2a): a client that sees it calls getTranscodeDecision before playing and fails.
    ("playbackReport", [1]),
    ("topSongsByArtistId", [1]),
    ("apiKeyAuthentication", [1]),
]

# Tier C (SPEC §4.6): fixed HTTP status, empty body, credentials not checked.
TIER_C = {}
for _n in ("getPodcasts", "getNewestPodcasts", "refreshPodcasts", "createPodcastChannel",
           "deletePodcastChannel", "deletePodcastEpisode", "downloadPodcastEpisode",
           "createUser", "updateUser", "deleteUser"):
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
    "getAvatar", "getArtistInfo", "getAlbumInfo", "getSimilarSongs",
    "getSimilarSongs2", "getBookmarks", "createBookmark", "deleteBookmark",
    "getInternetRadioStations", "createInternetRadioStation", "updateInternetRadioStation",
    "deleteInternetRadioStation", "getUsers",
} - library.IMPLEMENTED - {"getAvatar"}   # library.py's layer and getAvatar are live; the rest stays 501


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


def clear_throttle(username):
    """Drop every failed-login entry for `username` (all client IPs), so a new password works at once."""
    with _fail_lock:
        for k in [k for k in _fails if k[1] == "u:" + username]:
            del _fails[k]


# ---------------------------------------------------------------------------
# Per-user profile: preferences and avatar (SPEC §2.12, §6.7)
# ---------------------------------------------------------------------------
# key: (type, default). max_bitrate is kbps, 0 = original (no ceiling).
PREFS_SCHEMA = {"max_bitrate": (int, 0), "replaygain": (bool, True), "private_listening": (bool, False)}
MAX_BITRATE_PREF = 3000
AVATAR_MIMES = ("image/png", "image/jpeg", "image/webp", "image/gif")
AVATAR_MAX_BYTES = 5 * 1024 * 1024
AVATAR_MAX_BODY = 8 * 1024 * 1024      # base64 of 5 MB is ~6.7 MB, plus the JSON around it
EMAIL_MAX = 254
NAME_MAX = 128


def prefs_defaults():
    return {k: d for k, (_, d) in PREFS_SCHEMA.items()}


def parse_prefs(prefs_json):
    """Stored prefs merged over the defaults. Unknown or mistyped stored keys are ignored."""
    out = prefs_defaults()
    try:
        stored = json.loads(prefs_json or "{}")
    except ValueError:
        stored = {}
    if isinstance(stored, dict):
        for k, v in stored.items():
            try:
                out[k] = validate_pref(k, v)
            except ValueError:
                pass
    return out


def validate_pref(key, value):
    if key not in PREFS_SCHEMA:
        raise ValueError(f"unknown preference {key!r} (allowed: {', '.join(PREFS_SCHEMA)})")
    typ = PREFS_SCHEMA[key][0]
    if typ is bool:
        if not isinstance(value, bool):
            raise ValueError(f"preference {key} must be true or false")
        return value
    if not isinstance(value, int) or isinstance(value, bool) or not 0 <= value <= MAX_BITRATE_PREF:
        raise ValueError(f"preference {key} must be an integer in 0..{MAX_BITRATE_PREF} (0 = original)")
    return value


def sniff_image(data):
    """The image type from the magic bytes, or None."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def decode_avatar(body):
    """Validate a {mime, data(base64)} avatar upload. Returns (mime, bytes) or raises ApiError(0)."""
    import base64
    import binascii
    if not isinstance(body, dict):
        raise ApiError(0, 'body must be {"mime": "image/png|jpeg|webp|gif", "data": "<base64>"}')
    mime = body.get("mime")
    data = body.get("data")
    if mime not in AVATAR_MIMES:
        raise ApiError(0, f"unsupported image type {mime!r}: use one of {', '.join(AVATAR_MIMES)}")
    if not isinstance(data, str) or not data:
        raise ApiError(0, "data must be the image as a base64 string")
    if "," in data[:100] and data.startswith("data:"):   # tolerate a data: URL
        data = data.split(",", 1)[1]
    if len(data) > (AVATAR_MAX_BYTES * 4) // 3 + 8:
        raise ApiError(0, "image is larger than 5 MB: choose a smaller picture")
    try:
        raw = base64.b64decode(data, validate=True)
    except (binascii.Error, ValueError):
        raise ApiError(0, "data is not valid base64")
    if len(raw) > AVATAR_MAX_BYTES:
        raise ApiError(0, "image is larger than 5 MB: choose a smaller picture")
    if not raw:
        raise ApiError(0, "image is empty")
    if sniff_image(raw) != mime:
        raise ApiError(0, f"the file is not a valid {mime} image")
    return mime, raw


def validate_new_password(pw):
    if not isinstance(pw, str) or not pw.strip():
        raise ApiError(0, "password must not be blank")
    if len(pw) < MIN_PASSWORD_LEN:
        raise ApiError(0, f"password must be at least {MIN_PASSWORD_LEN} characters")
    return pw



class App(LibraryMixin):
    def __init__(self, music_dir, data_dir, port):
        self.music_dir, self.data_dir, self.port = music_dir, data_dir, port
        self.db_path = os.path.join(data_dir, "neon-core.db")
        self.db = init_db(self.db_path, music_dir)
        self.db_lock = threading.Lock()
        self.pwkey = load_password_key(data_dir, self.db)
        log.info("password key: %s", self.pwkey.source)
        self._bootstrap_user()
        self.scanner = scanner.Scanner(self.db_path)

    def start_background(self, scan_on_start=True):
        """Startup quick scan (SPEC §3.2) and the scan.schedule timer."""
        if scan_on_start:
            self.scanner.request(full=False, reason="startup")
        threading.Thread(target=self._schedule_loop, name="neon-core-schedule", daemon=True).start()
        self.watcher = scanner.DirWatcher(self.db_path, self.scanner)
        threading.Thread(target=self.watcher.loop, name="neon-core-watch", daemon=True).start()

    @staticmethod
    def _seconds(dur):
        total = 0
        for n, unit in __import__("re").findall(r"(\d+)([smhd])", dur or ""):
            total += int(n) * {"s": 1, "m": 60, "h": 3600, "d": 86400}[unit]
        return total

    def _schedule_loop(self):
        last = time.monotonic()
        while True:
            time.sleep(30)
            with self.db_lock:
                r = self.db.execute("SELECT v FROM settings WHERE k='scan.schedule'").fetchone()
            every = self._seconds(json.loads(r[0]) if r else "")
            if every and time.monotonic() - last >= every:
                last = time.monotonic()
                if not self.scanner.busy():
                    self.scanner.request(full=False, reason="schedule")

    def _bootstrap_user(self):
        with self.db_lock, self.db:
            if self.db.execute('SELECT 1 FROM "user" LIMIT 1').fetchone():
                return
            pw = os.environ.get("NEONCORE_PASSWORD", "")
            if not pw:
                log.warning("no user in neon-core.db: open http://<host>:<port>/ to onboard "
                            "(create the first admin), or run migrate_navidrome.py")
                return
            name = os.environ.get("NEONCORE_USERNAME", "admin")
            self.db.execute('INSERT INTO "user"(username, password_enc, is_admin, created) '
                            'VALUES (?, ?, 1, ?)', (name, self.pwkey.seal(pw), int(time.time())))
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
        plain = None
        if row is not None and row["password_enc"]:
            try:
                plain = self.pwkey.open(row["password_enc"])
            except ValueError:
                log.error("password of user %r does not decrypt with the configured key", u)
        if row is not None:
            if t is not None:
                if plain is not None:
                    want = hashlib.md5((plain + s).encode()).hexdigest()
                    ok = hmac.compare_digest(want, t.lower())
            else:
                if pw.startswith("enc:"):
                    try:
                        pw = bytes.fromhex(pw[4:]).decode("utf-8")
                    except ValueError:
                        pw = None
                if pw is not None:
                    ok = plain is not None and self.password_matches(row, pw, plain)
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

    def password_matches(self, row, candidate, plain=None):
        """The login path's key check: open password_enc with the configured key and compare in
        constant time. Used by authenticate() and by the change-password verification."""
        if plain is None:
            if not row["password_enc"]:
                return False
            try:
                plain = self.pwkey.open(row["password_enc"])
            except ValueError:
                log.error("password of user %r does not decrypt with the configured key", row["username"])
                return False
        return hmac.compare_digest(plain.encode(), candidate.encode())

    # --- profile, preferences, avatar (SPEC §2.12, §6.7) ----------------
    def _user_row(self, username):
        with self.db_lock:
            return self.db.execute('SELECT * FROM "user" WHERE username = ?', (username,)).fetchone()

    def user_prefs(self, row):
        return parse_prefs(row["prefs_json"] if "prefs_json" in row.keys() else "{}")

    def user_prefs_by_id(self, user_id):
        with self.db_lock:
            r = self.db.execute('SELECT prefs_json FROM "user" WHERE id = ?', (user_id,)).fetchone()
        return parse_prefs(r[0] if r else "{}")

    def profile_doc(self, username):
        from urllib.parse import quote
        r = self._user_row(username)
        if r is None:
            raise ApiError(70, "User not found")
        url = (f"/api/avatar/{quote(r['username'], safe='')}?v={r['avatar_sha1'][:8]}"
               if r["avatar_sha1"] else "")
        return {"username": r["username"], "name": r["name"], "email": r["email"],
                "isAdmin": bool(r["is_admin"]), "hasAvatar": bool(r["avatar_sha1"]),
                "avatarUrl": url, "prefs": self.user_prefs(r)}

    def put_profile(self, user, body):
        """Partial update of name / email / prefs. Validates everything first (all or nothing)."""
        if not isinstance(body, dict) or not body:
            raise ApiError(0, 'body must be a JSON object with any of "name", "email", "prefs"')
        unknown = set(body) - {"name", "email", "prefs"}
        if unknown:
            raise ApiError(0, f"unknown profile field(s): {', '.join(sorted(unknown))}")
        sets = {}
        if "name" in body:
            name = body["name"]
            if not isinstance(name, str) or len(name.strip()) > NAME_MAX or any(ord(c) < 32 for c in name):
                raise ApiError(0, f"name must be text of at most {NAME_MAX} printable characters")
            sets["name"] = name.strip()
        if "email" in body:
            email = body["email"]
            if not isinstance(email, str):
                raise ApiError(0, "email must be a string")
            email = email.strip()
            if email and ("@" not in email or len(email) > EMAIL_MAX or any(ord(c) < 33 for c in email)):
                raise ApiError(0, f'email must contain "@" and be at most {EMAIL_MAX} characters, or be ""')
            sets["email"] = email
        if "prefs" in body:
            if not isinstance(body["prefs"], dict):
                raise ApiError(0, "prefs must be an object")
            prefs = self.user_prefs(self._user_row(user["username"]))
            for k, v in body["prefs"].items():
                try:
                    prefs[k] = validate_pref(k, v)
                except ValueError as e:
                    raise ApiError(0, str(e))
            sets["prefs_json"] = json.dumps(prefs, sort_keys=True)
        with self.db_lock, self.db:
            for col, val in sets.items():   # col is from the fixed set above
                self.db.execute(f'UPDATE "user" SET {col} = ? WHERE id = ?', (val, user["id"]))
        log.info("profile of %s updated: %s", user["username"], sorted(sets))
        return self.profile_doc(user["username"])

    def set_password(self, username, new_password, by):
        """Seal and store a new password for `username`, then clear that user's throttle."""
        validate_new_password(new_password)
        sealed = self.pwkey.seal(new_password)
        with self.db_lock, self.db:
            n = self.db.execute('UPDATE "user" SET password_enc = ? WHERE username = ?',
                                (sealed, username)).rowcount
        if not n:
            raise ApiError(70, "User not found")
        clear_throttle(username)
        log.info("password of %s changed by %s", username, by)

    def change_own_password(self, user, body, ip):
        if not isinstance(body, dict):
            raise ApiError(0, 'body must be {"currentPassword": "...", "newPassword": "..."}')
        cur, new = body.get("currentPassword"), body.get("newPassword")
        if not isinstance(cur, str) or not cur:
            raise ApiError(0, "currentPassword is required")
        validate_new_password(new)
        row = self._user_row(user["username"])
        if row is None or not self.password_matches(row, cur):
            _record_fail((ip, "u:" + user["username"]))   # same throttle as a failed login
            raise ApiError(0, "current password is incorrect")
        self.set_password(user["username"], new, user["username"])
        return {"ok": True}

    def set_avatar(self, user, body):
        mime, raw = decode_avatar(body)
        sha = hashlib.sha1(raw).hexdigest()
        with self.db_lock, self.db:
            self.db.execute("INSERT INTO user_avatar(username, mime, bytes, sha1, data, updated) "
                            "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(username) DO UPDATE SET mime = excluded.mime, "
                            "bytes = excluded.bytes, sha1 = excluded.sha1, data = excluded.data, "
                            "updated = excluded.updated",
                            (user["username"], mime, len(raw), sha, raw, int(time.time())))
            self.db.execute('UPDATE "user" SET avatar_sha1 = ? WHERE id = ?', (sha, user["id"]))
        log.info("avatar of %s set (%s, %d bytes)", user["username"], mime, len(raw))
        return self.profile_doc(user["username"])

    def delete_avatar(self, user):
        with self.db_lock, self.db:
            self.db.execute("DELETE FROM user_avatar WHERE username = ?", (user["username"],))
            self.db.execute('UPDATE "user" SET avatar_sha1 = NULL WHERE id = ?', (user["id"],))
        return self.profile_doc(user["username"])

    def avatar(self, username):
        """(mime, sha1, data) or None."""
        with self.db_lock:
            r = self.db.execute("SELECT mime, sha1, data FROM user_avatar WHERE username = ?",
                                (username,)).fetchone()
        return (r[0], r[1], bytes(r[2])) if r else None

    def ep_changePassword(self, p, user):
        """Subsonic changePassword: your own password, or anyone's as an admin."""
        target = p.get("username") or ""
        pw = p.get("password")
        if not target:
            raise ApiError(10, "Required parameter is missing: username")
        if pw is None:
            raise ApiError(10, "Required parameter is missing: password")
        if pw.startswith("enc:"):
            try:
                pw = bytes.fromhex(pw[4:]).decode("utf-8")
            except ValueError:
                raise ApiError(0, "password: invalid enc: hex value")
        if target != user["username"] and not user["is_admin"]:
            raise ApiError(50, "User not authorized: you can only change your own password")
        self.set_password(target, pw, user["username"])
        return {}

    def bin_getAvatar(self, p, user, h):
        """Subsonic getAvatar: the stored image; the placeholder PNG when the user has none."""
        target = p.get("username") or user["username"]
        if target != user["username"] and not user["is_admin"]:
            raise ApiError(50, "User not authorized")
        if target != user["username"] and self._user_row(target) is None:
            raise ApiError(70, "User not found")
        av = self.avatar(target)
        if av is None:
            return send_binary(h, 200, "image/png", library.PLACEHOLDER_PNG, {"Cache-Control": "no-store"})
        return send_avatar(h, av)

    # --- endpoints -------------------------------------------------------
    def scan_status(self):
        """SPEC §4.3 getScanStatus: live progress while scanning, the last run otherwise."""
        live = self.scanner.snapshot()
        with self.db_lock:
            count = self.db.execute("SELECT count(*) FROM track WHERE missing=0").fetchone()[0]
            started = self.meta("last_scan_started")
            finished = self.meta("last_scan_finished")
            stype = self.meta("last_scan_type") or "quick"
            err = self.meta("last_scan_error")
            reason = self.meta("last_scan_reason")
            folders = self.db.execute("SELECT count(*) FROM music_folder").fetchone()[0]
        if live["scanning"]:
            st = {"scanning": True, "count": live["count"], "folderCount": live["folderCount"],
                  "scanType": live["scanType"], "elapsedTime": live.get("elapsedTime", 0)}
            reason = live.get("reason") or reason
        else:
            st = {"scanning": False, "count": count,
                  "folderCount": (self.scanner.last_result or {}).get("folders") or folders,
                  "scanType": stype}
            if finished:
                st["lastScan"] = iso(int(finished))
                if started:
                    st["elapsedTime"] = max(0, int(finished) - int(started)) * 1_000_000_000
            if err:
                st["error"] = err
        # Neon-Core extras (clients ignore unknown fields)
        st["scanQueued"] = bool(live.get("queued"))
        if reason:
            st["scanReason"] = reason
        st["waveformPending"] = live.get("analysisPending", 0)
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
        return self.start_scan(str(p.get("fullScan", "false")).lower() == "true")

    def start_scan(self, full, reason="startScan"):
        """Start (or queue) a background scan and return the status immediately
        (SPEC §3.2: a startScan during a scan returns the current status)."""
        self.scanner.request(full=full, reason=reason)
        return self.scan_status()

    def ep_getWaveform(self, p, user):
        """SPEC §9.1: peaks from the scanner's peaks pass, any authenticated user."""
        tid = p.get("id")
        if not tid:
            raise ApiError(10, "Required parameter is missing: id")
        with self.db_lock:
            r = self.db.execute("SELECT t.id, t.duration, t.missing, a.peaks, a.buckets, a.fp_duration, "
                                "a.analyzed_mtime_ns FROM track t LEFT JOIN track_analysis a "
                                "ON a.track_id = t.id WHERE t.id = ?", (tid,)).fetchone()
        if r is None or r["missing"]:
            raise ApiError(70, "Song not found")
        if not r["peaks"]:
            raise ApiError(70, "not indexed")
        return {"waveform": {"id": r["id"], "buckets": r["buckets"],
                             "duration": r["fp_duration"] or r["duration"],
                             "peaks": __import__("base64").b64encode(r["peaks"]).decode("ascii")},
                "__headers__": {"Cache-Control": "private, max-age=604800",
                                "ETag": f'"{r["id"]}-{r["analyzed_mtime_ns"]}"'}}


    # --- admin JSON API (SPEC §6.7) ------------------------------------
    def settings_doc(self):
        with self.db_lock:
            rows = self.db.execute("SELECT k, v FROM settings").fetchall()
            users = self.db.execute('SELECT username, name, is_admin FROM "user" '
                                    'ORDER BY username COLLATE NOCASE').fetchall()
        vals = {r["k"]: json.loads(r["v"]) for r in rows if r["k"] in SETTINGS_SCHEMA}
        return {"settings": vals,
                "schema": {k: {kk: vv for kk, vv in v.items()} for k, v in SETTINGS_SCHEMA.items()},
                "users": [{"username": u["username"], "name": u["name"],
                           "isAdmin": bool(u["is_admin"])} for u in users],
                "rescanOnChange": {k: ("full" if v else "quick") for k, v in RESCAN_ON_CHANGE.items()},
                "scan": self.scan_status()["scanStatus"]}

    def put_settings(self, body, admin):
        if not isinstance(body, dict) or not body:
            raise ApiError(0, "body must be a non-empty JSON object {key: value}")
        clean = {}
        for k, v in body.items():
            try:
                clean[k] = validate_setting(k, v)
            except ValueError as e:
                raise ApiError(0, str(e))
        now = int(time.time())
        with self.db_lock:
            before = {r["k"]: json.loads(r["v"]) for r in self.db.execute("SELECT k, v FROM settings")}
        changed = [k for k in clean if before.get(k) != clean[k]]
        with self.db_lock, self.db:
            for k, v in clean.items():
                self.db.execute("INSERT INTO settings(k, v, updated, updated_by) VALUES (?, ?, ?, ?) "
                                "ON CONFLICT(k) DO UPDATE SET v=excluded.v, updated=excluded.updated, "
                                "updated_by=excluded.updated_by",
                                (k, json.dumps(v), now, admin["username"]))
        log.info("settings changed by %s: %s", admin["username"], sorted(clean))
        # Re-rooting or re-keying the library schedules a scan (SPEC §2.16): tracks of a removed
        # root are marked missing by that scan, an added root is walked, and a re-added root's
        # tracks (missing=1) are re-read regardless of (size, mtime). Visible in getScanStatus
        # as scanning/scanQueued with scanReason "settings: <keys>".
        rescan = [k for k in changed if k in RESCAN_ON_CHANGE]
        if rescan:
            self.scanner.request(full=any(RESCAN_ON_CHANGE[k] for k in rescan),
                                 reason="settings: " + ", ".join(sorted(rescan)))
        return self.settings_doc()

    @staticmethod
    def _user_json(r):
        return {"username": r["username"], "name": r["name"], "email": r["email"],
                "isAdmin": bool(r["is_admin"]), "hasPassword": bool(r["password_enc"]),
                "created": iso(r["created"])}

    def list_users(self):
        with self.db_lock:
            rows = self.db.execute('SELECT * FROM "user" ORDER BY username COLLATE NOCASE').fetchall()
        return {"users": [self._user_json(r) for r in rows]}

    def set_admin(self, username, body, admin):
        if not isinstance(body, dict) or not isinstance(body.get("isAdmin"), bool):
            raise ApiError(0, 'body must be {"isAdmin": true|false}')
        flag = 1 if body["isAdmin"] else 0
        with self.db_lock, self.db:
            row = self.db.execute('SELECT * FROM "user" WHERE username=?', (username,)).fetchone()
            if row is None:
                raise ApiError(70, "User not found")
            if not flag and row["is_admin"]:
                others = self.db.execute('SELECT count(*) FROM "user" WHERE is_admin=1 AND id<>?',
                                         (row["id"],)).fetchone()[0]
                if others == 0:
                    raise ApiError(0, "refusing to remove the last admin")
            self.db.execute('UPDATE "user" SET is_admin=? WHERE id=?', (flag, row["id"]))
            row = self.db.execute('SELECT * FROM "user" WHERE id=?', (row["id"],)).fetchone()
        log.info("admin flag of %s set to %s by %s", username, bool(flag), admin["username"])
        return {"user": self._user_json(row)}


    # --- onboarding, public state, browser, reset (SPEC §6.8, §6.9) ----
    def user_count(self):
        with self.db_lock:
            return self.db.execute('SELECT count(*) FROM "user"').fetchone()[0]

    def public_state(self):
        """What the UI needs before sign-in. No secrets: name, version, onboarding flag,
        library paths and the present-track count (the status page)."""
        with self.db_lock:
            users = self.db.execute('SELECT count(*) FROM "user"').fetchone()[0]
            tracks = self.db.execute("SELECT count(*) FROM track WHERE missing = 0").fetchone()[0]
            r = self.db.execute("SELECT v FROM settings WHERE k = 'library.paths'").fetchone()
            done = self.meta("onboarding_done")
        return {"server": "Neon-Core", "type": SERVER_TYPE, "version": SERVER_VERSION,
                "needsOnboarding": users == 0, "onboardingDone": bool(done),
                "libraryPaths": json.loads(r[0]) if r else [], "trackCount": tracks,
                "scanning": self.scanner.snapshot()["scanning"]}

    def onboard(self, body):
        """Create the first admin. The ONLY credential-less user creation: allowed while the user
        table is empty, re-checked inside the inserting transaction (BEGIN IMMEDIATE takes the
        write lock, so a concurrent onboarding, migration or CLI cannot slip in between)."""
        if not isinstance(body, dict):
            raise ApiError(0, "body must be a JSON object")
        username = str(body.get("username") or "").strip()
        password = body.get("password")
        if not username or len(username) > 64 or any(ord(c) < 32 for c in username):
            raise ApiError(0, "username must be 1-64 printable characters")
        if not isinstance(password, str) or not password.strip():
            raise ApiError(0, "password must not be blank")
        if len(password) < MIN_PASSWORD_LEN:
            raise ApiError(0, f"password must be at least {MIN_PASSWORD_LEN} characters")
        if "passwordConfirm" in body and body["passwordConfirm"] != password:
            raise ApiError(0, "password and confirmation do not match")
        sealed = self.pwkey.seal(password)
        with self.db_lock:
            if self.db.in_transaction:
                self.db.commit()
            self.db.execute("BEGIN IMMEDIATE")
            try:
                n = self.db.execute('SELECT count(*) FROM "user"').fetchone()[0]
                done = self.db.execute("SELECT v FROM meta WHERE k = 'onboarding_done'").fetchone()
                if n or (done and done[0]):
                    raise ApiError(50, "onboarding is closed: a user already exists")
                self.db.execute('INSERT INTO "user"(username, password_enc, is_admin, created) '
                                'VALUES (?, ?, 1, ?)', (username, sealed, int(time.time())))
                self.db.execute("INSERT OR REPLACE INTO meta(k, v) VALUES ('onboarding_done', ?)",
                                (str(int(time.time())),))
                self.db.commit()
            except BaseException:
                self.db.rollback()
                raise
        log.info("onboarding: first admin %r created", username)
        return {"ok": True, "username": username}

    def browse_root(self):
        with self.db_lock:
            r = self.db.execute("SELECT v FROM settings WHERE k = 'library.browse_root'").fetchone()
        return json.loads(r[0]) if r else "/"

    def setting(self, key):
        with self.db_lock:
            r = self.db.execute("SELECT v FROM settings WHERE k = ?", (key,)).fetchone()
        return json.loads(r[0]) if r else SETTINGS_SCHEMA[key]["default"]

    def replay_gain_for(self, track_id):
        """The `replayGain` object for one song, from the settings and the stored values (SPEC §8.2)."""
        with self.db_lock:
            t = self.db.execute("SELECT rg_track_gain, rg_track_peak, rg_album_gain, rg_album_peak "
                                "FROM track WHERE id = ?", (track_id,)).fetchone()
            a = self.db.execute("SELECT rg_track_gain_c, rg_track_peak_c, rg_album_gain_c, rg_album_peak_c "
                                "FROM track_analysis WHERE track_id = ?", (track_id,)).fetchone()
        if t is None:
            raise ApiError(70, "Song not found")
        return replay_gain_object(dict(t), dict(a) if a else None, source=self.setting("replaygain.source"),
                                  enabled=self.setting("replaygain.enabled"))


def replay_gain_object(tags, computed, source="computed", enabled=True):
    """SPEC §8.2/§8.5. Per pair (track, album): with source=computed and a computed gain present,
    serve the computed gain AND the computed (true) peak; otherwise the tag gain and tag peak.
    Gain and peak always come from the same source. NULL fields are omitted; disabled → {}."""
    if not enabled:
        return {}
    out = {}
    for kind in ("track", "album"):
        g, pk = tags.get(f"rg_{kind}_gain"), tags.get(f"rg_{kind}_peak")
        if source == "computed" and computed and computed.get(f"rg_{kind}_gain_c") is not None:
            g, pk = computed[f"rg_{kind}_gain_c"], computed.get(f"rg_{kind}_peak_c")
        if g is not None:
            out[f"{kind}Gain"] = g
        if pk is not None:
            out[f"{kind}Peak"] = pk
    return out


MIN_PASSWORD_LEN = 8
NO_AUTH = {"getOpenSubsonicExtensions"}

API_HTTP_STATUS = {10: 401, 40: 401, 43: 401, 44: 401, 50: 403, 70: 404, 0: 400}


_REDACT = __import__("re").compile(r"(?i)([?&](?:p|t|s|apiKey|password)=)[^&\s\"]*")


def _redact(line):
    """Never log credentials: p, t, s and apiKey query values are masked."""
    return _REDACT.sub(r"\1***", line)


_UI_CACHE = {}


def ui_html():
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "neon_ui.html")
    st = os.stat(path)
    if _UI_CACHE.get("mtime") != st.st_mtime_ns:
        with open(path, "rb") as f:
            _UI_CACHE.update(mtime=st.st_mtime_ns, data=f.read())
    return _UI_CACHE["data"]


def client_link_html(app):
    """The link to the music client (setting ui.client_url), rendered into the page by the server.
    Unset, or before onboarding: nothing at all (no dead link)."""
    url = app.setting("ui.client_url") if app.user_count() else ""
    if not url:
        return ""
    return (f'<div class="clientlink" id="clientLink"><a href={quoteattr(url)} rel="noopener noreferrer">'
            f'Open the music client &#8594;</a> <span class="hint">{escape(url)}</span></div>')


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
                        if not isinstance(v, (dict, list)) and v != "")   # empty → omitted (§4.1)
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


def send_binary(h, status, ctype, data, headers):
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


def send_avatar(h, av):
    mime, sha, data = av
    etag = f'"{sha}"'
    hdr = {"ETag": etag, "Cache-Control": "public, max-age=300", "X-Content-Type-Options": "nosniff"}
    inm = h.headers.get("If-None-Match")
    if inm and (inm.strip() == "*" or etag in [t.strip() for t in inm.split(",")]):
        return send_binary(h, 304, None, b"", hdr)
    return send_binary(h, 200, mime, data, hdr)


# Neon-Core's own binary endpoints (write their own response, like library.BINARY)
CORE_BINARY = {"getAvatar"}
# The /api/ routes any signed-in user may call; they act on that user only (SPEC §6.7)
SELF_SERVICE = {("GET", "/api/profile"), ("PUT", "/api/profile"), ("POST", "/api/profile/password"),
                ("POST", "/api/profile/avatar"), ("DELETE", "/api/profile/avatar")}
SELF_SERVICE_PATHS = {pth for _, pth in SELF_SERVICE}


class Handler(BaseHTTPRequestHandler):
    server_version = "neon-core/" + SERVER_VERSION
    protocol_version = "HTTP/1.1"
    app = None  # set in main()

    def log_message(self, fmt, *args):
        log.info("%s %s", self.address_string(), _redact(fmt % args))

    def _cors(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Expose-Headers",
                         "X-Content-Duration, X-Total-Count, Content-Range, Accept-Ranges")

    def _status_only(self, code):
        self.send_response(code)
        self._cors()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _send(self, body, p, headers=None):
        ctype, data = render(body, p.get("f", "xml"), p.get("callback"))
        self.send_response(200)
        self._cors()
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        if urlsplit(self.path).path.startswith("/api/"):
            self.send_header("Access-Control-Allow-Methods", "GET, PUT, POST, DELETE, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
        else:
            self.send_header("Access-Control-Allow-Methods", "GET, POST, HEAD, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "*")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_HEAD(self):
        self.do_GET()

    def do_POST(self):
        if urlsplit(self.path).path.startswith("/api/"):
            return self.do_api()
        self.do_GET()

    def do_PUT(self):
        if urlsplit(self.path).path.startswith("/api/"):
            return self.do_api()
        self._status_only(405)

    def do_DELETE(self):
        if urlsplit(self.path).path.startswith("/api/"):
            return self.do_api()
        self._status_only(405)

    def _drain(self, n, limit=32 * 1024 * 1024):
        """Read and discard an oversized body so the client sees the 413 instead of a reset
        (up to `limit`; beyond that the connection is closed)."""
        if n > limit:
            self.close_connection = True
            return
        while n > 0:
            chunk = self.rfile.read(min(n, 65536))
            if not chunk:
                break
            n -= len(chunk)

    def _json(self, status, obj):
        data = json.dumps(obj).encode()
        self.send_response(status)
        self._cors()
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_api(self):
        """Neon-Core's own admin JSON API (SPEC §6.7). Not Subsonic: no envelope."""
        url = urlsplit(self.path)
        path = url.path.rstrip("/")
        p = dict(parse_qsl(url.query, keep_blank_values=True))
        body = None
        n = int(self.headers.get("Content-Length") or 0)
        cap = AVATAR_MAX_BODY if path == "/api/profile/avatar" else 1024 * 1024
        if n > cap:
            self._drain(n)
            msg = ("image is larger than 5 MB: choose a smaller picture" if path == "/api/profile/avatar"
                   else "body too large")
            return self._json(413, {"error": {"code": 0, "message": msg}})
        raw = self.rfile.read(n) if n else b""
        try:
            if self.command in ("PUT", "POST") and raw:
                try:
                    body = json.loads(raw)
                except ValueError:
                    raise ApiError(0, "body is not valid JSON")
            m = self.command
            # public: needed before anyone can sign in (SPEC §6.8)
            if path == "/api/state" and m == "GET":
                return self._json(200, self.app.public_state())
            if path == "/api/onboarding" and m == "POST":
                return self._json(200, self.app.onboard(body))
            no_users = self.app.user_count() == 0
            if path == "/api/browse" and m == "GET" and no_users:
                return self._json(200, scanner.browse(self.app.browse_root(), p.get("path", "")))
            if not any(k in p for k in ("u", "apiKey")):
                raise ApiError(10, "Required parameter is missing: u (or apiKey)")
            user = self.app.authenticate(p, self.client_address[0])
            # self-service tier: any signed-in user, acting on their own account only
            if path in SELF_SERVICE_PATHS or path.startswith("/api/avatar/"):
                return self._self_service(m, path, body, user)
            if not user["is_admin"]:
                raise ApiError(50, "User not authorized: admin only")
            if path == "/api/browse" and m == "GET":
                return self._json(200, scanner.browse(self.app.browse_root(), p.get("path", "")))
            if path == "/api/settings" and m == "GET":
                return self._json(200, self.app.settings_doc())
            if path == "/api/settings" and m == "PUT":
                return self._json(200, self.app.put_settings(body, user))
            if path == "/api/scan" and m == "GET":     # the web UI's progress poll, works with /rest/ off
                return self._json(200, {"scanStatus": self.app.scan_status()["scanStatus"]})
            if path == "/api/scan" and m == "POST":
                full = bool((body or {}).get("fullScan", False)) if isinstance(body, dict) else False
                return self._json(200, {"scanStatus": self.app.start_scan(full)["scanStatus"]})
            if path == "/api/users" and m == "GET":
                return self._json(200, self.app.list_users())
            if path.startswith("/api/users/") and m == "PUT":
                from urllib.parse import unquote
                return self._json(200, self.app.set_admin(unquote(path[len("/api/users/"):]),
                                                          body, user))
            return self._json(404, {"error": {"code": 70, "message": "no such API endpoint"}})
        except scanner.BrowseError as e:
            return self._json(e.http, {"error": {"code": e.code, "message": str(e)}})
        except ApiError as e:
            return self._json(API_HTTP_STATUS.get(e.code, 400),
                              {"error": {"code": e.code, "message": e.message}})
        except Exception as e:
            log.exception("error in %s %s", self.command, path)
            return self._json(500, {"error": {"code": 0, "message": f"internal error: {e}"}})

    def _self_service(self, m, path, body, user):
        app = self.app
        if path.startswith("/api/avatar/") and m in ("GET", "HEAD"):
            from urllib.parse import unquote
            name = unquote(path[len("/api/avatar/"):])
            av = app.avatar(name)
            if av is None:
                return self._json(404, {"error": {"code": 70, "message": f"user {name!r} has no avatar"}})
            return send_avatar(self, av)
        if (m, path) not in SELF_SERVICE:
            return self._json(405, {"error": {"code": 0, "message": f"{m} is not allowed on {path}"}})
        if path == "/api/profile":
            if m == "GET":
                return self._json(200, app.profile_doc(user["username"]))
            return self._json(200, app.put_profile(user, body))
        if path == "/api/profile/password":
            return self._json(200, app.change_own_password(user, body, self.client_address[0]))
        if m == "POST":
            return self._json(200, app.set_avatar(user, body))
        return self._json(200, app.delete_avatar(user))

    def _ui(self):
        data = ui_html().replace(b"<!--client-link-->", client_link_html(self.app).encode("utf-8"))
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def do_GET(self):
        url = urlsplit(self.path)
        if url.path.startswith("/api/"):
            return self.do_api()
        if url.path in ("/", "/index.html", "/settings", "/onboarding", "/profile"):
            return self._ui()   # one page; it asks /api/state which view to show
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
        p = Params(pairs, self.headers, self.command)   # p[k] = first value; p.getall(k) = repeats

        handler = getattr(self.app, "ep_" + name, None) or getattr(self.app, "bin_" + name, None)
        known = handler is not None or name in TIER_C or name in DISABLED or name in NOT_YET
        if not known:
            return self._status_only(404)
        if not self.app.setting("api.subsonic_enabled"):
            # SPEC §6.10: the whole /rest/ surface is off. Subsonic-style failure, code 0
            # (generic error), HTTP 200, before credentials; /api/ and the web UI are unaffected.
            return self._send(envelope(error=ApiError(
                0, "The Subsonic API is disabled on this server (setting api.subsonic_enabled). "
                   "An admin can turn it back on in the Neon-Core web UI.")), p)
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
            if name in library.BINARY or name in CORE_BINARY:   # stream / getCoverArt / getAvatar
                return handler(p, user, self)
            payload = handler(p, user) or {}
            headers = payload.pop("__headers__", None)
            return self._send(envelope(payload), p, headers)
        except ApiError as e:
            return self._send(envelope(error=e), p)
        except Exception as e:  # internal error → code 0, still HTTP 200
            log.exception("error in %s", name)
            return self._send(envelope(error=ApiError(0, f"internal error: {e}")), p)


def cli_reset_password(data_dir, music_dir, username=None, stream=None):
    """`neon_core.py --reset-password [username]`: no login needed (SPEC §6.9). Opens the DB
    directly with the configured password key, prints the block to stdout, and also to the
    server process's stdout (/proc/1/fd/1) when run with `docker exec`, so it lands in
    `docker logs neon-core` too. Returns the process exit code."""
    db_path = os.path.join(data_dir, "neon-core.db")
    if not os.path.exists(db_path):
        print(f"no database at {db_path}; nothing to reset. Open the web UI to onboard.", file=sys.stderr)
        return 2
    conn = init_db(db_path, music_dir)
    pk = load_password_key(data_dir, conn)
    try:
        name, pw = reset_password(conn, pk, username)
    except LookupError as e:
        print(f"reset failed: {e}. With no users at all, open the web UI to onboard.", file=sys.stderr)
        return 1
    finally:
        conn.close()
    text = print_reset_block(name, pw, stream)
    if stream is None and os.getpid() != 1:
        try:   # docker exec: also write to the container's main stdout → `docker logs`
            with open("/proc/1/fd/1", "w") as f:
                f.write(text)
                f.flush()
        except OSError:
            pass
    return 0


def main(argv=None):
    import argparse
    ap = argparse.ArgumentParser(description="Neon-Core server")
    ap.add_argument("--reset-password", nargs="?", const="", metavar="USERNAME",
                    help="set a new random password for USERNAME (default: the first admin), "
                         "print it to stdout, and exit. Needs no login.")
    args = ap.parse_args(argv)
    logging.basicConfig(level=os.environ.get("NEON_CORE_LOGLEVEL", "INFO").upper(),
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    music = os.path.abspath(os.environ.get("NEON_CORE_MUSIC", "/music"))
    data = os.path.abspath(os.environ.get("NEON_CORE_DATA", "/data"))
    if args.reset_password is not None:
        return cli_reset_password(data, music, args.reset_password or None)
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
    app.start_background(os.environ.get("NEON_CORE_SCAN_ON_START", "1") not in ("0", "false", "no"))
    srv.daemon_threads = True
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    sys.exit(main())
