#!/usr/bin/env python3
"""neontune-deezer: the Deezer extraction pipeline, owned by neontune.

Deezer catalogue search/browse for the neontune client, plus queueing downloads to the
extractor (deemix) and tracking their state. It never writes audio itself: the extractor
writes each finished file to its own download location, and the rest of the pipeline takes
it from there. Python standard library only. All configuration comes from the environment,
falling back to a JSON config file (DEEZER_API_CONFIG, default /data/config.json) and then
to built-in defaults. No credential is ever written into this file.

Endpoints
  GET  /health               -> {"status": "ok"}
  GET  /api/deezer?q=         -> flat Deezer track search (artist, title, album, duration, deezer_url)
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
                                 ("unknown" = inconclusive check, NOT bad)
  POST /api/arl               -> body {"arl"} + neon_session cookie + X-Neon-Session: 1
                                 (legacy: {"arl","u","t","s"}) -> {"status": "ok"|"invalid"}
                                 (admin only; 403 otherwise)
  POST /api/deezer-request    -> body {"artist","title","deezer_url"}

Access (Handler._ROUTES is the single dispatch table; anything not in it is denied):
  /health is open. Every other route needs a valid session: the caller's neon_session cookie
  is forwarded to the Core ("ping"; legacy Subsonic u/t/s from the query string or JSON body
  when there is no cookie) -> 401 without one, 503 if the Core cannot be asked. POST /api/arl
  is admin-only (getScanStatus) -> 403 for a non-admin. Every POST must also send
  Content-Type: application/json (415 otherwise) and X-Neon-Session: 1 (403 otherwise),
  which a cross-site form or no-cors fetch cannot do (CSRF).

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
# The LIBRARY root. No code path reads it any more (only the startup log names it); it is kept so
# the deployed env/mount keep meaning what they did. This service never writes audio: deemix
# (DEEMIX_URL, its own container) writes each download to ITS downloadLocation, which is set in
# deemix, not here. Point that at deemix's mount of the fp-gate staging ROOT (/mnt/music/staging);
# the gate moves the file to the library root. Never repoint MUSIC_DIR at staging.
MUSIC_DIR = cfg("MUSIC_DIR", "/music")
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
    """Flat track search: GET /api/deezer?q=."""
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


# ── HTTP ─────────────────────────────────────────────────────────────────────

_ID_PATH = re.compile(r"^/api/deezer/(artist|album)/(\d{1,20})$")
_GENRE_PATH = re.compile(r"^/api/deezer/genre/(\d{1,20})/(albums|tracks|curated)$")


# Route guards. OPEN: anyone. SESSION: any valid Core session ("ping"). ADMIN: getScanStatus.
OPEN, SESSION, ADMIN = "open", "session", "admin"


class Handler(BaseHTTPRequestHandler):
    server_version = "neontune-deezer/1.0"
    store = None      # DownloadStore
    extractor = None  # Extractor
    arl = None        # ArlStore

    # (method, exact path | compiled regex, guard, handler method). The ONLY dispatch table.
    _ROUTES = (
        ("GET", "/health", OPEN, "_get_health"),            # compose/ops liveness probe
        ("GET", "/api/deezer", SESSION, "_get_flat_search"),
        ("GET", "/api/deezer/search", SESSION, "_get_search"),
        ("GET", "/api/deezer/similar", SESSION, "_get_similar"),
        ("GET", "/api/deezer/genres", SESSION, "_get_genres"),
        ("GET", "/api/deezer/hot", SESSION, "_get_hot"),
        ("GET", _GENRE_PATH, SESSION, "_get_genre"),
        ("GET", _ID_PATH, SESSION, "_get_item"),
        ("GET", "/api/downloads", SESSION, "_get_downloads"),
        ("GET", "/api/arl/status", SESSION, "_get_arl_status"),
        ("POST", "/api/deezer-request", SESSION, "_post_deezer_request"),
        ("POST", "/api/arl", ADMIN, "_post_arl"),
    )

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

    # ── Access control ────────────────────────────────────────────────────────
    # Every route is listed in _ROUTES with its guard; do_GET/do_POST dispatch ONLY through that
    # table, so there is no second, unguarded dispatcher to drift out of sync. Anything not in the
    # table, or listed with a guard that is not one of the three below, is denied (fail closed).

    def _caller(self, data):
        """(label, u, t, s, cookie) for the caller: the neon_session cookie when present (forwarded
        to the Core, as /api/arl does), else legacy Subsonic u/t/s from the JSON body (POST) or the
        query string (GET). Legacy u/t/s only work against Navidrome: Neon-Core refuses token auth."""
        cookie = session_cookie(self.headers)
        if data is None:
            data = {k: v[0] for k, v in urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query).items()}
        u, t, s = data.get("u"), data.get("t"), data.get("s")
        if cookie:
            return (u if isinstance(u, str) and u else "(session)"), u, t, s, cookie
        if isinstance(u, str) and u and isinstance(t, str) and t and isinstance(s, str) and s:
            return u, u, t, s, None
        return None, None, None, None, None

    def _authorize(self, guard, data):
        """True if the caller passes `guard`; otherwise sends the denial (and logs it) and returns False."""
        what = "%s %s" % (self.command, urllib.parse.urlparse(self.path).path)
        if guard is OPEN:
            return True
        if guard not in (SESSION, ADMIN):     # unknown/missing guard: never allowed
            log("DENY   %s: route has no guard" % what)
            self._error(403, "forbidden")
            return False
        label, u, t, s, cookie = self._caller(data)
        if label is None:
            log("DENY   %s: no credentials" % what)
            self._error(401, "authentication required")
            return False
        status, _ = subsonic_call("ping", u, t, s, cookie)
        if status != "ok":
            if status == "error":             # Core unreachable / garbled: still denied
                log("DENY   %s user=%r: music server unavailable" % (what, label))
                self._error(503, "authentication unavailable")
            else:
                log("DENY   %s user=%r: invalid session" % (what, label))
                self._error(401, "authentication required")
            return False
        if guard is ADMIN and not is_admin(u, t, s, cookie):
            log("DENY   %s user=%r: admin required" % (what, label))
            self._error(403, "admin required")
            return False
        return True

    def _route(self, method, path):
        """(guard, handler_name, match) for a request, or None when it is not in the table."""
        for m, pattern, guard, name in self._ROUTES:
            if m != method:
                continue
            match = pattern.match(path) if hasattr(pattern, "match") else (path == pattern or None)
            if match:
                return guard, name, match
        return None

    def _dispatch(self, method, data):
        parsed = urllib.parse.urlparse(self.path)
        route = self._route(method, parsed.path)
        if route is None:
            # Unlisted: authenticate first (so the table cannot be probed anonymously), never dispatch.
            if self._authorize(SESSION, data):
                self._error(404, "not found")
            return
        guard, name, match = route
        if not self._authorize(guard, data):
            return
        handler = getattr(self, name)
        if method == "GET":
            handler(parsed, match)
        else:
            handler(data)

    def do_GET(self):
        self._dispatch("GET", None)

    def do_POST(self):
        # Cheap, credential-free checks first. A cross-site no-cors "simple request" can neither
        # send Content-Type: application/json nor a custom header, so these two close CSRF.
        ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        if ctype != "application/json":
            log("DENY   POST %s: Content-Type %r" % (urllib.parse.urlparse(self.path).path, ctype))
            self._error(415, "Content-Type must be application/json")
            return
        if not csrf_ok(self.headers):
            log("DENY   POST %s: no X-Neon-Session header" % urllib.parse.urlparse(self.path).path)
            self._error(403, "X-Neon-Session header required")
            return
        data = self._read_json()
        if data is None:
            self._error(400, "invalid JSON")
            return
        self._dispatch("POST", data)

    # ── GET handlers: (parsed_url, match) ─────────────────────────────────────

    @staticmethod
    def _q(parsed):
        return urllib.parse.parse_qs(parsed.query).get("q", [""])[0].strip()

    def _get_health(self, parsed, match):
        self._send(200, {"status": "ok"})

    def _get_flat_search(self, parsed, match):
        self._send(200, {"results": search_deezer(self._q(parsed))})

    def _get_search(self, parsed, match):
        q = self._q(parsed)
        if len(q) < 2:
            self._error(400, "q must be at least 2 characters")
            return
        self._deezer(deezer_search_all, q)

    def _get_similar(self, parsed, match):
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

    def _get_genres(self, parsed, match):
        self._deezer(lambda _a: deezer_genres(), None)

    def _get_hot(self, parsed, match):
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

    def _get_genre(self, parsed, match):
        _gid, _kind = match.groups()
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

    def _get_item(self, parsed, match):
        kind, item_id = match.groups()
        self._deezer(deezer_artist if kind == "artist" else deezer_album, item_id)

    def _get_downloads(self, parsed, match):
        state = urllib.parse.parse_qs(parsed.query).get("state", [""])[0]
        if state and state not in STATES:
            self._error(400, "unknown state")
            return
        self._send(200, {"downloads": self.store.list(state=state or None)})

    def _get_arl_status(self, parsed, match):
        self._send(200, {"status": self.arl.status(self.extractor)})

    def _deezer(self, fn, arg):
        try:
            self._send(200, fn(arg))
        except DeezerError as e:
            self._error(502, "deezer: %s" % e)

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
