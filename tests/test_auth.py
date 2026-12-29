"""Auth v3 (SPEC §6.4, §6.5, §6.11): one-way scrypt storage, error 41 for token auth, first-party
session cookies, per-account lockout, and the lossless migration from the reversible password_enc.

    python3 -m unittest discover -s tests -v        (from the repo root)
"""
import hashlib
import io
import json
import logging
import os
import secrets
import shutil
import sqlite3
import sys
import tempfile
import time
import unittest
import unittest.mock
import urllib.error
import urllib.parse
import urllib.request
from contextlib import redirect_stdout

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)

import aes_gcm  # noqa: E402
import neon_core  # noqa: E402
from neon_core import ApiError  # noqa: E402
from test_onboarding import HttpBase, cred, fast_hash, token_cred  # noqa: E402

logging.getLogger().addHandler(logging.NullHandler())


# ---------------------------------------------------------------------------
class TestHash(unittest.TestCase):
    def test_round_trip_and_format(self):
        h = neon_core.hash_password("correct horse battery")
        self.assertRegex(h, r"^\$scrypt\$n=32768,r=8,p=1\$[A-Za-z0-9+/=]{24}\$[A-Za-z0-9+/=]{44}$")
        self.assertTrue(neon_core.verify_password(h, "correct horse battery"))
        self.assertNotIn("correct horse", h)

    def test_wrong_password_fails(self):
        h = fast_hash("right-password")
        for bad in ("wrong-password", "right-password ", "", "RIGHT-PASSWORD"):
            self.assertFalse(neon_core.verify_password(h, bad), bad)

    def test_fresh_salt_each_time(self):
        self.assertNotEqual(neon_core.hash_password("same", n=1024), neon_core.hash_password("same", n=1024))

    def test_older_parameters_still_verify(self):
        """A row written with other n/r/p keeps verifying after the defaults change."""
        for n, r, p in ((1 << 10, 8, 1), (1 << 14, 8, 1), (1 << 12, 4, 2)):
            h = neon_core.hash_password("pw-" + str(n), n=n, r=r, p=p)
            self.assertIn(f"$scrypt$n={n},r={r},p={p}$", h)
            self.assertTrue(neon_core.verify_password(h, "pw-" + str(n)))
            self.assertFalse(neon_core.verify_password(h, "pw-x"))

    def test_maxmem_at_default_cost_does_not_raise(self):
        """OpenSSL's default 32 MB limit raises at n=2^15, r=8; we pass maxmem."""
        with self.assertRaises(ValueError):    # the pitfall itself, so the test proves something
            hashlib.scrypt(b"x", salt=b"s" * 16, n=1 << 15, r=8, p=1, dklen=32)
        h = neon_core.hash_password("x", n=1 << 15)
        self.assertTrue(neon_core.verify_password(h, "x"))

    def test_malformed_hashes_never_verify(self):
        good = fast_hash("pw")
        for bad in (None, "", "pw", "$scrypt$n=1024,r=8,p=1$!!$!!", good.replace("$scrypt$", "$bcrypt$"),
                    good.replace("n=1024", "n=1000"), good.replace("n=1024", "n=1073741824"),
                    "$scrypt$n=1024,r=8$AAAA$AAAA"):
            self.assertFalse(neon_core.verify_password(bad, "pw"), bad)

    def test_verified_cache_holds_no_plaintext_and_tracks_hash(self):
        c = neon_core.VerifiedCache(size=2)
        c.add(1, "secret-pw", "H1")
        self.assertTrue(c.hit(1, "secret-pw", "H1"))
        self.assertFalse(c.hit(1, "secret-pw", "H2"))      # password changed → no longer valid
        self.assertFalse(c.hit(2, "secret-pw", "H1"))      # other user
        self.assertFalse(c.hit(1, "other", "H1"))
        self.assertNotIn("secret-pw", repr(list(c._d.items())))
        c.add(2, "a", "x")
        c.add(3, "b", "y")
        self.assertFalse(c.hit(1, "secret-pw", "H1"))      # bounded: evicted


