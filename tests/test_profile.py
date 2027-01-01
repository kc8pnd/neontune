"""Per-user profile, preferences, avatar, password change (SPEC §2.12, §6.7) and schema v5.

    python3 -m unittest discover -s tests -v        (from the repo root)

HTTP-level tests run the real Handler on 127.0.0.1:<ephemeral> against a temp data dir.
"""
import base64
import hashlib
import json
import os
import secrets
import shutil
import sqlite3
import sys
import tempfile
import unittest
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)

import libfixture as fx  # noqa: E402
import aes_gcm  # noqa: E402
import library  # noqa: E402
import neon_core  # noqa: E402
from test_onboarding import HttpBase, cred  # noqa: E402

PNG = library._png(2, 2, 0x40)
GIF = b"GIF89a" + b"\x01\x00\x01\x00\x00\x00\x00;"


def b64(data):
    return base64.b64encode(data).decode()


class ProfileBase(HttpBase):
    def setUp(self):
        super().setUp()
        self.add_user("boss", "boss-password", admin=True)
        self.add_user("kid", "kid-password-1")

    def as_(self, name, pw, method, path, body=None, extra=None):
        return self.jcall(method, path, body=body, q={**cred(name, pw), **(extra or {})})

    def kid(self, method, path, body=None):
        return self.as_("kid", "kid-password-1", method, path, body)

    def rest(self, name, pw, ep, **q):
        st, h, raw = self.call("GET", f"/rest/{ep}", q={**cred(name, pw), "f": "json", **q})
        return st, h, raw


class TestProfileApi(ProfileBase):
    def test_non_admin_reads_own_profile(self):
        st, doc = self.kid("GET", "/api/profile")
        self.assertEqual(st, 200)
        self.assertEqual(doc, {"username": "kid", "name": "", "email": "", "isAdmin": False,
                               "hasAvatar": False, "avatarUrl": "",
                               "prefs": {"max_bitrate": 0, "replaygain": True, "private_listening": False}})

    def test_non_admin_refused_admin_routes(self):
        for method, path, body in (("GET", "/api/settings", None), ("PUT", "/api/settings", {"scan.watch": True}),
                                   ("GET", "/api/users", None), ("PUT", "/api/users/boss", {"isAdmin": False}),
                                   ("POST", "/api/scan", {}), ("GET", "/api/browse", None)):
            st, doc = self.kid(method, path, body)
            self.assertEqual((st, doc["error"]["code"]), (403, 50), (method, path))
        # and the admin gate is unchanged for admins
        st, _ = self.as_("boss", "boss-password", "GET", "/api/users")
        self.assertEqual(st, 200)

    def test_profile_needs_credentials(self):
        st, doc = self.jcall("GET", "/api/profile")
        self.assertEqual((st, doc["error"]["code"]), (401, 10))
        st, doc = self.as_("kid", "wrong-password", "GET", "/api/profile")
        self.assertEqual((st, doc["error"]["code"]), (401, 40))

    def test_put_profile_name_email_prefs(self):
        st, doc = self.kid("PUT", "/api/profile", {"name": "  Kiddo ", "email": "kid@example.org",
                                                   "prefs": {"max_bitrate": 192, "replaygain": False},
                                                   "currentPassword": "kid-password-1"})
        self.assertEqual(st, 200, doc)
        self.assertEqual((doc["name"], doc["email"]), ("Kiddo", "kid@example.org"))
        self.assertEqual(doc["prefs"], {"max_bitrate": 192, "replaygain": False, "private_listening": False})
        # partial update keeps the rest
        st, doc = self.kid("PUT", "/api/profile", {"prefs": {"private_listening": True}})
        self.assertEqual(doc["prefs"], {"max_bitrate": 192, "replaygain": False, "private_listening": True})
        self.assertEqual(doc["name"], "Kiddo")
        st, doc = self.kid("PUT", "/api/profile", {"email": "", "currentPassword": "kid-password-1"})
        self.assertEqual((st, doc["email"]), (200, ""))
        # only the caller's own row changed
        st, boss = self.as_("boss", "boss-password", "GET", "/api/profile")
        self.assertEqual((boss["username"], boss["name"], boss["isAdmin"]), ("boss", "", True))

    def test_profile_validation(self):
        bad = [{"email": "no-at-sign"}, {"email": "a@" + "b" * 260}, {"email": 5},
               {"prefs": {"volume": 3}}, {"prefs": {"replaygain": "yes"}}, {"prefs": {"max_bitrate": True}},
               {"prefs": {"max_bitrate": -1}}, {"prefs": {"max_bitrate": "128"}}, {"prefs": []},
               {"name": 3}, {"username": "boss"}, {"isAdmin": True}, {}]
        for body in bad:
            st, doc = self.kid("PUT", "/api/profile", body)
            self.assertEqual((st, doc["error"]["code"]), (400, 0), body)
        # all or nothing: a bad pref leaves a good name unwritten
        self.kid("PUT", "/api/profile", {"name": "X", "prefs": {"bogus": 1}})
        self.assertEqual(self.kid("GET", "/api/profile")[1]["name"], "")

    def test_cannot_escalate_via_profile(self):
        self.kid("PUT", "/api/profile", {"isAdmin": True})
        self.assertFalse(self.kid("GET", "/api/profile")[1]["isAdmin"])


