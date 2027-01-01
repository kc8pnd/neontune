"""Security hardening of Neon-Core: request framing (Content-Length), re-authentication for
credential changes, secrets that follow their address, and the slskd base-URL rule.

    python3 -m unittest discover -s tests -v        (from the repo root)

No real host or credential appears here: servers are on 127.0.0.1 and every secret is made at
run time.
"""
import json
import os
import secrets
import socket
import sys
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)

import neon_core  # noqa: E402
import soulseek  # noqa: E402
from test_auth import SessionBase  # noqa: E402
from test_onboarding import cred  # noqa: E402
from test_soulseek import StubSlskd  # noqa: E402


def rnd():
    return "t-" + secrets.token_hex(12)


# ── A. Content-Length is parsed once and validated before anything reads the body ─────────────

class TestBodyLength(SessionBase):
    def raw(self, request, half_close=True, timeout=5):
        """Send bytes as-is; return the reply's status code. half_close=False keeps the sending
        side open, so a server that reads to EOF shows up as a socket timeout, not a reply."""
        host, port = self.srv.server_address[:2]
        with socket.create_connection((host, port), timeout=timeout) as s:
            s.sendall(request)
            if half_close:
                s.shutdown(socket.SHUT_WR)
            data = b""
            while b"\r\n" not in data:
                chunk = s.recv(4096)
                if not chunk:
                    break
                data += chunk
        return int(data.split(b" ", 2)[1]) if data else None

    def post(self, path, length_header, body=b'{"username":"kid","password":"kid-password-1"}'):
        head = f"POST {path} HTTP/1.1\r\nHost: test\r\nContent-Type: application/json\r\n"
        if length_header is not None:
            head += f"Content-Length: {length_header}\r\n"
        return head.encode() + b"\r\n" + body

    def test_negative_length_is_400_without_reading_to_eof(self):
        # Old code: -1 passed the "> cap" check and rfile.read(-1) waited for EOF; with the socket
        # left open that was a timeout here instead of a reply.
        for path in ("/api/login", "/rest/ping?v=1.16.1&c=t"):
            self.assertEqual(self.raw(self.post(path, "-1"), half_close=False), 400, path)

    def test_non_integer_length_is_400(self):
        # Old code: int("abc") raised ValueError outside the handler's try -> dropped connection.
        for path in ("/api/login", "/rest/ping?v=1.16.1&c=t"):
            for bad in ("abc", "+5", "1e3", "0x10", "5, 5", "99999999999999999999999"):
                self.assertEqual(self.raw(self.post(path, bad)), 400, (path, bad))

    def test_missing_length_on_post_is_411(self):
        for path in ("/api/login", "/rest/ping?v=1.16.1&c=t"):
            self.assertEqual(self.raw(self.post(path, None, body=b"")), 411, path)

    def test_valid_and_oversized_lengths_unchanged(self):
        body = b'{"username":"kid","password":"kid-password-1"}'
        self.assertEqual(self.raw(self.post("/api/login", str(len(body)), body)), 200)
        self.assertEqual(self.raw(self.post("/api/login", str(2 * 1024 * 1024), b"")), 413)
        self.assertEqual(self.raw(self.post("/rest/ping?v=1.16.1&c=t", str(11 * 1024 * 1024), b"")), 413)
        self.assertEqual(self.raw(self.post("/api/profile/avatar", str(neon_core.AVATAR_MAX_BODY + 1),
                                            b"")), 413)
        # a GET without a body needs no Content-Length
        self.assertEqual(self.req("GET", "/api/state")[0], 200)


# ── B1. /rest/changePassword: a session cookie is not a credential for it ─────────────────────

class TestRestChangePasswordNeedsCredentials(SessionBase):
    def cp(self, cookie=None, **q):
        base = {"v": "1.16.1", "c": "t", "f": "json"}
        st, _, raw = self.req("GET", "/rest/changePassword", q={**base, **q}, cookie=cookie, csrf=True)
        self.assertEqual(st, 200)
        return json.loads(raw)["subsonic-response"]

    def test_cookie_alone_is_refused(self):
        kid = self.login()[0]
        r = self.cp(kid, username="kid", password="stolen-session-pass")
        self.assertEqual(r["status"], "failed")
        self.assertEqual(r["error"]["code"], 10)
        self.assertIn("session is not enough", r["error"]["message"])
        self.assertTrue(self.can_login(self.app, "kid", "kid-password-1"))
        self.assertFalse(self.can_login(self.app, "kid", "stolen-session-pass"))
        self.assertIsNotNone(self.app.resolve_session(kid))   # and the owner was not signed out

    def test_admin_cookie_alone_is_refused_for_another_user(self):
        dad = self.login("dad", "dad-password")[0]
        r = self.cp(dad, username="kid", password="hijacked-pass-1")
        self.assertEqual(r["error"]["code"], 10)
        self.assertTrue(self.can_login(self.app, "kid", "kid-password-1"))

    def test_cookie_does_not_stand_in_for_wrong_credentials(self):
        kid = self.login()[0]
        r = self.cp(kid, username="kid", password="new-pass-123", **cred("kid", "not-the-password"))
        self.assertEqual(r["error"]["code"], 40)
        self.assertTrue(self.can_login(self.app, "kid", "kid-password-1"))

    def test_credentials_in_the_request_still_work(self):
        kid = self.login()[0]
        r = self.cp(kid, username="kid", password="new-pass-123", **cred("kid", "kid-password-1"))
        self.assertEqual(r["status"], "ok")
        self.assertTrue(self.can_login(self.app, "kid", "new-pass-123"))
        r = self.cp(None, username="kid", password="newer-pass-456", **cred("kid", "new-pass-123"))
        self.assertEqual(r["status"], "ok")


