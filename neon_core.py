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
  * multi-user: passwords are stored as one-way scrypt hashes (SPEC §6.4); a database dump
    yields no password. Subsonic token auth (t/s) is refused with error 41 so clients fall back
    to p= (plaintext auth); apiKey auth is unchanged. Pre-v6 AES-GCM rows (password_enc) are
    migrated once at startup (or `neon_core.py migrate-hashes`), then the key is obsolete;
  * first-party web sessions (SPEC §6.11): POST /api/login → HttpOnly SameSite=Strict cookie
    neon_session, valid on /api/ and /rest/; GET /api/session, POST /api/logout;
  * admin JSON API (SPEC §6.7): GET/PUT /api/settings, POST /api/scan,
    GET /api/users, PUT /api/users/<username>, GET /api/processing (per-pass coverage);
  * synced lyrics for any signed-in user: GET /api/lyrics?path=<library-relative path>, fetched
    from LRCLIB by the Core (never the browser) and cached in lyrics_cache (lyrics.py);
  * one track's details for any signed-in user: GET /api/track?id=<track id> (tags, file, replay
    gain tag vs computed, analysis presence — never a blob or the absolute path);
  * self-service JSON API for any signed-in user (SPEC §6.7): GET/PUT /api/profile (name, email,
    prefs), POST /api/profile/password, POST/DELETE /api/profile/avatar, GET /api/avatar/<user>;
    Subsonic getAvatar and changePassword;
  * the browse-and-play layer (library.py): browsing, search3/search2 (empty-query fast sync),
    stream (ORIGINAL only, full Range support — SPEC §5.2a), getCoverArt, stars, scrobble,
    now playing, playlists (read), album/song lists — SPEC §4.3.4 lists what is live;
  * ingest (ingest.py) in a background thread: /incoming arrivals are tagged, named, given a
    verdict + waveform by the fp-gate, then placed in the library or the quarantine;
  * the library scanner (scanner.py, SPEC §3) in a background thread: startScan /
    getScanStatus report real progress; getWaveform serves the peaks pass's output;
  * its own web UI at / (neon_ui.html): first-run onboarding (SPEC §6.8), status,
    settings, a confined directory browser (GET /api/browse), and the folder watcher;
  * password reset (SPEC §6.9), console-only, no login needed:
    `python3 neon_core.py --reset-password [username]` (or `user reset-password`, and
    `user set-password USERNAME` reading the password from stdin). There is deliberately no HTTP
    reset endpoint (resetting a locked-out admin cannot require an admin login). The new password is
    printed ONLY to stdout (docker logs), never logged or returned.

