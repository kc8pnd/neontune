#!/usr/bin/env python3
"""neontune-admin: tiny stdlib-only HTTP service that deletes music files.

Endpoints
  GET  /health      -> 200 {"status":"ok"}
  POST /api/delete  -> body {"items":[{"id","path"}]} with the neon_session cookie and the
                       header X-Neon-Session: 1 (legacy: body {"u","t","s",...} for Navidrome)

Every delete request is authorised by asking the music server itself whether the
caller (its session cookie, else the supplied Subsonic credentials) is an admin
(getScanStatus is admin-only). A client-supplied admin flag is never trusted.
"""
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = int(os.environ.get("ADMIN_API_PORT", "9099"))
MUSIC_ROOT = os.environ.get("MUSIC_ROOT", "/music")
NAVIDROME_URL = os.environ.get("NAVIDROME_URL", "http://172.16.16.246:4533").rstrip("/")
CLIENT_NAME = "neontune-admin"
API_VERSION = "1.16.1"
NAVIDROME_TIMEOUT = 30
MAX_BODY = 1024 * 1024  # 1 MiB is far more than any delete request needs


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


def log(msg):
    print(msg, file=sys.stdout, flush=True)


# ── Music server ────────────────────────────────────────────────────────────────

def subsonic_call(endpoint, u, t, s, cookie=None):
    """Call a Subsonic endpoint as the caller: with their session cookie when given, else u/t/s.
    Returns (status, error_message_or_None)."""
    q = {"v": API_VERSION, "c": CLIENT_NAME, "f": "json"}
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


# ── Filesystem ───────────────────────────────────────────────────────────────

def resolve_target(rel_path, music_root=None):
    """Containment guard.

    Returns (full_path, None) if rel_path names an existing regular file inside
    music_root, else (None, reason). Never touches the filesystem beyond stat.
    """
    root = music_root if music_root is not None else MUSIC_ROOT
    if not isinstance(rel_path, str) or not rel_path.strip():
        return None, "missing path"
    if "\x00" in rel_path:
        return None, "invalid path"
    if os.path.isabs(rel_path) or rel_path.startswith(("/", "\\")):
        return None, "absolute path not allowed"
    real_root = os.path.realpath(root)
    full = os.path.join(root, rel_path)
    real_full = os.path.realpath(full)
    try:
        inside = os.path.commonpath([real_root, real_full]) == real_root
    except ValueError:
        inside = False
    if not inside or real_full == real_root:
        return None, "path outside music root"
    if not os.path.isfile(real_full):
        return None, "not an existing regular file"
    return real_full, None


def prune_empty_dirs(start_dir, music_root=None):
    """rmdir start_dir and its parents while empty, stopping at music_root."""
    real_root = os.path.realpath(music_root if music_root is not None else MUSIC_ROOT)
    d = os.path.realpath(start_dir)
    removed = []
    while True:
        try:
            if os.path.commonpath([real_root, d]) != real_root or d == real_root:
                break
        except ValueError:
            break
        try:
            if os.listdir(d):
                break
            os.rmdir(d)
            removed.append(d)
        except OSError:
            break
        d = os.path.dirname(d)
    return removed


def delete_item(item):
    """Returns (id, None) on success or (id, error)."""
    if not isinstance(item, dict):
        return None, "invalid item"
    item_id = item.get("id")
    rel = item.get("path")
    if not item_id:
        return None, "missing id"
    full, err = resolve_target(rel)
    if err:
        log("REJECT id=%s path=%r: %s" % (item_id, rel, err))
        return item_id, err
    try:
        os.remove(full)
    except OSError as e:
        log("ERROR  id=%s path=%r: %s" % (item_id, rel, e))
        return item_id, "delete failed: %s" % e.strerror
    log("DELETE id=%s path=%r" % (item_id, rel))
    for d in prune_empty_dirs(os.path.dirname(full)):
        log("RMDIR  %s" % os.path.relpath(d, os.path.realpath(MUSIC_ROOT)))
    return item_id, None


# ── HTTP ─────────────────────────────────────────────────────────────────────

class Handler(BaseHTTPRequestHandler):
    server_version = "neontune-admin/1.0"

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

    def log_message(self, fmt, *args):
        # Keep access logs out of the URL (no query strings here anyway)
        log("%s %s" % (self.address_string(), fmt % args))

    def do_GET(self):
        if self.path.split("?", 1)[0] == "/health":
            self._send(200, {"status": "ok"})
        else:
            self._error(404, "not found")

    def do_POST(self):
        if self.path.split("?", 1)[0] != "/api/delete":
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

        if not is_admin(u, t, s, cookie):
            log("DENY   user=%r: admin required" % u)
            self._error(403, "admin required")
            return

        items = req.get("items")
        if not isinstance(items, list) or not items:
            self._error(400, "items must be a non-empty list")
            return

        deleted, failed = [], []
        for item in items:
            item_id, err = delete_item(item)
            if err:
                failed.append({"id": item_id, "error": err})
            else:
                deleted.append(item_id)

        # A rescan failure is reported but never loses the deletion results
        status, msg = subsonic_call("startScan", u, t, s)
        if status == "ok":
            rescan = "started"
        else:
            rescan = "failed: %s" % (msg or status)
            log("ERROR  startScan: %s" % rescan)

        self._send(200, {"status": "ok", "deleted": deleted, "failed": failed, "rescan": rescan})


def main():
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    server.daemon_threads = True
    log("neontune-admin listening on :%d (MUSIC_ROOT=%s, NAVIDROME_URL=%s)"
        % (PORT, MUSIC_ROOT, NAVIDROME_URL))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
