#!/usr/bin/env python3
"""Fingerprint arrival gate: staging -> library (ALLOW) or quarantine.

Polls FP_STAGING for audio files. Once a file has stopped growing it is fingerprinted
(full file) and looked up in the index:

    score >= FP_DUP                 -> quarantine, reason "duplicate"
    FP_RELATED <= score < FP_DUP    -> quarantine, reason "related"  (never deleted)
    score <  FP_RELATED             -> ALLOW: move into FP_LIBRARY/<relpath>

Staging, the library and the quarantine may be separate mounts (in the container /staging and
/music are two bind mounts, even though they come from one host filesystem), and rename(2)
returns EXDEV across mount points. So moves go through move_file(): a plain os.replace() when
it works, otherwise copy to a dot-prefixed temp in the destination directory, fsync, then an
atomic os.replace() into place and unlink the source. A crash never leaves a half-written file
under its final name.

Destination already exists -> quarantine "exists". Any exception -> quarantine "error"
(never deleted). Every decision goes to the `decisions` table and one line on stdout.

A small HTTP API (FP_HTTP_PORT, default 9092, 0 disables) runs in a daemon thread so the
user can see and resolve what is held (proxied by neontune's nginx at /fp-api/):

    GET  /health                  -> {"status":"ok"}
    GET  /api/quarantine          -> {"status":"ok","items":[...]}   (read from the sidecars)
    POST /api/quarantine/action   -> body {name,action}; action = discard|restore|replace
    GET  /api/waveform?path=      -> {"peaks": base64, "duration", "buckets"}  (any signed-in user)
    GET  /api/status              -> {"indexed", "withoutPeaks", "paths": [...], "crawl": {...},
                                      "library", "db"}  (any signed-in user; the Core's coverage view)
    POST /api/analyze             -> body {path}: decode once -> peaks + fingerprint + verdict.
                                     Pure compute, no state change. `path` must be an existing
                                     audio file under FP_ANALYZE_ROOTS (default /incoming).
    POST /api/index               -> body {path, peaks, fingerprint, duration[, artist, title,
                                     size, mtime]}: write the index row for a FUTURE library path
                                     (Neon-Core calls it before it moves the file into place, so
                                     /api/waveform serves it the instant the track appears).

The two compute routes are Neon-Core's ingest calls (ingest.py). The Core calls them from a
background thread with no user session, so they accept EITHER the shared secret
NEON_INTERNAL_TOKEN in the X-Neon-Internal header (constant-time compare) OR an admin session
(neon_session cookie + X-Neon-Session: 1). NEON_INTERNAL_TOKEN unset (or shorter than 16 chars)
-> both routes answer 503: they never fall back to unauthenticated, and no default token exists.
The value must come from an env file, never from the compose body or this source.

Scheduled re-crawl: every FP_CRAWL_INTERVAL seconds (default 3600, 0 = off) a background thread
runs fp_crawl.crawl() over FP_LIBRARY, so files that reach the library without passing through
/staging (a deploy window, a manual copy, a restore) still get indexed. One crawl at a time
(a non-blocking lock: a tick that finds one in flight is skipped). The crawl uses its own sqlite
connection and commits per file, so /api/waveform and the gate loop never wait behind a decode.

Callers authenticate with the neontune web client's neon_session cookie (forwarded to the music
server; POSTs also need the header X-Neon-Session: 1), or legacy ?u=&t=&s= / body u,t,s (Navidrome).

The list and the actions are admin-only (the list exposes library paths): the caller's Subsonic credentials must pass the server's admin-only
getScanStatus (same contract as admin_api.py). A client-supplied flag is never trusted.
The waveform is NOT admin-only (every signed-in user plays music): it needs only a valid
session (Subsonic ping) and returns the indexed peaks for one library-relative path.

    python3 fp_gate.py [--once]
"""
import argparse
import base64
import errno
import hmac
import json
import os
import shutil
import sqlite3
import struct
import sys
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import fp_crawl
import fp_lib

IGNORED_SUFFIXES = (".part", ".tmp", ".!ut")


def env_bool(name, default=False):
    v = os.environ.get(name)
    if v is None:
        return default
    return v.strip().lower() in ("1", "true", "yes", "on")


class Config:
    def __init__(self):
        e = os.environ.get
        self.staging = os.path.abspath(e("FP_STAGING", "/staging"))
        self.library = os.path.abspath(e("FP_LIBRARY", "/music"))
        self.db = e("FP_DB", "/data/fingerprints.db")
        self.quarantine = os.path.abspath(e("FP_QUARANTINE", "/staging/.quarantine"))
        self.dup = float(e("FP_DUP", "0.50"))
        self.related = float(e("FP_RELATED", "0.15"))
        self.settle = float(e("FP_SETTLE", "10"))
        self.poll = float(e("FP_POLL", "5"))
        self.delete_duplicates = env_bool("FP_DELETE_DUPLICATES", False)
        self.http_port = int(e("FP_HTTP_PORT", "9092"))
        self.navidrome = e("NAVIDROME_URL", "http://172.16.16.246:4533").rstrip("/")
        # seconds between scheduled incremental re-crawls of the library; 0 disables them
        self.crawl_interval = float(e("FP_CRAWL_INTERVAL", "3600") or 0)
        # POST /api/analyze reads only files under these roots (':'-separated): Neon-Core's
        # /incoming, mounted at the SAME container path in both services
        self.analyze_roots = [os.path.abspath(p) for p in e("FP_ANALYZE_ROOTS", "/incoming").split(":")
                              if p.strip()]
        # shared secret for /api/analyze and /api/index (X-Neon-Internal); no default, ever
        self.internal_token = (e("NEON_INTERNAL_TOKEN") or "").strip()