# ---------------------------------------------------------------------------
class TestSubsonicAuth(HttpBase):
    def setUp(self):
        super().setUp()
        self.add_user("dad", "dad-password", admin=True)

    def test_token_only_is_error_41(self):
        with self.assertRaises(ApiError) as cm:
            self.app.authenticate(token_cred("dad", "dad-password"), "127.0.0.1")
        self.assertEqual((cm.exception.code, cm.exception.message),
                         (41, "Token authentication not supported for LDAP users"))
        # over HTTP: the standard Subsonic failure envelope with code 41
        st, _, raw = self.call("GET", "/rest/ping", q={**token_cred("dad", "dad-password"), "f": "json"})
        err = json.loads(raw)["subsonic-response"]["error"]
        self.assertEqual((st, err["code"]), (200, 41))
        # and it is not a failed password: no throttle entry
        self.assertFalse(neon_core._fails)

    def test_p_alongside_t_still_succeeds(self):
        q = {**token_cred("dad", "dad-password"), "p": "dad-password"}
        self.assertEqual(self.app.authenticate(q, "127.0.0.1")["username"], "dad")

    def test_plain_and_enc_both_authenticate(self):
        self.assertEqual(self.app.authenticate(cred("dad", "dad-password"), "1.1.1.1")["username"], "dad")
        enc = {"u": "dad", "p": "enc:" + "dad-password".encode().hex()}
        self.assertEqual(self.app.authenticate(enc, "1.1.1.1")["username"], "dad")
        st, _, raw = self.call("GET", "/rest/ping", q={**enc, "v": "1.16.1", "c": "t", "f": "json"})
        self.assertEqual(json.loads(raw)["subsonic-response"]["status"], "ok")

    def test_bad_password_is_40_and_counts(self):
        for bad in (cred("dad", "nope"), {"u": "dad", "p": "enc:zz"}, cred("ghost", "dad-password")):
            with self.assertRaises(ApiError) as cm:
                self.app.authenticate(bad, "1.1.1.1")
            self.assertEqual(cm.exception.code, 40)
        self.assertEqual(len(neon_core._fails[("1.1.1.1", "u:dad")]), 2)
        self.assertEqual(len(neon_core._fails[("*", "u:dad")]), 2)
        self.assertEqual(len(neon_core._fails[("1.1.1.1", "u:ghost")]), 1)

    def test_missing_credentials(self):
        for q, code in (({"u": "dad"}, 10), ({"p": "x"}, 10), ({"u": "dad", "t": "abc"}, 41)):
            with self.assertRaises(ApiError) as cm:
                self.app.authenticate(q, "1.1.1.1")
            self.assertEqual(cm.exception.code, code, q)

    def test_api_key_path_untouched(self):
        key = "nk-" + secrets.token_hex(16)
        uid = self.app._user_row("dad")["id"]
        with self.app.db_lock, self.app.db:
            self.app.db.execute("INSERT INTO api_key(user_id, key_sha256, prefix, created) VALUES (?, ?, ?, 0)",
                                (uid, hashlib.sha256(key.encode()).hexdigest(), key[:6]))
        self.assertEqual(self.app.authenticate({"apiKey": key}, "1.1.1.1")["username"], "dad")
        with self.assertRaises(ApiError) as cm:
            self.app.authenticate({"apiKey": key, "t": "x", "s": "y"}, "1.1.1.1")
        self.assertEqual(cm.exception.code, 43)

    def test_only_first_verify_pays_for_scrypt(self):
        calls = []
        real = neon_core.verify_password
        neon_core.verify_password = lambda h, c: calls.append(1) or real(h, c)
        try:
            for _ in range(5):
                self.app.authenticate(cred("dad", "dad-password"), "1.1.1.1")
        finally:
            neon_core.verify_password = real
        self.assertEqual(len(calls), 1)

    def test_no_password_is_ever_reversible(self):
        self.assertFalse(hasattr(self.app, "pwkey"))
        row = self.app._user_row("dad")
        self.assertIsNone(row["password_enc"])
        self.assertTrue(row["password_hash"].startswith("$scrypt$"))


# ---------------------------------------------------------------------------
class SessionBase(HttpBase):
    def setUp(self):
        super().setUp()
        self.add_user("dad", "dad-password", admin=True)
        self.add_user("kid", "kid-password-1")

    def req(self, method, path, body=None, q=None, cookie=None, csrf=False, headers=None):
        url = self.base + path + ("?" + urllib.parse.urlencode(q) if q else "")
        data = json.dumps(body).encode() if body is not None else None
        h = dict(headers or {})
        if data:
            h["Content-Type"] = "application/json"
        if cookie:
            h["Cookie"] = f"{neon_core.SESSION_COOKIE}={cookie}"
        if csrf:
            h["X-Neon-Session"] = "1"
        r = urllib.request.Request(url, data=data, method=method, headers=h)
        try:
            with urllib.request.urlopen(r, timeout=10) as resp:
                return resp.status, resp.headers, resp.read()
        except urllib.error.HTTPError as e:
            return e.code, e.headers, e.read()

    def login(self, user="kid", pw="kid-password-1", headers=None):
        st, h, raw = self.req("POST", "/api/login", {"username": user, "password": pw}, headers=headers)
        self.assertEqual(st, 200, raw)
        set_cookie = h["Set-Cookie"]
        token = set_cookie.split(";")[0].split("=", 1)[1]
        return token, set_cookie, json.loads(raw)