# ── B2. PUT /api/profile: changing the email needs the current password ───────────────────────

class TestEmailChangeNeedsPassword(SessionBase):
    def setUp(self):
        super().setUp()
        with self.app.db_lock, self.app.db:
            self.app.db.execute('UPDATE "user" SET email = ? WHERE username = ?', ("kid@example.com", "kid"))
        self.cookie = self.login()[0]

    def put(self, body):
        st, _, raw = self.req("PUT", "/api/profile", body, cookie=self.cookie, csrf=True)
        return st, json.loads(raw)

    def email(self):
        return self.app._user_row("kid")["email"]

    def test_name_and_prefs_need_no_password(self):
        st, doc = self.put({"name": "Kiddo", "prefs": {"max_bitrate": 128}})
        self.assertEqual(st, 200, doc)
        self.assertEqual((doc["name"], doc["prefs"]["max_bitrate"]), ("Kiddo", 128))
        # the UI always sends the email too: unchanged (even with spaces around it) needs nothing
        st, doc = self.put({"name": "Kid", "email": " kid@example.com "})
        self.assertEqual((st, doc["email"]), (200, "kid@example.com"))

    def test_session_alone_cannot_change_email(self):
        for body in ({"email": "attacker@example.net"}, {"email": ""},
                     {"email": "attacker@example.net", "currentPassword": ""},
                     {"email": "attacker@example.net", "currentPassword": 5}):
            st, doc = self.put(body)
            self.assertEqual((st, doc["error"]["code"]), (403, 50), body)
            self.assertIn("currentPassword", doc["error"]["message"])
        self.assertEqual(self.email(), "kid@example.com")

    def test_wrong_password_refused_and_counted(self):
        st, doc = self.put({"email": "attacker@example.net", "currentPassword": "not-it",
                            "name": "changed"})
        self.assertEqual((st, doc["error"]["code"]), (403, 50))
        self.assertEqual(doc["error"]["message"], "current password is incorrect")
        self.assertEqual(self.email(), "kid@example.com")
        self.assertEqual(self.app._user_row("kid")["name"], "")      # all or nothing
        for _ in range(neon_core.AUTH_FAIL_LIMIT):                    # same throttle as a failed login
            self.put({"email": "attacker@example.net", "currentPassword": "not-it"})
        st, doc = self.put({"email": "attacker@example.net", "currentPassword": "kid-password-1"})
        self.assertEqual((st, doc["error"]["code"]), (401, 40))
        self.assertEqual(self.email(), "kid@example.com")

    def test_correct_password_changes_email(self):
        st, doc = self.put({"email": "new@example.com", "currentPassword": "kid-password-1"})
        self.assertEqual((st, doc["email"]), (200, "new@example.com"))
        self.assertNotIn("currentPassword", json.dumps(doc))

    def test_ui_sends_current_password_when_email_changes(self):
        with open(os.path.join(os.path.dirname(HERE), "neon_ui.html"), encoding="utf-8") as f:
            html = f.read()
        self.assertIn('id="pfEmailPw"', html)
        self.assertIn("body.currentPassword = cur", html)


# ── E. a stored secret is cleared when the address it was entered for changes ─────────────────