class Crawler:
    """Scheduled incremental re-crawl of the library (fp_crawl.crawl) in a daemon thread.

    Concurrency: `self._busy` is acquired non-blocking, so at most one crawl runs in this process;
    a tick (or a run_now()) that finds one in flight is skipped, never queued. The crawl opens
    its own sqlite connection; nothing here touches Gate.conn or holds a lock across a decode."""

    FIRST_DELAY = 60  # seconds after start before the first crawl (let the gate settle first)

    def __init__(self, cfg, crawl=None, clock=time.time):
        self.cfg = cfg
        self._crawl = crawl or fp_crawl.crawl
        self._clock = clock
        self._busy = threading.Lock()
        self._state_lock = threading.Lock()
        self._stop = threading.Event()
        self.state = {"running": False, "lastStart": None, "lastEnd": None,
                      "added": None, "removed": None, "failed": None, "files": None,
                      "error": None, "interval": cfg.crawl_interval}

    def snapshot(self):
        with self._state_lock:
            return dict(self.state)

    def _set(self, **kw):
        with self._state_lock:
            self.state.update(kw)

    def run_now(self):
        """One crawl in the calling thread. Returns its stats, or None if one was already running."""
        if not self._busy.acquire(blocking=False):
            log("CRAWL   skipped: a crawl is already running")
            return None
        try:
            t0 = self._clock()
            self._set(running=True, lastStart=int(t0), error=None)
            try:
                st = self._crawl(self.cfg.library, self.cfg.db, out=lambda line: log("CRAWL   " + line))
            except Exception as e:  # recorded and logged; the next tick tries again
                self._set(lastEnd=int(self._clock()), error="%s: %s" % (type(e).__name__, e))
                log("CRAWL   failed after %.0fs: %s: %s" % (self._clock() - t0, type(e).__name__, e))
                traceback.print_exc()
                return None
            self._set(lastEnd=int(self._clock()), added=st["added"], removed=st["removed"],
                      failed=st["failed"], files=st["files"])
            log("CRAWL   done: %d files scanned, %d added, %d removed, %d failed, %d in index, %.1fs"
                % (st["files"], st["added"], st["removed"], st["failed"], st["indexed"],
                   st["seconds"]))
            return st
        finally:
            self._set(running=False)
            self._busy.release()

    def loop(self):
        if self._stop.wait(min(self.FIRST_DELAY, self.cfg.crawl_interval)):
            return
        while not self._stop.is_set():
            self.run_now()
            if self._stop.wait(self.cfg.crawl_interval):
                return

    def start(self):
        if self.cfg.crawl_interval <= 0:
            log("crawl: scheduled re-crawl disabled (FP_CRAWL_INTERVAL=%s)" % self.cfg.crawl_interval)
            return None
        t = threading.Thread(target=self.loop, name="fp-crawl", daemon=True)
        t.start()
        log("crawl: incremental re-crawl of %s every %.0fs" % (self.cfg.library, self.cfg.crawl_interval))
        return t

    def stop(self):
        self._stop.set()


