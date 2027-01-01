"""Soulseek through slskd, brokered by Neon-Core.

The Core holds the slskd credential (settings soulseek.*) and the slskd session token, in this
process only. The browser talks to /api/soulseek/... on the Core with its neon_session cookie and
gets slskd's answers back; it never receives the login, the API key or the token.

Restrictions on the pass-through (it must not become an open proxy):
  * only slskd's own base URL (soulseek.server) is ever contacted, and only under /api/v0/;
  * the path is a whitelist of the slskd resources the player uses (ALLOWED_ROOTS), each segment
    plain [A-Za-z0-9._~-] — no "..", no "%", no "//", no scheme, no host, no query string;
  * redirects are not followed (a redirect could carry the credential to another host) and
    environment proxies are not used;
  * every outbound call has a timeout; slskd's error bodies are never passed on (they could echo
    a credential), only "slskd answered HTTP <n>".
"""
import ipaddress
import json
import logging
import re
import socket
import threading
import urllib.error
import urllib.request
from urllib.parse import urlsplit

log = logging.getLogger("neon-core.soulseek")

TIMEOUT_S = 15
MAX_BODY = 32 * 1024 * 1024
_SEGMENT = re.compile(r"^[A-Za-z0-9._~-]+$")
# slskd resources the neontune player uses: searches (create, poll, responses) and download
# transfers (list, queue). Everything else under /api/v0/ (options, shares, files, ...) is refused.
ALLOWED_ROOTS = (("searches",), ("transfers", "downloads"))
METHODS = ("GET", "POST", "PUT", "DELETE")

NOT_CONFIGURED = ("Soulseek is not configured: an admin sets the slskd address and an API key "
                  "or login in Neon-Core settings (Soulseek section).")
DISABLED = "Soulseek is turned off in Neon-Core settings (soulseek.enabled)."


class SoulseekError(Exception):
    """A non-fatal, client-presentable failure: HTTP status + a message with no secret in it."""

    def __init__(self, http, message):
        super().__init__(message)
        self.http, self.message = http, message


def clean_path(sub):
    """The slskd path below /api/v0/ if it is allowed, else SoulseekError(400)."""
    segs = sub.split("/") if isinstance(sub, str) else []
    if not segs or any(not _SEGMENT.match(s) or s in (".", "..") for s in segs) or \
            not any(tuple(segs[:len(r)]) == r for r in ALLOWED_ROOTS):
        raise SoulseekError(400, "not an allowed slskd path: only searches and transfers/downloads "
                                 "under /api/v0/ are proxied")
    return "/".join(segs)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **kw):
        return None          # urllib then raises HTTPError(3xx): reported, never followed


def _local_host(host):
    """True for a loopback / link-local / unspecified literal, or the name localhost: from inside
    the Core's container none of these is a slskd on the LAN, and link-local includes cloud
    metadata services (169.254.169.254). A LAN (RFC1918) address stays allowed."""
    host = (host or "").lower().rstrip(".")
    if host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        ip = ipaddress.ip_address(host.split("%", 1)[0])
    except ValueError:
        try:                 # shorthand IPv4 the resolver still accepts: 127.1, 2130706433, 0x7f.1
            ip = ipaddress.IPv4Address(socket.inet_aton(host))
        except OSError:
            return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return ip.is_loopback or ip.is_link_local or ip.is_unspecified


def _base(server):
    u = urlsplit(server)
    if u.scheme not in ("http", "https") or not u.netloc or "@" in u.netloc or u.query or u.fragment:
        raise SoulseekError(503, NOT_CONFIGURED)
    if u.path not in ("", "/"):
        raise SoulseekError(503, "soulseek.server must be just the slskd address (scheme, host, "
                                 "port), without a path")
    try:
        host = u.hostname
    except ValueError:
        host = None
    if not host or _local_host(host):
        raise SoulseekError(503, "soulseek.server must not be a loopback or link-local address: "
                                 "use the slskd host's LAN address or name")
    return server.rstrip("/")


