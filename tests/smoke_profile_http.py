#!/usr/bin/env python3
"""Self-contained HTTP smoke test for the profile layer: boots the REAL server process
(`python3 neon_core.py`) against the synthetic fixture DB and walks, as the NON-admin fixture user:
login → GET/PUT profile → avatar upload → fetch it back → change password → sign in with the new one.

    python3 tests/smoke_profile_http.py          (exit 0 = all checks passed)
"""
import base64
import hashlib
import json
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
sys.path.insert(0, HERE)

import libfixture as fx  # noqa: E402
import library  # noqa: E402
import neon_core  # noqa: E402
from smoke_library_http import free_port  # noqa: E402

AVATAR = library._png(8, 8, 0xC0)
NEW_PW = "kid-brand-new-pw"


class Smoke:
    def __init__(self, out=print):
        self.out, self.ok, self.failed = out, 0, 0
        self.user, self.pw = fx.OTHER, fx.PASSWORD

    def check(self, label, cond, detail=""):
        if cond:
            self.ok += 1
            self.out(f"  PASS  {label}")
        else:
            self.failed += 1
            self.out(f"  FAIL  {label}  {detail}")

    def auth(self, pw=None):
        s = secrets.token_hex(8)
        return {"u": self.user, "t": hashlib.md5(((pw or self.pw) + s).encode()).hexdigest(), "s": s,
                "v": "1.16.1", "c": "smoke"}

    def http(self, method, path, body=None, q=None, pw=None):
        url = f"{self.base}{path}?" + urllib.parse.urlencode({**self.auth(pw), **(q or {})})
        data = json.dumps(body).encode() if body is not None else None
        r = urllib.request.Request(url, data=data, method=method,
                                   headers={"Content-Type": "application/json"} if data else {})
        try:
            with urllib.request.urlopen(r, timeout=10) as resp:
                return resp.status, resp.headers, resp.read()
        except urllib.error.HTTPError as e:
            return e.code, e.headers, e.read()

    def j(self, *a, **kw):
        st, _, raw = self.http(*a, **kw)
        return st, json.loads(raw)

    def run(self):
        tmp = tempfile.mkdtemp(prefix="nc-psmoke-")
        proc = None
        try:
            lib, data = os.path.join(tmp, "music"), os.path.join(tmp, "data")
            os.makedirs(lib)
            os.makedirs(data)
            key = secrets.token_hex(16)
            os.environ["NEON_CORE_PASSWORD_KEY"] = key
            app = neon_core.App(lib, data, 0)
            fx.build(app, lib)
            app.db.close()
            port = free_port()
            env = dict(os.environ, NEON_CORE_MUSIC=lib, NEON_CORE_DATA=data, NEON_CORE_PORT=str(port),
                       NEON_CORE_SCAN_ON_START="0", NEON_CORE_PASSWORD_KEY=key, NEON_CORE_LOGLEVEL="WARNING")
            proc = subprocess.Popen([sys.executable, os.path.join(ROOT, "neon_core.py")], env=env,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            self.base = f"http://127.0.0.1:{port}"
            for _ in range(100):
                try:
                    urllib.request.urlopen(self.base + "/rest/getOpenSubsonicExtensions", timeout=1).read()
                    break
                except OSError:
                    time.sleep(0.1)
            self.out(f"server booted: pid {proc.pid}, port {port}, user {self.user!r} (non-admin)")

            self.out("login:")
            st, h, raw = self.http("GET", "/rest/ping", q={"f": "json"})
            self.check("ping with u/t/s -> ok", json.loads(raw)["subsonic-response"]["status"] == "ok")
            st, h, raw = self.http("GET", "/rest/getScanStatus", q={"f": "json"})
            self.check("getScanStatus -> error 50 (non-admin, admin detection unchanged)",
                       json.loads(raw)["subsonic-response"]["error"]["code"] == 50)
            st, doc = self.j("GET", "/api/settings")
            self.check("admin route /api/settings refused: 403 / code 50", (st, doc["error"]["code"]) == (403, 50))

            self.out("profile:")
            st, doc = self.j("GET", "/api/profile")
            self.out(f"    GET /api/profile -> {st} {json.dumps(doc)}")
            self.check("GET /api/profile -> own profile, defaults",
                       st == 200 and doc["username"] == self.user and doc["isAdmin"] is False
                       and doc["prefs"] == {"max_bitrate": 0, "replaygain": True, "private_listening": False})
            st, doc = self.j("PUT", "/api/profile", {"name": "The Kid", "email": "kid@example.org",
                                                    "prefs": {"max_bitrate": 192, "replaygain": False}})
            self.out(f"    PUT /api/profile -> {st} {json.dumps(doc)}")
            self.check("PUT /api/profile saved name, email, prefs",
                       st == 200 and (doc["name"], doc["email"], doc["prefs"]["max_bitrate"],
                                      doc["prefs"]["replaygain"]) == ("The Kid", "kid@example.org", 192, False))
            st, doc = self.j("PUT", "/api/profile", {"email": "nope"})
            self.check(f"PUT bad email -> 400: {doc['error']['message']}", st == 400)
            st, doc = self.j("PUT", "/api/profile", {"prefs": {"volume": 11}})
            self.check(f"PUT unknown pref -> 400: {doc['error']['message']}", st == 400)

            self.out("avatar:")
            st, doc = self.j("POST", "/api/profile/avatar",
                             {"mime": "image/png", "data": base64.b64encode(AVATAR).decode()})
            self.check(f"POST /api/profile/avatar -> {st}, avatarUrl {doc.get('avatarUrl')}",
                       st == 200 and doc["hasAvatar"])
            st, doc = self.j("POST", "/api/profile/avatar", {"mime": "image/svg+xml", "data": "PHN2Zy8+"})
            self.check(f"SVG rejected -> 400: {doc['error']['message']}", st == 400)
            st, h, raw = self.http("GET", "/api/avatar/" + self.user)
            self.out(f"    GET /api/avatar/{self.user} -> {st} Content-Type: {h['Content-Type']}, "
                     f"ETag: {h['ETag']}, Cache-Control: {h['Cache-Control']}, {len(raw)} bytes")
            self.check("fetched avatar = uploaded bytes, ETag = sha1",
                       st == 200 and raw == AVATAR and h["ETag"] == f'"{hashlib.sha1(AVATAR).hexdigest()}"')
            st, h, raw = self.http("GET", "/rest/getAvatar", q={"f": "json"})
            self.check("Subsonic getAvatar returns the same image", st == 200 and raw == AVATAR)

            self.out("password:")
            st, doc = self.j("POST", "/api/profile/password", {"currentPassword": "wrong", "newPassword": NEW_PW})
            self.check(f"wrong current password -> 400: {doc['error']['message']}", st == 400)
            st, doc = self.j("POST", "/api/profile/password", {"currentPassword": self.pw, "newPassword": NEW_PW})
            self.check(f"POST /api/profile/password -> {st} {json.dumps(doc)}", st == 200 and doc == {"ok": True})
            st, h, raw = self.http("GET", "/rest/ping", q={"f": "json"})
            self.check("old password now refused (error 40)",
                       json.loads(raw)["subsonic-response"].get("error", {}).get("code") == 40)
            self.pw = NEW_PW
            st, h, raw = self.http("GET", "/rest/ping", q={"f": "json"})
            self.check("sign in with the new password -> ok", json.loads(raw)["subsonic-response"]["status"] == "ok")
            st, doc = self.j("GET", "/api/profile")
            self.check("profile with the new password still shows the saved data",
                       st == 200 and doc["name"] == "The Kid" and doc["hasAvatar"])
        finally:
            if proc:
                proc.terminate()
                try:
                    proc.wait(5)
                except subprocess.TimeoutExpired:
                    proc.kill()
            os.environ.pop("NEON_CORE_PASSWORD_KEY", None)
            shutil.rmtree(tmp, ignore_errors=True)
        self.out(f"{self.ok} passed, {self.failed} failed")
        return self.failed == 0


if __name__ == "__main__":
    sys.exit(0 if Smoke().run() else 1)