def move_file(src, dst):
    """Move src to dst, surviving a cross-mount rename.

    os.replace() is atomic only within one mount. /staging and /music are separate bind
    mounts, so rename returns EXDEV there. Fall back to copy-into-place:
      1. copy to a dot-prefixed temp in the DESTINATION directory (same mount as dst)
      2. flush + fsync, then os.replace() temp -> dst   (atomic, same mount)
      3. unlink the source
    A crash mid-copy leaves only a dot-prefixed temp, never a half-written file at dst.
    Only EXDEV triggers the fallback; any other OSError propagates. Like os.replace(), an
    existing dst is overwritten, so callers must check for it first.
    """
    try:
        os.replace(src, dst)
        return
    except OSError as e:
        if e.errno != errno.EXDEV:
            raise
    ddir = os.path.dirname(os.path.abspath(dst))
    tmp = os.path.join(ddir, "." + os.path.basename(dst) + ".fptmp")
    try:
        with open(src, "rb") as fi, open(tmp, "wb") as fo:
            shutil.copyfileobj(fi, fo, 1024 * 1024)
            fo.flush()
            shutil.copystat(src, tmp)  # mtime/atime/mode; before fsync so it is durable too
            os.fsync(fo.fileno())
        os.replace(tmp, dst)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    try:
        dfd = os.open(ddir, os.O_RDONLY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    except OSError:
        pass  # best effort: some filesystems refuse fsync on a directory
    os.unlink(src)


def log(msg):
    print("%s %s" % (time.strftime("%Y-%m-%dT%H:%M:%S"), msg), flush=True)


class Matcher:
    """The in-memory hash index, shared by the gate loop (main thread) and the HTTP API's
    /api/analyze and /api/index (handler threads). Every read or write of the index holds
    `lock`; no decode ever runs under it. The caller passes its OWN sqlite connection (a
    connection belongs to the thread that opened it)."""

    def __init__(self):
        self.index = None
        self.sig = None
        self.lock = threading.RLock()

    @staticmethod
    def sig_of(conn):
        return conn.execute("SELECT count(*), max(id), max(indexed_at) FROM track").fetchone()

    def reload(self, conn, force=False):
        """Rebuild the index if the table changed under us (a crawl ran). Returns the row count."""
        with self.lock:
            sig = self.sig_of(conn)
            if force or self.index is None or sig != self.sig:
                t0 = time.time()
                self.index = fp_lib.build_index(conn)
                self.sig = sig
                log("index loaded: %d tracks, %d hashes (%.1fs)" % (sig[0], len(self.index),
                                                                    time.time() - t0))
            return sig[0]

    def best(self, fp, conn):
        """(top match or None, score). An empty index is no match: (None, 0.0)."""
        with self.lock:
            self.reload(conn)
            matches = fp_lib.lookup(fp, self.index, conn)
        top = matches[0] if matches else None
        return top, (top["score"] if top else 0.0)

    def add(self, conn, tid, fp, sig_before=None):
        """Add one freshly written row's hashes. The signature is advanced only when nothing
        else changed the table since `sig_before` (else the next reload picks everything up)."""
        with self.lock:
            if self.index is None:
                return
            fp_lib.add_to_index(self.index, tid, fp)
            if sig_before is None or sig_before == self.sig:
                self.sig = self.sig_of(conn)


class Gate:
    def __init__(self, cfg, matcher=None):
        self.cfg = cfg
        self.conn = None
        self.matcher = matcher or Matcher()
        # path -> {"size", "mtime", "since"}: since = when (size, mtime) was first seen as-is
        self.seen = {}
        # path -> (size, mtime) of a file we failed to even quarantine; skip until it changes
        self.stuck = {}

    # ── index ────────────────────────────────────────────────────────────────
    @property
    def index(self):
        return self.matcher.index

    @property
    def index_sig(self):
        return self.matcher.sig

    def _sig(self):
        return Matcher.sig_of(self.conn)

    def open(self):
        """Open the index. Returns False (and logs loudly) when it is missing or empty."""
        if not os.path.exists(self.cfg.db):
            log("FATAL: fingerprint index %s does not exist — refusing to run. With no index "
                "every arrival would be ALLOWed into the library. Build it first: "
                "python3 /app/fp_crawl.py %s" % (self.cfg.db, self.cfg.library))
            return False
        self.conn = fp_lib.open_db(self.cfg.db)
        n = fp_lib.track_count(self.conn)
        if n == 0:
            log("FATAL: fingerprint index %s is EMPTY — refusing to run. With no index every "
                "arrival would be ALLOWed into the library. Build it first: "
                "python3 /app/fp_crawl.py %s" % (self.cfg.db, self.cfg.library))
            return False
        self.reload_index(force=True)
        return True

    def reload_index(self, force=False):
        """Rebuild the in-memory index if the table changed under us (e.g. a crawl ran)."""
        return self.matcher.reload(self.conn, force=force)

    # ── scanning ─────────────────────────────────────────────────────────────
    def candidates(self):
        q = os.path.realpath(self.cfg.quarantine)
        for dirpath, dirnames, filenames in os.walk(self.cfg.staging):
            dirnames[:] = [d for d in dirnames if not d.startswith(".")
                           and os.path.realpath(os.path.join(dirpath, d)) != q]
            for f in filenames:
                if f.startswith(".") or f.lower().endswith(IGNORED_SUFFIXES):
                    continue
                if fp_lib.is_audio(f):
                    yield os.path.join(dirpath, f)

    def ready(self, path, now, once):
        """True once size+mtime have been unchanged for FP_SETTLE seconds and mtime is older
        than FP_SETTLE. A half-written file fingerprints as garbage, so this is strict."""
        try:
            st = os.stat(path)
        except OSError:
            self.seen.pop(path, None)
            return False
        key = (st.st_size, st.st_mtime)
        if self.stuck.get(path) == key:
            return False
        prev = self.seen.get(path)
        if prev is None or (prev["size"], prev["mtime"]) != key:
            # first sighting, or it grew / was touched: (re)start the settle clock.
            # With --once there is no earlier poll to compare against, so the only evidence
            # of "stopped growing" is the mtime age; start the clock at the mtime instead.
            since = min(now, st.st_mtime) if once else now
            self.seen[path] = {"size": st.st_size, "mtime": st.st_mtime, "since": since}
            prev = self.seen[path]
        s = self.cfg.settle
        return (now - prev["since"] >= s) and (now - st.st_mtime >= s)

    def run_pass(self, once=False):
        if self.reload_index() == 0:
            log("FATAL: fingerprint index became EMPTY — not deciding anything this pass")
            return 0
        now = time.time()
        present = set()
        decided = 0
        for path in sorted(self.candidates()):
            present.add(path)
            if self.ready(path, now, once):
                self.process(path)
                decided += 1
        for p in list(self.seen):
            if p not in present:
                self.seen.pop(p, None)
        for p in list(self.stuck):
            if p not in present:
                self.stuck.pop(p, None)
        return decided

    # ── decisions ────────────────────────────────────────────────────────────
    def process(self, path):
        rel = os.path.relpath(path, self.cfg.staging)
        try:
            st0 = os.stat(path)
            info = fp_lib.analyze(path)
            st1 = os.stat(path)
            if (st0.st_size, st0.st_mtime) != (st1.st_size, st1.st_mtime):
                # it changed while we were decoding it: not settled after all, retry later
                log("RESET   %s changed during analysis; waiting for it to settle again" % rel)
                self.seen.pop(path, None)
                return
            top, score = self.matcher.best(info["fingerprint"], self.conn)
            v = fp_lib.verdict(score, self.cfg.dup, self.cfg.related)
            if v == "DUPLICATE":
                if self.cfg.delete_duplicates:
                    os.remove(path)
                    self.record(path, "delete", "duplicate", score, top)
                    self.cleanup_dirs(path)
                else:
                    self.quarantine(path, "duplicate", score, top, st1.st_size)
            elif v == "RELATED":
                self.quarantine(path, "related", score, top, st1.st_size)
            else:
                self.allow(path, rel, score, top, info, st1.st_size)
        except Exception as e:
            msg = "%s: %s" % (type(e).__name__, e)
            stderr = getattr(e, "stderr", None)
            if stderr:
                msg += " | " + (stderr.decode("utf-8", "replace") if isinstance(stderr, bytes)
                                else str(stderr)).strip()[-500:]
            try:
                size = os.stat(path).st_size
            except OSError:
                size = None
            try:
                self.quarantine(path, "error", None, None, size, message=msg)
            except Exception as e2:
                # could not even quarantine: leave the file exactly where it is, don't retry
                # until it changes, and never delete.
                log("STUCK   %s: %s; quarantine also failed: %s" % (rel, msg, e2))
                traceback.print_exc()
                try:
                    st = os.stat(path)
                    self.stuck[path] = (st.st_size, st.st_mtime)
                except OSError:
                    pass
                try:
                    self.record(path, "stuck", "error", None, None, message="%s; %s" % (msg, e2))
                except Exception:
                    pass
        finally:
            if not os.path.exists(path):
                self.seen.pop(path, None)

    def allow(self, path, rel, score, top, info, size):
        dest = os.path.join(self.cfg.library, rel)
        if os.path.lexists(dest):
            self.quarantine(path, "exists", score, top, size,
                            message="destination already exists: %s" % dest)
            return
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        move_file(path, dest)  # rename, or copy+fsync+rename across mounts
        self.record(path, "allow", "new", score, top, dest=dest)
        self.cleanup_dirs(path)
        # index the new arrival immediately, so a second copy arriving next is caught
        try:
            artist, title = fp_lib.read_tags(dest)
            tid = fp_lib.upsert(self.conn, dest, artist, title, info)
            self.matcher.add(self.conn, tid, info["fingerprint"])
        except Exception as e:
            log("WARN    allowed %s but could not add it to the index: %s" % (dest, e))

    def quarantine(self, path, reason, score, top, size, message=None):
        os.makedirs(self.cfg.quarantine, exist_ok=True)
        rel = os.path.relpath(path, self.cfg.staging)
        flat = rel.replace(os.sep, "__")
        base, ext = os.path.splitext(flat)
        name, n = flat, 1
        while os.path.lexists(os.path.join(self.cfg.quarantine, name)) or \
                os.path.lexists(os.path.join(self.cfg.quarantine, name + ".reason.json")):
            n += 1
            name = "%s (%d)%s" % (base, n, ext)
        dest = os.path.join(self.cfg.quarantine, name)
        move_file(path, dest)
        side = {
            "reason": reason,
            "score": None if score is None else round(score, 4),
            "matched": None if not top else {
                "artist": top["artist"], "title": top["title"], "path": top["path"],
                "exists": os.path.exists(top["path"])},
            "original_path": path,
            "quarantined_as": dest,
            "size": size,
            "decided_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        }
        if message:
            side["message"] = message
        tmp = dest + ".reason.json.tmp"
        with open(tmp, "w") as fh:
            json.dump(side, fh, indent=2)
        os.replace(tmp, dest + ".reason.json")
        self.record(path, "quarantine", reason, score, top, dest=dest, message=message)
        self.cleanup_dirs(path)

    def record(self, path, action, reason, score, top, dest=None, message=None):
        matched = top["path"] if top else None
        try:
            fp_lib.log_decision(self.conn, path, action, reason, score, matched, dest, message)
        except Exception as e:
            log("WARN    could not write decision row: %s" % e)
        line = "%-10s %-9s score=%s  %s" % (
            action.upper(), reason, "  -  " if score is None else "%.3f" % score,
            os.path.relpath(path, self.cfg.staging))
        if dest:
            line += "  ->  %s" % dest
        if top:
            line += "  [match: %s — %s | %s]" % (top["artist"], top["title"], top["path"])
        if message:
            line += "  (%s)" % message
        log(line)

    def cleanup_dirs(self, path):
        """Remove now-empty parent dirs inside staging (never staging itself or quarantine)."""
        root = os.path.realpath(self.cfg.staging)
        q = os.path.realpath(self.cfg.quarantine)
        d = os.path.realpath(os.path.dirname(path))
        while d != root and d.startswith(root + os.sep) and d != q:
            try:
                os.rmdir(d)  # fails if not empty
            except OSError:
                break
            d = os.path.dirname(d)


# ── quarantine HTTP API ──────────────────────────────────────────────────────
# Runs in its own daemon thread. It never touches Gate.conn / Gate.index: every request that
# writes opens its own short-lived sqlite connection. The gate loop only ever writes INTO the
# quarantine (and never reads it back), so the two sides do not race over held files.

SIDECAR = ".reason.json"
CLIENT_NAME = "neontune-fp-gate"
API_VERSION = "1.16.1"
NAVIDROME_TIMEOUT = 30
MAX_BODY = 1024 * 1024  # 1 MiB is far more than any action request needs
ACTIONS = ("discard", "restore", "replace")
ACTION_LOCK = threading.Lock()  # one action at a time: no two requests act on one item


class ApiError(Exception):
    def __init__(self, code, msg):
        Exception.__init__(self, msg)
        self.code = code
        self.msg = msg


def subsonic_call(base_url, endpoint, u, t, s, cookie=None):
    """Call a Subsonic endpoint as the caller: with their session cookie when given, else u/t/s.
    Returns (status, error_message_or_None). Same as admin_api.py."""
    q = {"v": API_VERSION, "c": CLIENT_NAME, "f": "json"}
    if not cookie:
        q.update(u=u, t=t, s=s)
    url = "%s/rest/%s?%s" % (base_url, endpoint, urllib.parse.urlencode(q))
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


def is_admin(base_url, u, t, s, cookie=None):
    """getScanStatus is admin-only on the server: "ok" means admin."""
    if not (cookie or (u and t and s)):
        return False
    status, _ = subsonic_call(base_url, "getScanStatus", u, t, s, cookie)
    return status == "ok"


def valid_user(base_url, u, t, s, cookie=None):
    """Any signed-in user: ping succeeds only with valid credentials. NOT an admin check."""
    if not (cookie or (u and t and s)):
        return False
    status, _ = subsonic_call(base_url, "ping", u, t, s, cookie)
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


WAVEFORM_CACHE = "public, max-age=604800"  # peaks for a given path never change


def waveform_path(cfg, rel):
    """Validate a song path and return the absolute path the index stores
    (fp_crawl/the gate store FP_LIBRARY + relpath, e.g. "/music/<rel>").

    Accepts either:
      - a library-relative path ("Artist - Title.mp3"), or
      - an absolute container path under FP_LIBRARY ("/music/Artist - Title.mp3"),
        as the server returns it (the real library-relative path).

    Same rules as resolve_held: no NUL, no backslashes, no empty/"."/".." parts,
    max 4096 chars, and the result must be strictly inside cfg.library.
    Raises ApiError 400 "invalid path" for a bad path."""
    if not isinstance(rel, str) or not rel or len(rel) > 4096:
        raise ApiError(400, "invalid path")
    if "\x00" in rel or "\\" in rel:
        raise ApiError(400, "invalid path")

    lib = cfg.library.rstrip("/")
    lib_prefix = lib + "/"  # "/music/" ("/" if the library is the root)

    if rel.startswith("/"):
        # Absolute form: must start with the library prefix. Strip the prefix and
        # validate what's left like a relative path.
        if not rel.startswith(lib_prefix):
            raise ApiError(400, "invalid path")
        sub = rel[len(lib_prefix):]
    else:
        if os.path.isabs(rel):
            raise ApiError(400, "invalid path")
        sub = rel

    if not sub or any(part in ("", ".", "..") for part in sub.split("/")):
        raise ApiError(400, "invalid path")

    # Build the stored form explicitly (FP_LIBRARY + relpath). sub is never
    # absolute here, so join cannot discard the library prefix.
    full = os.path.join(cfg.library, sub)
    if not inside(cfg.library, full):
        raise ApiError(400, "invalid path")
    return full


def get_waveform(cfg, rel):
    """Indexed peaks for one library track. Raises ApiError 400 (bad path) / 404 (not indexed)."""
    full = waveform_path(cfg, rel)
    # read-only, per request: the gate's own connection belongs to the main thread
    conn = sqlite3.connect("file:%s?mode=ro" % urllib.parse.quote(cfg.db), uri=True, timeout=10)
    try:
        row = conn.execute("SELECT peaks, duration FROM track WHERE path=?", (full,)).fetchone()
    finally:
        conn.close()
    if not row or not row[0]:
        raise ApiError(404, "not indexed")
    peaks = bytes(row[0])
    return {
        "peaks": base64.b64encode(peaks).decode("ascii"),
        "duration": float(row[1] or 0),
        "buckets": len(peaks),
    }


def index_status(cfg, crawler=None):
    """GET /api/status: the index's paths (those /api/waveform can serve, i.e. with peaks), the
    row counts and the scheduled crawl's state. Read-only, own connection, per request."""
    conn = sqlite3.connect("file:%s?mode=ro" % urllib.parse.quote(cfg.db), uri=True, timeout=10)
    try:
        rows = conn.execute("SELECT path, peaks IS NOT NULL AND length(peaks) > 0 FROM track").fetchall()
    finally:
        conn.close()
    paths = sorted(p for p, has in rows if has)
    crawl = crawler.snapshot() if crawler is not None else {
        "running": False, "lastStart": None, "lastEnd": None, "added": None, "removed": None,
        "interval": cfg.crawl_interval}
    return {"indexed": len(rows), "withoutPeaks": len(rows) - len(paths), "paths": paths,
            "crawl": crawl, "library": cfg.library, "db": cfg.db}


# ── compute routes for Neon-Core's ingest (POST /api/analyze, POST /api/index) ──────────────

INTERNAL_HEADER = "X-Neon-Internal"
INTERNAL_TOKEN_MIN = 16
MAX_PEAKS = 64 * 1024            # PEAK_BUCKETS is 1000; anything near this is not a waveform
MAX_FP_BYTES = 4 * 1024 * 1024   # ~1M hashes: hours of audio


def internal_auth(cfg, headers):
    """Who may call /api/analyze and /api/index. Returns "token", "session" or raises ApiError.

    Rule: NEON_INTERNAL_TOKEN must be set (>= 16 chars) or both routes answer 503 — there is no
    unauthenticated fallback and no default token. With it set, a request passes with EITHER
    X-Neon-Internal equal to it (constant-time compare; a wrong value is a 403, never a
    fall-through to the cookie) OR an admin neon_session cookie plus X-Neon-Session: 1."""
    token = cfg.internal_token
    if not token or len(token) < INTERNAL_TOKEN_MIN:
        raise ApiError(503, "NEON_INTERNAL_TOKEN is not set on the fp-gate (or is shorter than %d "
                            "characters): /api/analyze and /api/index are disabled"
                       % INTERNAL_TOKEN_MIN)
    sent = headers.get(INTERNAL_HEADER)
    if sent is not None:
        if hmac.compare_digest(sent.strip().encode("utf-8"), token.encode("utf-8")):
            return "token"
        raise ApiError(403, "invalid %s token" % INTERNAL_HEADER)
    cookie = session_cookie(headers)
    if not cookie:
        raise ApiError(403, "send %s, or sign in as an admin" % INTERNAL_HEADER)
    if not csrf_ok(headers):
        raise ApiError(403, "missing X-Neon-Session header")
    if not is_admin(cfg.navidrome, None, None, None, cookie):
        raise ApiError(403, "admin required")
    return "session"


def fp_encode(fp):
    """Chromaprint raw fingerprint (list of uint32) -> base64 of little-endian uint32s."""
    return base64.b64encode(struct.pack("<%dI" % len(fp), *[h & 0xFFFFFFFF for h in fp])).decode("ascii")


def fp_decode(b64):
    try:
        raw = base64.b64decode(b64, validate=True)
    except (ValueError, TypeError):
        raise ApiError(400, "fingerprint is not valid base64")
    if not raw or len(raw) % 4 or len(raw) > MAX_FP_BYTES:
        raise ApiError(400, "fingerprint must be a non-empty run of 32-bit hashes")
    return list(struct.unpack("<%dI" % (len(raw) // 4), raw))


def analyze_target(cfg, path):
    """Validate POST /api/analyze's path: absolute, no NUL, resolving (symlinks included) to an
    existing regular audio file strictly inside one of FP_ANALYZE_ROOTS. Returns the real path.
    This is what keeps the route from becoming an arbitrary-file-read primitive: only audio
    under the ingest roots is decoded, and only peaks/fingerprint ever leave the process."""
    if not isinstance(path, str) or not path or len(path) > 4096 or "\x00" in path \
            or not os.path.isabs(path):
        raise ApiError(400, "path must be an absolute path")
    if not cfg.analyze_roots:
        raise ApiError(503, "FP_ANALYZE_ROOTS is empty: /api/analyze has nothing it may read")
    real = os.path.realpath(path)
    if not any(inside(root, real) for root in cfg.analyze_roots):
        raise ApiError(403, "path is outside the configured roots (FP_ANALYZE_ROOTS=%s)"
                       % ":".join(cfg.analyze_roots))
    if not fp_lib.is_audio(real):
        raise ApiError(400, "not an audio file: %s" % os.path.basename(real))
    if not os.path.isfile(real):
        raise ApiError(404, "no such file")
    return real


def _ro_index(cfg):
    if not os.path.exists(cfg.db):
        # missing is NOT empty: never answer ALLOW for an index that is not there at all
        raise ApiError(503, "fingerprint index %s does not exist" % cfg.db)
    return sqlite3.connect("file:%s?mode=ro" % urllib.parse.quote(cfg.db), uri=True, timeout=30)


def api_analyze(cfg, matcher, body):
    """POST /api/analyze: decode once -> peaks + fingerprint, look the fingerprint up, apply
    fp_lib.verdict. Writes nothing (read-only index connection)."""
    real = analyze_target(cfg, body.get("path"))
    info = fp_lib.analyze(real)
    conn = _ro_index(cfg)
    try:
        top, score = matcher.best(info["fingerprint"], conn)
    finally:
        conn.close()
    v = fp_lib.verdict(score, cfg.dup, cfg.related)
    return {
        "peaks": base64.b64encode(info["peaks"]).decode("ascii"),
        "duration": info["duration"],
        "fingerprint": fp_encode(info["fingerprint"]),
        "bestMatch": None if not top else {"path": top["path"], "score": round(score, 4),
                                           "title": top["title"], "artist": top["artist"]},
        "verdict": v,
    }


def api_index(cfg, matcher, body):
    """POST /api/index: write the track row for a (future) library path exactly as the arrival
    path does (fp_lib.upsert), and add its hashes to the live index, so /api/waveform serves it
    and the next /api/analyze of a second copy finds it. The file need not exist yet."""
    full = waveform_path(cfg, body.get("path"))
    pk = body.get("peaks")
    try:
        peaks = base64.b64decode(pk, validate=True) if isinstance(pk, str) else b""
    except (ValueError, TypeError):
        raise ApiError(400, "peaks is not valid base64")
    if not peaks or len(peaks) > MAX_PEAKS:
        raise ApiError(400, "peaks must be non-empty base64 of at most %d bytes" % MAX_PEAKS)
    fp = fp_decode(body.get("fingerprint"))
    dur = body.get("duration")
    if isinstance(dur, bool) or not isinstance(dur, (int, float)) or dur < 0:
        raise ApiError(400, "duration must be a non-negative number")
    size, mtime = body.get("size"), body.get("mtime")
    if size is not None and (isinstance(size, bool) or not isinstance(size, int) or size < 0):
        raise ApiError(400, "size must be a non-negative integer")
    if mtime is not None and (isinstance(mtime, bool) or not isinstance(mtime, (int, float))):
        raise ApiError(400, "mtime must be a number")
    artist, title = body.get("artist"), body.get("title")
    if not (isinstance(artist, str) and isinstance(title, str) and title):
        stem = os.path.splitext(os.path.basename(full))[0]
        a, sep, t = stem.partition(" - ")
        artist, title = (a.strip(), t.strip()) if sep else ("", stem)
    info = {"peaks": peaks, "fingerprint": fp, "duration": float(dur)}
    conn = fp_lib.open_db(cfg.db)
    try:
        with matcher.lock:
            before = Matcher.sig_of(conn)
            tid = fp_lib.upsert(conn, full, artist[:512], title[:512], info, size_mtime=(size, mtime))
            matcher.add(conn, tid, fp, sig_before=before)
        try:
            fp_lib.log_decision(conn, full, "index", "core-ingest", None, None, dest=full,
                                message="indexed by Neon-Core before the move")
        except Exception as e:
            log("WARN    could not write decision row: %s" % e)
    finally:
        conn.close()
    log("INDEX     core-ingest  %s  (%d hashes, %d peak buckets)" % (full, len(fp), len(peaks)))
    return {"status": "ok", "path": full, "id": tid}


def inside(root, path):
    """True if realpath(path) is strictly inside realpath(root)."""
    r = os.path.realpath(root)
    p = os.path.realpath(path)
    try:
        return p != r and os.path.commonpath([r, p]) == r
    except ValueError:
        return False


def list_quarantine(cfg):
    """One item per sidecar in the quarantine dir, newest decided_at first. An unreadable
    sidecar is logged and skipped; it never breaks the list."""
    qdir = cfg.quarantine
    try:
        entries = os.listdir(qdir)
    except FileNotFoundError:
        return []
    items = []
    for entry in entries:
        if not entry.endswith(SIDECAR) or entry.startswith("."):
            continue
        name = entry[:-len(SIDECAR)]
        if not name:
            continue
        try:
            with open(os.path.join(qdir, entry), "r", encoding="utf-8") as fh:
                side = json.load(fh)
            if not isinstance(side, dict):
                raise ValueError("sidecar is not a JSON object")
            m = side.get("matched")
            matched = None
            if isinstance(m, dict):
                mpath = m.get("path")
                matched = {
                    "artist": m.get("artist"), "title": m.get("title"), "path": mpath,
                    # re-checked live: the sidecar's value is from decision time
                    "exists": bool(isinstance(mpath, str) and os.path.isfile(mpath)),
                }
            items.append({
                "name": name,
                "reason": side.get("reason"),
                "score": side.get("score"),
                "size": side.get("size"),
                "decided_at": side.get("decided_at"),
                "original_path": side.get("original_path"),
                "matched": matched,
                "message": side.get("message"),
                "missing_file": not os.path.isfile(os.path.join(qdir, name)),
            })
        except Exception as e:
            log("WARN    skipping unreadable sidecar %s: %s" % (entry, e))
    items.sort(key=lambda i: str(i.get("decided_at") or ""), reverse=True)
    return items


def resolve_held(cfg, name):
    """Validate `name` (a held file's name, never a path) and return (held, sidecar_path).
    Raises ApiError 400 for a bad name, 404 for a missing item."""
    if not isinstance(name, str) or not name or name in (".", ".."):
        raise ApiError(400, "invalid name")
    if "/" in name or "\\" in name or "\x00" in name or ".." in name or name.startswith("."):
        raise ApiError(400, "invalid name")
    if name.endswith(SIDECAR):
        raise ApiError(400, "invalid name")
    qreal = os.path.realpath(cfg.quarantine)
    held = os.path.join(cfg.quarantine, name)
    side = held + SIDECAR
    if os.path.dirname(os.path.realpath(held)) != qreal or \
            os.path.dirname(os.path.realpath(side)) != qreal:
        raise ApiError(400, "invalid name")
    if not os.path.isfile(side):
        raise ApiError(404, "no such quarantined item")
    if os.path.islink(held) or not os.path.isfile(held):
        raise ApiError(404, "held file is missing (already acted on?)")
    return held, side


def load_sidecar(side):
    try:
        with open(side, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError) as e:
        raise ApiError(500, "unreadable sidecar: %s" % e)
    if not isinstance(data, dict):
        raise ApiError(500, "unreadable sidecar: not a JSON object")
    return data


def reindex(conn, path, old_path=None):
    """Best effort: put the file now in the library into the index (and drop old_path when the
    replacement landed under a different name). The gate notices the changed index signature
    and reloads its in-memory index on its next pass."""
    try:
        info = fp_lib.analyze(path)
        artist, title = fp_lib.read_tags(path)
        fp_lib.upsert(conn, path, artist, title, info)
        if old_path and old_path != path:
            conn.execute("DELETE FROM track WHERE path=?", (old_path,))
            conn.commit()
    except Exception as e:
        log("WARN    %s is in the library but could not be re-indexed: %s" % (path, e))


def do_action(cfg, name, action):
    """Run one quarantine action. Returns the library path it landed at (None for discard)."""
    if action not in ACTIONS:
        raise ApiError(400, "action must be one of: %s" % ", ".join(ACTIONS))
    held, side = resolve_held(cfg, name)
    meta = load_sidecar(side)
    reason = meta.get("reason")
    score = meta.get("score")
    m = meta.get("matched") if isinstance(meta.get("matched"), dict) else {}
    matched = m.get("path") if isinstance(m.get("path"), str) else None
    orig = meta.get("original_path") if isinstance(meta.get("original_path"), str) else held
    dest = old = None

    if action == "discard":
        os.unlink(held)
    elif action == "restore":
        rel = os.path.relpath(os.path.abspath(orig), cfg.staging) if os.path.isabs(orig) else None
        if not rel or rel == "." or rel.startswith(".." + os.sep) or rel == ".." or os.path.isabs(rel):
            raise ApiError(400, "original_path is not inside staging: %r" % orig)
        dest = os.path.join(cfg.library, rel)
        if not inside(cfg.library, dest):
            raise ApiError(400, "destination escapes the library: %r" % dest)
        if os.path.lexists(dest):
            raise ApiError(409, "destination already exists: %s" % dest)
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        move_file(held, dest)
    else:  # replace
        if not matched:
            raise ApiError(400, "this item has no matched library file to replace")
        if not inside(cfg.library, matched) or os.path.islink(matched):
            raise ApiError(400, "matched file is not inside the library: %r" % matched)
        if not os.path.isfile(matched):
            raise ApiError(409, "matched file no longer exists: %s" % matched)
        # Keep the held file's own extension: a FLAC must not land under a .mp3 name.
        dest = os.path.splitext(matched)[0] + os.path.splitext(held)[1]
        if dest == matched:
            # Never remove the old file first: move_file ends in os.replace(), so the old
            # content disappears only at the instant the new content is fully in place.
            move_file(held, dest)
        else:
            if os.path.lexists(dest):
                raise ApiError(409, "destination already exists: %s" % dest)
            move_file(held, dest)
            old = matched
            os.unlink(matched)  # only after the new copy is fully in place

    try:
        os.unlink(side)
    except OSError as e:
        log("WARN    acted on %s but could not remove its sidecar: %s" % (name, e))

    conn = None
    try:
        conn = fp_lib.open_db(cfg.db)
        if dest:
            reindex(conn, dest, old)
        try:
            fp_lib.log_decision(conn, orig, action, reason, score, matched, dest,
                                "user action on quarantined %s" % name)
        except Exception as e:
            log("WARN    could not write decision row: %s" % e)
    except Exception as e:
        log("WARN    could not open index %s after %s: %s" % (cfg.db, action, e))
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass

    line = "%-10s %-9s score=%s  %s" % (
        action.upper(), reason, "  -  " if score is None else "%.3f" % score, name)
    if dest:
        line += "  ->  %s" % dest
    if action == "replace":
        line += "  (replaced %s)" % matched
    log(line)
    return dest


class QuarantineHandler(BaseHTTPRequestHandler):
    server_version = "neontune-fp-gate/1.0"
    cfg = None  # set by start_http()
    crawler = None  # set by start_http(); None = no scheduled crawl in this process
    matcher = None  # set by start_http(); the gate's shared in-memory index

    def _send(self, code, obj, cache="no-store"):
        body = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache)
        self.end_headers()
        self.wfile.write(body)

    def _error(self, code, msg):
        self._send(code, {"status": "error", "error": msg})

    def log_message(self, fmt, *args):
        log("HTTP    %s %s" % (self.address_string(), fmt % args))

    def do_GET(self):
        try:
            path = self.path.split("?", 1)[0]
            if path == "/health":
                self._send(200, {"status": "ok"})
            elif path == "/api/quarantine":
                # the list exposes file names, library paths and scores: admin-only like the
                # actions. Missing credentials are a 403 too (nothing to tell an anonymous caller).
                qs = urllib.parse.parse_qs(self.path.split("?", 1)[1] if "?" in self.path else "")
                u, t, s = (qs.get(k, [""])[0] for k in ("u", "t", "s"))
                if not is_admin(self.cfg.navidrome, u, t, s, session_cookie(self.headers)):
                    log("DENY    list user=%r: admin required" % u)
                    self._error(403, "admin required")
                    return
                self._send(200, {"status": "ok", "items": list_quarantine(self.cfg)})
            elif path == "/api/waveform":
                # any signed-in user (not admin-only): everyone who can play a track may see it
                qs = urllib.parse.parse_qs(self.path.split("?", 1)[1] if "?" in self.path else "")
                u, t, s = (qs.get(k, [""])[0] for k in ("u", "t", "s"))
                if not valid_user(self.cfg.navidrome, u, t, s, session_cookie(self.headers)):
                    log("DENY    waveform user=%r: valid session required" % u)
                    self._error(403, "valid session required")
                    return
                try:
                    wf = get_waveform(self.cfg, qs.get("path", [""])[0])
                except ApiError as e:
                    self._error(e.code, e.msg)
                    return
                self._send(200, wf, cache=WAVEFORM_CACHE)
            elif path == "/api/status":
                # same check as /api/waveform: any signed-in user (it reveals only what the
                # library's own browse API already shows: which paths exist)
                qs = urllib.parse.parse_qs(self.path.split("?", 1)[1] if "?" in self.path else "")
                u, t, s = (qs.get(k, [""])[0] for k in ("u", "t", "s"))
                if not valid_user(self.cfg.navidrome, u, t, s, session_cookie(self.headers)):
                    log("DENY    status user=%r: valid session required" % u)
                    self._error(403, "valid session required")
                    return
                self._send(200, index_status(self.cfg, self.crawler))
            else:
                self._error(404, "not found")
        except Exception as e:
            log("ERROR   GET %s: %s" % (self.path, e))
            traceback.print_exc()
            try:
                self._error(500, "internal error: %s" % e)
            except Exception:
                pass

    def do_POST(self):
        try:
            self._post()
        except Exception as e:
            log("ERROR   POST %s: %s" % (self.path, e))
            traceback.print_exc()
            try:
                self._error(500, "internal error: %s" % e)
            except Exception:
                pass

    def _post(self):
        route = self.path.split("?", 1)[0]
        if route in ("/api/analyze", "/api/index"):
            self._compute(route)
            return
        if route != "/api/quarantine/action":
            self._error(404, "not found")
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0 or length > MAX_BODY:
            self._error(400, "missing or oversized body")
            return
        try:
            req = json.loads(self.rfile.read(length).decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            self._error(400, "invalid JSON")
            return
        if not isinstance(req, dict):
            self._error(400, "invalid JSON")
            return

        cookie = session_cookie(self.headers)
        u, t, s = req.get("u"), req.get("t"), req.get("s")
        if cookie:
            if not csrf_ok(self.headers):
                self._error(403, "missing X-Neon-Session header")
                return
            u = u if isinstance(u, str) and u else "(session)"
        elif not (isinstance(u, str) and u and isinstance(t, str) and t and isinstance(s, str) and s):
            self._error(400, "sign in first (session cookie), or send u, t and s")
            return
        if not is_admin(self.cfg.navidrome, u, t, s, cookie):
            log("DENY    user=%r: admin required" % u)
            self._error(403, "admin required")
            return

        name, action = req.get("name"), req.get("action")
        try:
            with ACTION_LOCK:
                do_action(self.cfg, name, action)
        except ApiError as e:
            log("REJECT  user=%r %s %r: %s" % (u, action, name, e.msg))
            self._error(e.code, e.msg)
            return
        except OSError as e:
            log("ERROR   user=%r %s %r: %s" % (u, action, name, e))
            self._error(500, "%s failed: %s" % (action, e.strerror or e))
            return
        self._send(200, {"status": "ok", "action": action, "name": name})


    def _compute(self, route):
        """POST /api/analyze and /api/index (Neon-Core's ingest). Auth first, body second."""
        try:
            who = internal_auth(self.cfg, self.headers)
        except ApiError as e:
            log("DENY    %s: %s" % (route, e.msg))
            self._error(e.code, e.msg)
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0 or length > 2 * MAX_FP_BYTES:
            self._error(400, "missing or oversized body")
            return
        try:
            req = json.loads(self.rfile.read(length).decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            self._error(400, "invalid JSON")
            return
        if not isinstance(req, dict):
            self._error(400, "invalid JSON")
            return
        if type(self).matcher is None:
            type(self).matcher = Matcher()
        try:
            if route == "/api/analyze":
                out = api_analyze(self.cfg, self.matcher, req)
            else:
                out = api_index(self.cfg, self.matcher, req)
        except ApiError as e:
            log("REJECT  %s (%s) %r: %s" % (route, who, req.get("path"), e.msg))
            self._error(e.code, e.msg)
            return
        except Exception as e:
            msg = "%s: %s" % (type(e).__name__, e)
            stderr = getattr(e, "stderr", None)
            if stderr:
                msg += " | " + (stderr.decode("utf-8", "replace") if isinstance(stderr, bytes)
                                else str(stderr)).strip()[-300:]
            log("ERROR   %s %r: %s" % (route, req.get("path"), msg))
            # 422: the gate is up but could not process THIS file (undecodable, silent, ...)
            self._error(422, msg)
            return
        self._send(200, out)


def start_http(cfg, crawler=None, matcher=None):
    """Start the quarantine API in a daemon thread. Returns the server, or None if disabled or
    the port cannot be bound (the gate keeps running either way)."""
    if cfg.http_port <= 0:
        log("http: disabled (FP_HTTP_PORT=%s)" % cfg.http_port)
        return None
    handler = type("Handler", (QuarantineHandler,), {"cfg": cfg, "crawler": crawler,
                                                     "matcher": matcher or Matcher()})
    try:
        server = ThreadingHTTPServer(("0.0.0.0", cfg.http_port), handler)
    except OSError as e:
        log("ERROR   http: cannot listen on :%d (%s); quarantine API disabled" % (cfg.http_port, e))
        return None
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, name="fp-http", daemon=True).start()
    log("http: quarantine API listening on :%d (NAVIDROME_URL=%s)" % (cfg.http_port, cfg.navidrome))
    log("http: /api/analyze + /api/index %s (analyze roots: %s)" % (
        "enabled" if len(cfg.internal_token) >= INTERNAL_TOKEN_MIN else
        "DISABLED: NEON_INTERNAL_TOKEN unset", ":".join(cfg.analyze_roots) or "none"))
    return server


def main(argv=None):
    ap = argparse.ArgumentParser(description="fingerprint arrival gate")
    ap.add_argument("--once", action="store_true", help="one pass over what is ready, then exit")
    args = ap.parse_args(argv)
    cfg = Config()
    log("fp-gate: staging=%s library=%s quarantine=%s db=%s dup=%.2f related=%.2f settle=%ss "
        "poll=%ss delete_duplicates=%s%s" % (
            cfg.staging, cfg.library, cfg.quarantine, cfg.db, cfg.dup, cfg.related, cfg.settle,
            cfg.poll, cfg.delete_duplicates, " (once)" if args.once else ""))
    if not (cfg.related < cfg.dup):
        log("FATAL: FP_RELATED (%s) must be < FP_DUP (%s)" % (cfg.related, cfg.dup))
        return 2
    if os.path.realpath(cfg.staging) == os.path.realpath(cfg.library) or \
            os.path.realpath(cfg.staging).startswith(os.path.realpath(cfg.library) + os.sep):
        log("FATAL: staging %s must be outside the library %s" % (cfg.staging, cfg.library))
        return 2
    if not os.path.isdir(cfg.staging):
        log("FATAL: staging dir %s does not exist" % cfg.staging)
        return 2
    gate = Gate(cfg)
    if not gate.open():
        if not args.once:
            time.sleep(60)  # don't hot-loop the container restart policy
        return 2
    if args.once:
        n = gate.run_pass(once=True)
        log("once: %d file(s) decided" % n)
        return 0
    crawler = Crawler(cfg)
    start_http(cfg, crawler, gate.matcher)
    crawler.start()
    while True:
        try:
            gate.run_pass()
        except Exception:
            log("ERROR   pass failed; continuing")
            traceback.print_exc()
        time.sleep(cfg.poll)


if __name__ == "__main__":
    sys.exit(main())