class TestSessions(SessionBase):
    def test_login_sets_httponly_strict_cookie(self):
        token, sc, doc = self.login()
        attrs = [a.strip() for a in sc.split(";")]
        self.assertEqual(attrs[0], f"neon_session={token}")
        for a in ("HttpOnly", "SameSite=Strict", "Path=/", "Max-Age=2592000"):
            self.assertIn(a, attrs)
        self.assertNotIn("Secure", attrs)                  # plain http here
        self.assertGreaterEqual(len(token), 43)
        self.assertEqual((doc["username"], doc["isAdmin"]), ("kid", False))
        self.assertEqual(set(doc) >= {"username", "isAdmin", "name", "email", "prefs"}, True)
        # only the hash is stored
        rows = self.app.db.execute("SELECT token_sha256 FROM session").fetchall()
        self.assertEqual([r[0] for r in rows], [hashlib.sha256(token.encode()).hexdigest()])

    def test_secure_behind_tls_proxy(self):
        _, sc, _ = self.login(headers={"X-Forwarded-Proto": "https"})
        self.assertIn("Secure", [a.strip() for a in sc.split(";")])

    def test_bad_login(self):
        st, _, raw = self.req("POST", "/api/login", {"username": "kid", "password": "nope"})
        self.assertEqual((st, json.loads(raw)["error"]["code"]), (401, 40))
        st, h, _ = self.req("POST", "/api/login", {"username": "ghost", "password": "nope"})
        self.assertEqual(st, 401)
        self.assertIsNone(h.get("Set-Cookie"))
        self.assertEqual(self.app.db.execute("SELECT count(*) FROM session").fetchone()[0], 0)

    def test_cookie_authenticates_api_and_rest_without_credentials(self):
        token, _, _ = self.login()
        st, _, raw = self.req("GET", "/api/profile", cookie=token)
        self.assertEqual((st, json.loads(raw)["username"]), (200, "kid"))
        st, _, raw = self.req("GET", "/rest/ping", q={"v": "1.16.1", "c": "web", "f": "json"}, cookie=token)
        self.assertEqual(json.loads(raw)["subsonic-response"]["status"], "ok")
        st, _, raw = self.req("GET", "/rest/tokenInfo", q={"v": "1.16.1", "c": "web", "f": "json"}, cookie=token)
        self.assertEqual(json.loads(raw)["subsonic-response"]["tokenInfo"]["username"], "kid")
        st, _, raw = self.req("GET", "/api/session", cookie=token)
        self.assertEqual((st, json.loads(raw)["username"]), (200, "kid"))

    def test_cookie_never_grants_more_than_the_row(self):
        token, _, _ = self.login()
        st, _, raw = self.req("GET", "/api/settings", cookie=token)
        self.assertEqual((st, json.loads(raw)["error"]["code"]), (403, 50))
        st, _, raw = self.req("GET", "/rest/getScanStatus", q={"v": "1", "c": "w", "f": "json"}, cookie=token)
        self.assertEqual(json.loads(raw)["subsonic-response"]["error"]["code"], 50)
        # demoting an admin takes effect on the next request of an existing session
        dtok, _, _ = self.login("dad", "dad-password")
        self.assertEqual(self.req("GET", "/api/settings", cookie=dtok)[0], 200)
        with self.app.db_lock, self.app.db:
            self.app.db.execute('UPDATE "user" SET is_admin = 0 WHERE username = "dad"')
        self.assertEqual(self.req("GET", "/api/settings", cookie=dtok)[0], 403)

    def test_cookie_wins_over_query_credentials(self):
        token, _, _ = self.login()
        st, _, raw = self.req("GET", "/api/profile", q=cred("dad", "dad-password"), cookie=token)
        self.assertEqual(json.loads(raw)["username"], "kid")

    def test_logout_invalidates(self):
        token, _, _ = self.login()
        st, _, _ = self.req("POST", "/api/logout", cookie=token)          # no CSRF header → refused
        self.assertEqual(st, 403)
        st, h, _ = self.req("POST", "/api/logout", cookie=token, csrf=True)
        self.assertEqual(st, 200)
        self.assertIn("Max-Age=0", h["Set-Cookie"])
        st, _, raw = self.req("GET", "/api/profile", cookie=token)
        self.assertEqual((st, json.loads(raw)["error"]["code"]), (401, 40))
        st, _, raw = self.req("GET", "/rest/ping", q={"v": "1", "c": "w", "f": "json"}, cookie=token)
        self.assertEqual(json.loads(raw)["subsonic-response"]["error"]["code"], 40)
        self.assertEqual(self.req("GET", "/api/session", cookie=token)[0], 401)
        self.assertEqual(self.app.db.execute("SELECT count(*) FROM session").fetchone()[0], 0)

    def test_expired_row_refused_and_swept(self):
        token, _, _ = self.login()
        h = hashlib.sha256(token.encode()).hexdigest()
        with self.app.db_lock, self.app.db:
            self.app.db.execute("UPDATE session SET expires = ? WHERE token_sha256 = ?", (int(time.time()) - 1, h))
        st, _, raw = self.req("GET", "/api/profile", cookie=token)
        self.assertEqual((st, json.loads(raw)["error"]["code"]), (401, 40))
        self.assertIsNone(self.app.db.execute("SELECT 1 FROM session WHERE token_sha256 = ?", (h,)).fetchone())
        self.assertEqual(self.req("GET", "/api/session", cookie=token)[0], 401)

    def test_sliding_expiry_capped_at_90_days(self):
        token, _, _ = self.login()
        h = hashlib.sha256(token.encode()).hexdigest()
        now = int(time.time())
        with self.app.db_lock, self.app.db:   # created 89.9 days ago, last seen long ago
            self.app.db.execute("UPDATE session SET created = ?, last_seen = ?, expires = ? WHERE token_sha256 = ?",
                                (now - neon_core.SESSION_MAX_S + 600, now - 3600, now + 100, h))
        self.assertEqual(self.req("GET", "/api/profile", cookie=token)[0], 200)
        exp = self.app.db.execute("SELECT expires FROM session WHERE token_sha256 = ?", (h,)).fetchone()[0]
        self.assertAlmostEqual(exp, now + 600, delta=5)    # capped at created + 90 d, not now + 30 d
        with self.app.db_lock, self.app.db:
            self.app.db.execute("UPDATE session SET created = ?, last_seen = ?, expires = ? WHERE token_sha256 = ?",
                                (now - 86400, now - 3600, now + 100, h))
        self.req("GET", "/api/profile", cookie=token)
        exp = self.app.db.execute("SELECT expires FROM session WHERE token_sha256 = ?", (h,)).fetchone()[0]
        self.assertAlmostEqual(exp, now + neon_core.SESSION_TTL_S, delta=5)

    def test_state_change_by_cookie_needs_csrf_header(self):
        token, _, _ = self.login()
        st, _, raw = self.req("PUT", "/api/profile", {"name": "Evil"}, cookie=token)
        self.assertEqual((st, json.loads(raw)["error"]["code"]), (403, 50))
        self.assertEqual(self.app.profile_doc("kid")["name"], "")
        st, _, raw = self.req("PUT", "/api/profile", {"name": "Kiddo"}, cookie=token, csrf=True)
        self.assertEqual((st, json.loads(raw)["name"]), (200, "Kiddo"))
        # GET is exempt; password-authenticated writes are exempt (no ambient authority)
        self.assertEqual(self.req("GET", "/api/profile", cookie=token)[0], 200)
        st, _, _ = self.req("PUT", "/api/profile", {"name": "K2"}, q=cred("kid", "kid-password-1"))
        self.assertEqual(st, 200)
        # /rest/ writes by cookie need it too
        st, _, raw = self.req("GET", "/rest/star", q={"v": "1", "c": "w", "f": "json", "id": "x"}, cookie=token)
        self.assertEqual(json.loads(raw)["subsonic-response"]["error"]["code"], 50)

    def test_password_change_keeps_this_session_and_ends_others(self):
        t1, _, _ = self.login()
        t2, _, _ = self.login()
        st, _, raw = self.req("POST", "/api/profile/password",
                              {"currentPassword": "kid-password-1", "newPassword": "kid-password-2"},
                              cookie=t1, csrf=True)
        self.assertEqual(st, 200, raw)
        self.assertEqual(self.req("GET", "/api/profile", cookie=t1)[0], 200)
        self.assertEqual(self.req("GET", "/api/profile", cookie=t2)[0], 401)
        # the change still needs the current password
        st, _, raw = self.req("POST", "/api/profile/password",
                              {"currentPassword": "wrong", "newPassword": "kid-password-3"}, cookie=t1, csrf=True)
        self.assertEqual(st, 400)

    def test_onboarding_signs_in(self):
        tmp_app_users = self.app.user_count()
        self.assertEqual(tmp_app_users, 2)   # fixture users exist; use a fresh app for onboarding
        with self.app.db_lock, self.app.db:
            self.app.db.execute('DELETE FROM "user"')
        st, h, raw = self.req("POST", "/api/onboarding", {"username": "root", "password": "root-password"})
        self.assertEqual(st, 200, raw)
        token = h["Set-Cookie"].split(";")[0].split("=", 1)[1]
        st, _, raw = self.req("GET", "/api/settings", cookie=token)
        self.assertEqual(st, 200)

    def test_garbage_cookie_values(self):
        for c in ("", "x", "a" * 500, "abc;def", "../../etc"):
            st, _, _ = self.req("GET", "/api/profile", headers={"Cookie": f"neon_session={c}"})
            self.assertEqual(st, 401, c)
        self.assertIsNone(neon_core.cookie_value("other=1; neon_session=\x00bad"))
        self.assertEqual(neon_core.cookie_value("a=b; neon_session=" + "Q" * 43 + "; c=d"), "Q" * 43)