class TestPasswordChange(ProfileBase):
    def test_verifies_current_password(self):
        st, doc = self.kid("POST", "/api/profile/password",
                           {"currentPassword": "not-it", "newPassword": "brand-new-pass"})
        self.assertEqual((st, doc["error"]["code"]), (400, 0))
        self.assertIn("current password", doc["error"]["message"])
        self.assertTrue(self.can_login(self.app, "kid", "kid-password-1"))
        self.assertFalse(self.can_login(self.app, "kid", "brand-new-pass"))

    def test_policy(self):
        for new in ("short", "", "        ", None):
            st, doc = self.kid("POST", "/api/profile/password",
                               {"currentPassword": "kid-password-1", "newPassword": new})
            self.assertEqual(st, 400, new)
        self.assertTrue(self.can_login(self.app, "kid", "kid-password-1"))

    def test_change_rehashes_and_clears_throttle(self):
        before = self.app.db.execute('SELECT password_hash FROM "user" WHERE username="kid"').fetchone()[0]
        st, doc = self.kid("POST", "/api/profile/password",
                           {"currentPassword": "kid-password-1", "newPassword": "brand-new-pass"})
        self.assertEqual((st, doc), (200, {"ok": True}))
        after = self.app.db.execute('SELECT password_hash, password_enc FROM "user" WHERE username="kid"').fetchone()
        self.assertNotEqual(before, after[0])
        self.assertTrue(after[0].startswith("$scrypt$n=32768,r=8,p=1$"))  # one-way, default cost
        self.assertTrue(neon_core.verify_password(after[0], "brand-new-pass"))
        self.assertIsNone(after[1])
        self.assertNotIn("brand-new-pass", after[0])
        self.assertFalse(self.can_login(self.app, "kid", "kid-password-1"))
        self.assertTrue(self.can_login(self.app, "kid", "brand-new-pass"))

    def test_throttle_cleared_by_change(self):
        neon_core._fails[("10.0.0.9", "u:kid")] = [__import__("time").monotonic()] * 5
        self.assertTrue(neon_core._throttled(("10.0.0.9", "u:kid")))
        self.app.set_password("kid", "another-new-pass", "test")
        self.assertFalse(neon_core._throttled(("10.0.0.9", "u:kid")))

    def test_wrong_current_counts_as_failed_login(self):
        for _ in range(neon_core.AUTH_FAIL_LIMIT):
            self.kid("POST", "/api/profile/password", {"currentPassword": "guess", "newPassword": "brand-new-pass"})
        st, doc = self.kid("GET", "/api/profile")     # throttled now, even with the right password
        self.assertEqual((st, doc["error"]["code"]), (401, 40))


