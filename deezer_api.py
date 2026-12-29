#!/usr/bin/env python3
"""neontune-deezer: the Deezer extraction pipeline, owned by neontune.

Stdlib + pymysql. All configuration comes from the environment, falling back to
a JSON config file (DEEZER_API_CONFIG, default /data/config.json) and then to
built-in defaults. No credential is ever written into this file.

Endpoints
  GET  /                      -> AzuraCast listener request page
  GET  /api/np                -> now playing
  GET  /api/history           -> recently played (+ has_file for the delete button)
  GET  /api/upnext            -> next track
  GET  /api/queue             -> pending AzuraCast requests
  GET  /api/library?q=        -> AzuraCast library search
  GET  /api/deezer?q=         -> flat Deezer track search (request page)
  GET  /api/deezer/search?q=  -> Deezer search: tracks, artists, albums
  GET  /api/deezer/artist/ID  -> artist + albums + top tracks
  GET  /api/deezer/album/ID   -> album with its tracks
  GET  /api/deezer/similar?artist=&limit=20
                              -> Quick list: top tracks of related artists, round-robin,
                                 deduped, preview-only (max 50; cached 10 min per artist)
                                 {"tracks":[{id,title,artist,album,duration,cover,preview,link}],
                                  "seed":{"artist","artistId"|null},"reason":str|null}
  GET  /api/deezer/genres     -> Deezer genre list (id 0 "All" excluded)
  GET  /api/deezer/genre/ID/albums|tracks -> genre chart (via /chart/ID/...)
  GET  /api/deezer/hot?limit=100&index=0&genre=ID
                              -> chart tracks by chart position (global, or genre-scoped)
                                 {"tracks", "next": int|null, "genre": id|null}
  GET  /api/downloads         -> persisted download state
  GET  /api/arl/status        -> {"status": "missing"|"valid"|"invalid"|"unknown"}
                                 (no auth; "unknown" = inconclusive check, NOT bad)
  POST /api/arl               -> body {"arl"} + neon_session cookie + X-Neon-Session: 1
                                 (legacy: {"arl","u","t","s"}) -> {"status": "ok"|"invalid"}
                                 (admin only; 403 otherwise)
  POST /api/local-request     -> body {"unique_id"} or {"artist","title"}
  POST /api/deezer-request    -> body {"artist","title","deezer_url"}
  POST /api/delete-history    -> body {"artist","title"}

The ARL is never returned in any response and never logged.

Setting the ARL is admin-only. Every POST /api/arl is authorised by asking
the music server itself whether the supplied Subsonic credentials belong to an admin
(getScanStatus is admin-only) — the same check as admin_api.py. A
client-supplied admin flag is never trusted.
"""
import abc
import hashlib
import http.cookiejar
import json
import os
import re
import sqlite3
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


def log(msg):
    print(msg, file=sys.stdout, flush=True)


# ── Config ───────────────────────────────────────────────────────────────────

CONFIG_FILE = os.environ.get("DEEZER_API_CONFIG", "/data/config.json")


def _load_file_config(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        log("WARN   config %s unreadable: %s" % (path, e))
        return {}
    if not isinstance(data, dict):
        log("WARN   config %s is not a JSON object; ignored" % path)
        return {}
    return data


_FILE_CONFIG = _load_file_config(CONFIG_FILE)


def cfg(key, default=""):
    """Environment wins, then the config file, then the default."""
    value = os.environ.get(key)
    if value:
        return value
    value = _FILE_CONFIG.get(key)
    if value is None or value == "":
        return default
    return str(value)


PORT = int(cfg("PORT", "9091"))
EXTRACTOR = cfg("EXTRACTOR", "deemix")
ARL_FILE = cfg("ARL_FILE", "/data/arl")
STATE_DB = cfg("STATE_DB", "/data/state.db")
# The LIBRARY root, read for ownership only: scan_for_new_downloads() / _root_mp3s() (what is
# already owned) and delete_track()'s *.deleted rename. This service never writes audio: deemix
# (DEEMIX_URL, its own container) writes each download to ITS downloadLocation, which is set in
# deemix, not here. Point that at deemix's mount of the fp-gate staging ROOT (/mnt/music/staging);
# the gate moves the file to the library root, where scan_for_new_downloads() sees it as before.
# Never repoint MUSIC_DIR at staging: ownership checks would then miss the whole library.
MUSIC_DIR = cfg("MUSIC_DIR", "/music")
AZURA_URL = cfg("AZURA_URL", "http://azuracast").rstrip("/")
AZURA_API_KEY = cfg("AZURA_API_KEY", "")
AZURA_DB_HOST = cfg("AZURA_DB_HOST", "azuracast")
AZURA_DB_PORT = int(cfg("AZURA_DB_PORT", "3306"))
AZURA_DB_USER = cfg("AZURA_DB_USER", "azuracast")
AZURA_DB_PASSWORD = cfg("AZURA_DB_PASSWORD", "")
AZURA_DB_NAME = cfg("AZURA_DB_NAME", "azuracast")
AZURA_STORAGE_LOCATION_ID = int(cfg("AZURA_STORAGE_LOCATION_ID", "3"))
STATION_ID = int(cfg("STATION_ID", "1"))
STREAM_URL = cfg("STREAM_URL", "/radio.mp3")
DEEZER_API_BASE = cfg("DEEZER_API_BASE", "https://api.deezer.com").rstrip("/")
DEEZER_CACHE_TTL = int(cfg("DEEZER_CACHE_TTL", "300"))
SYNC_INTERVAL = int(cfg("SYNC_INTERVAL", "5"))
STALE_AFTER = int(cfg("STALE_AFTER", "1800"))
NAVIDROME_URL = cfg("NAVIDROME_URL", "http://172.16.16.246:4533").rstrip("/")
ARL_STATUS_TTL = int(cfg("ARL_STATUS_TTL", "60"))
DEEZER_GW_URL = cfg("DEEZER_GW_URL", "https://www.deezer.com/ajax/gw-light.php")

HTTP_TIMEOUT = 10
MAX_BODY = 64 * 1024
NAVIDROME_TIMEOUT = 30
SUBSONIC_CLIENT = "neontune-deezer"
SUBSONIC_API_VERSION = "1.16.1"
REQUEST_SPACING = 150  # seconds between auto-requests of new downloads (AzuraCast rate limit)


# ── Extractor interface ──────────────────────────────────────────────────────

class Extractor(abc.ABC):
    """A backend that turns a Deezer URL into a downloaded file. Where the file is written is the
    backend's own setting (deemix: downloadLocation), not MUSIC_DIR; see the note at MUSIC_DIR.

    Job refs are opaque strings owned by the extractor. list_queue() maps each
    ref it still knows about to {"state", "progress", "error"}, where state is
    one of queued | downloading | done | failed.
    """

    @abc.abstractmethod
    def set_credential(self, credential):
        """Set the credential ensure_authenticated() will use (no network)."""

    @abc.abstractmethod
    def check_credential(self, credential):
        """Side-effect-free check. True / False, or None if it can't tell."""

    @abc.abstractmethod
    def login(self, credential):
        """Authenticate with credential and keep the session. Returns bool."""

    @abc.abstractmethod
    def ensure_authenticated(self):
        """Make sure a session exists, logging in with the current credential."""

    @abc.abstractmethod
    def enqueue(self, url):
        """Queue a download. Returns a job ref, or None on failure."""

    @abc.abstractmethod
    def list_queue(self):
        """Returns {job_ref: {"state", "progress", "error"}}, or None on error."""


class DeemixExtractor(Extractor):
    """Deemix web API. /api/loginArl returns a connect.sid session cookie that
    every later call must carry, so one cookie jar is kept for the lifetime of
    the extractor and re-login happens only when deemix says we're logged out.
    """

    # Deemix LoginStatus: 1 SUCCESS, 2 ALREADY_LOGGED, 3 FORCED_SUCCESS
    _LOGIN_OK = (1, 2, 3)
    _GW_URL = (DEEZER_GW_URL
               + "?method=deezer.getUserData&input=3&api_version=1.0&api_token=")

    def __init__(self, base_url, bitrate=1):
        self.base_url = base_url.rstrip("/")
        self.bitrate = bitrate
        self._credential = ""
        self._authed = False
        self._lock = threading.Lock()
        self._new_session()

    @classmethod
    def from_config(cls):
        return cls(cfg("DEEMIX_URL", "http://deemix:6595"), int(cfg("DEEMIX_BITRATE", "1")))

    def set_credential(self, credential):
        with self._lock:
            if credential != self._credential:
                self._credential = credential or ""
                self._authed = False

    def _new_session(self):
        self._opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))

    def _call(self, path, body=None):
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(self.base_url + path, data=data,
                                     headers={"Content-Type": "application/json"})
        with self._opener.open(req, timeout=HTTP_TIMEOUT) as resp:
            text = resp.read().decode("utf-8")
        return json.loads(text) if text else None

    def check_credential(self, credential):
        if not credential:
            return False
        req = urllib.request.Request(self._GW_URL, data=b"{}", headers={
            "Cookie": "arl=" + credential,
            "Content-Type": "application/json",
            "User-Agent": "Mozilla/5.0",
        })
        try:
            with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            user_id = data["results"]["USER"]["USER_ID"]
        except (urllib.error.URLError, OSError, ValueError, KeyError, TypeError) as e:
            log("WARN   credential check inconclusive: %s" % type(e).__name__)
            return None
        try:
            return int(user_id) != 0
        except (TypeError, ValueError):
            return None

    def login(self, credential):
        """Returns True / False, or None if deemix is unreachable."""
        if not credential:
            return False
        with self._lock:
            self._new_session()
            try:
                data = self._call("/api/loginArl", {"arl": credential})
            except (urllib.error.URLError, OSError, ValueError) as e:
                log("ERROR  deemix login: %s" % e)
                self._authed = False
                return None
            # The response echoes the ARL back — only the status is read from it.
            ok = isinstance(data, dict) and data.get("status") in self._LOGIN_OK
            self._authed = ok
            if ok:
                self._credential = credential
            return ok

    def ensure_authenticated(self):
        if self._authed:
            return True
        return bool(self.login(self._credential))

    @staticmethod
    def _parse_url(url):
        m = re.match(r"^https?://(?:www\.)?deezer\.com/(?:[a-z]{2}(?:-[a-z]{2})?/)?"
                     r"(track|album|playlist)/(\d+)", url or "")
        return (m.group(1), m.group(2)) if m else (None, None)

    def enqueue(self, url):
        kind, item_id = self._parse_url(url)
        if not kind:
            return None
        for attempt in (1, 2):
            if not self.ensure_authenticated():
                return None
            try:
                data = self._call("/api/addToQueue", {"url": url, "bitrate": self.bitrate})
            except urllib.error.HTTPError as e:
                if e.code in (401, 403) and attempt == 1:
                    self._authed = False
                    continue
                log("ERROR  deemix addToQueue: HTTP %s" % e.code)
                return None
            except (urllib.error.URLError, OSError, ValueError) as e:
                log("ERROR  deemix addToQueue: %s" % e)
                return None
            if isinstance(data, dict) and data.get("result"):
                return self._uuid_from(data) or "%s_%s_%s" % (kind, item_id, self.bitrate)
            if isinstance(data, dict) and data.get("errid") == "NotLoggedIn" and attempt == 1:
                self._authed = False
                continue
            log("ERROR  deemix addToQueue rejected: %s" % (data or {}).get("errid"))
            return None
        return None

    @staticmethod
    def _uuid_from(data):
        obj = (data.get("data") or {}).get("obj")
        if isinstance(obj, list) and obj and isinstance(obj[0], dict):
            obj = obj[0]
        return obj.get("uuid") if isinstance(obj, dict) else None

    @staticmethod
    def _map_item(item):
        status = item.get("status") or ""
        size = item.get("size") or 0
        downloaded = item.get("downloaded") or 0
        failed = item.get("failed") or 0
        try:
            progress = float(item.get("progress") or 0)
        except (TypeError, ValueError):
            progress = 0.0
        error = None
        if status == "completed":
            state = "done"
        elif status == "withErrors":
            state = "done" if downloaded else "failed"
        elif status == "failed":
            state = "failed"
        elif size and downloaded + failed >= size:
            state = "done" if downloaded else "failed"
        elif status == "downloading" or progress > 0:
            state = "downloading"
        else:
            state = "queued"
        if state == "failed":
            errs = item.get("errors") or []
            if errs and isinstance(errs[0], dict):
                error = errs[0].get("message") or errs[0].get("errid")
            error = error or "download failed"
        if state == "done":
            progress = 100.0
        return {"state": state, "progress": round(progress, 1), "error": error}

    def list_queue(self):
        if not self.ensure_authenticated():
            return None
        try:
            data = self._call("/api/getQueue")
        except (urllib.error.URLError, OSError, ValueError) as e:
            log("ERROR  deemix getQueue: %s" % e)
            if isinstance(e, urllib.error.HTTPError) and e.code in (401, 403):
                self._authed = False
            return None
        queue = (data or {}).get("queue") or {}
        return {ref: self._map_item(item) for ref, item in queue.items() if isinstance(item, dict)}