class TestSidecarsForwardTheCookie(SessionBase):
    """admin_api / fp_gate / deezer_api verify the caller by forwarding the session cookie to the core."""

    def test_admin_check_by_cookie(self):
        import admin_api
        import deezer_api
        import fp_gate
        dad, _, _ = self.login("dad", "dad-password")
        kid, _, _ = self.login()
        with unittest.mock.patch.object(admin_api, "NAVIDROME_URL", self.base), \
                unittest.mock.patch.object(deezer_api, "NAVIDROME_URL", self.base):
            self.assertTrue(admin_api.is_admin(None, None, None, dad))
            self.assertFalse(admin_api.is_admin(None, None, None, kid))
            self.assertFalse(admin_api.is_admin(None, None, None, "x" * 43))
            self.assertTrue(deezer_api.is_admin(None, None, None, dad))
            self.assertFalse(deezer_api.is_admin(None, None, None, kid))
            # the old token path is refused by Neon-Core (error 41), so it cannot pass
            t = token_cred("dad", "dad-password")
            self.assertFalse(admin_api.is_admin(t["u"], t["t"], t["s"]))
        self.assertTrue(fp_gate.is_admin(self.base, "", "", "", dad))
        self.assertFalse(fp_gate.is_admin(self.base, "", "", "", kid))
        self.assertTrue(fp_gate.valid_user(self.base, "", "", "", kid))
        self.assertFalse(fp_gate.valid_user(self.base, "", "", "", None))
        hdr = {"Cookie": f"other=1; neon_session={kid}"}
        self.assertEqual(admin_api.session_cookie(hdr), kid)
        self.assertTrue(admin_api.csrf_ok({"X-Neon-Session": "1"}))
        self.assertFalse(admin_api.csrf_ok({}))