Stdlib only (hashlib.scrypt; the vendored aes_gcm.py is imported only by the one-time migration
of legacy encrypted passwords). Config by environment:
  NEON_CORE_MUSIC         library root           (default /music)
  NEON_CORE_DATA          data dir               (default /data)
  NEON_CORE_PORT          listen port            (default 4533 — the container port, always)
  NEON_CORE_CLIENT_PORT   public host port the neontune web client is published on (default 8082,
                          compose.yaml "8082:80"). With ui.client_url unset, the "Music client link"
                          is the address the admin is using, with this port instead of the Core's
  NEON_CORE_PASSWORD_KEY  LEGACY: only to migrate pre-v6 encrypted passwords once (else
                          $NEON_CORE_DATA/password.key if present; never created any more)
  AUTH_FAIL_LIMIT / AUTH_FAIL_WINDOW_S                per-(IP, user) throttle (default 5 / 20 s)
  AUTH_ACCOUNT_FAIL_LIMIT / AUTH_ACCOUNT_FAIL_WINDOW_S / AUTH_LOCKOUT_S
                          per-account lockout, any IP (default 10 / 300 s → 60 s)
  NEON_CORE_ESSENTIA_URL  neontune-essentia sidecar (e.g. http://neontune-essentia:9094) for the tempo/
                          style/embedding analysis; unset = that part of the analysis pass is off
  NEON_CORE_ESSENTIA_TIMEOUT  seconds to wait for one track's analysis (default 900)
  NEON_CORE_FP_GATE_URL   neontune-fp-gate (default http://neontune-fp-gate:9092): GET /api/processing
                          asks its /api/status which tracks have a waveform, forwarding the caller's
                          neon_session cookie; the ingest pass calls /api/analyze + /api/index with
                          NEON_INTERNAL_TOKEN. Empty = waveform coverage unknown and ingest waits
  NEON_INTERNAL_TOKEN     shared secret sent as X-Neon-Internal to the fp-gate's /api/analyze and
                          /api/index (the ingest pass, ingest.py, has no user session) and to
                          neontune-essentia's /analyze and /status. From an env file, never the
                          compose body; unset = ingest leaves every arrival in place and the
                          tempo/style analysis stops (the sidecar answers 503)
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
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qsl, urlsplit
from xml.sax.saxutils import escape, quoteattr

import ingest
import library
import lyrics
import mailer
import scanner
import soulseek
from library import ApiError, LibraryMixin, Params

SERVER_VERSION = "0.1.0-skeleton"
API_VERSION = "1.16.1"
SERVER_TYPE = os.environ.get("SERVER_TYPE", "neon-core")
SCHEMA_VERSION = 6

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
  rg_album_peak_c REAL,
  -- tempo + style (neontune-essentia sidecar, scanner.essentia_analyze): bpm (float), musical_key
  -- ("A minor"), style (JSON [{"name","p"}] top 5 Discogs styles), danceability (0..1), embedding
  -- (packed little-endian float32 x 1280, mean-pooled discogs-effnet: similarity, §9.2).
  -- sonic_at = when measured (NULL = never), sonic_error = why the last attempt failed.
  bpm REAL, musical_key TEXT, style TEXT, danceability REAL, embedding BLOB, sonic_at INTEGER,
  sonic_error TEXT);

CREATE TABLE IF NOT EXISTS "user" (
  id INTEGER PRIMARY KEY, username TEXT NOT NULL UNIQUE, name TEXT NOT NULL DEFAULT '',
  password_enc TEXT, email TEXT NOT NULL DEFAULT '', is_admin INTEGER NOT NULL DEFAULT 0,
  nd_user_id TEXT UNIQUE, created INTEGER NOT NULL,
  avatar_sha1 TEXT, prefs_json TEXT NOT NULL DEFAULT '{}',
  -- v6 (SPEC §6.4): one-way "$scrypt$n=..,r=..,p=..$salt$dk". password_enc (pre-v6, reversible)
  -- is NULL on every migrated row and is read only by migrate_password_hashes().
  password_hash TEXT);

-- v6 (SPEC §6.11): first-party web sessions. Only sha256(cookie value) is stored.
CREATE TABLE IF NOT EXISTS session (
  token_sha256 TEXT PRIMARY KEY,
  user_id INTEGER NOT NULL REFERENCES "user"(id) ON DELETE CASCADE,
  created INTEGER NOT NULL, expires INTEGER NOT NULL, last_seen INTEGER,
  user_agent TEXT NOT NULL DEFAULT '');
CREATE INDEX IF NOT EXISTS session_user ON session(user_id);
CREATE INDEX IF NOT EXISTS session_expires ON session(expires);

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

-- synced lyrics from LRCLIB (lyrics.py), keyed by the library-relative track path. query = the
-- artist/title/album/duration the answer was fetched for (a retagged track is a miss); doc = the
-- /api/lyrics document; negative and failed lookups are cached too, with shorter expiries.
CREATE TABLE IF NOT EXISTS lyrics_cache (
  path TEXT PRIMARY KEY, query TEXT NOT NULL, found INTEGER NOT NULL,
  fetched INTEGER NOT NULL, expires INTEGER NOT NULL, doc TEXT NOT NULL);

-- self-service email-code password reset (one pending reset per user). Only hashes are stored:
-- code_hash = sha256 of the username-bound code (cleared once the code is used), ticket_hash =
-- sha256 of the one-time ticket that /api/reset/verify hands out and /api/reset consumes.
CREATE TABLE IF NOT EXISTS password_reset (
  username TEXT PRIMARY KEY, code_hash TEXT, expires INTEGER NOT NULL,
  attempts INTEGER NOT NULL DEFAULT 0, ticket_hash TEXT, ticket_expires INTEGER,
  created INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS password_reset_ticket ON password_reset(ticket_hash);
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
        _upgrade_v5_password_hash(conn)
        conn.executescript(SCHEMA)
        _upgrade_v3_loudness(conn)
        _upgrade_sonic(conn)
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
            default = [os.path.normpath(music_dir)] if k == "library.paths" else \
                os.path.normpath(music_dir) if k == "ingest.destination" else spec["default"]
            conn.execute("INSERT OR IGNORE INTO settings(k, v, updated, updated_by) VALUES (?, ?, ?, '')",
                         (k, json.dumps(default), now))
        # ui.client_url used to be seeded with one fixed address. A row no admin ever saved
        # (updated_by '') still holds that seed, so it becomes "" = automatic; a pinned URL is kept.
        conn.execute("UPDATE settings SET v = ? WHERE k = 'ui.client_url' AND updated_by = '' AND v <> ?",
                     (json.dumps(""), json.dumps("")))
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


SONIC_COLUMNS = (("bpm", "REAL"), ("musical_key", "TEXT"), ("style", "TEXT"), ("danceability", "REAL"),
                 ("embedding", "BLOB"), ("sonic_at", "INTEGER"), ("sonic_error", "TEXT"))


def _upgrade_sonic(conn):
    """tempo/style/embedding columns on track_analysis (additive, idempotent; schema_version is
    unchanged because nothing existing changes meaning)."""
    have = {r[1] for r in conn.execute("PRAGMA table_info(track_analysis)")}
    for col, typ in SONIC_COLUMNS:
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


def _upgrade_v5_password_hash(conn):
    """schema v6: add "user".password_hash to an existing table (additive). The session table
    comes from SCHEMA; the rows are hashed by migrate_password_hashes()."""
    have = {r[1] for r in conn.execute('PRAGMA table_info("user")')}
    if have and "password_hash" not in have and "password_enc" in have:
        conn.execute('ALTER TABLE "user" ADD COLUMN password_hash TEXT')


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
    SCHEMA recreates the table; migrate_password_hashes() hashes the rows and drops user_v1."""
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
# Password storage — one-way scrypt (SPEC §6.4)
#
# user.password_hash = "$scrypt$n=<N>,r=<r>,p=<p>$<b64(salt)>$<b64(dk)>". Self-describing: a row
# keeps verifying after the defaults below are raised. Nothing reversible is stored, so a database
# dump yields no password. Subsonic token auth (t = md5(password + s)) needs the plaintext on the
# server and is therefore refused with error 41; clients fall back to p= (plaintext auth).
# ---------------------------------------------------------------------------
SCRYPT_N, SCRYPT_R, SCRYPT_P = 32768, 8, 1          # n=2^15: ~127 ms in the alpine image
SCRYPT_DKLEN, SCRYPT_SALT_BYTES = 32, 16
# OpenSSL refuses scrypt above 32 MB by default ("memory limit exceeded" at n=2^15, r=8):
# maxmem MUST be passed. 64 MB covers the defaults; larger stored parameters get what they need.
SCRYPT_MAXMEM = 64 * 1024 * 1024
# Each scrypt call holds ~32 MB: bound how many run at once so a burst of logins cannot exhaust RAM.
_SCRYPT_SLOTS = threading.BoundedSemaphore(int(os.environ.get("NEON_CORE_SCRYPT_CONCURRENCY", "4")))


def _b64(b):
    import base64
    return base64.b64encode(b).decode("ascii")


def _scrypt(password, salt, n, r, p, dklen):
    need = 128 * r * (n + p + 2) + (1 << 20)
    with _SCRYPT_SLOTS:
        return hashlib.scrypt(password.encode("utf-8"), salt=salt, n=n, r=r, p=p, dklen=dklen,
                              maxmem=max(SCRYPT_MAXMEM, need))


def hash_password(password, n=SCRYPT_N, r=SCRYPT_R, p=SCRYPT_P):
    """One-way hash of `password` in the stored "$scrypt$..." format (fresh 16-byte salt)."""
    if not isinstance(password, str):
        raise TypeError("password must be a string")
    salt = secrets.token_bytes(SCRYPT_SALT_BYTES)
    dk = _scrypt(password, salt, n, r, p, SCRYPT_DKLEN)
    return f"$scrypt$n={n},r={r},p={p}${_b64(salt)}${_b64(dk)}"


def _parse_hash(stored):
    """(n, r, p, salt, dk) from a stored hash, or None when it is not a well-formed scrypt hash.
    Parameters are bounded so a corrupt row cannot ask for gigabytes."""
    import base64
    import binascii
    try:
        empty, scheme, params, salt_b64, dk_b64 = stored.split("$")
        if empty or scheme != "scrypt":
            return None
        kv = dict(item.split("=", 1) for item in params.split(","))
        n, r, p = int(kv["n"]), int(kv["r"]), int(kv["p"])
        salt = base64.b64decode(salt_b64, validate=True)
        dk = base64.b64decode(dk_b64, validate=True)
    except (AttributeError, ValueError, KeyError, binascii.Error):
        return None
    if not (2 <= n <= 1 << 20 and n & (n - 1) == 0 and 1 <= r <= 32 and 1 <= p <= 16
            and 8 <= len(salt) <= 64 and 16 <= len(dk) <= 64):
        return None
    return n, r, p, salt, dk


def verify_password(stored, candidate):
    """True when `candidate` hashes to `stored` (parameters read from the stored string).
    Constant-time comparison of the derived keys; False for a missing or malformed hash."""
    parsed = _parse_hash(stored) if stored else None
    if parsed is None or not isinstance(candidate, str):
        return False
    n, r, p, salt, dk = parsed
    return hmac.compare_digest(_scrypt(candidate, salt, n, r, p, len(dk)), dk)


_DUMMY_HASH = []


def _dummy_hash():
    """A hash to verify against when the user does not exist, so the response time does not
    reveal which usernames are real."""
    if not _DUMMY_HASH:
        _DUMMY_HASH.append(hash_password(secrets.token_hex(16)))
    return _DUMMY_HASH[0]


class VerifiedCache:
    """Remembers recently verified (user, candidate) pairs so only the first request per user per
    process pays for scrypt. Holds HMAC-SHA256(per-process random key, candidate), never the
    plaintext; an entry counts only while the user's password_hash is unchanged. Bounded LRU."""

    def __init__(self, size=256):
        from collections import OrderedDict
        self._key = secrets.token_bytes(32)
        self._d = OrderedDict()
        self._size = size
        self._lock = threading.Lock()

    def _k(self, user_id, candidate):
        return user_id, hmac.new(self._key, candidate.encode("utf-8"), hashlib.sha256).digest()

    def hit(self, user_id, candidate, password_hash):
        k = self._k(user_id, candidate)
        with self._lock:
            if self._d.get(k) == password_hash:
                self._d.move_to_end(k)
                return True
        return False

    def add(self, user_id, candidate, password_hash):
        k = self._k(user_id, candidate)
        with self._lock:
            self._d[k] = password_hash
            self._d.move_to_end(k)
            while len(self._d) > self._size:
                self._d.popitem(last=False)


# --- legacy: reading password_enc for the one-time migration ONLY ---------
# Before schema v6 passwords were stored AES-256-GCM encrypted (password_enc) under
# NEON_CORE_PASSWORD_KEY or <data>/password.key. PasswordKey/load_password_key exist only so
# migrate_password_hashes() can open those rows once and hash them. No login path uses them.
_KEY_CHECK_MSG = b"neon-core password key check"


class PasswordKey:
    """LEGACY (migration only): the derived AES-256 key that opens pre-v6 password_enc values."""

    def __init__(self, passphrase, source):
        import aes_gcm
        self.key = aes_gcm.derive_key(passphrase)
        self.source = source
        self.check = hmac.new(self.key, _KEY_CHECK_MSG, hashlib.sha256).hexdigest()

    def open(self, password_enc):
        import aes_gcm
        return aes_gcm.decrypt_password(self.key, password_enc)


def load_password_key(data_dir, conn=None):
    """LEGACY (migration only): NEON_CORE_PASSWORD_KEY, else <data_dir>/password.key; None when
    neither exists (never creates one). With `conn`: refuse a key that does not match
    meta.password_key_check when that row exists (a wrong key would open nothing)."""
    import aes_gcm
    env = os.environ.get("NEON_CORE_PASSWORD_KEY", "")
    if env:
        if env == aes_gcm.NAVIDROME_DEFAULT_KEY:
            raise SystemExit("NEON_CORE_PASSWORD_KEY must not be Navidrome's public default key")
        pk = PasswordKey(env, "env NEON_CORE_PASSWORD_KEY")
    else:
        path = os.path.join(data_dir, "password.key")
        if not os.path.exists(path):
            return None
        with open(path) as f:
            pk = PasswordKey(f.read().strip(), path)
    if conn is not None:
        row = conn.execute("SELECT v FROM meta WHERE k='password_key_check'").fetchone()
        if row is not None and not hmac.compare_digest(row[0], pk.check):
            raise SystemExit(
                f"the password key ({pk.source}) does not match the key this database was created with "
                "(meta.password_key_check), so the stored passwords cannot be migrated to hashes. Restore "
                "the original NEON_CORE_PASSWORD_KEY or <data>/password.key and restart (SPEC §6.4).")
    return pk


def migrate_password_hashes(conn, data_dir, dry_run=False, require_key=True, out=None):
    """Schema v6 (SPEC §6.4): replace every reversible password_enc with a one-way password_hash.

    Idempotent and transactional. Each password_enc is opened with the legacy key, hashed, and
    NULLed. Rows left from a v1 database (user_v1, clear text) are hashed directly. With
    require_key and rows to migrate but no key: SystemExit with an actionable message (starting
    anyway would lock those users out). Returns the number of rows migrated (or, with dry_run,
    that would be). Sets meta passwords_hashed = 1 once no password_enc remains."""
    say = out or log.info
    cols = {r[1] for r in conn.execute('PRAGMA table_info("user")')}
    if "password_hash" not in cols:            # dry run on a pre-v6 file: nothing upgraded yet
        if not dry_run:
            raise RuntimeError("migrate_password_hashes needs the v6 schema (init_db first)")
        pending = conn.execute('SELECT id, username, password_enc FROM "user" '
                               'WHERE password_enc IS NOT NULL').fetchall()
    else:
        pending = conn.execute('SELECT id, username, password_enc FROM "user" '
                               'WHERE password_enc IS NOT NULL AND password_hash IS NULL').fetchall()
    v1 = conn.execute("SELECT 1 FROM sqlite_master WHERE name='user_v1'").fetchone() is not None
    pk = None
    if pending:
        pk = load_password_key(data_dir, conn)
        if pk is None:
            msg = (f"{len(pending)} user password(s) are still stored reversibly encrypted (user.password_enc) "
                   "and must be migrated to one-way scrypt hashes, but the key that opens them is unavailable. "
                   "Set NEON_CORE_PASSWORD_KEY to the original key, or put the original password.key back in "
                   f"{data_dir}, and restart; the migration then runs once and the key is no longer needed. "
                   "If the key is lost for good, reset each affected user with "
                   "`python3 neon_core.py --reset-password <username>`. Affected: "
                   + ", ".join(repr(r["username"]) for r in pending))
            if require_key:
                raise SystemExit(msg)
            log.error("%s", msg)
            pending = []
    hashed, failed = [], []
    for r in pending:
        try:
            plain = pk.open(r["password_enc"])
        except (ValueError, UnicodeDecodeError) as e:
            failed.append(r["username"])
            log.error("password of user %r does not open with %s (%s): left as is; reset it with "
                      "--reset-password", r["username"], pk.source, e)
            continue
        hashed.append((r["id"], r["password_enc"], None if dry_run else hash_password(plain)))
    if dry_run:
        nv1 = conn.execute("SELECT count(*) FROM user_v1").fetchone()[0] if v1 else 0
        say(f"dry run: would migrate {len(hashed) + nv1} password(s) to scrypt hashes; nothing written"
            + (f"; {len(failed)} do not open: {', '.join(failed)}" if failed else "")
            + (f" (key: {pk.source})" if pk else ""))
        return len(hashed) + nv1
    if conn.in_transaction:
        conn.commit()
    # zero the freed bytes of the overwritten ciphertexts (else they linger in free page space)
    conn.execute("PRAGMA secure_delete=ON")
    conn.execute("BEGIN IMMEDIATE")
    try:
        n = 0
        for uid, enc, h in hashed:
            n += conn.execute('UPDATE "user" SET password_hash = ?, password_enc = NULL '
                              'WHERE id = ? AND password_enc = ? AND password_hash IS NULL',
                              (h, uid, enc)).rowcount
        if v1:   # finish a v1 -> v2+ upgrade: the old table held the password in clear text
            for r in conn.execute("SELECT * FROM user_v1").fetchall():
                conn.execute('INSERT OR IGNORE INTO "user"(id, username, password_hash, email, is_admin, created) '
                             'VALUES (?, ?, ?, ?, ?, ?)', (r["id"], r["username"], hash_password(r["password"]),
                                                          r["email"], r["is_admin"], r["created"]))
                n += 1
            conn.execute("DROP TABLE user_v1")
        # a row that already has a hash keeps no reversible copy
        conn.execute('UPDATE "user" SET password_enc = NULL WHERE password_enc IS NOT NULL '
                     'AND password_hash IS NOT NULL')
        left = conn.execute('SELECT count(*) FROM "user" WHERE password_enc IS NOT NULL').fetchone()[0]
        first = conn.execute("SELECT v FROM meta WHERE k='passwords_hashed'").fetchone() is None
        if not left:
            conn.execute("INSERT OR REPLACE INTO meta(k, v) VALUES ('passwords_hashed', '1')")
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    if n:
        # move the scrubbed pages into the main file and empty the WAL, which may hold older frames
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        say(f"migrated {n} password(s) to scrypt hashes")
    if n and not left and first and pk is not None:
        say("password.key is no longer needed; delete it after verifying logins"
            + (" (and remove NEON_CORE_PASSWORD_KEY from the environment)" if pk.source.startswith("env") else
               f" ({pk.source})"))
    return n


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


def reset_password(conn, username=None):
    """Set a fresh random password for `username` (default: the first admin by id).
    Returns (username, password). Stores only its scrypt hash, NULLs any legacy password_enc and
    signs out the user's web sessions. Raises LookupError when there is no such user."""
    with conn:
        if username:
            row = conn.execute('SELECT id, username FROM "user" WHERE username = ?', (username,)).fetchone()
        else:
            row = conn.execute('SELECT id, username FROM "user" WHERE is_admin = 1 ORDER BY id LIMIT 1'
                               ).fetchone()
        if row is None:
            raise LookupError(f"no user {username!r}" if username else "no admin user exists")
        pw = generate_password()
        conn.execute('UPDATE "user" SET password_hash = ?, password_enc = NULL WHERE id = ?',
                     (hash_password(pw), row[0]))
        conn.execute("DELETE FROM session WHERE user_id = ?", (row[0],))
    clear_throttle(row[1])   # a locked-out user must be able to sign in right away
    return row[1], pw


# ---------------------------------------------------------------------------
# Settings — SPEC §2.16 / §6.7
# ---------------------------------------------------------------------------
_DURATION_RE = __import__("re").compile(r"^(\d+[smhd])+$")

# ui.client_url: "" (the default) = automatic, derived per request from the Host the admin used
# (derived_client_url); "off" hides the link; anything else is a pinned http(s) URL.
DEFAULT_CLIENT_URL = ""
CLIENT_URL_OFF = "off"
_HOST_RE = __import__("re").compile(r"^(\[[0-9A-Fa-f:.]+\]|[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?)(?::\d{1,5})?$")


def derived_client_url(scheme, host):
    """The neontune web client's address as seen from a browser: the request's Host (port dropped,
    IPv6 "[..]:port" handled) with NEON_CORE_CLIENT_PORT (default 8082). The port is omitted when it
    is the scheme's default. "" when the Host is absent or not a plain host name / IP literal (the
    header is client-controlled, so nothing else is ever echoed into the link)."""
    m = _HOST_RE.match((host or "").strip())
    if not m:
        return ""
    scheme = "https" if scheme == "https" else "http"
    port = (os.environ.get("NEON_CORE_CLIENT_PORT") or "8082").strip()
    if not port.isdigit() or not 0 < int(port) < 65536:
        port = "8082"
    port = str(int(port))
    default = "443" if scheme == "https" else "80"
    return f"{scheme}://{m.group(1)}{'' if port == default else ':' + port}/"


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
    # tempo/style/embedding via the neontune-essentia sidecar (NEON_CORE_ESSENTIA_URL; unset = off)
    "analysis.sonic_enabled": {"type": "bool", "default": True},
    "replaygain.source": {"type": "enum", "default": "computed", "allowed": ["computed", "tags"]},
    "api.subsonic_enabled": {"type": "bool", "default": True},
    "ui.client_url": {"type": "url", "default": DEFAULT_CLIENT_URL},
    "scan.watch_interval": {"type": "int", "default": 60, "min": 10, "max": 3600},
    "library.browse_root": {"type": "abspath", "default": "/"},
    # in-process ingest (ingest.py): /incoming -> fp-gate verdict -> library or quarantine
    "ingest.enabled": {"type": "bool", "default": True},
    "ingest.path": {"type": "abspath", "default": "/incoming"},
    "ingest.settle_seconds": {"type": "int", "default": 120, "min": 5, "max": 86400},
    "ingest.quarantine_path": {"type": "abspath", "default": "/incoming/.quarantine"},
    "ingest.poll_seconds": {"type": "int", "default": 30, "min": 5, "max": 3600},
    # the library root by default (init_db substitutes the real NEON_CORE_MUSIC)
    "ingest.destination": {"type": "abspath", "default": "/music"},
    # Soulseek through slskd, brokered by the Core (soulseek.py): the browser never sees the
    # login, the API key or slskd's session token. Everything is empty/off until an admin sets it.
    "soulseek.enabled": {"type": "bool", "default": False},
    "soulseek.server": {"type": "url", "default": ""},
    "soulseek.username": {"type": "text", "default": "", "max": 256},
    "soulseek.password": {"type": "secret", "default": "", "max": 1024},
    "soulseek.api_key": {"type": "secret", "default": "", "max": 1024},
    # Outgoing email (mailer.py), used only for the self-service password-reset code. Off and empty
    # until an admin sets it; without it "Forgot password?" sends nothing (the answer is the same).
    "smtp.enabled": {"type": "bool", "default": False},
    "smtp.host": {"type": "text", "default": "", "max": 253},
    "smtp.port": {"type": "int", "default": 587, "min": 1, "max": 65535},
    "smtp.security": {"type": "enum", "default": "starttls", "allowed": ["starttls", "ssl", "none"]},
    "smtp.username": {"type": "text", "default": "", "max": 256},
    "smtp.password": {"type": "secret", "default": "", "max": 1024},
    "smtp.from_address": {"type": "text", "default": "", "max": 254},
    "smtp.from_name": {"type": "text", "default": "", "max": 128},
}
INGEST_KEYS = tuple(k for k in SETTINGS_SCHEMA if k.startswith("ingest."))
# Changing these re-keys or re-roots the library: the change schedules a scan.
SOULSEEK_KEYS = tuple(k for k in SETTINGS_SCHEMA if k.startswith("soulseek."))
SMTP_KEYS = tuple(k for k in SETTINGS_SCHEMA if k.startswith("smtp."))
# Write-only settings: a read returns {"set": bool}, never the value (settings_doc).
# address setting -> the secrets entered for it, cleared when the address changes (put_settings)
SECRET_OWNER = {"soulseek.server": ("soulseek.password", "soulseek.api_key"),
                "smtp.host": ("smtp.password",)}
SECRET_KEYS = frozenset(k for k, v in SETTINGS_SCHEMA.items() if v["type"] == "secret")
RESCAN_ON_CHANGE = {"library.paths": False, "library.follow_symlinks": False,
                    "library.ignore_dot_folders": False, "album.pid": True,
                    "analysis.loudness_enabled": False,
                    "analysis.sonic_enabled": False}      # True = full scan


def check_soulseek(c):
    """Cross-setting rule for the resulting soulseek.* values: on needs a server and a credential."""
    if not c["enabled"]:
        return
    if not c["server"]:
        raise ApiError(0, "Soulseek cannot be turned on without soulseek.server (the slskd address)")
    if not c["api_key"] and not (c["username"] and c["password"]):
        raise ApiError(0, "Soulseek cannot be turned on without a credential: set soulseek.api_key, "
                          "or both soulseek.username and soulseek.password (a stored one is cleared "
                          "when soulseek.server changes: enter it again with the new address)")


def check_smtp(c):
    """Cross-setting rule for the resulting smtp.* values: on needs a server and a sender address."""
    if not c["enabled"]:
        return
    if not c["host"]:
        raise ApiError(0, "Email cannot be turned on without smtp.host (the mail server's name)")
    if not c["from_address"]:
        raise ApiError(0, "Email cannot be turned on without smtp.from_address (the sender address)")
    if "@" not in c["from_address"] or any(ch.isspace() for ch in c["from_address"]):
        raise ApiError(0, 'smtp.from_address must be an email address such as "neon@example.com"')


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
        if key == "ui.client_url" and value.lower() == CLIENT_URL_OFF:   # this key only: hide the link
            return CLIENT_URL_OFF
        u = urlsplit(value)
        if u.scheme not in ("http", "https") or not u.netloc or any(c in value for c in "\x00\r\n<>\"'` "):
            raise ValueError(f'{key} must be "" or an http(s) URL such as "http://host:8082/"')
        if "@" in u.netloc:     # no user:password@ in a URL: credentials have their own settings
            raise ValueError(f"{key} must not contain a user name or password; use the separate settings")
        return value
    if t in ("text", "secret"):
        # The message never quotes the value: for a secret that would put it in a response or a log.
        if not isinstance(value, str):
            raise ValueError(f"{key} must be a string")
        if t == "text":
            value = value.strip()
        if len(value) > spec["max"] or any(ord(c) < 32 or ord(c) == 127 for c in value):
            raise ValueError(f"{key} must be at most {spec['max']} characters, with no control characters")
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
# Extensions — SPEC §4.7. An advertised extension with a stub endpoint breaks clients, so
# sonicSimilarity is appended below only when BOTH of its endpoints are really implemented
# (library.py: cosine over the Essentia embeddings, §9.2/§9.4).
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
SONIC_ENDPOINTS = ("getSonicSimilarTracks", "findSonicPath")
if all(callable(getattr(LibraryMixin, "ep_" + _n, None)) and _n in library.IMPLEMENTED for _n in SONIC_ENDPOINTS):
    EXTENSIONS.append(("sonicSimilarity", [1]))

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
    "savePlayQueueByIndex", "getUser",
    "getAvatar", "getArtistInfo", "getAlbumInfo", "getBookmarks", "createBookmark", "deleteBookmark",
    "getInternetRadioStations", "createInternetRadioStation", "updateInternetRadioStation",
    "deleteInternetRadioStation", "getUsers",
} - library.IMPLEMENTED - {"getAvatar"}   # library.py's layer and getAvatar are live; the rest stays 501