EXTRACTORS = {"deemix": DeemixExtractor}


def make_extractor(name):
    try:
        return EXTRACTORS[name].from_config()
    except KeyError:
        raise SystemExit("unknown EXTRACTOR %r (have: %s)" % (name, ", ".join(EXTRACTORS)))


# ── Download state store ─────────────────────────────────────────────────────

STATES = ("queued", "downloading", "done", "failed")
ACTIVE_STATES = ("queued", "downloading")


class DownloadStore:
    """SQLite-backed per-download state. Survives restarts."""

    _COLUMNS = ("id", "artist", "title", "deezer_url", "state", "progress", "error",
                "job_ref", "created_at", "updated_at")

    def __init__(self, path):
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        self._lock = threading.Lock()
        self._db = sqlite3.connect(path, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        with self._lock, self._db:
            self._db.execute("PRAGMA journal_mode=WAL")
            self._db.execute("""
                CREATE TABLE IF NOT EXISTS downloads (
                    id          INTEGER PRIMARY KEY AUTOINCREMENT,
                    artist      TEXT NOT NULL DEFAULT '',
                    title       TEXT NOT NULL DEFAULT '',
                    deezer_url  TEXT NOT NULL,
                    state       TEXT NOT NULL CHECK (state IN ('queued','downloading','done','failed')),
                    progress    REAL NOT NULL DEFAULT 0,
                    error       TEXT,
                    job_ref     TEXT,
                    created_at  INTEGER NOT NULL,
                    updated_at  INTEGER NOT NULL
                )""")
            self._db.execute("CREATE INDEX IF NOT EXISTS downloads_state ON downloads(state)")
            self._db.execute("CREATE INDEX IF NOT EXISTS downloads_url ON downloads(deezer_url)")

    def _row(self, row):
        return {k: row[k] for k in self._COLUMNS} if row else None

    def create(self, artist, title, deezer_url, state="queued", job_ref=None, error=None):
        now = int(time.time())
        with self._lock, self._db:
            cur = self._db.execute(
                "INSERT INTO downloads (artist, title, deezer_url, state, progress, error, job_ref,"
                " created_at, updated_at) VALUES (?, ?, ?, ?, 0, ?, ?, ?, ?)",
                (artist, title, deezer_url, state, error, job_ref, now, now))
            row_id = cur.lastrowid
        return self.get(row_id)

    def get(self, row_id):
        with self._lock:
            row = self._db.execute("SELECT * FROM downloads WHERE id=?", (row_id,)).fetchone()
        return self._row(row)

    def find_active(self, deezer_url):
        with self._lock:
            row = self._db.execute(
                "SELECT * FROM downloads WHERE deezer_url=? AND state IN ('queued','downloading')"
                " ORDER BY id DESC LIMIT 1", (deezer_url,)).fetchone()
        return self._row(row)

    def list(self, limit=100, state=None):
        sql, args = "SELECT * FROM downloads", []
        if state:
            sql += " WHERE state=?"
            args.append(state)
        sql += " ORDER BY id DESC LIMIT ?"
        args.append(limit)
        with self._lock:
            rows = self._db.execute(sql, args).fetchall()
        return [self._row(r) for r in rows]

    def active(self):
        with self._lock:
            rows = self._db.execute(
                "SELECT * FROM downloads WHERE state IN ('queued','downloading') ORDER BY id").fetchall()
        return [self._row(r) for r in rows]

    def update(self, row_id, **fields):
        allowed = {k: v for k, v in fields.items() if k in ("state", "progress", "error", "job_ref")}
        if "state" in allowed and allowed["state"] not in STATES:
            raise ValueError("bad state %r" % allowed["state"])
        if not allowed:
            return
        sets = ", ".join("%s=?" % k for k in allowed)
        args = list(allowed.values()) + [int(time.time()), row_id]
        with self._lock, self._db:
            self._db.execute("UPDATE downloads SET %s, updated_at=? WHERE id=?" % sets, args)

    def close(self):
        with self._lock:
            self._db.close()


def sync_downloads(store, extractor, now=None):
    """Fold the extractor's queue into the store. One pass."""
    active = store.active()
    if not active:
        return
    queue = extractor.list_queue()
    if queue is None:
        return
    now = now or time.time()
    for row in active:
        info = queue.get(row["job_ref"]) if row["job_ref"] else None
        if info:
            if (info["state"], info["progress"], info["error"]) != (row["state"], row["progress"], row["error"]):
                store.update(row["id"], **info)
        elif row["state"] == "downloading" and row["progress"] >= 100:
            store.update(row["id"], state="done")
        elif now - row["updated_at"] > STALE_AFTER:
            store.update(row["id"], state="failed", error="no longer in the download queue")


def sync_loop(store, extractor):
    while True:
        time.sleep(SYNC_INTERVAL)
        try:
            sync_downloads(store, extractor)
        except Exception as e:  # keep the thread alive whatever happens
            log("ERROR  sync_downloads: %s" % e)


# ── Music server (admin check) ──────────────────────────────────────────────────

def subsonic_call(endpoint, u, t, s, cookie=None):
    """Call a Subsonic endpoint as the caller: with their session cookie when given, else u/t/s.
    Returns (status, error_message_or_None)."""
    q = {"v": SUBSONIC_API_VERSION, "c": SUBSONIC_CLIENT, "f": "json"}
    if not cookie:
        q.update(u=u, t=t, s=s)
    url = "%s/rest/%s?%s" % (NAVIDROME_URL, endpoint, urllib.parse.urlencode(q))
    req = urllib.request.Request(url, headers={"Cookie": "%s=%s" % (SESSION_COOKIE, cookie)} if cookie else {})
    try:
        with urllib.request.urlopen(req, timeout=NAVIDROME_TIMEOUT) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, OSError, ValueError) as e:
        return "error", str(e)
    body = data.get("subsonic-response") if isinstance(data, dict) else None
    if not isinstance(body, dict):
        return "error", "not a subsonic response"
    status = body.get("status")
    if status == "ok":
        return "ok", None
    err = body.get("error") or {}
    return status or "error", err.get("message") if isinstance(err, dict) else str(err)


