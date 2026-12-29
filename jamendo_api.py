#!/usr/bin/env python3
"""neontune-jamendo: royalty-free "Quick list" tracks from Jamendo, cached on disk.

Stdlib only. The Jamendo client_id comes from the environment, else from the
JSON config file (NEONTUNE_JAMENDO_CONFIG, default <data>/config.json; copy
config.example.jamendo.json there). It is never written into this file, never
logged, never returned, and never sent to the browser. Without it every route
that needs the Jamendo API answers 503 {"status":"error","error":"jamendo client_id not configured"}.

Endpoints (nginx strips /jamendo-api/)
  GET  /health                       -> {"status":"ok"}
  GET  /api/similar?artist=&genres=a,b&limit=20
                                     -> {"seed":{"artist","genres"},"cached","count","tracks":[...]}
  GET  /api/track?id=N               -> one normalized track (disk first)
  GET  /api/cache                    -> on-disk cache summary
  GET  /stream?trackid=N   (+HEAD)   -> audio/mpeg, Range-capable; disk first, else proxied
                                        from the fixed Jamendo CDN and stored once complete
  GET  /waveform?trackid=N           -> {"peaks": base64, "duration", "buckets"} (the shape
                                        fp_gate's /api/waveform serves), 404 if Jamendo has none

On-disk layout under NEONTUNE_JAMENDO_DATA (default /data), created on demand:
  cache/queries/<sha1>.json   raw API response + fetched_at (TTL QUERY_TTL)
  tracks/<id>.json            normalized track record (metadata + licence)
  waveform/<id>.json          waveform in the client's shape
  audio/<id>.mp32             audio, stored only when complete and the artist allows downloads

Every write is atomic (temp file in the same directory, then os.replace). An unreadable
or corrupt cache file is a miss, never an error.

The only hosts ever contacted are api.jamendo.com (API) and prod-1.storage.jamendo.com
(audio); both URLs are built here from validated integers and fixed constants, and a
redirect is followed only to another https://*.jamendo.com URL.
"""
import base64
import hashlib
import json
import os
import re
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


def log(msg):
    print(_scrub(str(msg)), file=sys.stdout, flush=True)


# ── Config ───────────────────────────────────────────────────────────────────

DATA_DIR = os.environ.get("NEONTUNE_JAMENDO_DATA") or "/data"
CONFIG_FILE = os.environ.get("NEONTUNE_JAMENDO_CONFIG") or os.path.join(DATA_DIR, "config.json")
PORT = int(os.environ.get("NEONTUNE_JAMENDO_PORT") or "9093")

API_BASE = "https://api.jamendo.com/v3.0/"
AUDIO_URL = "https://prod-1.storage.jamendo.com/?trackid=%d&format=mp32"
STREAM_PATH = "/jamendo-api/stream?trackid=%d"   # what the browser uses (through nginx)

QUERY_TTL = 7 * 24 * 3600   # cached API responses are served from disk for 7 days
HTTP_TIMEOUT = 15
AUDIO_TIMEOUT = 60
DEFAULT_LIMIT = 20
MAX_LIMIT = 50
PAGE_LIMIT = 50             # per Jamendo request (API max is 200)
MAX_TAGS = 8
MAX_AUDIO_BYTES = 200 * 1024 * 1024
CHUNK = 64 * 1024

NOT_CONFIGURED = "jamendo client_id not configured"
_PLACEHOLDERS = {"", "your_client_id", "your-client-id", "changeme", "placeholder", "xxxxxxxx"}

_cfg_lock = threading.Lock()
_cfg_state = {"mtime": None, "data": {}}


def _file_config():
    """The config file as a dict, re-read when its mtime changes (no restart to add the key)."""
    try:
        mtime = os.stat(CONFIG_FILE).st_mtime
    except OSError:
        return {}
    warn = None
    with _cfg_lock:
        if _cfg_state["mtime"] != mtime:
            data = {}
            try:
                with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                    data = json.load(f)
            except (OSError, ValueError) as e:
                warn = type(e).__name__
            if not isinstance(data, dict):
                data = {}
            _cfg_state.update(mtime=mtime, data=data)
        data = _cfg_state["data"]
    if warn:  # logged outside the lock: log() -> _scrub() -> client_id() comes back here
        log("WARN   config %s unreadable: %s" % (CONFIG_FILE, warn))
    return data