# ---------------------------------------------------------------------------
# Failed-login throttle — SPEC §6.5 (in memory). Two independent limits:
#   per (client IP, username): AUTH_FAIL_LIMIT failures within AUTH_FAIL_WINDOW_S;
#   per account, any IP:       AUTH_ACCOUNT_FAIL_LIMIT failures within AUTH_ACCOUNT_FAIL_WINDOW_S
#                              lock the account for AUTH_LOCKOUT_S (rotating source IPs is no way round).
# A valid session cookie is not a password check and is never throttled.
# ---------------------------------------------------------------------------
AUTH_FAIL_LIMIT = int(os.environ.get("AUTH_FAIL_LIMIT", "5"))
AUTH_FAIL_WINDOW_S = float(os.environ.get("AUTH_FAIL_WINDOW_S", "20"))
AUTH_ACCOUNT_FAIL_LIMIT = int(os.environ.get("AUTH_ACCOUNT_FAIL_LIMIT", "10"))
AUTH_ACCOUNT_FAIL_WINDOW_S = float(os.environ.get("AUTH_ACCOUNT_FAIL_WINDOW_S", "300"))
AUTH_LOCKOUT_S = float(os.environ.get("AUTH_LOCKOUT_S", "60"))
_fail_lock = threading.Lock()
# (ip, "u:"+name) -> [monotonic failure times]; ("*", "u:"+name) -> the per-account failures;
# ("lock", "u:"+name) -> [monotonic unlock time]. One dict, so clearing it clears everything.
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
        if len(_fails) > 20000:    # bound memory under a spray of made-up usernames
            now = time.monotonic()
            horizon = max(AUTH_FAIL_WINDOW_S, AUTH_ACCOUNT_FAIL_WINDOW_S, AUTH_LOCKOUT_S)
            for k in [k for k, v in _fails.items() if not v or now - max(v) > horizon]:
                del _fails[k]
        _fails.setdefault(key, []).append(time.monotonic())


def login_blocked(username, ip):
    """True while either limit refuses a password check for `username` from `ip`."""
    with _fail_lock:
        until = _fails.get(("lock", "u:" + username))
        if until:
            if time.monotonic() < until[0]:
                return True
            del _fails[("lock", "u:" + username)]
    return _throttled((ip, "u:" + username))


def login_failed(username, ip):
    """Count one failed password check against both limits; lock the account when its limit is hit."""
    _record_fail((ip, "u:" + username))
    akey = ("*", "u:" + username)
    now = time.monotonic()
    with _fail_lock:
        lst = [t for t in _fails.get(akey, []) if now - t < AUTH_ACCOUNT_FAIL_WINDOW_S] + [now]
        if len(lst) < AUTH_ACCOUNT_FAIL_LIMIT:
            _fails[akey] = lst
            locked = False
        else:
            _fails.pop(akey, None)
            _fails[("lock", "u:" + username)] = [now + AUTH_LOCKOUT_S]
            locked = True
    if locked:
        log.warning("auth: account %r LOCKED for %ds after %d failed sign-ins within %ds (latest from %s)",
                    username, AUTH_LOCKOUT_S, len(lst), AUTH_ACCOUNT_FAIL_WINDOW_S, ip)
    else:
        log.info("auth: failed sign-in for %r from %s", username, ip)


def clear_throttle(username):
    """Drop every failed-login entry and the account lock for `username` (all client IPs), so a new
    password works at once."""
    with _fail_lock:
        for k in [k for k in _fails if k[1] == "u:" + username]:
            del _fails[k]


# ---------------------------------------------------------------------------
# Self-service password reset by emailed code (SPEC §6.9a; complements the console reset, §6.9).
#   POST /api/forgot {username}             -> always 200 {"ok": true}; emails a 6-digit code when
#                                              SMTP is on and the user exists and has an email
#   POST /api/reset/verify {username, code} -> {"ok": true, "ticket"}; the only way to get a ticket
#   POST /api/reset {ticket, newPassword}   -> set_password(); the ticket is single-use
# Throttles: /api/forgot per client IP through the auth limiter (AUTH_FAIL_LIMIT per
# AUTH_FAIL_WINDOW_S, key (ip, "forgot")); sends per username at most one per
# RESET_SEND_INTERVAL_S and RESET_SENDS_PER_HOUR an hour (in memory); wrong codes per IP through
# the same limiter (key (ip, "reset-verify")) and per code (RESET_MAX_ATTEMPTS, then it is burned).
# ---------------------------------------------------------------------------
RESET_CODE_TTL_S = 600
RESET_TICKET_TTL_S = 600
RESET_MAX_ATTEMPTS = 5
RESET_SEND_INTERVAL_S = float(os.environ.get("RESET_SEND_INTERVAL_S", "60"))
RESET_SENDS_PER_HOUR = int(os.environ.get("RESET_SENDS_PER_HOUR", "5"))
RESET_BAD_CODE = "That code is wrong or has expired. Ask for a new code if you need one."
RESET_BAD_TICKET = "This password reset has expired or was already used: start again with \"Forgot password?\"."
_reset_sends = {}       # username -> [monotonic send times within the last hour]


def reset_send_allowed(username):
    """Check-and-record one reset email for `username` against the per-user limits."""
    now = time.monotonic()
    with _fail_lock:
        lst = [t for t in _reset_sends.get(username, []) if now - t < 3600]
        if (lst and now - lst[-1] < RESET_SEND_INTERVAL_S) or len(lst) >= RESET_SENDS_PER_HOUR:
            _reset_sends[username] = lst
            return False
        lst.append(now)
        _reset_sends[username] = lst
        return True