# ---------------------------------------------------------------------------
class TestLockout(SessionBase):
    def test_per_account_lock_despite_rotating_ips(self):
        n = neon_core.AUTH_ACCOUNT_FAIL_LIMIT
        self.assertLess(neon_core.AUTH_FAIL_LIMIT, n + 1)
        with self.assertLogs("neon-core", "WARNING") as logs:
            for i in range(n):
                with self.assertRaises(ApiError):
                    self.app.authenticate(cred("kid", "guess-%d" % i), f"10.0.{i}.1")   # a new IP each time
        self.assertTrue(any("'kid'" in m and "LOCKED" in m and "10.0.%d.1" % (n - 1) in m for m in logs.output),
                        logs.output)
        # now even the right password from a fresh IP is refused, on Subsonic and on /api/login
        with self.assertRaises(ApiError) as cm:
            self.app.authenticate(cred("kid", "kid-password-1"), "192.0.2.99")
        self.assertEqual(cm.exception.code, 40)
        st, _, _ = self.req("POST", "/api/login", {"username": "kid", "password": "kid-password-1"})
        self.assertEqual(st, 401)
        # other accounts are unaffected
        self.assertEqual(self.app.authenticate(cred("dad", "dad-password"), "10.0.0.1")["username"], "dad")
        # the lock expires after AUTH_LOCKOUT_S
        key = ("lock", "u:kid")
        neon_core._fails[key] = [time.monotonic() - 1]
        self.assertEqual(self.app.authenticate(cred("kid", "kid-password-1"), "192.0.2.99")["username"], "kid")

    def test_login_endpoint_failures_count(self):
        # the per-IP throttle would stop a single test client first; lift it to reach the account limit
        with unittest.mock.patch.object(neon_core, "AUTH_FAIL_LIMIT", 1000):
            for i in range(neon_core.AUTH_ACCOUNT_FAIL_LIMIT):
                self.req("POST", "/api/login", {"username": "kid", "password": "nope"})
        self.assertTrue(neon_core.login_blocked("kid", "203.0.113.5"))

    def test_reset_clears_lock(self):
        for i in range(neon_core.AUTH_ACCOUNT_FAIL_LIMIT):
            neon_core.login_failed("kid", f"10.1.{i}.1")
        self.assertTrue(neon_core.login_blocked("kid", "10.9.9.9"))
        self.app.set_password("kid", "fresh-password", "test")
        self.assertFalse(neon_core.login_blocked("kid", "10.9.9.9"))

    def test_session_is_not_throttled(self):
        token, _, _ = self.login()
        for i in range(neon_core.AUTH_ACCOUNT_FAIL_LIMIT):
            neon_core.login_failed("kid", f"10.1.{i}.1")
        self.assertEqual(self.req("GET", "/api/profile", cookie=token)[0], 200)