class TestAvatar(ProfileBase):
    def test_upload_fetch_delete(self):
        st, doc = self.kid("POST", "/api/profile/avatar", {"mime": "image/png", "data": b64(PNG)})
        self.assertEqual(st, 200, doc)
        sha = hashlib.sha1(PNG).hexdigest()
        self.assertTrue(doc["hasAvatar"])
        self.assertEqual(doc["avatarUrl"], f"/api/avatar/kid?v={sha[:8]}")
        st, h, raw = self.call("GET", "/api/avatar/kid", q=cred("boss", "boss-password"))
        self.assertEqual((st, h["Content-Type"], raw), (200, "image/png", PNG))
        self.assertEqual((h["ETag"], h["Cache-Control"]), (f'"{sha}"', "public, max-age=300"))
        # conditional request
        req = urllib.request.Request(self.base + "/api/avatar/kid?" + urllib.parse.urlencode(cred("kid", "kid-password-1")),
                                     headers={"If-None-Match": f'"{sha}"'})
        try:
            urllib.request.urlopen(req, timeout=5)
            self.fail("expected 304")
        except urllib.error.HTTPError as e:
            self.assertEqual(e.code, 304)
        # replace with a GIF
        st, doc = self.kid("POST", "/api/profile/avatar", {"mime": "image/gif", "data": b64(GIF)})
        st, h, raw = self.call("GET", "/api/avatar/kid", q=cred("kid", "kid-password-1"))
        self.assertEqual((h["Content-Type"], raw), ("image/gif", GIF))
        st, doc = self.kid("DELETE", "/api/profile/avatar")
        self.assertEqual((st, doc["hasAvatar"], doc["avatarUrl"]), (200, False, ""))
        st, doc = self.jcall("GET", "/api/avatar/kid", q=cred("kid", "kid-password-1"))
        self.assertEqual((st, doc["error"]["code"]), (404, 70))
        self.assertIn("has no avatar", doc["error"]["message"])
        self.assertIsNone(self.app.db.execute("SELECT 1 FROM user_avatar").fetchone())

    def test_avatar_needs_sign_in(self):
        self.kid("POST", "/api/profile/avatar", {"mime": "image/png", "data": b64(PNG)})
        st, doc = self.jcall("GET", "/api/avatar/kid")
        self.assertEqual(st, 401)

    def test_mime_rejection(self):
        for body in ({"mime": "image/svg+xml", "data": b64(b"<svg/>")},
                     {"mime": "text/html", "data": b64(b"<html>")},
                     {"mime": "image/png", "data": b64(b"<html><script>")},   # content does not match
                     {"mime": "image/jpeg", "data": b64(PNG)},
                     {"mime": "image/png", "data": "@@not base64@@"},
                     {"mime": "image/png", "data": ""},
                     {"mime": "image/png"}, ["x"]):
            st, doc = self.kid("POST", "/api/profile/avatar", body)
            self.assertEqual((st, doc["error"]["code"]), (400, 0), body)
        self.assertFalse(self.kid("GET", "/api/profile")[1]["hasAvatar"])

    def test_size_rejection(self):
        big = b"\x89PNG\r\n\x1a\n" + b"\0" * (5 * 1024 * 1024)    # 8 bytes over 5 MB
        st, doc = self.kid("POST", "/api/profile/avatar", {"mime": "image/png", "data": b64(big)})
        self.assertEqual((st, doc["error"]["code"]), (400, 0))
        self.assertIn("larger than 5 MB", doc["error"]["message"])
        huge = b"\x89PNG\r\n\x1a\n" + b"\0" * (7 * 1024 * 1024)    # body over the 8 MB cap
        st, doc = self.kid("POST", "/api/profile/avatar", {"mime": "image/png", "data": b64(huge)})
        self.assertEqual(st, 413)
        self.assertIn("larger than 5 MB", doc["error"]["message"])
        ok = b"\x89PNG\r\n\x1a\n" + b"\0" * (5 * 1024 * 1024 - 8)   # exactly 5 MB is accepted
        st, doc = self.kid("POST", "/api/profile/avatar", {"mime": "image/png", "data": b64(ok)})
        self.assertEqual(st, 200, doc)

    def test_avatar_removed_with_user(self):
        self.kid("POST", "/api/profile/avatar", {"mime": "image/png", "data": b64(PNG)})
        with self.app.db_lock, self.app.db:
            self.app.db.execute('DELETE FROM "user" WHERE username = "kid"')
        self.assertIsNone(self.app.db.execute("SELECT 1 FROM user_avatar").fetchone())