def client_id():
    """The configured client_id, or None when missing or still the placeholder."""
    value = os.environ.get("NEONTUNE_JAMENDO_CLIENT_ID") or _file_config().get("NEONTUNE_JAMENDO_CLIENT_ID")
    if not isinstance(value, str):
        return None
    value = value.strip()
    if value.lower() in _PLACEHOLDERS or value.startswith("<") or "your" in value.lower():
        return None
    return value


def _scrub(text):
    """Never let the client_id reach a log line, an error message or a cache file."""
    cid = None
    try:
        cid = client_id()
    except Exception:  # noqa: BLE001 - scrubbing must never raise
        pass
    if cid and isinstance(text, str):
        text = text.replace(cid, "***")
    return text


class ApiError(Exception):
    def __init__(self, code, msg):
        super().__init__(msg)
        self.code = code
        self.msg = msg


# ── Disk helpers ─────────────────────────────────────────────────────────────

def _dir(*parts):
    d = os.path.join(DATA_DIR, *parts)
    os.makedirs(d, exist_ok=True)
    return d


def atomic_write_bytes(path, data):
    d = os.path.dirname(path)
    os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".tmp-", dir=d)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def atomic_write_json(path, obj):
    atomic_write_bytes(path, _scrub(json.dumps(obj, separators=(",", ":"))).encode("utf-8"))


def read_json(path):
    """The JSON object at path, or None if missing, unreadable or corrupt (= a cache miss)."""
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as e:
        log("WARN   corrupt cache file %s (%s): treated as a miss" % (path, type(e).__name__))
        return None
    return data if isinstance(data, dict) else None


def track_path(tid):
    return os.path.join(DATA_DIR, "tracks", "%d.json" % tid)


def audio_path(tid):
    return os.path.join(DATA_DIR, "audio", "%d.mp32" % tid)


def waveform_path(tid):
    return os.path.join(DATA_DIR, "waveform", "%d.json" % tid)


# Per-key locks: two simultaneous requests for the same key never both hit the network
_locks_guard = threading.Lock()
_locks = {}


def key_lock(key):
    with _locks_guard:
        lk = _locks.get(key)
        if lk is None:
            lk = _locks[key] = threading.Lock()
        return lk


# ── Network (fixed Jamendo hosts only) ───────────────────────────────────────