def reset_code_hash(username, code):
    """sha256 of the code, bound to the username: a stored hash is only good for its own account."""
    return hashlib.sha256(b"neon-core reset code\0" + username.encode() + b"\0" + code.encode()).hexdigest()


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



# ---------------------------------------------------------------------------
# Processing coverage (GET /api/processing): the fp-gate's waveform index + Essentia's queue
# ---------------------------------------------------------------------------
FP_GATE_URL = os.environ.get("NEON_CORE_FP_GATE_URL", "http://neontune-fp-gate:9092").strip().rstrip("/")
REMOTE_TIMEOUT_S = 3          # a dead sidecar must not stall the admin view
GATE_TTL_S = 60               # the gate's path set (~60 KB): a table scroll must not refetch it
GATE_TTL_CRAWLING_S = 10      # ...but follow a running crawl more closely
REMOTE_FAIL_TTL_S = 10        # an unreachable service is retried at most this often
ESSENTIA_TTL_S = 5
PROCESSING_LIMIT_DEFAULT, PROCESSING_LIMIT_MAX = 200, 500


def _get_json(url, headers=None, timeout=REMOTE_TIMEOUT_S):
    """GET url → parsed JSON object, or None on any failure (unreachable, non-200, not JSON)."""
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=headers or {}),
                                    timeout=timeout) as r:
            doc = json.loads(r.read().decode("utf-8"))
    except (urllib.error.URLError, OSError, ValueError) as e:
        log.info("processing: %s unavailable: %s", url.split("?")[0], e)
        return None
    return doc if isinstance(doc, dict) else None


class RemoteStatus:
    """Cached status of the two services the Core does not own.

    gate(cookie): the fp-gate's /api/status, fetched AS THE CALLER (their neon_session cookie is
    forwarded; the gate checks it against this server, like /api/waveform). The parsed result is
    {"rel": set of library-relative paths with peaks, "indexed", "withoutPeaks", "crawl"}, cached
    process-wide for GATE_TTL_S (the path set is the same for every admin). None = unknown
    (unreachable, refused, not configured, or no cookie to forward and nothing cached).
    essentia(): the sidecar's /status, cached ESSENTIA_TTL_S."""

    def __init__(self, gate_url=None, essentia_url=None, fetch=None, clock=time.monotonic,
                 essentia_token=None):
        self.gate_url = FP_GATE_URL if gate_url is None else gate_url
        self.essentia_url = scanner.ESSENTIA_URL if essentia_url is None else essentia_url
        # the sidecar's /status needs X-Neon-Internal (NEON_INTERNAL_TOKEN), like /analyze
        self.essentia_token = scanner.ESSENTIA_TOKEN if essentia_token is None else essentia_token
        self.fetch = fetch or _get_json
        self.clock = clock
        self._lock = threading.Lock()
        self._gate = (0.0, None)          # (expires, doc-or-None)
        self._ess = (0.0, None)

    def gate(self, cookie):
        if not self.gate_url:
            return None
        with self._lock:                  # held across the fetch: concurrent callers share one
            expires, doc = self._gate
            if self.clock() < expires:
                return doc
            if not cookie:                # nothing to authenticate with: unknown, not cached
                return None
            raw = self.fetch(self.gate_url + "/api/status",
                             {"Cookie": f"{SESSION_COOKIE}={cookie}"})
            doc = None
            if raw is not None and isinstance(raw.get("paths"), list):
                lib = str(raw.get("library") or "/music").rstrip("/") + "/"
                rel = {p[len(lib):] for p in raw["paths"] if isinstance(p, str) and p.startswith(lib)}
                crawl = raw.get("crawl") if isinstance(raw.get("crawl"), dict) else {}
                doc = {"rel": rel, "indexed": raw.get("indexed"),
                       "withoutPeaks": raw.get("withoutPeaks"), "crawl": crawl}
                ttl = GATE_TTL_CRAWLING_S if crawl.get("running") else GATE_TTL_S
            else:
                ttl = REMOTE_FAIL_TTL_S
            self._gate = (self.clock() + ttl, doc)
            return doc

    def essentia(self):
        if not self.essentia_url:
            return {"configured": False, "reachable": None, "queue": None, "busy": None}
        with self._lock:
            expires, doc = self._ess
            if self.clock() >= expires:
                doc = self.fetch(self.essentia_url + "/status",
                                 {scanner.INTERNAL_HEADER: self.essentia_token} if self.essentia_token else None)
                self._ess = (self.clock() + (ESSENTIA_TTL_S if doc else REMOTE_FAIL_TTL_S), doc)
        if not doc:
            return {"configured": True, "reachable": False, "queue": None, "busy": None}
        return {"configured": True, "reachable": True, "queue": doc.get("queue"),
                "busy": doc.get("busy"), "analysed": doc.get("analysed"), "errors": doc.get("errors")}


def _int_param(p, key, default, lo, hi):
    try:
        v = int(p.get(key, default))
    except (TypeError, ValueError):
        raise ApiError(0, f"{key} must be an integer")
    return max(lo, min(hi, v))