class TestSubsonicAccount(ProfileBase):
    def test_get_avatar(self):
        st, h, raw = self.rest("kid", "kid-password-1", "getAvatar")
        self.assertEqual((st, h["Content-Type"], raw, h["Cache-Control"]),
                         (200, "image/png", library.PLACEHOLDER_PNG, "no-store"))
        self.kid("POST", "/api/profile/avatar", {"mime": "image/gif", "data": b64(GIF)})
        st, h, raw = self.rest("kid", "kid-password-1", "getAvatar", username="kid")
        self.assertEqual((st, h["Content-Type"], raw), (200, "image/gif", GIF))
        st, h, raw = self.rest("boss", "boss-password", "getAvatar", username="kid")   # admin: anyone
        self.assertEqual(raw, GIF)
        st, h, raw = self.rest("kid", "kid-password-1", "getAvatar", username="boss")
        self.assertEqual(json.loads(raw)["subsonic-response"]["error"]["code"], 50)
        st, h, raw = self.rest("boss", "boss-password", "getAvatar", username="nobody")
        self.assertEqual(json.loads(raw)["subsonic-response"]["error"]["code"], 70)

    def test_change_password_rules(self):
        def cp(who, pw, **q):
            st, h, raw = self.rest(who, pw, "changePassword", **q)
            self.assertEqual(st, 200)
            return json.loads(raw)["subsonic-response"]
        self.assertNotIn("changePassword", neon_core.TIER_C)
        r = cp("kid", "kid-password-1", username="boss", password="hijacked-pass")
        self.assertEqual(r["error"]["code"], 50)
        self.assertTrue(self.can_login(self.app, "boss", "boss-password"))
        r = cp("kid", "kid-password-1", username="kid", password="short")
        self.assertEqual(r["error"]["code"], 0)
        r = cp("kid", "kid-password-1", username="kid",
               password="enc:" + "kid-new-password".encode().hex())
        self.assertEqual(r["status"], "ok")
        self.assertTrue(self.can_login(self.app, "kid", "kid-new-password"))
        neon_core._fails[("1.2.3.4", "u:kid")] = [__import__("time").monotonic()] * 5
        r = cp("boss", "boss-password", username="kid", password="set-by-admin")
        self.assertEqual(r["status"], "ok")
        self.assertNotIn(("1.2.3.4", "u:kid"), neon_core._fails)
        self.assertTrue(self.can_login(self.app, "kid", "set-by-admin"))
        r = cp("boss", "boss-password", username="ghost", password="whatever-long")
        self.assertEqual(r["error"]["code"], 70)
        r = cp("boss", "boss-password", password="whatever-long")
        self.assertEqual(r["error"]["code"], 10)


class TestPrivateListening(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="nc-prof-")
        lib, data = os.path.join(self.tmp, "music"), os.path.join(self.tmp, "data")
        os.makedirs(lib)
        os.makedirs(data)
        os.environ.pop("NEON_CORE_PASSWORD_KEY", None)
        neon_core._fails.clear()
        self.app = neon_core.App(lib, data, 0)
        fx.build(self.app, lib)
        self.dad = self.row(fx.USER)
        self.kid = self.row(fx.OTHER)

    def tearDown(self):
        self.app.db.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def row(self, name):
        return self.app.db.execute('SELECT * FROM "user" WHERE username = ?', (name,)).fetchone()

    def call(self, ep, user, **p):
        return getattr(self.app, "ep_" + ep)(library.Params(p.items()), user)

    def users_playing(self, viewer):
        return sorted(e["username"] for e in self.call("getNowPlaying", viewer)["nowPlaying"].get("entry", []))

    def test_private_user_hidden_from_others_only(self):
        self.call("scrobble", self.dad, id=fx.tid("t_ct"), submission="false", c="a")
        self.call("scrobble", self.kid, id=fx.tid("t_help"), submission="false", c="b")
        self.assertEqual(self.users_playing(self.dad), ["dad", "kid"])
        self.app.put_profile(self.kid, {"prefs": {"private_listening": True}})
        self.assertEqual(self.users_playing(self.dad), ["dad"])          # hidden from dad
        self.assertEqual(self.users_playing(self.kid), ["dad", "kid"])   # kid still sees themself
        self.app.put_profile(self.kid, {"prefs": {"private_listening": False}})
        self.assertEqual(self.users_playing(self.dad), ["dad", "kid"])


V4_MARKERS = ("avatar_sha1", "prefs_json", "user_avatar")


def _drop_block(s, marker):
    start = s.index(marker)
    end = s.index(");", start) + 2
    return s[:start] + s[end:]


def v4_schema():
    """The schema as it was at v4: SCHEMA minus the v5 (profile) and v6 (hash, session) additions."""
    start = neon_core.SCHEMA.index('CREATE TABLE IF NOT EXISTS "user" (')
    end = neon_core.SCHEMA.index("password_hash TEXT);", start) + len("password_hash TEXT);")
    s = (neon_core.SCHEMA[:start] + 'CREATE TABLE IF NOT EXISTS "user" (\n'
         "  id INTEGER PRIMARY KEY, username TEXT NOT NULL UNIQUE, name TEXT NOT NULL DEFAULT '',\n"
         "  password_enc TEXT, email TEXT NOT NULL DEFAULT '', is_admin INTEGER NOT NULL DEFAULT 0,\n"
         "  nd_user_id TEXT UNIQUE, created INTEGER NOT NULL);" + neon_core.SCHEMA[end:])
    s = _drop_block(s, "CREATE TABLE IF NOT EXISTS user_avatar")
    s = _drop_block(s, "CREATE TABLE IF NOT EXISTS session")
    s = "\n".join(ln for ln in s.split("\n") if "ON session(" not in ln and not ln.startswith("-- v6"))
    assert not any(m in s for m in V4_MARKERS + ("password_hash", "session"))
    return s