# ---------------------------------------------------------------------------
class TestMigration(unittest.TestCase):
    PASSWORDS = {"alice": "Alice-Unique-Pw-7731", "bob": "Bob-Unique-Pw-4410"}

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="nc-mig-")
        self.lib, self.data = os.path.join(self.tmp, "music"), os.path.join(self.tmp, "data")
        os.makedirs(self.lib)
        os.makedirs(self.data)
        os.environ.pop("NEON_CORE_PASSWORD_KEY", None)
        neon_core._fails.clear()
        self.db = os.path.join(self.data, "neon-core.db")

    def tearDown(self):
        os.environ.pop("NEON_CORE_PASSWORD_KEY", None)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def make_v5(self, key_in="file"):
        """A schema-v5 database as the live one is: password_enc sealed under password.key."""
        passphrase = secrets.token_hex(32)
        if key_in == "file":
            with open(os.path.join(self.data, "password.key"), "w") as f:
                f.write(passphrase + "\n")
        elif key_in == "env":
            os.environ["NEON_CORE_PASSWORD_KEY"] = passphrase
        pk = neon_core.PasswordKey(passphrase, "test")
        conn = neon_core.init_db(self.db, self.lib)      # current schema; then make it look like v5
        with conn:
            conn.execute("UPDATE meta SET v = '5' WHERE k = 'schema_version'")
            conn.execute("INSERT INTO meta(k, v) VALUES ('password_key_check', ?)", (pk.check,))
            for name, pw in self.PASSWORDS.items():
                conn.execute('INSERT INTO "user"(username, password_enc, created) VALUES (?, ?, 0)',
                             (name, aes_gcm.encrypt_password(pk.key, pw)))
        conn.close()
        return passphrase

    def can_login(self, app, name, pw):
        try:
            app.authenticate(cred(name, pw), "127.0.0.1")
            return True
        except ApiError:
            return False

    def test_migrates_losslessly_and_is_idempotent(self):
        self.make_v5("file")
        with self.assertLogs("neon-core", "INFO") as logs:
            app = neon_core.App(self.lib, self.data, 0)
        try:
            self.assertIn("migrated 2 password(s) to scrypt hashes", "\n".join(logs.output))
            self.assertIn("password.key is no longer needed; delete it after verifying logins",
                          "\n".join(logs.output))
            rows = app.db.execute('SELECT username, password_enc, password_hash FROM "user"').fetchall()
            for r in rows:
                self.assertIsNone(r["password_enc"])
                self.assertTrue(r["password_hash"].startswith("$scrypt$n=32768,r=8,p=1$"))
            for name, pw in self.PASSWORDS.items():
                self.assertTrue(self.can_login(app, name, pw))
                self.assertFalse(self.can_login(app, name, pw + "x"))
            self.assertEqual((app.meta("passwords_hashed"), app.meta("schema_version")), ("1", "6"))
            hashes = dict(app.db.execute('SELECT username, password_hash FROM "user"').fetchall())
        finally:
            app.db.close()
        # the key is no longer needed: remove it, restart, still fine; a second run changes nothing
        os.remove(os.path.join(self.data, "password.key"))
        with self.assertLogs("neon-core", "INFO") as logs:
            app = neon_core.App(self.lib, self.data, 0)
            logging.getLogger("neon-core").info("marker")
        try:
            self.assertNotIn("migrated", "\n".join(logs.output))
            self.assertEqual(dict(app.db.execute('SELECT username, password_hash FROM "user"').fetchall()), hashes)
            self.assertTrue(self.can_login(app, "bob", self.PASSWORDS["bob"]))
        finally:
            app.db.close()
        conn = neon_core.init_db(self.db, self.lib)
        try:
            self.assertEqual(neon_core.migrate_password_hashes(conn, self.data), 0)
        finally:
            conn.close()

    def test_plaintext_appears_nowhere_after_migration(self):
        self.make_v5("env")
        app = neon_core.App(self.lib, self.data, 0)
        app.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        app.db.execute("VACUUM")                         # drop freed pages that held old rows
        app.db.close()
        blobs = b""
        for f in os.listdir(self.data):
            with open(os.path.join(self.data, f), "rb") as fh:
                blobs += fh.read()
        self.assertGreater(len(blobs), 0)
        for pw in self.PASSWORDS.values():
            self.assertNotIn(pw.encode(), blobs)
            self.assertNotIn(pw.encode("utf-16-le"), blobs)
        # nor anything reversible: no password_enc value is left
        c = sqlite3.connect(self.db)
        self.assertEqual(c.execute('SELECT count(*) FROM "user" WHERE password_enc IS NOT NULL').fetchone()[0], 0)
        c.close()

    def test_secure_delete_scrubs_freed_pages(self):
        """Even without VACUUM the old ciphertext pages must not keep a reversible copy around: the
        migration runs with secure_delete so overwritten values are zeroed."""
        self.make_v5("file")
        conn = neon_core.connect(self.db)
        enc_before = [r[0] for r in conn.execute('SELECT password_enc FROM "user"')]
        conn.close()
        app = neon_core.App(self.lib, self.data, 0)
        app.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        app.db.close()
        blobs = b""
        for f in os.listdir(self.data):
            if f.startswith("neon-core.db"):
                with open(os.path.join(self.data, f), "rb") as fh:
                    blobs += fh.read()
        for e in enc_before:
            self.assertNotIn(e.encode(), blobs)

    def test_missing_key_fails_loudly(self):
        self.make_v5("file")
        os.remove(os.path.join(self.data, "password.key"))
        with self.assertRaises(SystemExit) as cm:
            neon_core.App(self.lib, self.data, 0)
        msg = str(cm.exception)
        for part in ("NEON_CORE_PASSWORD_KEY", "password.key", "'alice'", "'bob'", "--reset-password"):
            self.assertIn(part, msg)
        # nothing was changed or created
        self.assertFalse(os.path.exists(os.path.join(self.data, "password.key")))
        c = sqlite3.connect(self.db)
        self.assertEqual(c.execute('SELECT count(*) FROM "user" WHERE password_enc IS NOT NULL').fetchone()[0], 2)
        c.close()

    def test_wrong_key_fails_loudly(self):
        self.make_v5("file")
        os.environ["NEON_CORE_PASSWORD_KEY"] = secrets.token_hex(16)
        with self.assertRaises(SystemExit) as cm:
            neon_core.App(self.lib, self.data, 0)
        self.assertIn("password_key_check", str(cm.exception))

    def test_cli_migrate_hashes_dry_run_then_real(self):
        self.make_v5("file")
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(neon_core.cli_migrate_hashes(self.data, self.lib, dry_run=True), 0)
        self.assertIn("would migrate 2 password(s)", out.getvalue())
        c = sqlite3.connect(self.db)
        self.assertEqual(c.execute('SELECT count(*) FROM "user" WHERE password_enc IS NOT NULL').fetchone()[0], 2)
        c.close()
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(neon_core.cli_migrate_hashes(self.data, self.lib), 0)
        self.assertIn("migrated 2 password(s) to scrypt hashes", out.getvalue())
        out = io.StringIO()
        with redirect_stdout(out):
            neon_core.cli_migrate_hashes(self.data, self.lib)
        self.assertIn("nothing to migrate", out.getvalue())

    def test_reset_works_when_key_is_lost(self):
        self.make_v5("file")
        os.remove(os.path.join(self.data, "password.key"))
        out = io.StringIO()
        self.assertEqual(neon_core.cli_reset_password(self.data, self.lib, "alice", stream=out), 0)
        c = sqlite3.connect(self.db)
        r = c.execute('SELECT password_enc, password_hash FROM "user" WHERE username = "alice"').fetchone()
        c.close()
        self.assertIsNone(r[0])
        self.assertTrue(r[1].startswith("$scrypt$"))

    def test_cli_set_password(self):
        conn = neon_core.init_db(self.db, self.lib)
        with conn:
            conn.execute('INSERT INTO "user"(username, password_hash, created) VALUES (?, ?, 0)',
                         ("carol", fast_hash("old-password")))
        conn.close()
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(neon_core.cli_set_password(self.data, self.lib, "carol", "new-password-9"), 0)
        self.assertNotIn("new-password-9", out.getvalue())
        c = sqlite3.connect(self.db)
        h = c.execute('SELECT password_hash FROM "user" WHERE username = "carol"').fetchone()[0]
        c.close()
        self.assertTrue(neon_core.verify_password(h, "new-password-9"))
        with redirect_stdout(io.StringIO()), unittest.mock.patch.object(sys, "stderr", io.StringIO()):
            self.assertEqual(neon_core.cli_set_password(self.data, self.lib, "carol", "short"), 1)
            self.assertEqual(neon_core.cli_set_password(self.data, self.lib, "nobody", "long-enough-1"), 1)

    def test_v1_cleartext_table_is_hashed(self):
        c = sqlite3.connect(self.db)
        c.execute('CREATE TABLE "user" (id INTEGER PRIMARY KEY, username TEXT, password TEXT, email TEXT, '
                  'is_admin INTEGER, created INTEGER)')
        c.execute('INSERT INTO "user" VALUES (1, "admin", "v1-Clear-Pw-998", "", 1, 0)')
        c.commit()
        c.close()
        app = neon_core.App(self.lib, self.data, 0)
        try:
            self.assertTrue(self.can_login(app, "admin", "v1-Clear-Pw-998"))
            self.assertIsNone(app.db.execute("SELECT 1 FROM sqlite_master WHERE name='user_v1'").fetchone())
        finally:
            app.db.close()