class App(LibraryMixin):
    def __init__(self, music_dir, data_dir, port):
        self.music_dir, self.data_dir, self.port = music_dir, data_dir, port
        self.db_path = os.path.join(data_dir, "neon-core.db")
        self.db = init_db(self.db_path, music_dir)
        self.db_lock = threading.Lock()
        with self.db_lock:
            migrate_password_hashes(self.db, data_dir)   # schema v6: SystemExit if it cannot
        self.verified = VerifiedCache()
        self._bootstrap_user()
        self.scanner = scanner.Scanner(self.db_path)
        self.remote = RemoteStatus()
        # in-process ingest: the gate is called with the internal token, the scan is requested
        # through self.scanner — no Subsonic call and no user credential anywhere
        self.ingest = ingest.Ingester(
            os.path.join(data_dir, "ingest-state.json"), self.scanner, self._ingest_settings,
            ingest.GateClient(FP_GATE_URL, os.environ.get("NEON_INTERNAL_TOKEN", "")))
        # Soulseek: the Core signs in to slskd and keeps the token here; the browser never gets it
        self.soulseek = soulseek.Broker(self.soulseek_config)
        # synced lyrics: the Core asks LRCLIB and caches in lyrics_cache; the browser never calls out
        self.lyrics = lyrics.Lyrics()
        # outgoing email (password-reset codes): the send function and how it is run are attributes
        # so tests can substitute them; a reset code is sent off the request thread
        self.send_mail = mailer.send_mail
        self.run_mail = lambda fn: threading.Thread(target=fn, name="mail", daemon=True).start()

    def lyrics_doc(self, p):
        """GET /api/lyrics?path=<library-relative path>: any signed-in user. 400 on a malformed
        path, 404 when it is not a present library track; an LRCLIB failure is NOT an error here
        (200, found false, unavailable true) so the client just shows nothing."""
        try:
            path = lyrics.clean_path(p.get("path"))
        except ValueError as e:
            raise ApiError(0, str(e))
        doc = self.lyrics.lookup(self.db, self.db_lock, path)
        if doc is None:
            raise ApiError(70, "no such track in the library")
        return doc

    def track_doc(self, p, user):
        """GET /api/track?id=<track id>: everything known about one track, any signed-in user (it
        resolves library data, so never open). 404 (70) for an unknown id; a missing track is still
        described (file.missing = true). Never a blob: peaks / fingerprint / embedding / sonic_code
        are reported as presence (+ size) only, embedded lyrics as a boolean, the path is the
        library-relative one."""
        tid = (p.get("id") or "").strip()
        if not tid:
            raise ApiError(0, "Required parameter is missing: id")   # 400, not 10 (→ 401)
        with self.db_lock:
            t = self.db.execute(
                "SELECT t.*, al.art_sha1 AS al_art, al.album_artist_id AS al_artist_id, "
                "al.name AS al_name FROM track t LEFT JOIN album al ON al.id = t.album_id WHERE t.id = ?",
                (tid,)).fetchone()
            if t is None:
                raise ApiError(70, "Track not found")
            a = self.db.execute(
                "SELECT length(peaks) AS peaks_n, buckets, fingerprint IS NOT NULL AND fingerprint != '' "
                "AS has_fp, length(fingerprint) AS fp_n, fp_duration, length(sonic_code) AS sonic_n, "
                "analyzed_at, error, loudness_lufs, true_peak_dbfs, loudness_range, loudness_at, "
                "loudness_error, rg_track_gain_c, rg_track_peak_c, rg_album_gain_c, rg_album_peak_c, bpm, "
                "musical_key, style, danceability, length(embedding) AS emb_n, sonic_at, sonic_error "
                "FROM track_analysis WHERE track_id = ?", (tid,)).fetchone()
            an = self.db.execute(
                "SELECT starred_at, rating, play_count, play_date FROM annotation "
                "WHERE user_id = ? AND item_type = 'track' AND item_id = ?", (user["id"], tid)).fetchone()
            genres = [r[0] for r in self.db.execute(
                "SELECT g.name FROM track_genre tg JOIN genre g ON g.id = tg.genre_id "
                "WHERE tg.track_id = ? ORDER BY tg.position", (tid,))]
            parts = self.db.execute(
                "SELECT ta.role, ta.sub_role, ta.artist_id, r.name FROM track_artist ta "
                "JOIN artist r ON r.id = ta.artist_id WHERE ta.track_id = ? ORDER BY ta.role, ta.position",
                (tid,)).fetchall()

        def ts(v):
            return library.iso(v) if v else None

        try:
            isrc = [x for x in json.loads(t["isrc"] or "[]") if x]
        except ValueError:
            isrc = []
        cover = (library.cover_id("mf", tid, t["art_sha1"])
                 or library.cover_id("al", t["album_id"], t["al_art"]))
        album_artist = next(({"id": r["artist_id"], "name": r["name"]} for r in parts
                             if r["role"] == "albumartist"), None)
        doc = {
            "id": tid,
            "coverArt": cover,
            "identity": {
                "title": t["title"], "subtitle": t["subtitle"],
                "artist": t["artist_display"], "artistId": t["artist_id"],
                "artists": [{"id": r["artist_id"], "name": r["name"]} for r in parts if r["role"] == "artist"],
                "album": t["album_name"], "albumId": t["album_id"],
                "albumArtist": t["album_artist_display"],
                "albumArtistId": album_artist["id"] if album_artist else t["al_artist_id"],
                "composer": t["composer_display"],
                "contributors": [dict({"role": r["role"], "id": r["artist_id"], "name": r["name"]},
                                      **({"subRole": r["sub_role"]} if r["sub_role"] else {}))
                                 for r in parts if r["role"] not in ("artist", "albumartist")],
                "track": t["track_no"], "disc": t["disc_no"], "discSubtitle": t["disc_subtitle"],
                "year": t["year"], "releaseDate": t["release_date"], "originalDate": t["original_date"],
                "compilation": bool(t["compilation"]), "genres": genres, "bpmTag": t["bpm"],
                "comment": t["comment"], "isrc": isrc, "explicitStatus": t["explicit_status"],
                "musicBrainzRecordingId": t["mbz_recording_id"],
                "musicBrainzReleaseTrackId": t["mbz_release_track_id"],
                "musicBrainzAlbumId": t["mbz_album_id"],
                "hasEmbeddedLyrics": bool(t["lyrics_embedded"]),
                "hasEmbeddedArt": bool(t["has_embedded_art"]),
            },
            "file": {
                "path": t["path"],            # library-relative, as stored; never the server path
                "suffix": t["suffix"], "contentType": t["content_type"], "codec": t["codec"],
                "duration": t["duration"], "bitRate": t["bit_rate"], "sampleRate": t["sample_rate"],
                "bitDepth": t["bit_depth"], "channels": t["channels"], "size": t["size"],
                "added": ts(t["birth"]), "updated": ts(t["updated"]),
                "missing": bool(t["missing"]), "missingSince": ts(t["missing_since"]),
            },
            "replayGain": {
                "tag": {"trackGain": t["rg_track_gain"], "trackPeak": t["rg_track_peak"],
                        "albumGain": t["rg_album_gain"], "albumPeak": t["rg_album_peak"]},
                "computed": {k2: (a[k] if a else None) for k, k2 in (
                    ("rg_track_gain_c", "trackGain"), ("rg_track_peak_c", "trackPeak"),
                    ("rg_album_gain_c", "albumGain"), ("rg_album_peak_c", "albumPeak"))},
            },
            "analysis": None,
            "library": {
                "added": ts(t["birth"]),
                "playCount": an["play_count"] if an else 0,
                "lastPlayed": ts(an["play_date"]) if an else None,
                "starred": ts(an["starred_at"]) if an else None,
                "rating": an["rating"] if an else 0,
            },
        }
        if a is not None:
            try:
                styles = [{"name": s.get("name"), "p": s.get("p")}
                          for s in json.loads(a["style"] or "[]") if isinstance(s, dict)]
            except ValueError:
                styles = []
            doc["analysis"] = {
                "loudnessLufs": a["loudness_lufs"], "truePeakDbfs": a["true_peak_dbfs"],
                "loudnessRange": a["loudness_range"], "loudnessAt": ts(a["loudness_at"]),
                "loudnessError": a["loudness_error"],
                "bpm": a["bpm"], "key": a["musical_key"], "danceability": a["danceability"],
                "styles": styles, "sonicAt": ts(a["sonic_at"]), "sonicError": a["sonic_error"],
                "hasWaveform": bool(a["peaks_n"]), "waveformBytes": a["peaks_n"] or 0,
                "waveformBuckets": a["buckets"] if a["peaks_n"] else None,
                "hasFingerprint": bool(a["has_fp"]), "fingerprintBytes": a["fp_n"] or 0,
                "fingerprintDuration": a["fp_duration"],
                "hasSonicCode": bool(a["sonic_n"]),
                "hasEmbedding": bool(a["emb_n"]), "embeddingBytes": a["emb_n"] or 0,
                "analyzedAt": ts(a["analyzed_at"]), "error": a["error"],
            }
        return doc

    def soulseek_config(self):
        return {k[len("soulseek."):]: self.setting(k) for k in SOULSEEK_KEYS}

    def start_background(self, scan_on_start=True):
        """Startup quick scan (SPEC §3.2) and the scan.schedule timer."""
        if scan_on_start:
            self.scanner.request(full=False, reason="startup")
        threading.Thread(target=self._schedule_loop, name="neon-core-schedule", daemon=True).start()
        self.watcher = scanner.DirWatcher(self.db_path, self.scanner)
        threading.Thread(target=self.watcher.loop, name="neon-core-watch", daemon=True).start()
        threading.Thread(target=self.ingest.loop, name="neon-core-ingest", daemon=True).start()

    def _ingest_settings(self):
        keys = INGEST_KEYS + ("library.paths",)
        with self.db_lock:
            rows = self.db.execute("SELECT k, v FROM settings WHERE k IN (%s)"
                                   % ",".join("?" * len(keys)), keys).fetchall()
        out = {k: SETTINGS_SCHEMA[k]["default"] for k in keys}
        out.update({r["k"]: json.loads(r["v"]) for r in rows})
        return out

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
            self.db.execute('INSERT INTO "user"(username, password_hash, is_admin, created) '
                            'VALUES (?, ?, 1, ?)', (name, hash_password(pw), int(time.time())))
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
        pw = p.get("p")
        if pw is None:
            if p.get("t") is not None or p.get("s") is not None:
                # Token auth needs the plaintext on the server (t = md5(password + s)); passwords are
                # stored one-way (SPEC §6.4). Code 41 makes clients fall back to p= (plaintext auth).
                raise ApiError(41, "Token authentication not supported for LDAP users")
            raise ApiError(10, "Required parameter is missing: p")
        if login_blocked(u, ip):
            raise ApiError(40, "Wrong username or password")
        if pw.startswith("enc:"):
            try:
                pw = bytes.fromhex(pw[4:]).decode("utf-8")
            except ValueError:
                pw = None
        with self.db_lock:
            row = self.db.execute('SELECT * FROM "user" WHERE username=?', (u,)).fetchone()
        ok = False
        if pw is not None:
            if row is None:
                verify_password(_dummy_hash(), pw)      # same cost as a real check: no user enumeration
            else:
                ok = self.password_matches(row, pw)
                if not ok:  # API key as password
                    h = hashlib.sha256(pw.encode()).hexdigest()
                    with self.db_lock:
                        ok = self.db.execute(
                            "SELECT 1 FROM api_key WHERE key_sha256=? AND user_id=? "
                            "AND revoked IS NULL", (h, row["id"])).fetchone() is not None
        if not ok:
            login_failed(u, ip)
            raise ApiError(40, "Wrong username or password")
        return row

    def password_matches(self, row, candidate):
        """The login path's password check: scrypt-verify `candidate` against row["password_hash"]
        (constant-time). A verified pair is cached (keyed by a keyed hash of the candidate) while the
        stored hash is unchanged. Used by authenticate(), /api/login and change-password."""
        stored = row["password_hash"]
        if not stored or not isinstance(candidate, str):
            return False
        if self.verified.hit(row["id"], candidate, stored):
            return True
        if verify_password(stored, candidate):
            self.verified.add(row["id"], candidate, stored)
            return True
        return False

    def login(self, body, ip):
        """POST /api/login: verify {username, password} (same lockout as Subsonic auth).
        Returns the user row; the caller mints the session."""
        if not isinstance(body, dict):
            raise ApiError(0, 'body must be {"username": "...", "password": "..."}')
        u, pw = body.get("username"), body.get("password")
        if not isinstance(u, str) or not u or not isinstance(pw, str) or not pw:
            raise ApiError(10, "username and password are required")
        if login_blocked(u, ip):
            raise ApiError(40, "Wrong username or password")
        row = self._user_row(u)
        if row is None:
            verify_password(_dummy_hash(), pw)
        if row is None or not self.password_matches(row, pw):
            login_failed(u, ip)
            raise ApiError(40, "Wrong username or password")
        log.info("auth: %r signed in (web session) from %s", u, ip)
        return row

    # --- first-party web sessions (SPEC §6.11) ----------------------------
    def create_session(self, user_id, user_agent=""):
        """Mint a session; returns the cookie value. Only its sha256 is stored. Sweeps expired rows."""
        token = secrets.token_urlsafe(32)
        now = int(time.time())
        with self.db_lock, self.db:
            self.db.execute("DELETE FROM session WHERE expires <= ?", (now,))
            self.db.execute("INSERT INTO session(token_sha256, user_id, created, expires, last_seen, user_agent) "
                            "VALUES (?, ?, ?, ?, ?, ?)", (_sha256(token), user_id, now,
                                                         now + SESSION_TTL_S, now, (user_agent or "")[:256]))
        return token

    def resolve_session(self, token):
        """The user row for a valid session cookie value, else None. Sliding expiry: each use (at most
        once a minute) moves `expires` to now + SESSION_TTL_S, capped at created + SESSION_MAX_S.
        The row is re-read every time, so the cookie never carries more than the user row says."""
        if not token or len(token) > 128:
            return None
        h = _sha256(token)
        now = int(time.time())
        with self.db_lock, self.db:
            s = self.db.execute("SELECT user_id, created, expires, last_seen FROM session WHERE token_sha256 = ?",
                                (h,)).fetchone()
            if s is None:
                return None
            if s["expires"] <= now:
                self.db.execute("DELETE FROM session WHERE token_sha256 = ?", (h,))
                return None
            if s["last_seen"] is None or now - s["last_seen"] >= 60:
                self.db.execute("UPDATE session SET last_seen = ?, expires = ? WHERE token_sha256 = ?",
                                (now, min(now + SESSION_TTL_S, s["created"] + SESSION_MAX_S), h))
            return self.db.execute('SELECT * FROM "user" WHERE id = ?', (s["user_id"],)).fetchone()

    def session_expires(self, token):
        with self.db_lock:
            r = self.db.execute("SELECT expires FROM session WHERE token_sha256 = ?", (_sha256(token),)).fetchone()
        return r[0] if r else 0

    def delete_session(self, token):
        with self.db_lock, self.db:
            self.db.execute("DELETE FROM session WHERE token_sha256 = ?", (_sha256(token),))

    def revoke_sessions(self, username, keep_token=None):
        """Sign out every web session of `username` (except `keep_token`): after a password change."""
        keep = _sha256(keep_token) if keep_token else ""
        with self.db_lock, self.db:
            self.db.execute('DELETE FROM session WHERE token_sha256 <> ? AND user_id = '
                            '(SELECT id FROM "user" WHERE username = ?)', (keep, username))

    def authenticate_request(self, p, ip, cookie_token):
        """Auth precedence for /api/ and /rest/: a valid session cookie → that user; else the
        credentials in the request (u/p, apiKey). Returns (user_row, via_cookie)."""
        if cookie_token:
            row = self.resolve_session(cookie_token)
            if row is not None:
                return row, True
            if not any(k in p for k in ("u", "apiKey")):
                raise ApiError(40, "Your session has expired or was signed out: sign in again")
        return self.authenticate(p, ip), False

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

    def profile_doc(self, username, prefix=""):
        """prefix: the validated X-Forwarded-Prefix (Handler.url_prefix), "" on direct access. avatarUrl
        goes into an <img src>, so it must carry the prefix itself."""
        from urllib.parse import quote
        r = self._user_row(username)
        if r is None:
            raise ApiError(70, "User not found")
        url = (f"{prefix}/api/avatar/{quote(r['username'], safe='')}?v={r['avatar_sha1'][:8]}"
               if r["avatar_sha1"] else "")
        return {"username": r["username"], "name": r["name"], "email": r["email"],
                "isAdmin": bool(r["is_admin"]), "hasAvatar": bool(r["avatar_sha1"]),
                "avatarUrl": url, "prefs": self.user_prefs(r)}

    def put_profile(self, user, body, prefix="", ip=None):
        """Partial update of name / email / prefs. Validates everything first (all or nothing).
        Changing the email needs "currentPassword" too: reset codes go to that address, so a
        borrowed session must not be able to redirect them (same check and throttle as
        change_own_password). An unchanged email, name and prefs need no password."""
        if not isinstance(body, dict) or not body:
            raise ApiError(0, 'body must be a JSON object with any of "name", "email", "prefs"')
        body = dict(body)
        current = body.pop("currentPassword", None)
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
            row = self._user_row(user["username"])
            if row is not None and email != (row["email"] or ""):
                if not isinstance(current, str) or not current:
                    raise ApiError(50, "currentPassword is required to change the email address")
                if login_blocked(user["username"], ip):
                    raise ApiError(40, "Wrong username or password")
                if not self.password_matches(row, current):
                    login_failed(user["username"], ip)   # same throttle and lockout as a failed login
                    raise ApiError(50, "current password is incorrect")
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
        return self.profile_doc(user["username"], prefix)

    def set_password(self, username, new_password, by, keep_session=None):
        """Hash and store a new password for `username`, sign out that user's other web sessions
        (all but `keep_session`), then clear that user's throttle."""
        validate_new_password(new_password)
        hashed = hash_password(new_password)
        with self.db_lock, self.db:
            n = self.db.execute('UPDATE "user" SET password_hash = ?, password_enc = NULL WHERE username = ?',
                                (hashed, username)).rowcount
        if not n:
            raise ApiError(70, "User not found")
        self.revoke_sessions(username, keep_session)
        clear_throttle(username)
        log.info("password of %s changed by %s", username, by)

    # --- self-service reset by emailed code (SPEC §6.9a) -------------------
    def smtp_config(self):
        return {k[len("smtp."):]: self.setting(k) for k in SMTP_KEYS}

    def forgot_password(self, body, ip):
        """POST /api/forgot. The caller always gets the same {"ok": true}: whether the user exists,
        has an email, SMTP is configured, a limit was hit or the send failed is never revealed. The
        email goes out on another thread, so the response time does not reveal it either."""
        if not isinstance(body, dict) or not isinstance(body.get("username"), str):
            raise ApiError(0, 'body must be {"username": "..."}')
        username = body["username"]
        generic = {"ok": True}
        if not username or len(username) > 256:
            return generic
        if _throttled((ip, "forgot")):
            log.info("reset: forgot-password requests from %s throttled", ip)
            return generic
        _record_fail((ip, "forgot"))
        cfg = self.smtp_config()
        if not mailer.configured(cfg):
            return generic
        row = self._user_row(username)
        email = (row["email"] or "").strip() if row is not None else ""
        if not email:
            return generic
        if not reset_send_allowed(username):
            log.info("reset: code for %r not sent again yet (per-user send limit)", username)
            return generic
        code = f"{secrets.randbelow(1000000):06d}"
        now = int(time.time())
        with self.db_lock, self.db:
            self.db.execute("DELETE FROM password_reset WHERE expires <= ? AND "
                            "(ticket_expires IS NULL OR ticket_expires <= ?)", (now, now))
            self.db.execute("INSERT OR REPLACE INTO password_reset(username, code_hash, expires, attempts, "
                            "ticket_hash, ticket_expires, created) VALUES (?, ?, ?, 0, NULL, NULL, ?)",
                            (username, reset_code_hash(username, code), now + RESET_CODE_TTL_S, now))
        self.run_mail(lambda: self._send_reset_code(cfg, email, username, code))
        return generic

    def _send_reset_code(self, cfg, email, username, code):
        try:
            mailer.send_reset_code(cfg, email, username, code, RESET_CODE_TTL_S // 60, send=self.send_mail)
            log.info("reset: code emailed to the address of %r", username)     # never the code
        except Exception as e:          # never surfaces to the caller, who already has {"ok": true}
            log.warning("reset: could not email the code for %r: %s", username,
                        e.message if isinstance(e, mailer.MailError) else e)

    def verify_reset_code(self, body, ip):
        """POST /api/reset/verify: a correct, unexpired code is exchanged (once) for a ticket. Every
        failure has the same message; RESET_MAX_ATTEMPTS wrong codes burn the pending reset."""
        if not isinstance(body, dict) or not isinstance(body.get("username"), str) \
                or not isinstance(body.get("code"), str):
            raise ApiError(0, 'body must be {"username": "...", "code": "..."}')
        username = body["username"]
        code = "".join(body["code"].split())          # "123 456" is accepted as typed
        if _throttled((ip, "reset-verify")):
            raise ApiError(0, RESET_BAD_CODE)
        now = int(time.time())
        ticket = None
        with self.db_lock, self.db:
            r = self.db.execute("SELECT code_hash, expires, attempts FROM password_reset WHERE username = ?",
                                (username,)).fetchone()
            if r is not None and r["code_hash"] and r["expires"] > now:
                if hmac.compare_digest(r["code_hash"], reset_code_hash(username, code)):
                    ticket = secrets.token_urlsafe(32)
                    self.db.execute("UPDATE password_reset SET code_hash = NULL, ticket_hash = ?, "
                                    "ticket_expires = ? WHERE username = ?",
                                    (_sha256(ticket), now + RESET_TICKET_TTL_S, username))
                elif r["attempts"] + 1 >= RESET_MAX_ATTEMPTS:
                    self.db.execute("DELETE FROM password_reset WHERE username = ?", (username,))
                    log.warning("reset: pending reset for %r burned after %d wrong codes (latest from %s)",
                                username, RESET_MAX_ATTEMPTS, ip)
                else:
                    self.db.execute("UPDATE password_reset SET attempts = attempts + 1 WHERE username = ?",
                                    (username,))
            elif r is not None and r["code_hash"]:      # expired: drop it
                self.db.execute("DELETE FROM password_reset WHERE username = ?", (username,))
        if ticket is None:
            _record_fail((ip, "reset-verify"))
            raise ApiError(0, RESET_BAD_CODE)
        log.info("reset: code for %r verified from %s", username, ip)
        return {"ok": True, "ticket": ticket}

    def finish_reset(self, body, ip):
        """POST /api/reset: the ticket from /api/reset/verify (and nothing else) sets a new password
        through set_password, which ends every session of the user and clears the throttle. A
        password the policy refuses leaves the ticket usable, so the user can try again."""
        if not isinstance(body, dict):
            raise ApiError(0, 'body must be {"ticket": "...", "newPassword": "..."}')
        ticket, new = body.get("ticket"), body.get("newPassword")
        if not isinstance(ticket, str) or not 16 <= len(ticket) <= 128:
            raise ApiError(0, RESET_BAD_TICKET)
        h = _sha256(ticket)
        now = int(time.time())
        with self.db_lock:
            r = self.db.execute("SELECT username, ticket_hash, ticket_expires FROM password_reset "
                                "WHERE ticket_hash = ?", (h,)).fetchone()
        if r is None or not hmac.compare_digest(r["ticket_hash"], h) or r["ticket_expires"] <= now:
            raise ApiError(0, RESET_BAD_TICKET)
        validate_new_password(new)                    # before the ticket is used up
        with self.db_lock, self.db:                   # consume: exactly one caller wins
            n = self.db.execute("DELETE FROM password_reset WHERE ticket_hash = ? AND ticket_expires > ?",
                                (h, now)).rowcount
        if n != 1:
            raise ApiError(0, RESET_BAD_TICKET)
        self.set_password(r["username"], new, by="email-reset", keep_session=None)
        log.info("reset: password of %r set with an emailed code (from %s)", r["username"], ip)
        return {"ok": True}

    def smtp_test(self):
        """POST /api/smtp/test (admin): a live connect + login + send to smtp.from_address, with the
        saved settings. Works before smtp.enabled is switched on, so it can be checked first."""
        cfg = self.smtp_config()
        if not cfg["host"] or not cfg["from_address"]:
            raise ApiError(0, "Set and save smtp.host and smtp.from_address first")
        mailer.send_test(cfg, send=self.send_mail)
        log.info("smtp: test email sent to smtp.from_address")
        return {"ok": True, "message": f"Test email sent to {cfg['from_address']}"}

    def change_own_password(self, user, body, ip, keep_session=None):
        if not isinstance(body, dict):
            raise ApiError(0, 'body must be {"currentPassword": "...", "newPassword": "..."}')
        cur, new = body.get("currentPassword"), body.get("newPassword")
        if not isinstance(cur, str) or not cur:
            raise ApiError(0, "currentPassword is required")
        validate_new_password(new)
        if login_blocked(user["username"], ip):
            raise ApiError(40, "Wrong username or password")
        row = self._user_row(user["username"])
        if row is None or not self.password_matches(row, cur):
            login_failed(user["username"], ip)   # same throttle and lockout as a failed login
            raise ApiError(0, "current password is incorrect")
        self.set_password(user["username"], new, user["username"], keep_session)
        return {"ok": True}

    def set_avatar(self, user, body, prefix=""):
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
        return self.profile_doc(user["username"], prefix)

    def delete_avatar(self, user, prefix=""):
        with self.db_lock, self.db:
            self.db.execute("DELETE FROM user_avatar WHERE username = ?", (user["username"],))
            self.db.execute('UPDATE "user" SET avatar_sha1 = NULL WHERE id = ?', (user["id"],))
        return self.profile_doc(user["username"], prefix)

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


    # --- processing coverage (admin) -------------------------------------
    def processing_running(self, live, titles):
        """The live pass from the scanner's state. `current` only when the state names a track."""
        idle = {"pass": None, "current": None, "done": 0, "total": 0, "startedAt": None,
                "etaSeconds": None, "ratePerMinute": None}
        now_m, now = time.monotonic(), time.time()
        if live.get("scanning") or live.get("phase") == "tags":
            sm = live.get("started_mono")
            # the tag pass walks the tree: no total is known in advance, so no rate/ETA
            return dict(idle, **{"pass": "scan", "done": live.get("count", 0), "total": None,
                                 "startedAt": int(now - (now_m - sm)) if sm else None})
        if live.get("phase") != "peaks":
            return idle
        done, pending = live.get("analysisDone", 0), live.get("analysisPending", 0)
        cur_id = live.get("analysisCurrent")
        cur = None
        if cur_id is not None:
            t = titles.get(cur_id)
            cur = {"id": cur_id, "title": t[0] if t else None, "artist": t[1] if t else None}
        sm = live.get("analysisStartedMono")
        elapsed = (now_m - sm) if sm else 0
        rate = eta = None
        if done > 0 and elapsed >= 1:      # a real rate only after real work
            rate = done / elapsed
            eta = int(round(pending / rate)) if pending else 0
        return {"pass": "analysis", "current": cur, "done": done, "total": done + pending,
                "startedAt": live.get("analysisStarted"), "etaSeconds": eta,
                "ratePerMinute": round(rate * 60, 1) if rate else None}

    def processing(self, p, cookie):
        """GET /api/processing: per-pass coverage of every present track (admin only).
        One SQL query for the whole library; waveform coverage from the fp-gate (cached);
        waveform is None (unknown) — never False — when the gate cannot be asked."""
        offset = _int_param(p, "offset", 0, 0, 10**9)
        limit = _int_param(p, "limit", PROCESSING_LIMIT_DEFAULT, 1, PROCESSING_LIMIT_MAX)
        only_incomplete = str(p.get("incomplete", "")).lower() in ("1", "true", "yes")
        q = str(p.get("q", "")).strip().lower()
        gate = self.remote.gate(cookie)
        wf = gate["rel"] if gate is not None else None
        with self.db_lock:
            rows = self.db.execute(
                "SELECT t.id, t.path, t.title, t.artist_display, t.album_name, "
                " a.loudness_at IS NOT NULL AS l, a.sonic_at IS NOT NULL AS s, "
                " a.loudness_error, a.sonic_error FROM track t "
                "LEFT JOIN track_analysis a ON a.track_id = t.id WHERE t.missing = 0 "
                "ORDER BY t.artist_display COLLATE NOCASE, t.title COLLATE NOCASE, t.seq").fetchall()
        live = self.scanner.snapshot()
        summary = {"tracks": len(rows), "waveform": None if wf is None else 0, "loudness": 0,
                   "sonic": 0, "loudnessErrors": 0, "sonicErrors": 0,
                   "waveformIndexed": gate["indexed"] if gate else None,
                   "waveformWithoutPeaks": gate["withoutPeaks"] if gate else None}
        out, titles = [], {}
        for r in rows:
            w = None if wf is None else (r["path"] in wf)
            l_err = None if r["l"] else r["loudness_error"]
            s_err = None if r["s"] else r["sonic_error"]
            summary["waveform"] = summary["waveform"] + 1 if w else summary["waveform"]
            summary["loudness"] += bool(r["l"])
            summary["sonic"] += bool(r["s"])
            summary["loudnessErrors"] += l_err is not None
            summary["sonicErrors"] += s_err is not None
            titles[r["id"]] = (r["title"], r["artist_display"])
            if only_incomplete and not (w is False or not r["l"] or not r["s"]):
                continue
            if q and q not in (r["title"] or "").lower() and q not in (r["artist_display"] or "").lower():
                continue
            out.append({"id": r["id"], "title": r["title"], "artist": r["artist_display"],
                        "album": r["album_name"], "waveform": w, "loudness": bool(r["l"]),
                        "sonic": bool(r["s"]), "loudnessError": l_err, "sonicError": s_err})
        crawl = gate["crawl"] if gate else {}
        return {"summary": summary,
                "running": self.processing_running(live, titles),
                "ingest": self.ingest.snapshot(),
                "essentia": self.remote.essentia(),
                "crawl": {"reachable": gate is not None, "running": crawl.get("running"),
                          "lastStart": crawl.get("lastStart"), "lastEnd": crawl.get("lastEnd"),
                          "added": crawl.get("added"), "removed": crawl.get("removed"),
                          "interval": crawl.get("interval")},
                "tracks": out[offset:offset + limit], "total": len(out),
                "offset": offset, "limit": limit}

    # --- admin JSON API (SPEC §6.7) ------------------------------------
    def settings_doc(self, auto=None):
        """`auto`: values derived from the request for settings whose empty value means "automatic"
        (ui.client_url), shown by the settings page as the field's placeholder."""
        with self.db_lock:
            rows = self.db.execute("SELECT k, v FROM settings").fetchall()
            users = self.db.execute('SELECT username, name, is_admin FROM "user" '
                                    'ORDER BY username COLLATE NOCASE').fetchall()
        vals = {r["k"]: json.loads(r["v"]) for r in rows if r["k"] in SETTINGS_SCHEMA}
        for k in SECRET_KEYS:                    # write-only: whether it is set, never the value
            vals[k] = {"set": bool(vals.get(k))}
        return {"settings": vals,
                "schema": {k: {kk: vv for kk, vv in v.items()} for k, v in SETTINGS_SCHEMA.items()},
                "users": [{"username": u["username"], "name": u["name"],
                           "isAdmin": bool(u["is_admin"])} for u in users],
                "rescanOnChange": {k: ("full" if v else "quick") for k, v in RESCAN_ON_CHANGE.items()},
                "scan": self.scan_status()["scanStatus"],
                "auto": dict(auto or {})}

    def put_settings(self, body, admin, auto=None):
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
        # A stored secret belongs to the address it was entered for: when that address changes, the
        # old secret is cleared (unless this same PUT supplies a new one), so the Core never sends it
        # to a host an admin just chose. The slskd token goes with soulseek.reset() below.
        for addr, secrets_ in SECRET_OWNER.items():
            if addr in clean and clean[addr] != before.get(addr, SETTINGS_SCHEMA[addr]["default"]):
                for k in secrets_:
                    if k not in clean and before.get(k):
                        clean[k] = ""
        check_soulseek({k[len("soulseek."):]: clean.get(k, before.get(k, SETTINGS_SCHEMA[k]["default"]))
                        for k in SOULSEEK_KEYS})
        check_smtp({k[len("smtp."):]: clean.get(k, before.get(k, SETTINGS_SCHEMA[k]["default"]))
                    for k in SMTP_KEYS})
        changed = [k for k in clean if before.get(k) != clean[k]]
        with self.db_lock, self.db:
            for k, v in clean.items():
                self.db.execute("INSERT INTO settings(k, v, updated, updated_by) VALUES (?, ?, ?, ?) "
                                "ON CONFLICT(k) DO UPDATE SET v=excluded.v, updated=excluded.updated, "
                                "updated_by=excluded.updated_by",
                                (k, json.dumps(v), now, admin["username"]))
        log.info("settings changed by %s: %s", admin["username"], sorted(clean))   # names only
        # Re-rooting or re-keying the library schedules a scan (SPEC §2.16): tracks of a removed
        # root are marked missing by that scan, an added root is walked, and a re-added root's
        # tracks (missing=1) are re-read regardless of (size, mtime). Visible in getScanStatus
        # as scanning/scanQueued with scanReason "settings: <keys>".
        if any(k in SOULSEEK_KEYS for k in changed):
            self.soulseek.reset()                # new address or credential: sign in afresh
        rescan = [k for k in changed if k in RESCAN_ON_CHANGE]
        if rescan:
            self.scanner.request(full=any(RESCAN_ON_CHANGE[k] for k in rescan),
                                 reason="settings: " + ", ".join(sorted(rescan)))
        return self.settings_doc(auto)

    @staticmethod
    def _user_json(r):
        return {"username": r["username"], "name": r["name"], "email": r["email"],
                "isAdmin": bool(r["is_admin"]), "hasPassword": bool(r["password_hash"]),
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
        hashed = hash_password(password)
        with self.db_lock:
            if self.db.in_transaction:
                self.db.commit()
            self.db.execute("BEGIN IMMEDIATE")
            try:
                n = self.db.execute('SELECT count(*) FROM "user"').fetchone()[0]
                done = self.db.execute("SELECT v FROM meta WHERE k = 'onboarding_done'").fetchone()
                if n or (done and done[0]):
                    raise ApiError(50, "onboarding is closed: a user already exists")
                self.db.execute('INSERT INTO "user"(username, password_hash, is_admin, created) '
                                'VALUES (?, ?, 1, ?)', (username, hashed, int(time.time())))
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

API_HTTP_STATUS = {10: 401, 40: 401, 41: 401, 43: 401, 44: 401, 50: 403, 70: 404, 0: 400}

# --- web sessions (SPEC §6.11) ---------------------------------------------
SESSION_COOKIE = "neon_session"
SESSION_TTL_S = 30 * 86400          # sliding: refreshed on use
SESSION_MAX_S = 90 * 86400          # absolute cap from creation
CSRF_HEADER = "X-Neon-Session"      # required (value "1") on cookie-authenticated state changes
# Subsonic endpoints a session cookie does not stand in for: they change a credential, so a borrowed
# or stolen session must not be enough. Subsonic apps send u/p (or an apiKey) anyway; the web
# clients change passwords through /api/profile/password, which asks for the current one.
REST_NO_COOKIE = {"changePassword"}
# Subsonic endpoints that change state: with cookie auth they need CSRF_HEADER like /api/ writes.
REST_WRITES = {"star", "unstar", "setRating", "scrobble", "changePassword", "startScan",
               "createPlaylist", "updatePlaylist", "deletePlaylist", "savePlayQueue",
               "savePlayQueueByIndex", "createBookmark", "deleteBookmark", "reportPlayback",
               "createInternetRadioStation", "updateInternetRadioStation", "deleteInternetRadioStation",
               "createShare", "updateShare", "deleteShare", "jukeboxControl"}


def _sha256(s):
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


def cookie_value(header, name=SESSION_COOKIE):
    """The first `name` value in a Cookie header (no SimpleCookie: it rejects whole headers on
    one odd cookie from another app on the same host). Only URL-safe base64 is accepted."""
    for part in (header or "").split(";"):
        k, sep, v = part.strip().partition("=")
        if sep and k == name:
            v = v.strip().strip('"')
            if 16 <= len(v) <= 128 and all(c.isalnum() or c in "-_" for c in v):
                return v
            return None
    return None


_REDACT = __import__("re").compile(r"(?i)([?&](?:p|t|s|apiKey|password)=)[^&\s\"]*")


def _redact(line):
    """Never log credentials: p, t, s and apiKey query values are masked."""
    return _REDACT.sub(r"\1***", line)


_UI_CACHE = {}
_PREFIX_RE = __import__("re").compile(r"/[A-Za-z0-9._-]*")


def clean_prefix(raw):
    """Validate an X-Forwarded-Prefix value. The header is attacker-controlled (the Core is reachable
    directly), so only a single path segment of [A-Za-z0-9._-] is accepted; anything else is "".
    "" also means "no prefix": direct access behaves exactly as without a proxy."""
    v = (raw or "").split(",")[0].strip()
    if v.endswith("/"):
        v = v[:-1]                                   # one trailing slash; "//" stays invalid
    if len(v) > 64 or not _PREFIX_RE.fullmatch(v) or v in ("/.", "/.."):
        return ""
    return v


def base_script(prefix):
    """<script> carrying the prefix for the page's JS. json.dumps + escaping '<' keeps any value
    inside the string literal (belt and braces on top of clean_prefix)."""
    js = json.dumps(prefix).replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")
    return f"<script>window.NEON_BASE = {js};</script>"


def ui_html():
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "neon_ui.html")
    st = os.stat(path)
    if _UI_CACHE.get("mtime") != st.st_mtime_ns:
        with open(path, "rb") as f:
            _UI_CACHE.update(mtime=st.st_mtime_ns, data=f.read())
    return _UI_CACHE["data"]


def client_link_html(app, prefix="", scheme="http", host=""):
    """The link to the music client (setting ui.client_url), rendered into the page by the server.
    Before onboarding, or set to "off": nothing at all (no dead link). Served under a proxy prefix,
    the client is the site root of the same origin, so link "/" (survives a tunnel hostname).
    Otherwise unset ("") = automatic: derived_client_url(scheme, host) from the request; any other
    value is a pinned URL and is used as is."""
    if not app.user_count():
        return ""
    url = app.setting("ui.client_url")
    if url == CLIENT_URL_OFF:
        return ""
    if prefix:
        url = "/"
    elif not url:
        url = derived_client_url(scheme, host)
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
# Signed-out self-service password reset by emailed code (SPEC §6.9a)
RESET_PATHS = ("/api/forgot", "/api/reset/verify", "/api/reset")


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

    def _body_length(self):
        """The request's Content-Length, parsed once for every route that reads a body, BEFORE any
        authentication: (n, None) with n >= 0, or (None, (status, message)) — 400 when the header is
        not a non-negative decimal integer (int() alone would accept "-1", "+5" and "1_0", and a
        negative n would read to EOF), 411 when POST/PUT carry none. The body cannot be framed
        after a refusal, so the connection is closed."""
        raw = self.headers.get("Content-Length")
        if raw is None:
            if self.command in ("POST", "PUT"):
                self.close_connection = True
                return None, (411, "Content-Length is required")
            return 0, None
        raw = raw.strip()
        if not raw.isdigit() or not raw.isascii() or len(raw) > 18:
            self.close_connection = True
            return None, (400, "invalid Content-Length")
        return int(raw), None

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

    def _json(self, status, obj, headers=None):
        data = json.dumps(obj).encode()
        self.send_response(status)
        self._cors()
        for k, v in (headers or {}).items():
            self.send_header(k, v)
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
        n, bad = self._body_length()
        if bad:
            return self._json(bad[0], {"error": {"code": 0, "message": bad[1]}})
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
                doc = self.app.onboard(body)
                row = self.app._user_row(doc["username"])     # signed in as the new admin at once
                token = self.app.create_session(row["id"], self.headers.get("User-Agent", ""))
                return self._json(200, doc, {"Set-Cookie": self._session_cookie(token, SESSION_TTL_S),
                                             "Cache-Control": "no-store"})
            if path in ("/api/login", "/api/logout", "/api/session"):
                return self._session_route(m, path, body)
            if path in RESET_PATHS:          # signed-out self-service reset (SPEC §6.9a): no cookie needed
                return self._reset_route(m, path, body)
            no_users = self.app.user_count() == 0
            if path == "/api/browse" and m == "GET" and no_users:
                return self._json(200, scanner.browse(self.app.browse_root(), p.get("path", "")))
            tok = self._cookie_token()
            if not tok and not any(k in p for k in ("u", "apiKey")):
                raise ApiError(10, "Required parameter is missing: u (or apiKey), or sign in")
            user, via_cookie = self.app.authenticate_request(p, self.client_address[0], tok)
            if via_cookie and m not in ("GET", "HEAD"):
                self._require_csrf_header()
            # self-service tier: any signed-in user, acting on their own account only
            if path in SELF_SERVICE_PATHS or path.startswith("/api/avatar/"):
                return self._self_service(m, path, body, user, tok if via_cookie else None)
            if path == "/api/lyrics" and m == "GET":     # any signed-in user (lyrics.py)
                return self._json(200, self.app.lyrics_doc(p), {"Cache-Control": "private, no-store"})
            if path == "/api/track" and m == "GET":      # any signed-in user: one track's details
                return self._json(200, self.app.track_doc(p, user), {"Cache-Control": "private, no-store"})
            if not user["is_admin"]:
                raise ApiError(50, "User not authorized: admin only")
            if path == "/api/browse" and m == "GET":
                return self._json(200, scanner.browse(self.app.browse_root(), p.get("path", "")))
            if path == "/api/settings" and m == "GET":
                return self._json(200, self.app.settings_doc(self._settings_auto()))
            if path == "/api/settings" and m == "PUT":
                return self._json(200, self.app.put_settings(body, user, self._settings_auto()))
            if path == "/api/scan" and m == "GET":     # the web UI's progress poll, works with /rest/ off
                return self._json(200, {"scanStatus": self.app.scan_status()["scanStatus"]})
            if path == "/api/scan" and m == "POST":
                full = bool((body or {}).get("fullScan", False)) if isinstance(body, dict) else False
                return self._json(200, {"scanStatus": self.app.start_scan(full)["scanStatus"]})
            if path == "/api/smtp/test" and m == "POST":
                return self._json(200, self.app.smtp_test(), {"Cache-Control": "no-store"})
            if path == "/api/soulseek" or path.startswith("/api/soulseek/"):
                return self._soulseek(m, path[len("/api/soulseek"):], body)
            if path == "/api/users" and m == "GET":
                return self._json(200, self.app.list_users())
            if path == "/api/processing" and m == "GET":
                return self._json(200, self.app.processing(p, tok), {"Cache-Control": "no-store"})
            if path.startswith("/api/users/") and m == "PUT":
                from urllib.parse import unquote
                return self._json(200, self.app.set_admin(unquote(path[len("/api/users/"):]),
                                                          body, user))
            return self._json(404, {"error": {"code": 70, "message": "no such API endpoint"}})
        except scanner.BrowseError as e:
            return self._json(e.http, {"error": {"code": e.code, "message": str(e)}})
        except soulseek.SoulseekError as e:      # non-fatal, shown by the client; no secret in it
            return self._json(e.http, {"error": {"code": 0, "message": e.message}})
        except mailer.MailError as e:            # the SMTP test failed; the message has no password
            return self._json(502, {"error": {"code": 0, "message": e.message}})
        except ApiError as e:
            return self._json(API_HTTP_STATUS.get(e.code, 400),
                              {"error": {"code": e.code, "message": e.message}})
        except Exception as e:
            log.exception("error in %s %s", self.command, path)
            return self._json(500, {"error": {"code": 0, "message": f"internal error: {e}"}})

    # --- Soulseek broker (soulseek.py) --------------------------------------
    def _soulseek(self, m, rest, body):
        """/api/soulseek            GET: status (never the address's credential or token)
        /api/soulseek/connect       POST: the Core signs in to slskd
        /api/soulseek/disconnect    POST: the Core drops its slskd token
        /api/soulseek/v0/<path>     slskd's /api/v0/<path>, whitelisted (soulseek.clean_path)"""
        b = self.app.soulseek
        nostore = {"Cache-Control": "no-store"}
        if rest == "" and m == "GET":
            return self._json(200, b.status(), nostore)
        if rest == "/connect" and m == "POST":
            return self._json(200, b.connect(), nostore)
        if rest == "/disconnect" and m == "POST":
            return self._json(200, b.disconnect(), nostore)
        if rest.startswith("/v0/"):
            # the raw request path, not a decoded one: "%2e%2e" or "%2f" is refused, not unwrapped
            raw = urlsplit(self.path).path
            sub = raw[raw.index("/api/soulseek/v0/") + len("/api/soulseek/v0/"):].rstrip("/")
            st, data = b.forward(m, sub, body)
            self.send_response(st)
            self._cors()
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)
            return None
        return self._json(404, {"error": {"code": 70, "message": "no such Soulseek endpoint"}})

    # --- web sessions (SPEC §6.11) ---------------------------------------
    def _cookie_token(self):
        return cookie_value(self.headers.get("Cookie"))

    def url_prefix(self):
        """Validated X-Forwarded-Prefix (e.g. /core behind the client's nginx); "" when absent/invalid."""
        return clean_prefix(self.headers.get("X-Forwarded-Prefix"))

    def _is_tls(self):
        proto = (self.headers.get("X-Forwarded-Proto") or "").split(",")[0].strip().lower()
        return proto == "https" or hasattr(self.connection, "getpeercert")

    def _scheme(self):
        return "https" if self._is_tls() else "http"

    def _settings_auto(self):
        """What the "automatic" settings resolve to for this request (the settings page placeholder)."""
        url = "/" if self.url_prefix() else derived_client_url(self._scheme(), self.headers.get("Host"))
        return {"ui.client_url": url}

    def _session_cookie(self, value, max_age):
        parts = [f"{SESSION_COOKIE}={value}", "HttpOnly", "SameSite=Strict", "Path=/", f"Max-Age={int(max_age)}"]
        if self._is_tls():
            parts.append("Secure")
        return "; ".join(parts)

    def _require_csrf_header(self):
        """Cookie-authenticated state changes need X-Neon-Session: 1. A cross-site page cannot set a
        custom header without a CORS preflight, which this server never grants with credentials."""
        if (self.headers.get(CSRF_HEADER) or "").strip() != "1":
            raise ApiError(50, f"missing {CSRF_HEADER}: 1 header (required on cookie-authenticated changes)")

    def _session_route(self, m, path, body):
        app, ip = self.app, self.client_address[0]
        nostore = {"Cache-Control": "no-store"}
        tok = self._cookie_token()
        if path == "/api/login" and m == "POST":
            row = app.login(body, ip)
            if tok:                                    # replacing a session: drop the old row
                app.delete_session(tok)
            token = app.create_session(row["id"], self.headers.get("User-Agent", ""))
            return self._json(200, app.profile_doc(row["username"], self.url_prefix()),
                              {"Set-Cookie": self._session_cookie(token, SESSION_TTL_S), **nostore})
        if path == "/api/session" and m in ("GET", "HEAD"):
            row = app.resolve_session(tok) if tok else None
            if row is None:
                hdr = {"Set-Cookie": self._session_cookie("", 0), **nostore} if tok else nostore
                return self._json(401, {"error": {"code": 40, "message": "not signed in"}}, hdr)
            left = max(0, app.session_expires(tok) - int(time.time()))   # re-send: the browser slides too
            return self._json(200, app.profile_doc(row["username"], self.url_prefix()),
                              {"Set-Cookie": self._session_cookie(tok, left), **nostore})
        if path == "/api/logout" and m == "POST":
            row = app.resolve_session(tok) if tok else None
            if row is not None:
                self._require_csrf_header()
                app.delete_session(tok)
                log.info("auth: %r signed out (web session)", row["username"])
            return self._json(200, {"ok": True}, {"Set-Cookie": self._session_cookie("", 0), **nostore})
        return self._json(405, {"error": {"code": 0, "message": f"{m} is not allowed on {path}"}})

    def _reset_route(self, m, path, body):
        """Pre-auth like /api/login, plus X-Neon-Session: 1 is required: a cross-site form cannot
        send it (no CORS preflight grants it), so another site cannot make this server send mail."""
        nostore = {"Cache-Control": "no-store"}
        if m != "POST":
            return self._json(405, {"error": {"code": 0, "message": f"{m} is not allowed on {path}"}}, nostore)
        self._require_csrf_header()
        ip = self.client_address[0]
        if path == "/api/forgot":
            return self._json(200, self.app.forgot_password(body, ip), nostore)
        if path == "/api/reset/verify":
            return self._json(200, self.app.verify_reset_code(body, ip), nostore)
        return self._json(200, self.app.finish_reset(body, ip), nostore)

    def _self_service(self, m, path, body, user, session_token=None):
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
                return self._json(200, app.profile_doc(user["username"], self.url_prefix()))
            return self._json(200, app.put_profile(user, body, self.url_prefix(), self.client_address[0]))
        if path == "/api/profile/password":   # keeps the session that made the change, ends the others
            return self._json(200, app.change_own_password(user, body, self.client_address[0], session_token))
        if m == "POST":
            return self._json(200, app.set_avatar(user, body, self.url_prefix()))
        return self._json(200, app.delete_avatar(user, self.url_prefix()))

    def _ui(self):
        prefix = self.url_prefix()
        data = (ui_html().replace(b"<!--base-->", base_script(prefix).encode("utf-8"))
                .replace(b"<!--client-link-->", client_link_html(self.app, prefix, self._scheme(),
                                                                 self.headers.get("Host") or "").encode("utf-8")))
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
            n, bad = self._body_length()
            if bad:
                return self._status_only(bad[0])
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
            # a valid neon_session cookie (the first-party web client) stands in for u/p (SPEC §6.11),
            # except on REST_NO_COOKIE: there the cookie is ignored and only u/p or apiKey count
            tok = self._cookie_token()
            if name in REST_NO_COOKIE:
                if not any(k in p for k in ("u", "apiKey")):
                    raise ApiError(10, f"{name} needs the account's credentials in the request (u and p, "
                                       "or apiKey): a signed-in session is not enough")
                tok = None
            user, via_cookie = self.app.authenticate_request(p, self.client_address[0], tok)
            if via_cookie and name in REST_WRITES:
                self._require_csrf_header()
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