class TestSchemaV5Upgrade(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="nc-v4-")
        self.lib, self.data = os.path.join(self.tmp, "music"), os.path.join(self.tmp, "data")
        os.makedirs(self.lib)
        os.makedirs(self.data)
        self.key = secrets.token_hex(16)
        os.environ["NEON_CORE_PASSWORD_KEY"] = self.key

    def tearDown(self):
        os.environ.pop("NEON_CORE_PASSWORD_KEY", None)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def make_v4(self):
        path = os.path.join(self.data, "neon-core.db")
        pk = neon_core.PasswordKey(self.key, "test")
        seal = lambda pw: aes_gcm.encrypt_password(pk.key, pw)   # noqa: E731  the pre-v6 storage
        c = sqlite3.connect(path)
        c.executescript(v4_schema())
        c.execute("INSERT INTO meta(k, v) VALUES ('schema_version', '4')")
        c.execute("INSERT INTO meta(k, v) VALUES ('password_key_check', ?)", (pk.check,))
        c.execute("INSERT INTO meta(k, v) VALUES ('onboarding_done', '1')")
        for i, (name, admin) in enumerate((("alice", 1), ("bob", 0))):
            c.execute('INSERT INTO "user"(username, name, password_enc, email, is_admin, nd_user_id, created) '
                      'VALUES (?, ?, ?, ?, ?, ?, ?)', (name, name.title(), seal(name + "-password"),
                                                       f"{name}@x.org", admin, f"nd-{i}", 1000 + i))
        c.commit()
        cols = [r[1] for r in c.execute('PRAGMA table_info("user")')]
        c.close()
        self.assertFalse(set(cols) & {"avatar_sha1", "prefs_json"})
        return path

    def test_v4_db_upgrades_in_place_and_keeps_users(self):
        self.make_v4()
        app = neon_core.App(self.lib, self.data, 0)
        try:
            self.assertEqual(app.meta("schema_version"), str(neon_core.SCHEMA_VERSION))
            cols = {r[1] for r in app.db.execute('PRAGMA table_info("user")')}
            self.assertTrue({"avatar_sha1", "prefs_json"} <= cols)
            self.assertIsNotNone(app.db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='user_avatar'").fetchone())
            users = [tuple(r) for r in app.db.execute(
                'SELECT username, name, email, is_admin, nd_user_id, prefs_json, avatar_sha1 FROM "user" ORDER BY id')]
            self.assertEqual(users, [("alice", "Alice", "alice@x.org", 1, "nd-0", "{}", None),
                                     ("bob", "Bob", "bob@x.org", 0, "nd-1", "{}", None)])
            app.authenticate(cred("bob", "bob-password"), "127.0.0.1")     # passwords migrated to hashes
            bob = app.db.execute('SELECT * FROM "user" WHERE username = "bob"').fetchone()
            doc = app.put_profile(bob, {"prefs": {"max_bitrate": 320}})
            self.assertEqual(doc["prefs"]["max_bitrate"], 320)
            app.set_avatar(bob, {"mime": "image/png", "data": b64(PNG)})
            self.assertEqual(app.avatar("bob")[2], PNG)
        finally:
            app.db.close()
        # idempotent: re-opening the upgraded DB changes nothing
        app = neon_core.App(self.lib, self.data, 0)
        try:
            self.assertEqual(app.meta("schema_version"), str(neon_core.SCHEMA_VERSION))
            self.assertEqual(app.profile_doc("bob")["prefs"]["max_bitrate"], 320)
            self.assertTrue(app.profile_doc("bob")["hasAvatar"])
        finally:
            app.db.close()


class TestPrefsParsing(unittest.TestCase):
    def test_defaults_and_bad_stored_values(self):
        self.assertEqual(neon_core.parse_prefs("{}"), neon_core.prefs_defaults())
        self.assertEqual(neon_core.parse_prefs("not json"), neon_core.prefs_defaults())
        self.assertEqual(neon_core.parse_prefs('{"replaygain": "x", "junk": 1, "max_bitrate": 128}'),
                         {"max_bitrate": 128, "replaygain": True, "private_listening": False})


if __name__ == "__main__":
    unittest.main()