# ---------------------------------------------------------------------------
ND_SCHEMA = """
CREATE TABLE user (id TEXT PRIMARY KEY, user_name TEXT, name TEXT, email TEXT, password TEXT,
  is_admin INTEGER, created_at TEXT);
CREATE TABLE library (id INTEGER PRIMARY KEY, path TEXT);
CREATE TABLE media_file (id TEXT PRIMARY KEY, path TEXT, library_id INTEGER, missing INTEGER, title TEXT,
  artist TEXT, album TEXT, album_artist TEXT, album_id TEXT, release_date TEXT, mbz_album_id TEXT, tags TEXT);
CREATE TABLE artist (id TEXT PRIMARY KEY, name TEXT, missing INTEGER);
CREATE TABLE album (id TEXT PRIMARY KEY, name TEXT, album_artist TEXT, release_date TEXT);
CREATE TABLE annotation (user_id TEXT, item_type TEXT, item_id TEXT, play_count INTEGER, play_date TEXT,
  rating INTEGER, rated_at TEXT, starred INTEGER, starred_at TEXT);
CREATE TABLE playlist (id TEXT PRIMARY KEY, name TEXT, comment TEXT, public INTEGER, created_at TEXT,
  updated_at TEXT, song_count INTEGER, path TEXT, sync INTEGER, rules TEXT, uploaded_image TEXT,
  external_image_url TEXT, owner_id TEXT);
CREATE TABLE playlist_tracks (id INTEGER PRIMARY KEY, playlist_id TEXT, media_file_id TEXT);
CREATE TABLE scrobbles (id INTEGER PRIMARY KEY, media_file_id TEXT, user_id TEXT, submission_time TEXT);
"""