def _cli_db(data_dir, music_dir):
    db_path = os.path.join(data_dir, "neon-core.db")
    if not os.path.exists(db_path):
        print(f"no database at {db_path}. Open the web UI to onboard.", file=sys.stderr)
        return None
    return init_db(db_path, music_dir)


def cli_reset_password(data_dir, music_dir, username=None, stream=None):
    """`neon_core.py --reset-password [username]` (alias `user reset-password`): no login needed
    (SPEC §6.9). Opens the DB directly, stores a scrypt hash of a fresh random password, prints the
    block to stdout, and also to the server process's stdout (/proc/1/fd/1) when run with
    `docker exec`, so it lands in `docker logs neon-core` too. Returns the process exit code.
    Works even when the legacy password key is lost: the other rows are left for the migration."""
    conn = _cli_db(data_dir, music_dir)
    if conn is None:
        return 2
    try:
        migrate_password_hashes(conn, data_dir, require_key=False)
        name, pw = reset_password(conn, username)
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


def cli_set_password(data_dir, music_dir, username, password=None):
    """`neon_core.py user set-password USERNAME`: read the new password (twice from a terminal, else
    one line of stdin), store its scrypt hash, sign out the user's web sessions. Never echoed."""
    if password is None:
        if sys.stdin.isatty():
            import getpass
            password = getpass.getpass(f"new password for {username}: ")
            if getpass.getpass("again: ") != password:
                print("the passwords do not match; nothing changed", file=sys.stderr)
                return 1
        else:
            password = sys.stdin.readline().rstrip("\r\n")
    try:
        validate_new_password(password)
    except ApiError as e:
        print(f"refused: {e.message}", file=sys.stderr)
        return 1
    conn = _cli_db(data_dir, music_dir)
    if conn is None:
        return 2
    try:
        migrate_password_hashes(conn, data_dir, require_key=False)
        with conn:
            row = conn.execute('SELECT id FROM "user" WHERE username = ?', (username,)).fetchone()
            if row is None:
                print(f"no user {username!r}", file=sys.stderr)
                return 1
            conn.execute('UPDATE "user" SET password_hash = ?, password_enc = NULL WHERE id = ?',
                         (hash_password(password), row[0]))
            conn.execute("DELETE FROM session WHERE user_id = ?", (row[0],))
    finally:
        conn.close()
    clear_throttle(username)
    print(f"password of {username} set (stored as a one-way scrypt hash)")
    return 0