class TestSecretFollowsAddress(SessionBase):
    def setUp(self):
        super().setUp()
        self.cookie = self.login("dad", "dad-password")[0]

    def put(self, body):
        st, _, raw = self.req("PUT", "/api/settings", body, cookie=self.cookie, csrf=True)
        return st, json.loads(raw)

    def test_soulseek_server_change_clears_password_and_api_key(self):
        pw, key = rnd(), rnd()
        st, doc = self.put({"soulseek.server": "http://slskd-a.example:5030", "soulseek.username": "u",
                            "soulseek.password": pw, "soulseek.api_key": key})
        self.assertEqual(st, 200, doc)
        st, doc = self.put({"soulseek.server": "http://slskd-a.example:5030"})   # same address: kept
        self.assertEqual((self.app.setting("soulseek.password"), self.app.setting("soulseek.api_key")),
                         (pw, key))
        st, doc = self.put({"soulseek.server": "http://elsewhere.example:5030"})
        self.assertEqual(st, 200, doc)
        self.assertEqual(self.app.setting("soulseek.password"), "")
        self.assertEqual(self.app.setting("soulseek.api_key"), "")
        self.assertEqual(doc["settings"]["soulseek.password"], {"set": False})
        self.assertEqual(self.app.setting("soulseek.username"), "u")          # not a secret

    def test_secret_supplied_with_the_new_address_is_kept(self):
        self.put({"soulseek.server": "http://slskd-a.example:5030", "soulseek.password": rnd(),
                  "soulseek.api_key": rnd()})
        key = rnd()
        st, _ = self.put({"soulseek.server": "http://slskd-b.example:5030", "soulseek.api_key": key})
        self.assertEqual(st, 200)
        self.assertEqual((self.app.setting("soulseek.api_key"), self.app.setting("soulseek.password")),
                         (key, ""))

    def test_enabled_server_change_without_credential_is_refused_and_keeps_all(self):
        key = rnd()
        self.put({"soulseek.enabled": True, "soulseek.server": "http://slskd-a.example:5030",
                  "soulseek.api_key": key})
        st, doc = self.put({"soulseek.server": "http://elsewhere.example:5030"})
        self.assertEqual(st, 400)
        self.assertIn("soulseek.server changes", doc["error"]["message"])
        self.assertEqual((self.app.setting("soulseek.server"), self.app.setting("soulseek.api_key")),
                         ("http://slskd-a.example:5030", key))

    def test_server_change_never_sends_old_credential(self):
        """End to end: the old key never reaches the new address."""
        stub = StubSlskd("u", rnd(), api_key=rnd())
        self.addCleanup(stub.close)
        with mock.patch.object(soulseek, "_local_host", lambda host: False):   # stub is on loopback
            self.put({"soulseek.server": "http://slskd-a.example:5030", "soulseek.api_key": stub.api_key})
            self.put({"soulseek.server": stub.url})
            self.put({"soulseek.enabled": True, "soulseek.api_key": "other-" + rnd()})
            self.req("POST", "/api/soulseek/connect", {}, cookie=self.cookie, csrf=True)
        self.assertTrue(stub.seen)
        self.assertNotIn(stub.api_key, json.dumps(stub.seen))

    def test_smtp_host_change_clears_password(self):
        pw = rnd()
        self.put({"smtp.host": "mail-a.example.com", "smtp.password": pw})
        self.put({"smtp.from_address": "neon@example.com"})                 # other keys: kept
        self.assertEqual(self.app.setting("smtp.password"), pw)
        st, doc = self.put({"smtp.host": "mail.attacker.example"})
        self.assertEqual(st, 200, doc)
        self.assertEqual(self.app.setting("smtp.password"), "")
        pw2 = rnd()
        self.put({"smtp.host": "mail-b.example.com", "smtp.password": pw2})
        self.assertEqual(self.app.setting("smtp.password"), pw2)


class TestSoulseekBaseUrl(unittest.TestCase):
    def test_refused(self):
        for bad in ("http://slskd.example:5030/api", "http://slskd.example/x/", "http://slskd.example/%2e%2e",
                    "http://127.0.0.1:5030", "http://127.9.9.9", "http://localhost:5030",
                    "http://LOCALHOST.", "http://a.localhost", "http://[::1]:5030",
                    "http://169.254.169.254", "http://[fe80::1]:5030", "http://[::ffff:127.0.0.1]",
                    "http://0.0.0.0:5030", "http://127.1:5030", "http://2130706433", "http://0x7f.1",
                    "http://0177.0.0.1",
                    # the existing rules still hold
                    "ftp://slskd.example", "http://u:p@slskd.example", "http://slskd.example/?q=1",
                    "http://slskd.example/#f", "slskd.example:5030", ""):
            with self.assertRaises(soulseek.SoulseekError, msg=bad):
                soulseek._base(bad)

    def test_lan_and_named_hosts_allowed(self):
        for ok in ("http://192.168.1.50:5030", "http://10.0.0.5:5030/", "http://172.20.0.9:5030",
                   "https://slskd.example.org", "http://slskd:5030"):
            self.assertEqual(soulseek._base(ok), ok.rstrip("/"))


# ── C (Core side). /status to neontune-essentia carries the internal token ─────────────────────

class TestEssentiaStatusSendsToken(unittest.TestCase):
    def test_status_fetch_has_header(self):
        seen = []
        rs = neon_core.RemoteStatus(gate_url="", essentia_url="http://neontune-essentia:9094",
                                    essentia_token="x" * 20,
                                    fetch=lambda url, headers=None: seen.append((url, headers)) or {"queue": 0})
        self.assertTrue(rs.essentia()["reachable"])
        self.assertEqual(seen, [("http://neontune-essentia:9094/status", {"X-Neon-Internal": "x" * 20})])

    def test_token_comes_from_the_environment(self):
        self.assertEqual(neon_core.RemoteStatus(essentia_url="").essentia_token, neon_core.scanner.ESSENTIA_TOKEN)


if __name__ == "__main__":
    unittest.main()