class TestNavidromeImport(unittest.TestCase):
    """migrate_navidrome.py decrypts Navidrome's AES-GCM passwords and stores scrypt hashes."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="nc-ndimp-")
        os.environ.pop("NEON_CORE_PASSWORD_KEY", None)
        self.src = os.path.join(self.tmp, "navidrome.db")
        self.target = os.path.join(self.tmp, "data", "neon-core.db")
        key = aes_gcm.derive_key(aes_gcm.NAVIDROME_DEFAULT_KEY)
        c = sqlite3.connect(self.src)
        c.executescript(ND_SCHEMA)
        for i, (name, pw) in enumerate((("dad", "Dad-ND-Secret-123"), ("kid", "Kid-ND-Secret-456"))):
            c.execute("INSERT INTO user VALUES (?, ?, ?, '', ?, ?, '2024-01-01T00:00:00Z')",
                      (f"nd{i}", name, name.title(), aes_gcm.encrypt_password(key, pw), int(i == 0)))
        c.commit()
        c.close()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_migration(self, dry_run):
        import migrate_navidrome
        args = type("A", (), {"source": self.src, "target": self.target, "nd_password_key": None,
                              "dry_run": dry_run})()
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(migrate_navidrome.migrate(args), 0)
        return out.getvalue()

    def test_dry_run_reports_round_trip_and_writes_nothing(self):
        text = self.run_migration(True)
        self.assertEqual(text.count("PASSWORD ROUND TRIP True"), 2, text)
        self.assertNotIn("PASSWORD ROUND TRIP False", text)
        self.assertFalse(os.path.exists(self.target))
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "data", "password.key")))
        for pw in ("Dad-ND-Secret-123", "Kid-ND-Secret-456"):
            self.assertNotIn(pw, text)

    def test_write_stores_hashes_only(self):
        text = self.run_migration(False)
        self.assertEqual(text.count("PASSWORD ROUND TRIP True"), 2, text)
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "data", "password.key")))
        data = os.path.dirname(self.target)
        app = neon_core.App(os.path.join(self.tmp, "music"), data, 0)
        try:
            rows = app.db.execute('SELECT username, password_enc, password_hash FROM "user" ORDER BY id').fetchall()
            self.assertEqual([r[0] for r in rows], ["dad", "kid"])
            for r in rows:
                self.assertIsNone(r[1])
                self.assertTrue(r[2].startswith("$scrypt$"))
            app.authenticate(cred("kid", "Kid-ND-Secret-456"), "127.0.0.1")
            self.assertEqual(app.meta("passwords_hashed"), "1")
        finally:
            app.db.close()
        blobs = b""
        for f in os.listdir(data):
            with open(os.path.join(data, f), "rb") as fh:
                blobs += fh.read()
        self.assertNotIn(b"Kid-ND-Secret-456", blobs)


# ---------------------------------------------------------------------------
class TestNoReversiblePath(unittest.TestCase):
    def test_aes_gcm_not_imported_by_the_server_module(self):
        with open(os.path.join(os.path.dirname(HERE), "neon_core.py")) as f:
            src = f.read()
        top = [ln for ln in src.split("\n") if ln.startswith("import ") or ln.startswith("from ")]
        self.assertFalse(any("aes_gcm" in ln for ln in top), top)
        # the only function bodies that touch password_enc are the migration and the legacy loader
        import ast
        tree = ast.parse(src)
        users = set()
        docstrings = {id(n.body[0].value) for n in ast.walk(tree)
                      if isinstance(n, (ast.FunctionDef, ast.ClassDef, ast.Module)) and n.body
                      and isinstance(n.body[0], ast.Expr) and isinstance(n.body[0].value, ast.Constant)}
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.ClassDef)):
                for sub in ast.walk(node):
                    if id(sub) in docstrings:
                        continue
                    if isinstance(sub, ast.Constant) and isinstance(sub.value, str) \
                            and "password_enc" in sub.value and "password_enc = NULL" not in sub.value:
                        users.add(node.name)
        self.assertTrue(users <= {"migrate_password_hashes", "PasswordKey", "open", "_upgrade_v5_password_hash",
                                  "_upgrade_v1_user_table", "load_password_key"}, users)


if __name__ == "__main__":
    unittest.main()