def cli_migrate_hashes(data_dir, music_dir, dry_run=False):
    """`neon_core.py migrate-hashes [--dry-run]`: the startup migration, on demand (SPEC §6.4)."""
    db_path = os.path.join(data_dir, "neon-core.db")
    if not os.path.exists(db_path):
        print(f"no database at {db_path}; nothing to migrate", file=sys.stderr)
        return 2
    conn = connect(db_path) if dry_run else init_db(db_path, music_dir)   # dry run: no schema change
    try:
        n = migrate_password_hashes(conn, data_dir, dry_run=dry_run, out=print)
    finally:
        conn.close()
    if not n:
        print("nothing to migrate: every password is already a one-way hash")
    return 0


def main(argv=None):
    import argparse
    ap = argparse.ArgumentParser(description="Neon-Core server",
                                 epilog="With no command: run the server.")
    ap.add_argument("--reset-password", nargs="?", const="", metavar="USERNAME",
                    help="set a new random password for USERNAME (default: the first admin), "
                         "print it to stdout, and exit. Needs no login.")
    sub = ap.add_subparsers(dest="cmd")
    up = sub.add_parser("user", help="user accounts (console, no login needed)")
    usub = up.add_subparsers(dest="ucmd", required=True)
    sp = usub.add_parser("set-password", help="set USERNAME's password (read from the terminal or stdin)")
    sp.add_argument("username")
    rp = usub.add_parser("reset-password", help="same as --reset-password")
    rp.add_argument("username", nargs="?")
    mh = sub.add_parser("migrate-hashes", help="turn legacy encrypted passwords into scrypt hashes "
                                               "(also runs automatically at startup)")
    mh.add_argument("--dry-run", action="store_true", help="report only; write nothing")
    args = ap.parse_args(argv)
    logging.basicConfig(level=os.environ.get("NEON_CORE_LOGLEVEL", "INFO").upper(),
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    music = os.path.abspath(os.environ.get("NEON_CORE_MUSIC", "/music"))
    data = os.path.abspath(os.environ.get("NEON_CORE_DATA", "/data"))
    if args.reset_password is not None:
        return cli_reset_password(data, music, args.reset_password or None)
    if args.cmd == "user" and args.ucmd == "reset-password":
        return cli_reset_password(data, music, args.username or None)
    if args.cmd == "user" and args.ucmd == "set-password":
        return cli_set_password(data, music, args.username)
    if args.cmd == "migrate-hashes":
        return cli_migrate_hashes(data, music, args.dry_run)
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