class _JamendoOnlyRedirects(urllib.request.HTTPRedirectHandler):
    """Follow a redirect only to another https://*.jamendo.com URL."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        u = urllib.parse.urlsplit(newurl)
        host = (u.hostname or "").lower()
        if u.scheme != "https" or not (host == "jamendo.com" or host.endswith(".jamendo.com")):
            raise urllib.error.HTTPError(newurl, code, "redirect to a non-Jamendo host refused", headers, fp)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_opener = urllib.request.build_opener(_JamendoOnlyRedirects)
_UA = {"User-Agent": "neontune-jamendo/1.0"}


def _api_get(endpoint, params):
    """One Jamendo API call. endpoint is a fixed constant from this file."""
    cid = client_id()
    if not cid:
        raise ApiError(503, NOT_CONFIGURED)
    q = dict(params, client_id=cid, format="json")
    url = API_BASE + endpoint + "/?" + urllib.parse.urlencode(q)
    try:
        with _opener.open(urllib.request.Request(url, headers=_UA), timeout=HTTP_TIMEOUT) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        raise ApiError(502, _scrub("jamendo API HTTP %s" % e.code))
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise ApiError(502, _scrub("jamendo API unreachable: %s" % type(e).__name__))
    hdr = data.get("headers") if isinstance(data, dict) else None
    if not isinstance(hdr, dict) or hdr.get("status") != "success":
        msg = (hdr or {}).get("error_message") or "unexpected response"
        raise ApiError(502, _scrub("jamendo API error: %s" % msg))
    hdr.pop("next", None)  # a next-page URL would carry the client_id
    if not isinstance(data.get("results"), list):
        data["results"] = []
    return data


def cached_api(endpoint, params):
    """(response, cached) for one API query, from disk if fresh (QUERY_TTL), else fetched,
    stored atomically, and its tracks written to tracks/. client_id is not part of the key."""
    canon = endpoint + "?" + urllib.parse.urlencode(sorted(params.items()))
    key = hashlib.sha1(canon.encode("utf-8")).hexdigest()
    path = os.path.join(_dir("cache", "queries"), key + ".json")

    def fresh():
        c = read_json(path)
        if c and isinstance(c.get("response"), dict) and time.time() - float(c.get("fetched_at") or 0) < QUERY_TTL:
            return c["response"]
        return None

    hit = fresh()
    if hit is not None:
        return hit, True
    with key_lock("q:" + key):
        hit = fresh()  # someone else may have fetched it while we waited
        if hit is not None:
            return hit, True
        data = _api_get(endpoint, params)
        atomic_write_json(path, {"fetched_at": time.time(), "query": canon, "response": data})
        store_tracks(data["results"])
        return data, False


# ── Normalization ────────────────────────────────────────────────────────────

def _int(v, default=0):
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def _http_url(v):
    return v if isinstance(v, str) and v.startswith(("https://", "http://")) else ""


def licence_name(url):
    """'http://creativecommons.org/licenses/by-nc-nd/3.0/' -> 'CC BY-NC-ND 3.0'."""
    m = re.search(r"/licenses/([a-z\-]+)/([0-9.]+)", url or "")
    if m:
        return "CC %s %s" % (m.group(1).upper(), m.group(2))
    if "publicdomain" in (url or ""):
        return "Public Domain"
    return "Creative Commons" if url else ""


def normalize(t):
    """A Jamendo track -> the exact shape the client queues."""
    tid = _int(t.get("id"))
    mi = t.get("musicinfo") if isinstance(t.get("musicinfo"), dict) else {}
    tags = mi.get("tags") if isinstance(mi.get("tags"), dict) else {}
    genres = [g for g in (tags.get("genres") or []) if isinstance(g, str)]
    lic = t.get("license_ccurl") if isinstance(t.get("license_ccurl"), str) else ""
    return {
        "id": tid,
        "title": str(t.get("name") or ""),
        "artist": str(t.get("artist_name") or ""),
        "album": str(t.get("album_name") or ""),
        "duration": _int(t.get("duration")),
        "image": _http_url(t.get("album_image")) or _http_url(t.get("image")),
        "genres": genres,
        "license": lic,
        "licenseName": licence_name(lic),
        "dlAllowed": bool(t.get("audiodownload_allowed")),
        "contentIdFree": bool(t.get("content_id_free")),
        "streamUrl": STREAM_PATH % tid,
        "shareUrl": _http_url(t.get("shareurl")) or "https://www.jamendo.com/track/%d" % tid,
    }


NORMALIZED_KEYS = ("id", "title", "artist", "album", "duration", "image", "genres", "license",
                   "licenseName", "dlAllowed", "contentIdFree", "streamUrl", "shareUrl")


def _peaks(t):
    """The waveform peaks list of a raw track, or None. The field may arrive as a JSON string."""
    w = t.get("waveform")
    if isinstance(w, str):
        try:
            w = json.loads(w)
        except ValueError:
            return None
    p = w.get("peaks") if isinstance(w, dict) else None
    if not isinstance(p, list):
        return None
    vals = [abs(_int(v)) for v in p if isinstance(v, (int, float))]
    return vals or None


def waveform_record(peaks, duration):
    """Peaks -> {"peaks": base64 bytes 0..255, "duration", "buckets"} (fp_gate's shape).
    Jamendo's peak scale is not documented, so they are scaled so the loudest is 255."""
    top = max(peaks) or 1
    b = bytes(min(255, round(v * 255 / top)) for v in peaks)
    return {"peaks": base64.b64encode(b).decode("ascii"), "duration": duration, "buckets": len(b)}


def store_tracks(results):
    """One normalized record per track (+ its waveform), so a queue can be rebuilt offline."""
    now = time.time()
    for t in results:
        if not isinstance(t, dict) or _int(t.get("id")) <= 0:
            continue
        rec = normalize(t)
        rec.update({
            "releaseDate": str(t.get("releasedate") or ""),
            "shortUrl": _http_url(t.get("shorturl")),
            "position": _int(t.get("position")),
            "fetchedAt": now,
        })
        try:
            atomic_write_json(track_path(rec["id"]), rec)
            peaks = _peaks(t)
            if peaks:
                atomic_write_json(waveform_path(rec["id"]), waveform_record(peaks, rec["duration"]))
        except OSError as e:
            log("WARN   could not store track %d: %s" % (rec["id"], e))


def public(rec):
    return {k: rec.get(k) for k in NORMALIZED_KEYS}


# ── Features ─────────────────────────────────────────────────────────────────

_ARTIST_SPLIT = re.compile(r"\s*(?:/|,|&|;|\bfeat\.|\bft\.|\bwith\b)\s*", re.IGNORECASE)


def seed_artist(s):
    """'Tame Impala/JENNIE' -> 'Tame Impala'. xartist needs a single clean name."""
    s = (s or "").strip()
    for tok in _ARTIST_SPLIT.split(s):
        tok = tok.strip()
        if tok:
            return tok[:100]
    return ""


def seed_tags(genres):
    """'Alternative,Indie Pop,Dance' -> ['alternative','indie','pop','dance'] (Jamendo tags
    are single lower-case words)."""
    out = []
    for g in (genres or "").split(","):
        for w in re.split(r"[\s/&\-_+]+", g.strip().lower()):
            w = re.sub(r"[^a-z0-9]", "", w)
            if w and w not in out:
                out.append(w)
    return out[:MAX_TAGS]


_SIMILAR_BASE = {"include": "musicinfo licenses", "audioformat": "mp32", "limit": str(PAGE_LIMIT)}


def similar(artist, genres, limit):
    token = seed_artist(artist)
    tags = seed_tags(genres)
    if not token and not tags:
        raise ApiError(400, "artist or genres required")
    if not client_id():
        raise ApiError(503, NOT_CONFIGURED)
    lists, all_cached = [], True
    # xartist and fuzzytags are AND-ed by Jamendo, so they are two separate queries, merged
    if token:
        data, cached = cached_api("tracks", dict(_SIMILAR_BASE, xartist=token))
        lists.append(data["results"])
        all_cached = all_cached and cached
    if tags:
        data, cached = cached_api("tracks", dict(_SIMILAR_BASE, fuzzytags=" ".join(tags)))
        lists.append(data["results"])
        all_cached = all_cached and cached
    seen, tracks = set(), []
    for results in lists:  # artist hits first
        for t in results:
            if not isinstance(t, dict):
                continue
            tid = _int(t.get("id"))
            if tid <= 0 or tid in seen:
                continue
            seen.add(tid)
            tracks.append(normalize(t))
            if len(tracks) >= limit:
                break
        if len(tracks) >= limit:
            break
    return {"seed": {"artist": token, "genres": tags}, "cached": all_cached,
            "count": len(tracks), "tracks": tracks}


def get_track(tid):
    """The stored record for tid; fetched by id (and stored) only when not on disk."""
    rec = read_json(track_path(tid))
    if rec and _int(rec.get("id")) == tid:
        return rec
    data, _ = cached_api("tracks", {"id": str(tid), "include": "musicinfo licenses", "audioformat": "mp32"})
    rec = read_json(track_path(tid))
    if not rec or _int(rec.get("id")) != tid:
        if not data["results"]:
            raise ApiError(404, "track not found")
        raise ApiError(500, "could not store track record")
    return rec


def get_waveform(tid):
    w = read_json(waveform_path(tid))
    if w and isinstance(w.get("peaks"), str):
        return w
    if os.path.exists(track_path(tid)) or not client_id():
        # the track was stored without peaks: Jamendo has none for it
        raise ApiError(404, "no waveform for this track")
    get_track(tid)  # stores the waveform too, when Jamendo has one
    w = read_json(waveform_path(tid))
    if w and isinstance(w.get("peaks"), str):
        return w
    raise ApiError(404, "no waveform for this track")


def cache_summary():
    def count(d, suffix):
        try:
            return sum(1 for n in os.listdir(d) if n.endswith(suffix) and not n.startswith("."))
        except OSError:
            return 0
    audio_dir = os.path.join(DATA_DIR, "audio")
    n_audio, total = 0, 0
    try:
        for n in os.listdir(audio_dir):
            if n.endswith(".mp32") and not n.startswith("."):
                n_audio += 1
                try:
                    total += os.path.getsize(os.path.join(audio_dir, n))
                except OSError:
                    pass
    except OSError:
        pass
    return {
        "configured": bool(client_id()),
        "queryTtlSeconds": QUERY_TTL,
        "queries": count(os.path.join(DATA_DIR, "cache", "queries"), ".json"),
        "tracks": count(os.path.join(DATA_DIR, "tracks"), ".json"),
        "waveforms": count(os.path.join(DATA_DIR, "waveform"), ".json"),
        "audio": n_audio,
        "audioBytes": total,
    }


# ── Range parsing ────────────────────────────────────────────────────────────

_RANGE = re.compile(r"^bytes=(\d*)-(\d*)$")


def parse_range(header, size):
    """(start, end) inclusive for a single-range header against a known size.
    None = no/ignorable header (serve all). 'invalid' = 416."""
    if not header:
        return None
    m = _RANGE.match(header.strip())
    if not m or (not m.group(1) and not m.group(2)):
        return None  # multi-range or malformed: RFC 7233 allows ignoring it
    if m.group(1):
        start = int(m.group(1))
        end = int(m.group(2)) if m.group(2) else size - 1
    else:
        n = int(m.group(2))
        if n == 0:
            return "invalid"
        start, end = max(0, size - n), size - 1
    if start >= size or end < start:
        return "invalid"
    return start, min(end, size - 1)


def positive_id(v):
    if not isinstance(v, str) or not re.fullmatch(r"[1-9][0-9]{0,11}", v):
        return None
    return int(v)


# ── HTTP ─────────────────────────────────────────────────────────────────────

class Handler(BaseHTTPRequestHandler):
    server_version = "neontune-jamendo/1.0"
    protocol_version = "HTTP/1.1"

    def _send(self, code, obj, cache="no-store"):
        body = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _error(self, code, msg):
        self._send(code, {"status": "error", "error": _scrub(msg)})

    def log_message(self, fmt, *args):
        log("%s %s" % (self.address_string(), fmt % args))

    def _qs(self):
        parsed = urllib.parse.urlparse(self.path)
        return parsed.path, {k: v[0] for k, v in urllib.parse.parse_qs(parsed.query).items()}

    def do_HEAD(self):
        path, q = self._qs()
        if path == "/stream":
            self._stream(q, head=True)
        elif path == "/health":
            self._send(200, {"status": "ok"})
        else:
            self._error(404, "not found")

    def do_GET(self):
        path, q = self._qs()
        try:
            if path == "/health":
                self._send(200, {"status": "ok"})
            elif path == "/api/similar":
                limit = max(1, min(MAX_LIMIT, _int(q.get("limit"), DEFAULT_LIMIT) or DEFAULT_LIMIT))
                self._send(200, similar(q.get("artist", ""), q.get("genres", ""), limit))
            elif path == "/api/track":
                tid = positive_id(q.get("id"))
                if not tid:
                    raise ApiError(400, "id must be a positive integer")
                self._send(200, public(get_track(tid)))
            elif path == "/api/cache":
                self._send(200, cache_summary())
            elif path == "/stream":
                self._stream(q, head=False)
            elif path == "/waveform":
                tid = positive_id(q.get("trackid"))
                if not tid:
                    raise ApiError(400, "trackid must be a positive integer")
                self._send(200, get_waveform(tid), cache="public, max-age=604800")
            else:
                self._error(404, "not found")
        except ApiError as e:
            self._error(e.code, e.msg)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:  # noqa: BLE001 - one bad request must not kill the thread silently
            log("ERROR  %s: %s" % (path, e))
            try:
                self._error(500, "internal error")
            except OSError:
                pass

    # ── /stream ──

    def _stream(self, q, head):
        tid = positive_id(q.get("trackid"))
        if not tid:
            self._error(400, "trackid must be a positive integer")
            return
        rng = self.headers.get("Range")
        path = audio_path(tid)
        if os.path.isfile(path):
            self._serve_file(path, rng, head)
            return
        upstream = AUDIO_URL % tid  # fixed host and path; tid is a validated int
        if head:
            self._proxy(upstream, None, head=True)
            return
        r = _RANGE.match((rng or "").strip())
        # No Range, or "bytes=0-": a whole-file read we can tee into the cache (answered 200)
        from_start = not rng or bool(r and r.group(1) == "0" and not r.group(2))
        if from_start and self._may_cache(tid):
            lk = key_lock("a:%d" % tid)
            if lk.acquire(blocking=False):
                try:
                    if os.path.isfile(path):  # finished by another request meanwhile
                        self._serve_file(path, rng, head)
                    else:
                        self._fetch_and_store(upstream, path)
                finally:
                    lk.release()
                return
        # A mid-file Range (seek before the file is cached), a download in progress elsewhere,
        # or an artist who does not allow downloads: stream through, never cache the part.
        self._proxy(upstream, rng, head=False)
        if rng and self._may_cache(tid):
            threading.Thread(target=background_fill, args=(tid,), daemon=True).start()

    @staticmethod
    def _may_cache(tid):
        rec = read_json(track_path(tid))
        return bool(rec and rec.get("dlAllowed"))

    def _audio_headers(self, code, length, extra=None):
        self.send_response(code)
        self.send_header("Content-Type", "audio/mpeg")
        self.send_header("Accept-Ranges", "bytes")
        if length is not None:
            self.send_header("Content-Length", str(length))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        if length is None:
            self.send_header("Connection", "close")
            self.close_connection = True
        self.end_headers()

    def _serve_file(self, path, rng, head):
        try:
            f = open(path, "rb")
        except OSError:
            self._error(404, "audio not available")
            return
        with f:
            size = os.fstat(f.fileno()).st_size
            span = parse_range(rng, size)
            if span == "invalid":
                self.send_response(416)
                self.send_header("Content-Range", "bytes */%d" % size)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if span is None:
                start, end, code, extra = 0, size - 1, 200, {}
            else:
                start, end = span
                code, extra = 206, {"Content-Range": "bytes %d-%d/%d" % (start, end, size)}
            self._audio_headers(code, end - start + 1, extra)
            if head:
                return
            f.seek(start)
            left = end - start + 1
            while left > 0:
                buf = f.read(min(CHUNK, left))
                if not buf:
                    break
                self.wfile.write(buf)
                left -= len(buf)

    def _open_upstream(self, url, rng, method="GET"):
        headers = dict(_UA)
        if rng:
            m = _RANGE.match(rng.strip())
            if m and (m.group(1) or m.group(2)):
                headers["Range"] = "bytes=%s-%s" % (m.group(1), m.group(2))  # only digits pass
        return _opener.open(urllib.request.Request(url, headers=headers, method=method), timeout=AUDIO_TIMEOUT)

    def _proxy(self, url, rng, head):
        """Pass-through (no caching): relay status, length and Content-Range."""
        try:
            resp = self._open_upstream(url, rng, "HEAD" if head else "GET")
        except urllib.error.HTTPError as e:
            if e.code == 416:
                self.send_response(416)
                cr = e.headers.get("Content-Range") if e.headers else None
                if cr:
                    self.send_header("Content-Range", cr)
                self.send_header("Content-Length", "0")
                self.end_headers()
            else:
                self._error(502, "jamendo audio HTTP %s" % e.code)
            return
        except (urllib.error.URLError, OSError) as e:
            self._error(502, "jamendo audio unreachable: %s" % type(e).__name__)
            return
        with resp:
            code = resp.status if resp.status in (200, 206) else 502
            if code == 502:
                self._error(502, "jamendo audio HTTP %s" % resp.status)
                return
            length = resp.headers.get("Content-Length")
            extra = {}
            if code == 206 and resp.headers.get("Content-Range"):
                extra["Content-Range"] = resp.headers["Content-Range"]
            self._audio_headers(code, int(length) if length and length.isdigit() else None, extra)
            if head:
                return
            while True:
                buf = resp.read(CHUNK)
                if not buf:
                    break
                self.wfile.write(buf)

    def _fetch_and_store(self, url, path):
        """Full GET from the start: tee to the browser and to a temp file; the temp file is
        renamed into place only when every byte arrived. If the browser goes away mid-way the
        download still finishes (so the cache completes)."""
        try:
            resp = self._open_upstream(url, None)
        except urllib.error.HTTPError as e:
            self._error(502, "jamendo audio HTTP %s" % e.code)
            return
        except (urllib.error.URLError, OSError) as e:
            self._error(502, "jamendo audio unreachable: %s" % type(e).__name__)
            return
        with resp:
            if resp.status != 200:
                self._error(502, "jamendo audio HTTP %s" % resp.status)
                return
            length = resp.headers.get("Content-Length")
            total = int(length) if length and length.isdigit() else None
            out = self.wfile
            try:
                self._audio_headers(200, total)
            except OSError:
                out = None
            _tee_to_cache(resp, path, total, out)


def _tee_to_cache(resp, path, total, out):
    """Copy resp to a temp file (and to out while it accepts writes). os.replace into path
    only if complete. Returns whether out still accepted writes at the end."""
    d = _dir("audio")
    fd, tmp = tempfile.mkstemp(prefix=".tmp-", dir=d)
    got, ok = 0, False
    try:
        with os.fdopen(fd, "wb") as f:
            while True:
                buf = resp.read(CHUNK)
                if not buf:
                    break
                got += len(buf)
                if got > MAX_AUDIO_BYTES:
                    raise OSError("audio larger than %d bytes" % MAX_AUDIO_BYTES)
                f.write(buf)
                if out is not None:
                    try:
                        out.write(buf)
                    except OSError:
                        out = None  # browser gone (seek/skip): keep filling the cache
            f.flush()
            os.fsync(f.fileno())
        ok = got > 0 and (total is None or got == total)
        if ok:
            os.replace(tmp, path)
            log("CACHED %s (%d bytes)" % (os.path.basename(path), got))
        else:
            log("WARN   incomplete audio for %s (%d of %s bytes): not cached"
                % (os.path.basename(path), got, total))
    except (OSError, urllib.error.URLError) as e:
        log("WARN   audio fetch for %s failed: %s" % (os.path.basename(path), e))
    finally:
        if not ok:
            try:
                os.unlink(tmp)
            except OSError:
                pass
    return out is not None


def background_fill(tid):
    """Fetch the whole file into the cache (after a mid-file seek passed through uncached)."""
    lk = key_lock("a:%d" % tid)
    if not lk.acquire(blocking=False):
        return  # already being fetched
    try:
        if os.path.isfile(audio_path(tid)):
            return
        req = urllib.request.Request(AUDIO_URL % tid, headers=_UA)
        with _opener.open(req, timeout=AUDIO_TIMEOUT) as resp:
            if resp.status != 200:
                return
            length = resp.headers.get("Content-Length")
            _tee_to_cache(resp, audio_path(tid), int(length) if length and length.isdigit() else None, None)
    except (urllib.error.URLError, OSError) as e:
        log("WARN   background audio fill %d failed: %s" % (tid, type(e).__name__))
    finally:
        lk.release()


def main():
    for sub in (("cache", "queries"), ("tracks",), ("audio",), ("waveform",)):
        try:
            _dir(*sub)
        except OSError as e:
            log("WARN   cannot create %s: %s" % (os.path.join(DATA_DIR, *sub), e))
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    server.daemon_threads = True
    log("neontune-jamendo listening on :%d (DATA=%s, client_id %s)"
        % (PORT, DATA_DIR, "set" if client_id() else "NOT set"))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