def is_admin(u, t, s, cookie=None):
    status, _ = subsonic_call("getScanStatus", u, t, s, cookie)
    return status == "ok"


# The neontune web client signs in to Neon-Core with an HttpOnly session cookie (SPEC §6.11). The
# browser sends it here too (same origin via nginx); it is forwarded to the music server, which
# decides. Without it, legacy Subsonic u/t/s are forwarded (works only against Navidrome: Neon-Core
# refuses token auth with error 41). Cookie-authenticated POSTs must carry X-Neon-Session: 1 (CSRF).
SESSION_COOKIE = "neon_session"


def session_cookie(headers):
    """The neon_session cookie value from a request's headers, or None."""
    for part in (headers.get("Cookie") or "").split(";"):
        k, sep, v = part.strip().partition("=")
        if sep and k == SESSION_COOKIE:
            v = v.strip()
            return v if 16 <= len(v) <= 128 and all(c.isalnum() or c in "-_" for c in v) else None
    return None


def csrf_ok(headers):
    return (headers.get("X-Neon-Session") or "").strip() == "1"


# ── ARL lifecycle ────────────────────────────────────────────────────────────

class ArlStore:
    """Holds the one ARL shared by every user. A persisted ARL_FILE (set via
    POST /api/arl) wins over the ARL config key. The file lives outside the
    repo (a mounted volume) and is written 0600.

    Status is one of: missing | valid | invalid | unknown.

    Validity is sticky. Once the ARL validates, that fact is persisted next to
    it (<ARL_FILE>.state, 0600, holding a SHA-256 fingerprint of the ARL —
    never the ARL itself), so a restart with the same ARL is valid straight
    away. After that, only a definitive rejection by Deezer
    (check_credential() -> False) can move it to invalid. An inconclusive
    check (None: network error, flaky gateway, unparseable reply) never
    downgrades a known-valid ARL; it is logged and "valid" keeps being served.
    """

    STATUS_TTL = ARL_STATUS_TTL

    def __init__(self, path, initial=""):
        self.path = path
        self.state_path = path + ".state"
        self._lock = threading.Lock()
        self._value = self._read() or initial or ""
        self._status = ("unknown", 0.0)
        if self._value and self._load_state() == ("valid", self._fp(self._value)):
            self._status = ("valid", time.time())
            log("ARL    persisted state: valid (same ARL) — no live check needed")

    @staticmethod
    def _fp(value):
        return hashlib.sha256(value.encode("utf-8")).hexdigest()

    def _read(self):
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                return f.read().strip()
        except OSError:
            return ""

    def _load_state(self):
        try:
            with open(self.state_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            return (data.get("status"), data.get("fp"))
        except (OSError, ValueError, AttributeError):
            return (None, None)

    @staticmethod
    def _write_0600(path, text):
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        tmp = path + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, path)

    def _persist_state(self, status, value):
        """Record the last DEFINITIVE result (valid/invalid) for this ARL."""
        try:
            self._write_0600(self.state_path, json.dumps(
                {"status": status, "fp": self._fp(value), "at": int(time.time())}) + "\n")
        except OSError as e:
            log("WARN   ARL state not persisted: %s" % e.strerror)

    def get(self):
        with self._lock:
            return self._value

    def save(self, value):
        self._write_0600(self.path, value + "\n")
        with self._lock:
            self._value = value
            self._status = ("valid", time.time())
            self._persist_state("valid", value)

    def status(self, extractor):
        with self._lock:
            value = self._value
            cached, at = self._status
        if not value:
            return "missing"
        if cached != "unknown" and time.time() - at < self.STATUS_TTL:
            return cached
        ok = extractor.check_credential(value)
        with self._lock:
            if self._value != value:  # ARL replaced while we were checking
                return self._status[0]
            if ok is None:
                known = self._status[0]
                if known in ("valid", "invalid"):
                    # Inconclusive never overrides a definitive result: it must
                    # not downgrade a known-valid ARL (nor un-flag a rejected one).
                    log("ARL    re-check inconclusive; keeping known status %s" % known)
                    self._status = (known, time.time())
                    return known
                self._status = ("unknown", time.time())
                return "unknown"
            result = "valid" if ok else "invalid"
            if result != self._status[0]:
                log("ARL    status %s -> %s" % (self._status[0], result))
            self._status = (result, time.time())
            self._persist_state(result, value)
            return result


ARL_RE = re.compile(r"^[A-Za-z0-9]{32,1024}$")


# ── Deezer public API (browse only) ──────────────────────────────────────────

class TTLCache:
    def __init__(self, ttl, max_items=512):
        self.ttl = ttl
        self.max_items = max_items
        self._lock = threading.Lock()
        self._data = {}

    def get(self, key, default=None):
        with self._lock:
            hit = self._data.get(key)
            if hit and hit[0] > time.time():
                return hit[1]
            self._data.pop(key, None)
            return default

    def put(self, key, value):
        with self._lock:
            if len(self._data) >= self.max_items:
                now = time.time()
                self._data = {k: v for k, v in self._data.items() if v[0] > now}
                if len(self._data) >= self.max_items:
                    self._data.pop(next(iter(self._data)))
            self._data[key] = (time.time() + self.ttl, value)


_deezer_cache = TTLCache(DEEZER_CACHE_TTL)
# Album release years never change, so they get their own long-lived cache instead of sharing (and
# evicting) the 300 s chart cache. Values are the parsed year, or None for "no usable date".
_album_cache = TTLCache(604800, max_items=4096)   # 7 days
_genre_name_cache = TTLCache(604800, max_items=256)
DEEZER_FANOUT = 8   # concurrent /album calls; Deezer allows ~50 requests / 5 s
CURATED_MAX_TRACKS = 100


class DeezerError(Exception):
    pass


def deezer_get(path, cache=True, **params):
    """GET the public Deezer API, cached unless cache=False. Raises DeezerError."""
    url = DEEZER_API_BASE + path
    if params:
        url += "?" + urllib.parse.urlencode(params)
    if cache:
        hit = _deezer_cache.get(url)
        if hit is not None:
            return hit
    try:
        with urllib.request.urlopen(url, timeout=HTTP_TIMEOUT) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise DeezerError(str(e))
    if isinstance(data, dict) and data.get("error"):
        err = data["error"]
        raise DeezerError(err.get("message", "error") if isinstance(err, dict) else str(err))
    if cache:
        _deezer_cache.put(url, data)
    return data


def deezer_search_all(q, limit=25):
    return {
        "tracks": deezer_get("/search", q=q, limit=limit).get("data", []),
        "artists": deezer_get("/search/artist", q=q, limit=10).get("data", []),
        "albums": deezer_get("/search/album", q=q, limit=10).get("data", []),
    }


def deezer_artist(artist_id):
    return {
        "artist": deezer_get("/artist/%s" % artist_id),
        "albums": deezer_get("/artist/%s/albums" % artist_id, limit=100).get("data", []),
        "top": deezer_get("/artist/%s/top" % artist_id, limit=10).get("data", []),
    }


def deezer_album(album_id):
    return deezer_get("/album/%s" % album_id)


def deezer_genres():
    """Deezer's genre list. '/genre' and '/editorial' return the same shape."""
    return {"genres": [g for g in deezer_get("/genre").get("data", []) if g.get("id")]}


_MISS = object()


def deezer_album_year(album_id):
    """Release year of an album from '/album/{id}' (the only source of release_date), or None.

    Cached for 7 days in _album_cache, including None for an album with no usable date. A failed
    request is NOT cached, so a transient error does not hide the year for a week.
    """
    key = str(album_id)
    hit = _album_cache.get(key, _MISS)
    if hit is not _MISS:
        return hit
    try:
        data = deezer_get("/album/%s" % album_id, cache=False)
    except DeezerError:
        return None
    year = None
    date = data.get("release_date") if isinstance(data, dict) else None
    if isinstance(date, str) and len(date) >= 4 and date[:4].isdigit():
        year = int(date[:4]) or None   # Deezer uses 0000-00-00 for "unknown"
    _album_cache.put(key, year)
    return year


def _album_years(album_ids):
    """{album_id: year-or-None} for distinct ids, at most DEEZER_FANOUT requests in flight."""
    ids = list(dict.fromkeys(i for i in album_ids if i is not None))
    if not ids:
        return {}
    with ThreadPoolExecutor(max_workers=min(DEEZER_FANOUT, len(ids))) as pool:
        return dict(zip(ids, pool.map(deezer_album_year, ids)))


HOT_MAX_LIMIT = 100   # Deezer's max page size