class Broker:
    """One per Core. `config()` returns the current soulseek.* values (un-prefixed keys)."""

    def __init__(self, config, opener=None):
        self._config = config
        self._lock = threading.Lock()
        self._login_lock = threading.Lock()
        self._token = None           # slskd JWT (login mode); never leaves this object
        self._connected = False
        self._opener = opener or urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)

    # --- configuration -------------------------------------------------------------------
    def _cfg(self):
        c = self._config()
        if not c.get("enabled"):
            raise SoulseekError(503, DISABLED)
        if not c.get("server") or not (c.get("api_key") or (c.get("username") and c.get("password"))):
            raise SoulseekError(503, NOT_CONFIGURED)
        return c

    def reset(self):
        """Settings changed: forget the token; the client has to connect again."""
        with self._lock:
            self._token, self._connected = None, False

    def status(self):
        c = self._config()
        configured = bool(c.get("server")) and bool(c.get("api_key") or (c.get("username") and c.get("password")))
        auth = ("api_key" if c.get("api_key") else "login") if configured else None
        if not c.get("enabled"):
            message = DISABLED
        elif not configured:
            message = NOT_CONFIGURED
        else:
            message = "connected" if self._connected else "ready: press Connect"
        return {"enabled": bool(c.get("enabled")), "configured": configured, "auth": auth,
                "connected": bool(c.get("enabled")) and configured and self._connected,
                "message": message}

    # --- outbound --------------------------------------------------------------------------
    def _send(self, c, method, path, body=None, auth=True):
        """(status, bytes) from slskd. Network failures become SoulseekError with no detail
        that could carry a credential."""
        base = _base(c["server"])
        url = base + "/api/v0/" + path
        u, b = urlsplit(url), urlsplit(base)
        if (u.scheme, u.netloc) != (b.scheme, b.netloc) or not u.path.startswith(b.path + "/api/v0/"):
            raise SoulseekError(400, "not an allowed slskd path")
        headers = {"Accept": "application/json"}
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        if auth:
            if c.get("api_key"):
                headers["X-API-Key"] = c["api_key"]
            elif self._token:
                headers["Authorization"] = "Bearer " + self._token
        req = urllib.request.Request(url, data=data, method=method, headers=headers)
        try:
            with self._opener.open(req, timeout=TIMEOUT_S) as r:
                raw = r.read(MAX_BODY + 1)
                status = r.status
        except urllib.error.HTTPError as e:
            e.close()
            return e.code, b""           # the error body is dropped on purpose
        except (socket.timeout, TimeoutError):
            log.warning("slskd %s %s: timed out after %ss", method, path, TIMEOUT_S)
            raise SoulseekError(504, f"slskd did not answer within {TIMEOUT_S} s")
        except (urllib.error.URLError, OSError) as e:
            reason = getattr(e, "reason", e)
            log.warning("slskd %s %s: unreachable (%s)", method, path, type(reason).__name__)
            raise SoulseekError(502, "could not reach slskd at the address in Neon-Core settings")
        if len(raw) > MAX_BODY:
            raise SoulseekError(502, "slskd's answer is too large")
        return status, raw

    def _login(self, c):
        """Sign in to slskd (or check the API key). Raises SoulseekError on refusal."""
        with self._login_lock:
            if c.get("api_key"):
                st, _ = self._send(c, "GET", "session")
                if st in (401, 403):
                    raise SoulseekError(502, "slskd refused the API key set in Neon-Core settings")
                if not 200 <= st < 300:
                    raise SoulseekError(502, f"slskd answered HTTP {st} to the API key check")
                with self._lock:
                    self._token = None
                return
            st, raw = self._send(c, "POST", "session",
                                 {"username": c["username"], "password": c["password"]}, auth=False)
            if st in (400, 401, 403):
                raise SoulseekError(502, "slskd refused the login set in Neon-Core settings")
            if not 200 <= st < 300:
                raise SoulseekError(502, f"slskd answered HTTP {st} to the sign-in")
            try:
                token = json.loads(raw)["token"]
                if not isinstance(token, str) or not token:
                    raise ValueError
            except (ValueError, KeyError, TypeError):
                raise SoulseekError(502, "slskd's sign-in answer had no session token")
            with self._lock:
                self._token = token

    # --- the client's operations ----------------------------------------------------------
    def connect(self):
        c = self._cfg()
        self._login(c)
        with self._lock:
            self._connected = True
        log.info("soulseek: connected to slskd (%s)", "API key" if c.get("api_key") else "login")
        return self.status()

    def disconnect(self):
        self.reset()
        return self.status()

    def forward(self, method, sub, body=None):
        """Pass one client call through to slskd. Returns (status, bytes) of a 2xx answer."""
        if method not in METHODS:
            raise SoulseekError(405, f"{method} is not proxied to slskd")
        path = clean_path(sub)
        c = self._cfg()
        if not self._connected:
            raise SoulseekError(409, "Soulseek is not connected: press Connect")
        if not c.get("api_key") and not self._token:
            self._login(c)
        st, raw = self._send(c, method, path, body)
        if st == 401 and not c.get("api_key"):      # token expired: sign in again, retry once
            with self._lock:
                self._token = None
            self._login(c)
            st, raw = self._send(c, method, path, body)
        if st in (401, 403):
            raise SoulseekError(502, "slskd refused the credential set in Neon-Core settings")
        if not 200 <= st < 300:
            raise SoulseekError(502 if st >= 500 or 300 <= st < 400 else st, f"slskd answered HTTP {st}")
        return st, raw