def deezer_hot(genre_id=None, limit=HOT_MAX_LIMIT, index=0):
    """One page of the Deezer chart ('/chart/0/tracks', or '/chart/{genre}/tracks').

    'position' on each item is the chart rank and is continuous across pages; 'rank' is a separate
    lifetime-popularity score and the chart is NOT sorted by it. Items pass through unchanged.

    Deezer's 'total' just echoes 'limit', so it is ignored: 'next' is index + len(tracks) when a full
    page came back, else None (the chart is ~200-300 deep and ends with a short or empty page).
    """
    limit = max(1, min(HOT_MAX_LIMIT, int(limit)))
    index = max(0, int(index))
    gid = int(genre_id) if genre_id else 0
    tracks = deezer_get("/chart/%d/tracks" % gid, limit=limit, index=index).get("data", []) or []
    return {"tracks": tracks,
            "next": index + len(tracks) if len(tracks) >= limit else None,
            "genre": gid or None}


def _in_decades(year, decades):
    # Unknown year is kept: never silently drop a result we cannot date.
    return year is None or (year // 10 * 10) in decades


def deezer_genre_chart(genre_id, kind, limit=100, decades=None):
    """Genre-scoped charts, optionally filtered to decades (list of start years, e.g. [1990]).

    NOTE: '/genre/{id}/artists' is broken upstream — it returns the same global artist list for
    every id — and '/genre/{id}/albums|tracks' do not exist at all. The '/chart/{id}/...' routes are
    the ones that actually filter by genre.

    Chart items carry no release_date, so filtering costs one '/album/{id}' per distinct album
    (cached 7 days). The year is the album's release date — a reissue or compilation counts as its
    reissue year — so the filter is approximate.
    """
    data = deezer_get("/chart/%s/%s" % (genre_id, kind), limit=limit).get("data", [])
    if not decades:
        return {kind: data}
    decades = frozenset(decades)
    key = ("chart-filtered", str(genre_id), kind, limit, tuple(sorted(decades)))
    hit = _deezer_cache.get(key)
    if hit is not None:
        return hit
    if kind == "albums":
        album_id = lambda item: item.get("id")
    else:
        album_id = lambda item: (item.get("album") or {}).get("id")
    years = _album_years(album_id(item) for item in data)
    out = []
    for item in data:
        year = years.get(album_id(item))
        if _in_decades(year, decades):
            out.append(dict(item, release_year=year))
    result = {kind: out}
    _deezer_cache.put(key, result)
    return result


# ── Quick list: similar tracks (search/artist -> artist/ID/related -> artist/ID/top) ──
# NOTE: the 'artist:"Name"' search syntax returns nothing on Deezer; /search/artist is the one
# that works. Previews are the only audio the public API offers (30 s), and the preview CDN
# sends 'access-control-allow-origin: *', so the browser plays them directly (no proxy here).

_ARTIST_SPLIT = re.compile(r"\s*(?:/|,|&|;|\bfeat\.|\bft\.|\bwith\b)\s*", re.IGNORECASE)
SIMILAR_DEFAULT = 20
SIMILAR_MAX = 50
SIMILAR_RELATED = 10
# ~12 Deezer calls per list: the assembled result is cached in-process, keyed on the cleaned artist
_similar_cache = TTLCache(600, max_items=256)   # 10 minutes


def seed_artist(s):
    """'Tame Impala/JENNIE' -> 'Tame Impala' (same rule as jamendo_api.seed_artist)."""
    for tok in _ARTIST_SPLIT.split((s or "").strip()):
        tok = tok.strip()
        if tok:
            return tok[:100]
    return ""


def _similar_track(t):
    """A Deezer track as the Quick list's flat shape, or None when it is unplayable."""
    try:
        tid = int(t.get("id"))
    except (TypeError, ValueError):
        return None
    preview = t.get("preview")
    if not isinstance(preview, str) or not preview.startswith("https://"):
        return None
    album = t.get("album") or {}
    try:
        duration = int(t.get("duration") or 0)
    except (TypeError, ValueError):
        duration = 0
    return {
        "id": tid,
        "title": str(t.get("title") or ""),
        "artist": str((t.get("artist") or {}).get("name") or ""),
        "album": str(album.get("title") or ""),
        "duration": duration,
        "cover": str(album.get("cover_medium") or album.get("cover") or ""),
        "preview": preview,
        "link": str(t.get("link") or "https://www.deezer.com/track/%d" % tid),
    }


def _interleave(lists):
    """Round-robin across the lists: [a1,b1,c1,a2,b2,...]."""
    out, i = [], 0
    while any(i < len(x) for x in lists):
        out.extend(x[i] for x in lists if i < len(x))
        i += 1
    return out


def _similar_build(name):
    """(tracks, seed, reason, cacheable) for a cleaned artist name. Never raises DeezerError."""
    seed = {"artist": name, "artistId": None}
    try:
        found = deezer_get("/search/artist", q=name, limit=1).get("data") or []
    except DeezerError as e:
        return [], seed, "deezer unreachable: %s" % e, False
    try:
        artist_id = int(found[0].get("id")) if found else None
    except (TypeError, ValueError, AttributeError):
        artist_id = None
    if not artist_id:
        return [], seed, "artist not found on Deezer", True
    seed = {"artist": str(found[0].get("name") or name), "artistId": artist_id}
    try:
        related = deezer_get("/artist/%d/related" % artist_id, limit=SIMILAR_RELATED).get("data") or []
    except DeezerError as e:
        return [], seed, "deezer unreachable: %s" % e, False
    rel_ids = []
    for a in related[:SIMILAR_RELATED]:
        try:
            rid = int((a or {}).get("id"))
        except (TypeError, ValueError):
            continue
        if rid and rid != artist_id and rid not in rel_ids:
            rel_ids.append(rid)
    if not rel_ids:
        return [], seed, "Deezer has no related artists for %s" % seed["artist"], True
    # Enough per artist to fill SIMILAR_MAX after dedupe / preview-less skips
    k = min(25, -(-SIMILAR_MAX // len(rel_ids)) + 1)
    failed = [0]

    def top(rid):
        try:
            return deezer_get("/artist/%d/top" % rid, limit=k).get("data") or []
        except DeezerError:
            failed[0] += 1
            return []

    with ThreadPoolExecutor(max_workers=min(DEEZER_FANOUT, len(rel_ids))) as pool:
        per_artist = list(pool.map(top, rel_ids))
    seen, lists = set(), []
    for tracks in per_artist:
        row = []
        for t in tracks:
            item = _similar_track(t) if isinstance(t, dict) else None
            if item and item["id"] not in seen:
                seen.add(item["id"])
                row.append(item)
        lists.append(row)
    out = _interleave(lists)
    if not out:
        if failed[0]:
            return [], seed, "deezer unreachable: no top tracks for the related artists", False
        return [], seed, "no playable previews from artists related to %s" % seed["artist"], True
    # A partial failure still answers, but is not cached, so the next ask can fill it in
    return out, seed, None, failed[0] == 0


def deezer_similar(artist, limit=SIMILAR_DEFAULT):
    """{"tracks", "seed", "reason"} for GET /api/deezer/similar. Degrades to an empty list with a
    reason (not found / no related artists / no previews / unreachable); never raises."""
    name = seed_artist(artist)
    limit = max(1, min(SIMILAR_MAX, int(limit)))
    key = name.casefold()
    hit = _similar_cache.get(key)
    if hit is None:
        tracks, seed, reason, cacheable = _similar_build(name)
        hit = (tracks, seed, reason)
        if cacheable:
            _similar_cache.put(key, hit)
    tracks, seed, reason = hit
    return {"tracks": tracks[:limit], "seed": dict(seed), "reason": reason}


def decade_label(start):
    """1990 -> '90s', 2000 -> '00s'."""
    return "%02ds" % (start % 100)


def _norm(text):
    """Case/punctuation-folded words: "90's Hip-Hop & R&B" -> '90s hip hop and r and b'."""
    text = (text or "").lower().replace("'", "").replace("\u2019", "").replace("&", " and ")
    return " ".join(re.sub(r"[^a-z0-9]+", " ", text).split())


def _has_phrase(norm_title, phrase):
    return bool(phrase) and (" %s " % phrase) in (" %s " % norm_title)


def deezer_genre_name(genre_id):
    key = str(genre_id)
    hit = _genre_name_cache.get(key)
    if hit is not None:
        return hit
    name = deezer_get("/genre/%s" % genre_id).get("name") or ""
    if name:
        _genre_name_cache.put(key, name)
    return name


def _pick_playlist(playlists, start, genre_name):
    """First playlist titled with both the decade and the genre; else the first with the decade.

    A title without the decade token is never picked — it would be labelled as the wrong decade.
    """
    decade_tokens = (decade_label(start), "%ds" % start)
    # "Rap/Hip Hop" -> either half counts as the genre token.
    genre_tokens = [t for t in (_norm(part) for part in genre_name.split("/")) if t]
    fallback = None
    for p in playlists:
        title = _norm(p.get("title"))
        if not any(_has_phrase(title, t) for t in decade_tokens):
            continue
        if any(_has_phrase(title, g) for g in genre_tokens):
            return p
        if fallback is None:
            fallback = p
    return fallback


def deezer_genre_curated(genre_id, decades):
    """Deezer's own curated decade playlists for a genre ("90s Metal" etc.).

    One playlist per decade, tracks capped at CURATED_MAX_TRACKS and de-duplicated by track id
    across decades. A decade with no matching playlist is skipped.
    """
    if not decades:
        return {"playlists": []}
    genre_name = deezer_genre_name(genre_id)
    if not genre_name:
        return {"playlists": []}
    seen = set()
    out = []
    for start in sorted(set(decades)):
        found = deezer_get("/search/playlist", q="%s %s" % (decade_label(start), genre_name),
                           limit=25).get("data", [])
        pl = _pick_playlist(found, start, genre_name)
        if not pl or not pl.get("id"):
            continue
        tracks = deezer_get("/playlist/%s/tracks" % pl["id"],
                            limit=CURATED_MAX_TRACKS).get("data", [])
        unique = []
        for t in tracks[:CURATED_MAX_TRACKS]:
            tid = t.get("id")
            if tid is None or tid in seen:
                continue
            seen.add(tid)
            unique.append(t)
        if unique:
            out.append({"title": pl.get("title") or "", "id": pl["id"], "decade": start,
                        "tracks": unique})
    return {"playlists": out}


def parse_decades(raw):
    """'1990,2000' -> [1990, 2000]. Raises ValueError on anything that is not a decade start."""
    out = []
    for part in (raw or "").split(","):
        part = part.strip()
        if not part:
            continue
        if not part.isdigit() or len(part) != 4 or int(part) % 10 or not 1900 <= int(part) <= 2090:
            raise ValueError(part)
        out.append(int(part))
    return sorted(set(out))


def search_deezer(q):
    """Flat track search used by the request page."""
    if len(q) < 2:
        return []
    try:
        data = deezer_get("/search", q=q, limit=10)
    except DeezerError:
        return []
    return [{"artist": t["artist"]["name"], "title": t["title"],
             "album": t.get("album", {}).get("title", ""),
             "duration": "%d:%02d" % (t["duration"] // 60, t["duration"] % 60),
             "deezer_url": t["link"]} for t in data.get("data", [])]


# ── AzuraCast ────────────────────────────────────────────────────────────────

def mysql_conn():
    import pymysql
    return pymysql.connect(host=AZURA_DB_HOST, port=AZURA_DB_PORT, user=AZURA_DB_USER,
                           password=AZURA_DB_PASSWORD, database=AZURA_DB_NAME, charset="utf8mb4")


def azura_get(path):
    req = urllib.request.Request(AZURA_URL + path)
    if AZURA_API_KEY:
        req.add_header("X-API-Key", AZURA_API_KEY)
    with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
        return json.loads(resp.read().decode("utf-8"))


def get_now_playing():
    try:
        song = azura_get("/api/nowplaying/%d" % STATION_ID).get("now_playing", {}).get("song", {})
        return {"artist": song.get("artist", "") or "Unknown", "title": song.get("title", "") or "Silence",
                "art": song.get("art", "")}
    except Exception:
        return {"artist": "Offline", "title": "", "art": ""}


def get_history():
    try:
        resp = azura_get("/api/station/%d/history" % STATION_ID)
    except Exception:
        return []
    rows = resp if isinstance(resp, list) else resp.get("rows", [])
    items = []
    conn = None
    try:
        conn = mysql_conn()
    except Exception as e:
        log("ERROR  get_history mysql: %s" % e)
    try:
        for r in rows[:15]:
            song = r.get("song", {})
            artist = song.get("artist", "?")
            title = song.get("title", "?")
            has_file = False
            if conn:
                try:
                    cur = conn.cursor()
                    cur.execute("SELECT id FROM station_media WHERE artist LIKE %s AND title LIKE %s LIMIT 1",
                                ("%%%s%%" % artist[:30], "%%%s%%" % title[:30]))
                    has_file = cur.fetchone() is not None
                except Exception:
                    pass
            items.append({"artist": artist, "title": title, "has_file": has_file})
    finally:
        if conn:
            conn.close()
    return items


def get_upnext():
    try:
        song = azura_get("/api/nowplaying/%d" % STATION_ID).get("playing_next", {}).get("song", {})
        return {"artist": song.get("artist", "Unknown"), "title": song.get("title", "Up Next")}
    except Exception:
        return {"artist": "Unknown", "title": ""}


def get_queue():
    """Pending AzuraCast requests (MySQL), falling back to the API's list."""
    try:
        resp = azura_get("/api/station/%d/requests" % STATION_ID)
        all_reqs = resp if isinstance(resp, list) else resp.get("rows", [])
        conn = mysql_conn()
        try:
            cur = conn.cursor()
            cur.execute("SELECT s.artist, s.title FROM station_requests r JOIN station_media s ON r.track_id=s.id"
                        " WHERE r.station_id=%s AND r.played_at IS NULL ORDER BY r.timestamp LIMIT 10",
                        (STATION_ID,))
            pending = [{"artist": r[0], "title": r[1]} for r in cur.fetchall()]
        finally:
            conn.close()
        if pending:
            return pending
        return [{"artist": r.get("song", {}).get("artist", "?"), "title": r.get("song", {}).get("title", "?")}
                for r in all_reqs[:10]]
    except Exception:
        return []


def search_azura_mysql(q):
    if len(q) < 2:
        return []
    try:
        conn = mysql_conn()
        try:
            cur = conn.cursor()
            cur.execute("SELECT artist, title, album, unique_id FROM station_media"
                        " WHERE artist LIKE %s OR title LIKE %s LIMIT 15", ("%%%s%%" % q, "%%%s%%" % q))
            return [{"artist": r[0], "title": r[1], "album": r[2] or "", "unique_id": r[3]}
                    for r in cur.fetchall()]
        finally:
            conn.close()
    except Exception:
        return []


def request_local_via_api(unique_id):
    """Returns 'ok', 'already_queued', 'rate_limited' or 'error'."""
    url = "%s/api/station/%d/request/%s" % (AZURA_URL, STATION_ID, urllib.parse.quote(unique_id, safe=""))
    req = urllib.request.Request(url, data=b"{}", method="POST",
                                 headers={"Content-Type": "application/json"})
    if AZURA_API_KEY:
        req.add_header("X-API-Key", AZURA_API_KEY)
    try:
        try:
            with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
                body = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            msg = e.read().decode("utf-8", "replace").lower()
            if "already" in msg or "duplicate" in msg:
                return "already_queued"
            if e.code == 429 or "rate" in msg:
                return "rate_limited"
            return "error"
        if body.get("success"):
            return "ok"
        if "already" in str(body.get("message", body.get("error", ""))).lower():
            return "already_queued"
        return "error"
    except Exception as e:
        log("ERROR  request_local_via_api: %s" % e)
        return "error"


def find_unique_id(artist, title):
    conn = mysql_conn()
    try:
        cur = conn.cursor()
        cur.execute("SELECT unique_id FROM station_media WHERE artist LIKE %s AND title LIKE %s LIMIT 1",
                    ("%%%s%%" % artist[:30], "%%%s%%" % title[:30]))
        row = cur.fetchone()
        return row[0] if row else None
    finally:
        conn.close()


def find_and_request(artist, title):
    try:
        uid = find_unique_id(artist, title)
    except Exception:
        return "error"
    return request_local_via_api(uid) if uid else "error"


def delete_track(artist, title):
    """Remove a track from the AzuraCast library and rename its file *.deleted
    so it is never re-imported."""
    if not artist or not title:
        return {"status": "error", "error": "Missing artist or title"}
    conn = None
    try:
        conn = mysql_conn()
        cur = conn.cursor()
        cur.execute("SELECT id, path FROM station_media WHERE artist LIKE %s AND title LIKE %s LIMIT 1",
                    ("%%%s%%" % artist[:30], "%%%s%%" % title[:30]))
        row = cur.fetchone()
        if not row:
            return {"status": "error", "error": "Track not found in library"}
        media_id, rel_path = row
        cur.execute("DELETE FROM station_playlist_media WHERE media_id=%s", (media_id,))
        cur.execute("DELETE FROM station_media_custom_field WHERE media_id=%s", (media_id,))
        cur.execute("DELETE FROM station_media WHERE id=%s", (media_id,))
        conn.commit()
        log("DELETE media_id=%s path=%r" % (media_id, rel_path))
        if rel_path:
            for candidate in (os.path.join(MUSIC_DIR, rel_path),
                              os.path.join(MUSIC_DIR, os.path.basename(rel_path))):
                real_root = os.path.realpath(MUSIC_DIR)
                real = os.path.realpath(candidate)
                if os.path.commonpath([real_root, real]) != real_root:
                    continue
                if os.path.isfile(real) and not real.endswith(".deleted"):
                    os.rename(real, real + ".deleted")
                    log("RENAME %s -> .deleted" % os.path.relpath(real, real_root))
                    break
        return {"status": "ok", "artist": artist, "title": title}
    except Exception as e:
        log("ERROR  delete_track: %s" % e)
        return {"status": "error", "error": str(e)}
    finally:
        if conn:
            try:
                conn.close()
            except Exception:
                pass


def add_track_to_azuracast(artist, title, filepath):
    """Insert a downloaded track into station_media and the station's first playlist."""
    try:
        conn = mysql_conn()
    except Exception as e:
        log("ERROR  add_track_to_azuracast: %s" % e)
        return None
    try:
        cur = conn.cursor()
        cur.execute("SELECT id FROM station_media WHERE artist=%s AND title=%s LIMIT 1", (artist, title))
        existing = cur.fetchone()
        if existing:
            return existing[0]
        unique_id = hashlib.md5(("%s|%s" % (artist, title)).encode("utf-8")).hexdigest()[:25]
        cur.execute(
            "INSERT INTO station_media (storage_location_id, path, unique_id, artist, title, song_id, length,"
            " mtime, uploaded_at, art_updated_at) VALUES (%s, %s, %s, %s, %s, %s, 0, 0, UNIX_TIMESTAMP(), 0)",
            (AZURA_STORAGE_LOCATION_ID, filepath, unique_id, artist, title, unique_id))
        media_id = cur.lastrowid
        cur.execute("SELECT id FROM station_playlists WHERE station_id=%s LIMIT 1", (STATION_ID,))
        pl = cur.fetchone()
        if pl:
            cur.execute("INSERT IGNORE INTO station_playlist_media (playlist_id, media_id, weight)"
                        " VALUES (%s, %s, 1)", (pl[0], media_id))
        conn.commit()
        return media_id
    except Exception as e:
        log("ERROR  add_track_to_azuracast: %s" % e)
        return None
    finally:
        conn.close()


def _root_mp3s():
    try:
        return {f for f in os.listdir(MUSIC_DIR) if f.endswith(".mp3")}
    except OSError:
        return set()


def scan_for_new_downloads():
    """Background: new root-level 'Artist - Title.mp3' files are added to
    AzuraCast and requested, one request every REQUEST_SPACING seconds."""
    known_files = _root_mp3s()  # seed, so a restart doesn't re-request the whole library
    request_queue = []
    last_request_time = 0
    while True:
        time.sleep(15)
        try:
            current = _root_mp3s()
            new_files = current - known_files
            known_files = current
            for fname in sorted(new_files):
                stem = fname.rsplit(".", 1)[0]
                if " - " not in stem:
                    continue
                artist, title = (s.strip() for s in stem.split(" - ", 1))
                log("NEW    %s - %s" % (artist, title))
                mid = add_track_to_azuracast(artist, title, fname)
                if mid:
                    log("ADDED  media_id=%s" % mid)
                try:
                    uid = find_unique_id(artist, title)
                except Exception:
                    uid = None
                if uid:
                    request_queue.append((artist, title, uid))
            now = time.time()
            if request_queue and now - last_request_time > REQUEST_SPACING:
                artist, title, uid = request_queue.pop(0)
                log("REQ    %s - %s -> %s" % (artist, title, request_local_via_api(uid)))
                last_request_time = now
        except Exception as e:
            log("ERROR  scan_for_new_downloads: %s" % e)


# ── Request page ─────────────────────────────────────────────────────────────

HTML = r'''<!DOCTYPE html>
<html lang="en"><head>
<meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>KC Rock Radio</title>
<style>
*{margin:0;padding:0;box-sizing:border-box}
body{font-family:system-ui,sans-serif;background:#111;color:#ddd;padding:15px;max-width:900px;margin:auto}
h1{color:#e63946;font-size:1.5em;margin-bottom:5px}
h2{color:#888;font-size:.9em;font-weight:400;margin-bottom:20px}
.player-bar{background:#1a1a1a;border-radius:8px;padding:12px 16px;margin-bottom:20px;display:flex;align-items:center;gap:14px}
.btn-play{width:52px;height:52px;border-radius:50%;border:3px solid #e63946;background:transparent;cursor:pointer;display:flex;align-items:center;justify-content:center;transition:all .2s;flex-shrink:0}
.btn-play:hover{background:#e6394622;transform:scale(1.05)}
.btn-play:active{transform:scale(.95)}
.btn-play .icon{color:#e63946;font-size:22px;line-height:1}
.btn-play.playing .icon-pause{display:block}
.btn-play.playing .icon-play{display:none}
.btn-play .icon-pause{display:none}
.btn-play .icon-play{display:block}
.player-info{flex:1;min-width:0}
.player-label{font-size:.65em;text-transform:uppercase;letter-spacing:1.5px;color:#666;margin-bottom:2px}
.player-status{font-size:.85em;font-weight:600}
.player-status.off{color:#555}
.player-status.buffering{color:#f4a261}
.player-status.live{color:#2a9d8f}
.player-status.error{color:#e63946}
.vol-wrap{display:flex;align-items:center;gap:6px;flex-shrink:0}
.vol-icon{color:#666;font-size:1.1em;cursor:pointer}
.vol-slider{-webkit-appearance:none;appearance:none;width:80px;height:4px;background:#333;border-radius:2px;outline:none;cursor:pointer}
.vol-slider::-webkit-slider-thumb{-webkit-appearance:none;appearance:none;width:14px;height:14px;border-radius:50%;background:#e63946;cursor:pointer}
.vol-slider::-moz-range-thumb{width:14px;height:14px;border-radius:50%;background:#e63946;cursor:pointer;border:none}
.np-section{background:#1a1a1a;border-radius:8px;padding:15px;margin-bottom:20px;display:flex;align-items:center;gap:12px}
.np-art{width:64px;height:64px;background:#333;border-radius:4px;flex-shrink:0;overflow:hidden}
.np-art img{width:100%;height:100%;object-fit:cover}
.np-info{flex:1}
.np-title{font-size:1.2em;font-weight:700}
.np-artist{color:#e63946;font-weight:600}
.np-label{color:#666;font-size:.7em;text-transform:uppercase;letter-spacing:1px}
.history{background:#1a1a1a;border-radius:8px;padding:12px 15px;margin-bottom:20px;max-height:300px;overflow-y:auto}
.history h3{color:#666;font-size:.75em;text-transform:uppercase;margin-bottom:8px}
.hist-row{padding:4px 0;font-size:.85em;border-bottom:1px solid #222;display:flex;align-items:center}
.hist-row:last-child{border:none}
.hist-artist{color:#e63946;font-weight:600}
.hist-text{flex:1}
.hist-time{color:#555;font-size:.75em;float:right}
.btn-del{background:none;border:none;color:#555;cursor:pointer;font-size:1em;padding:2px 6px;margin-left:8px;border-radius:3px;transition:all .2s;line-height:1}
.btn-del:hover{color:#e63946;background:#e6394622}
.btn-del:disabled{opacity:.3;cursor:not-allowed}
input{width:100%;padding:12px;font-size:1.1em;border:1px solid #333;background:#222;color:#fff;border-radius:6px;margin-bottom:15px}
input:focus{outline:none;border-color:#e63946}
.section-title{font-size:.85em;text-transform:uppercase;letter-spacing:1px;margin:15px 0 8px;padding-bottom:4px;border-bottom:1px solid #222}
.local-title{color:#2a9d8f}.deezer-title{color:#e63946}
.row{display:flex;justify-content:space-between;align-items:center;padding:10px 12px;border-bottom:1px solid #222}
.row:hover{background:#1a1a1a}
.track-info{flex:1;min-width:0;padding-right:10px}
.artist{font-weight:600;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.album{color:#666;font-size:.8em;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.btn{padding:6px 14px;border:none;border-radius:4px;cursor:pointer;font-size:.8em;font-weight:600;white-space:nowrap;min-width:70px;transition:all .2s}
.btn:disabled{opacity:.5;cursor:not-allowed}
.btn-local{background:#2a9d8f;color:#fff}.btn-local:hover:not(:disabled){background:#218277}
.btn-deezer{background:#e63946;color:#fff}.btn-deezer:hover:not(:disabled){background:#c1121f}
.btn-ok{background:#444;color:#888}
.deezer-badge{font-size:.65em;background:#e6394633;color:#e63946;padding:1px 6px;border-radius:3px;margin-left:6px;font-weight:600}
.feedback{background:#2a9d8f33;color:#2a9d8f;padding:6px 10px;border-radius:4px;font-size:.8em;text-align:center;margin-top:10px;display:none}
.feedback.show{display:block}
.loading{text-align:center;padding:30px;color:#555}
</style></head><body>
<h1>KC Rock Radio</h1>
<h2>Listener-Powered Rock Radio</h2>

<div class="player-bar">
  <button class="btn-play" id="btn-play" onclick="togglePlay()" title="Play/Pause">
    <span class="icon icon-play">&#9654;</span>
    <span class="icon icon-pause">&#9646;&#9646;</span>
  </button>
  <div class="player-info">
    <div class="player-label">Live Stream</div>
    <div class="player-status off" id="player-status">Click play to listen</div>
  </div>
  <div class="vol-wrap">
    <span class="vol-icon" onclick="toggleMute()" id="vol-icon">&#128266;</span>
    <input type="range" class="vol-slider" id="vol-slider" min="0" max="100" value="75" oninput="setVolume(this.value)">
  </div>
</div>

<input type="text" id="q" placeholder="Search library + Deezer..." autofocus oninput="search()">
<div id="results"><div class="loading">Type to search...</div></div>
<div id="feedback" class="feedback"></div>

<div class="np-section" id="np">
  <div class="np-art" id="np-art"></div>
  <div class="np-info">
    <div class="np-label">Now Playing</div>
    <div class="np-title" id="np-title">Loading...</div>
    <div class="np-artist" id="np-artist"></div>
  </div>
</div>

<div class="history">
  <h3>Recently Played</h3>
  <div id="history">Loading...</div>
</div>

<div class="np-section" id="upnext-section" style="border-left:3px solid #e63946">
  <div class="np-info">
    <div class="np-label">Up Next</div>
    <div class="np-title" id="upnext-title">Loading...</div>
    <div class="np-artist" id="upnext-artist"></div>
  </div>
</div>

<div class="history"><h3>Request Queue</h3><div id="queue">Loading...</div></div>

<script>
function esc(s){return (s||'').replace(/&/g,'&amp;').replace(/"/g,'&quot;').replace(/</g,'&lt;').replace(/>/g,'&gt;')}
function jesc(s){return (s||'').replace(/\\/g,'\\\\').replace(/'/g,"\\'")}
function feedback(msg,c){var el=document.getElementById('feedback');el.textContent=msg;el.className='feedback show';el.style.background=(c||'#2a9d8f')+'33';el.style.color=c||'#2a9d8f';setTimeout(function(){el.className='feedback'},4000)}

// --- Audio Player ---
var audio=new Audio('__STREAM_URL__');
audio.preload='none';
var playerReady=false;

function setStatus(cls,msg){
  var s=document.getElementById('player-status');
  s.className='player-status '+cls;
  s.textContent=msg;
}
function togglePlay(){
  var btn=document.getElementById('btn-play');
  if(audio.paused){
    if(!playerReady){
      setStatus('buffering','Connecting...');
      audio.load();
      playerReady=true;
    }
    audio.play().then(function(){
      btn.classList.add('playing');
      setStatus('live','&#9679; LIVE — Streaming KC Rock');
    }).catch(function(e){
      setStatus('error','Stream unavailable — check connection');
      btn.classList.remove('playing');
    });
  }else{
    audio.pause();
    btn.classList.remove('playing');
    setStatus('off','Paused — click play to resume');
  }
}
audio.addEventListener('waiting',function(){setStatus('buffering','Buffering...')});
audio.addEventListener('playing',function(){
  document.getElementById('btn-play').classList.add('playing');
  setStatus('live','&#9679; LIVE — Streaming KC Rock');
});
audio.addEventListener('pause',function(){
  document.getElementById('btn-play').classList.remove('playing');
  setStatus('off','Paused — click play to resume');
});
audio.addEventListener('error',function(){
  setStatus('error','Stream unavailable');
  document.getElementById('btn-play').classList.remove('playing');
  playerReady=false;
});
function setVolume(v){
  audio.volume=v/100;
  updateVolIcon(v);
}
function toggleMute(){
  if(audio.muted){
    audio.muted=false;
    updateVolIcon(audio.volume*100);
    document.getElementById('vol-slider').value=audio.volume*100;
  }else{
    audio.muted=true;
    document.getElementById('vol-icon').innerHTML='&#128263;';
    document.getElementById('vol-slider').value=0;
  }
}
function updateVolIcon(v){
  var icon=document.getElementById('vol-icon');
  if(v==0) icon.innerHTML='&#128263;';
  else if(v<50) icon.innerHTML='&#128264;';
  else icon.innerHTML='&#128266;';
}

function updateNP(){fetch('/api/np').then(function(r){return r.json()}).then(function(d){document.getElementById('np-title').textContent=d.title||'Silence';document.getElementById('np-artist').textContent=d.artist||''}).catch(function(){})}
function updateHist(){fetch('/api/history').then(function(r){return r.json()}).then(function(d){var h='';d.forEach(function(t){h+='<div class=hist-row><span class=hist-text><span class=hist-artist>'+esc(t.artist)+'</span> &mdash; '+esc(t.title)+'</span>';if(t.has_file){h+='<button class=btn-del onclick="deleteHist(\''+jesc(t.artist)+'\',\''+jesc(t.title)+'\',this)" title="Remove from library">&#x2715;</button>'}h+='</div>'});document.getElementById('history').innerHTML=h||'No history yet'}).catch(function(){})}
updateNP();updateHist();setInterval(updateNP,15000);setInterval(updateHist,30000);

function updateQ(){fetch('/api/queue').then(function(r){return r.json()}).then(function(d){var h='';if(!d||d.length===0)h='<span style=color:#555>Queue empty</span>';else{for(var i=0;i<d.length;i++){var t=d[i];h+='<div class=hist-row>'+(i+1)+'. <span class=hist-artist>'+esc(t.artist)+'</span> '+esc(t.title)+'</div>'}}document.getElementById('queue').innerHTML=h}).catch(function(e){document.getElementById('queue').innerHTML='Queue unavailable'})}
function updateUN(){fetch('/api/upnext').then(function(r){return r.json()}).then(function(d){document.getElementById('upnext-title').textContent=d.title||'';document.getElementById('upnext-artist').textContent=d.artist||''}).catch(function(){})}
updateUN();setInterval(updateUN,10000);updateQ();setInterval(updateQ,10000);

var timer;
function search(){
  clearTimeout(timer);
  timer=setTimeout(function(){
    var q=document.getElementById('q').value.trim();
    if(q.length<2){document.getElementById('results').innerHTML='<div class=loading>Type at least 2 characters...</div>';return}
    document.getElementById('results').innerHTML='<div class=loading>Searching library + Deezer...</div>';
    Promise.all([
      fetch('/api/library?q='+encodeURIComponent(q)).then(function(r){return r.json()}),
      fetch('/api/deezer?q='+encodeURIComponent(q)).then(function(r){return r.json()})
    ]).then(function(d){
      var local=d[0].results||[],deezer=d[1].results||[],h='';
      if(local.length) h+='<div class="section-title local-title">Library ('+local.length+')</div>';
      local.forEach(function(t){
        var uid=t.unique_id||'';
        h+='<div class=row><div class=track-info><div class=artist>'+esc(t.artist)+' &mdash; '+esc(t.title)+'</div><div class=album>'+esc(t.album||'')+'</div></div><button class="btn btn-local" onclick="reqLocal(\''+jesc(uid)+'\',\''+jesc(t.artist)+'\',\''+jesc(t.title)+'\',this)">Request</button></div>';
      });
      if(deezer.length) h+='<div class="section-title deezer-title">Deezer ('+deezer.length+')</div>';
      deezer.forEach(function(t){
        h+='<div class=row><div class=track-info><div class=artist>'+esc(t.artist)+' &mdash; '+esc(t.title)+' <span class=deezer-badge>DOWNLOAD</span></div><div class=album>'+esc(t.album||'')+' &bull; '+esc(t.duration||'')+'</div></div><button class="btn btn-deezer" onclick="reqDeezer(\''+jesc(t.artist)+'\',\''+jesc(t.title)+'\',\''+jesc(t.deezer_url)+'\',this)">Download</button></div>';
      });
      if(!h) h='<div class=loading>No results found</div>';
      document.getElementById('results').innerHTML=h;
    });
  },300);
}

function reqLocal(uid,artist,title,el){
  el.disabled=true;el.textContent='Sending...';
  fetch('/api/local-request',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({unique_id:uid,artist:artist,title:title})}).then(function(r){return r.json()}).then(function(d){
    if(d.status==='ok'){el.textContent='Queued!';el.className='btn btn-ok';feedback(artist+' - '+title+' queued!','#2a9d8f');updateQ()}
    else if(d.status==='already_queued'){el.textContent='Queued!';el.className='btn btn-ok';feedback(artist+' - '+title+' already in queue','#2a9d8f')}
    else{el.disabled=false;el.textContent='Retry';feedback('Failed: '+d.error,'#e63946')}
  }).catch(function(e){
    el.disabled=false;el.textContent='Retry';feedback('Network error - try again','#e63946');
  });
}
function reqDeezer(artist,title,url,el){
  el.disabled=true;el.textContent='Sending...';
  fetch('/api/deezer-request',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({artist:artist,title:title,deezer_url:url})}).then(function(r){return r.json()}).then(function(d){
    if(d.status==='downloading'){el.textContent='Downloading...';el.className='btn btn-ok';feedback(artist+' - '+title+' sent to download queue!','#2a9d8f')}
    else if(d.status==='failed'){el.disabled=false;el.textContent='Retry';feedback('Download failed - track may not be available','#e63946')}
    else{el.disabled=false;el.textContent='Retry';feedback('Error: '+((d||{}).error||'unknown'),'#e63946')}
  }).catch(function(e){
    el.disabled=false;el.textContent='Retry';feedback('Network error - try again','#e63946');
  });
}

function deleteHist(artist,title,el){
  if(!confirm('Remove "'+artist+' - '+title+'" from the library?\n\nThis will delete the track from rotation and rename the file so it will never play again.')) return;
  el.disabled=true;el.textContent='...';
  fetch('/api/delete-history',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({artist:artist,title:title})}).then(function(r){return r.json()}).then(function(d){
    if(d.status==='ok'){
      feedback(artist+' - '+title+' removed from library','#e63946');
      updateHist();
    } else {
      el.disabled=false;el.textContent='\u2715';
      feedback('Failed: '+(d.error||'unknown'),'#e63946');
    }
  }).catch(function(e){
    el.disabled=false;el.textContent='\u2715';
    feedback('Network error - try again','#e63946');
  });
}
</script></body></html>'''.replace('__STREAM_URL__', STREAM_URL)


# ── HTTP ─────────────────────────────────────────────────────────────────────

_ID_PATH = re.compile(r"^/api/deezer/(artist|album)/(\d{1,20})$")
_GENRE_PATH = re.compile(r"^/api/deezer/genre/(\d{1,20})/(albums|tracks|curated)$")


class Handler(BaseHTTPRequestHandler):
    server_version = "neontune-deezer/1.0"
    store = None      # DownloadStore
    extractor = None  # Extractor
    arl = None        # ArlStore

    def _send(self, code, obj):
        body = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _error(self, code, msg):
        self._send(code, {"status": "error", "error": msg})

    def _html(self, s):
        body = s.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self):
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0:
            return {}
        if length > MAX_BODY:
            return None
        try:
            data = json.loads(self.rfile.read(length).decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return None
        return data if isinstance(data, dict) else None

    def log_message(self, fmt, *args):
        log("%s %s" % (self.address_string(), fmt % args))

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        q = urllib.parse.parse_qs(parsed.query).get("q", [""])[0].strip()
        if path in ("/", "/index.html"):
            self._html(HTML)
        elif path == "/health":
            self._send(200, {"status": "ok"})
        elif path == "/api/np":
            self._send(200, get_now_playing())
        elif path == "/api/history":
            self._send(200, get_history())
        elif path == "/api/upnext":
            self._send(200, get_upnext())
        elif path == "/api/queue":
            self._send(200, get_queue())
        elif path == "/api/library":
            self._send(200, {"results": search_azura_mysql(q)})
        elif path == "/api/deezer":
            self._send(200, {"results": search_deezer(q)})
        elif path == "/api/deezer/search":
            if len(q) < 2:
                self._error(400, "q must be at least 2 characters")
                return
            self._deezer(deezer_search_all, q)
        elif path == "/api/deezer/similar":
            _qs = urllib.parse.parse_qs(parsed.query)
            _artist = seed_artist(_qs.get("artist", [""])[0])
            if not _artist:
                self._error(400, "artist is required")
                return
            try:
                _limit = int(_qs.get("limit", [str(SIMILAR_DEFAULT)])[0].strip() or SIMILAR_DEFAULT)
            except ValueError:
                self._error(400, "limit must be an integer")
                return
            try:
                self._send(200, deezer_similar(_artist, _limit))
            except Exception as e:   # a 3rd-party failure must never 500
                log("WARN   similar %r: %s" % (_artist, type(e).__name__))
                self._send(200, {"tracks": [], "seed": {"artist": _artist, "artistId": None},
                                 "reason": "deezer error: %s" % type(e).__name__})
        elif path == "/api/deezer/genres":
            self._deezer(lambda _a: deezer_genres(), None)
        elif path == "/api/deezer/hot":
            _qs = urllib.parse.parse_qs(parsed.query)
            try:
                _hot = tuple(int(_qs.get(k, [d])[0].strip() or d)
                             for k, d in (("genre", "0"), ("limit", str(HOT_MAX_LIMIT)), ("index", "0")))
            except ValueError:
                self._error(400, "genre, limit and index must be integers")
                return
            if _hot[0] < 0:
                self._error(400, "genre must be a non-negative integer")
                return
            self._deezer(lambda a: deezer_hot(*a), _hot)
        elif _GENRE_PATH.match(path):
            _gid, _kind = _GENRE_PATH.match(path).groups()
            try:
                _dec = parse_decades(urllib.parse.parse_qs(parsed.query).get("decades", [""])[0])
            except ValueError:
                self._error(400, "decades must be comma-separated decade start years, e.g. 1990,2000")
                return
            if _kind == "curated":
                self._deezer(lambda a: deezer_genre_curated(a[0], a[1]), (_gid, _dec))
            else:
                self._deezer(lambda a: deezer_genre_chart(a[0], a[1], decades=a[2]),
                             (_gid, _kind, _dec))
        elif _ID_PATH.match(path):
            kind, item_id = _ID_PATH.match(path).groups()
            self._deezer(deezer_artist if kind == "artist" else deezer_album, item_id)
        elif path == "/api/downloads":
            state = urllib.parse.parse_qs(parsed.query).get("state", [""])[0]
            if state and state not in STATES:
                self._error(400, "unknown state")
                return
            self._send(200, {"downloads": self.store.list(state=state or None)})
        elif path == "/api/arl/status":
            self._send(200, {"status": self.arl.status(self.extractor)})
        else:
            self._error(404, "not found")

    def _deezer(self, fn, arg):
        try:
            self._send(200, fn(arg))
        except DeezerError as e:
            self._error(502, "deezer: %s" % e)

    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path
        data = self._read_json()
        if data is None:
            self._error(400, "invalid JSON")
            return
        if path == "/api/arl":
            self._post_arl(data)
        elif path == "/api/local-request":
            self._post_local_request(data)
        elif path == "/api/deezer-request":
            self._post_deezer_request(data)
        elif path == "/api/delete-history":
            self._send(200, delete_track(str(data.get("artist", "")), str(data.get("title", ""))))
        else:
            self._error(404, "not found")

    def _post_arl(self, data):
        # Admin first: nothing about the ARL is looked at until the server has
        # confirmed these Subsonic credentials belong to an admin.
        cookie = session_cookie(self.headers)
        u, t, s = data.get("u"), data.get("t"), data.get("s")
        if cookie:
            if not csrf_ok(self.headers):
                log("DENY   ARL update: cookie without X-Neon-Session header")
                self._error(403, "admin required")
                return
            u = u if isinstance(u, str) and u else "(session)"
        elif not (isinstance(u, str) and u and isinstance(t, str) and t and isinstance(s, str) and s):
            log("DENY   ARL update: no credentials")
            self._error(403, "admin required")
            return
        if not is_admin(u, t, s, cookie):
            log("DENY   ARL update user=%r: admin required" % u)
            self._error(403, "admin required")
            return
        # Response is only ever {"status": "ok"|"invalid"} — never the ARL.
        value = data.get("arl")
        value = value.strip() if isinstance(value, str) else ""
        if not ARL_RE.match(value):
            self._send(400, {"status": "invalid"})
            return
        ok = self.extractor.login(value)
        if not ok:
            if ok is None:
                log("ARL    not validated: extractor unreachable")
            else:
                log("ARL    rejected")
            self._send(502 if ok is None else 400, {"status": "invalid"})
            return
        try:
            self.arl.save(value)
        except OSError as e:
            log("ERROR  ARL save: %s" % e.strerror)
            self._send(500, {"status": "invalid"})
            return
        log("ARL    updated by user=%r" % u)
        self._send(200, {"status": "ok"})

    def _post_local_request(self, data):
        uid, artist, title = data.get("unique_id", ""), data.get("artist", ""), data.get("title", "")
        if uid:
            result = request_local_via_api(str(uid))
            if result == "ok":
                self._send(200, {"status": "ok"})
            elif result == "already_queued":
                self._send(200, {"status": "already_queued", "error": "Already in queue"})
            elif result == "rate_limited":
                self._send(200, {"status": "error", "error": "Rate limited - wait a moment"})
            else:
                self._send(200, {"status": "error", "error": "Request rejected"})
        elif artist and title:
            ok = find_and_request(str(artist), str(title)) == "ok"
            self._send(200, {"status": "ok" if ok else "error", "error": "" if ok else "Not found"})
        else:
            self._send(200, {"status": "error", "error": "Missing unique_id or artist+title"})

    def _post_deezer_request(self, data):
        url = data.get("deezer_url", "")
        if not isinstance(url, str) or not url:
            self._send(200, {"status": "error", "error": "No URL"})
            return
        artist, title = str(data.get("artist", ""))[:300], str(data.get("title", ""))[:300]
        existing = self.store.find_active(url)
        if existing:
            self._send(200, {"status": "downloading", "id": existing["id"], "download": existing})
            return
        ref = self.extractor.enqueue(url)
        if ref:
            row = self.store.create(artist, title, url, job_ref=ref)
            log("QUEUE  id=%s %s - %s" % (row["id"], artist, title))
            self._send(200, {"status": "downloading", "id": row["id"], "download": row})
        else:
            row = self.store.create(artist, title, url, state="failed", error="could not queue download")
            self._send(200, {"status": "failed", "id": row["id"], "download": row})


def main():
    extractor = make_extractor(EXTRACTOR)
    arl = ArlStore(ARL_FILE, cfg("ARL", ""))
    extractor.set_credential(arl.get())
    store = DownloadStore(STATE_DB)
    Handler.store, Handler.extractor, Handler.arl = store, extractor, arl

    threading.Thread(target=sync_loop, args=(store, extractor), daemon=True).start()
    threading.Thread(target=scan_for_new_downloads, daemon=True).start()

    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    server.daemon_threads = True
    log("neontune-deezer listening on :%d (EXTRACTOR=%s, MUSIC_DIR=%s, STATE_DB=%s, NAVIDROME_URL=%s, ARL %s)"
        % (PORT, EXTRACTOR, MUSIC_DIR, STATE_DB, NAVIDROME_URL, "set" if arl.get() else "NOT set"))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
