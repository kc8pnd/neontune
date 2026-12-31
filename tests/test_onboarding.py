"""Onboarding, password reset, directory browser and folder watcher (SPEC §3.2, §6.8, §6.9).

    python3 -m unittest discover -s tests -v        (from the repo root)

HTTP-level tests run the real Handler on 127.0.0.1:<ephemeral> against a temp data dir.
No ffmpeg or audio is needed: no scan is started (or the scanner is a stub).
"""
import functools
import hashlib
import io
import json
import logging
import os
import re
import secrets
import shutil
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from contextlib import redirect_stdout
from http.server import ThreadingHTTPServer
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

import neon_core  # noqa: E402
import scanner  # noqa: E402

logging.getLogger().addHandler(logging.NullHandler())   # keep warnings off the test output

BLOCK_RE = re.compile(
    r"^={64}\n  PASSWORD RESET — user: (?P<user>.+)\n  New password:  (?P<pw>\S+)\n"
    r"  Shown ONCE\. Change it after signing in\.\n={64}\n\Z")


def cred(username, password):
    """Subsonic plaintext auth (p=). Token auth (t/s) is refused with error 41 (SPEC §6.4)."""
    return {"u": username, "p": password, "v": "1.16.1", "c": "test"}


def token_cred(username, password):
    s = secrets.token_hex(8)
    return {"u": username, "t": hashlib.md5((password + s).encode()).hexdigest(), "s": s,
            "v": "1.16.1", "c": "test"}


@functools.lru_cache(maxsize=None)
def fast_hash(password):
    """A real scrypt hash at a low cost (n=2^10) for fixtures: the stored string carries its
    parameters, so it verifies exactly like a default-cost one, just faster."""
    return neon_core.hash_password(password, n=1024)


class AppBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="nc-onb-")
        self.lib = os.path.join(self.tmp, "music")
        self.data = os.path.join(self.tmp, "data")
        os.makedirs(self.lib)
        os.makedirs(self.data)
        os.environ.pop("NEON_CORE_PASSWORD_KEY", None)
        os.environ.pop("NEONCORE_PASSWORD", None)
        neon_core._fails.clear()
        self.app = neon_core.App(self.lib, self.data, 0)

    def tearDown(self):
        try:
            self.app.db.close()
        except Exception:
            pass
        shutil.rmtree(self.tmp, ignore_errors=True)

    def add_user(self, name, password, admin=False):
        with self.app.db_lock, self.app.db:
            self.app.db.execute('INSERT INTO "user"(username, password_hash, is_admin, created) '
                                'VALUES (?, ?, ?, 0)', (name, fast_hash(password), int(admin)))

    def can_login(self, app, name, password):
        try:
            app.authenticate(cred(name, password), "127.0.0.1")
            return True
        except neon_core.ApiError:
            return False


class HttpBase(AppBase):
    def setUp(self):
        super().setUp()
        handler = type("H", (neon_core.Handler,), {"app": self.app})
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.base = f"http://127.0.0.1:{self.srv.server_address[1]}"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        super().tearDown()

    def call(self, method, path, body=None, q=None):
        url = self.base + path + ("?" + urllib.parse.urlencode(q) if q else "")
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, method=method,
                                     headers={"Content-Type": "application/json"} if data else {})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                raw = r.read()
                return r.status, r.headers, raw
        except urllib.error.HTTPError as e:
            return e.code, e.headers, e.read()

    def jcall(self, *a, **kw):
        st, _, raw = self.call(*a, **kw)
        return st, json.loads(raw)


# ---------------------------------------------------------------------------
class TestOnboarding(HttpBase):
    def test_succeeds_on_empty_table_then_refused(self):
        st, s = self.jcall("GET", "/api/state")
        self.assertEqual(st, 200)
        self.assertTrue(s["needsOnboarding"])
        st, r = self.jcall("POST", "/api/onboarding",
                           {"username": "admin", "password": "correct horse", "passwordConfirm": "correct horse"})
        self.assertEqual((st, r["ok"], r["username"]), (200, True, "admin"))
        row = self.app.db.execute('SELECT is_admin FROM "user" WHERE username = ?', ("admin",)).fetchone()
        self.assertEqual(row[0], 1)
        self.assertTrue(self.can_login(self.app, "admin", "correct horse"))
        # refused once any user exists
        st, r = self.jcall("POST", "/api/onboarding", {"username": "evil", "password": "whatever123"})
        self.assertEqual((st, r["error"]["code"]), (403, 50))
        self.assertEqual(self.app.user_count(), 1)
        self.assertFalse(self.jcall("GET", "/api/state")[1]["needsOnboarding"])

    def test_refused_when_a_migrated_user_exists(self):
        self.add_user("Dad", "pw-from-navidrome", admin=True)
        st, r = self.jcall("POST", "/api/onboarding", {"username": "x", "password": "longenough"})
        self.assertEqual((st, r["error"]["code"]), (403, 50))

    def test_flag_keeps_it_closed_even_if_users_vanish(self):
        self.app.onboard({"username": "admin", "password": "longenough"})
        with self.app.db_lock, self.app.db:
            self.app.db.execute('DELETE FROM "user"')
        with self.assertRaises(neon_core.ApiError) as cm:
            self.app.onboard({"username": "again", "password": "longenough"})
        self.assertEqual(cm.exception.code, 50)

    def test_concurrent_onboarding_creates_exactly_one_admin(self):
        results, barrier = [], threading.Barrier(8)

        def go(i):
            barrier.wait()
            results.append(self.jcall("POST", "/api/onboarding", {"username": f"u{i}", "password": "longenough"})[0])
        ts = [threading.Thread(target=go, args=(i,)) for i in range(8)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        self.assertEqual(sorted(results), [200] + [403] * 7)
        self.assertEqual(self.app.user_count(), 1)

    def test_validation(self):
        for body, frag in (({"username": " ", "password": "longenough"}, "username"),
                           ({"username": "a", "password": "        "}, "blank"),
                           ({"username": "a", "password": "short"}, "at least 8"),
                           ({"username": "a", "password": "longenough", "passwordConfirm": "other"}, "match"),
                           ({"username": "a\x01", "password": "longenough"}, "printable")):
            st, r = self.jcall("POST", "/api/onboarding", body)
            self.assertEqual(st, 400, body)
            self.assertIn(frag, r["error"]["message"])
        self.assertEqual(self.app.user_count(), 0)

    def test_root_serves_the_ui_page(self):
        st, h, raw = self.call("GET", "/")
        self.assertEqual(st, 200)
        self.assertIn("text/html", h["Content-Type"])
        self.assertIn(b"Create the admin account", raw)
        self.assertIn(b"/api/state", raw)


# ---------------------------------------------------------------------------
class TestPasswordReset(HttpBase):
    def setUp(self):
        super().setUp()
        self.app.onboard({"username": "admin", "password": "original-pw"})
        self.add_user("Brady", "brady-pw")

    def run_cli(self, username):
        out = io.StringIO()
        rc = neon_core.cli_reset_password(self.data, self.lib, username, stream=out)
        return rc, out.getvalue()

    def test_cli_sets_a_password_that_authenticates(self):
        rc, text = self.run_cli("admin")
        self.assertEqual(rc, 0)
        m = BLOCK_RE.match(text)
        self.assertIsNotNone(m, text)
        self.assertEqual(m["user"], "admin")
        pw = m["pw"]
        self.assertGreaterEqual(len(pw), 16)
        # a fresh process (new App, new key load) accepts the printed password, not the old one
        app2 = neon_core.App(self.lib, self.data, 0)
        try:
            self.assertTrue(self.can_login(app2, "admin", pw))
            self.assertFalse(self.can_login(app2, "admin", "original-pw"))
        finally:
            app2.db.close()
        # never stored in plaintext
        for f in os.listdir(self.data):
            with open(os.path.join(self.data, f), "rb") as fh:
                self.assertNotIn(pw.encode(), fh.read(), f)

    def test_cli_without_username_resets_first_admin(self):
        rc, text = self.run_cli(None)
        self.assertEqual((rc, BLOCK_RE.match(text)["user"]), (0, "admin"))

    def test_cli_unknown_user_fails_cleanly(self):
        err = io.StringIO()
        with mock.patch.object(sys, "stderr", err):
            rc, text = self.run_cli("nobody")
        self.assertEqual((rc, text), (1, ""))
        self.assertIn("nobody", err.getvalue())
        self.assertTrue(self.can_login(self.app, "admin", "original-pw"))   # nothing changed
        self.assertTrue(self.can_login(self.app, "Brady", "brady-pw"))

    def test_main_flag_prints_block_to_stdout(self):
        env = {"NEON_CORE_DATA": self.data, "NEON_CORE_MUSIC": self.lib}
        out = io.StringIO()
        with mock.patch.dict(os.environ, env), redirect_stdout(out), \
                mock.patch.object(neon_core.os, "getpid", return_value=1), \
                mock.patch.object(neon_core.logging, "basicConfig"):   # no /proc/1 echo in tests
            rc = neon_core.main(["--reset-password", "Brady"])
        self.assertEqual(rc, 0)
        m = BLOCK_RE.match(out.getvalue())
        self.assertEqual(m["user"], "Brady")
        self.assertTrue(self.can_login(self.app, "Brady", m["pw"]))

    def test_reset_clears_the_failed_login_throttle(self):
        for _ in range(6):
            self.can_login(self.app, "admin", "wrong")
        rc, text = self.run_cli("admin")
        self.assertTrue(self.can_login(self.app, "admin", BLOCK_RE.match(text)["pw"]))

    def test_http_reset_endpoint_is_no_longer_routed(self):
        """Reset is console-only (SPEC §6.9): the old path is an unknown endpoint and resets nothing."""
        def pw_enc():
            return dict(self.app.db.execute('SELECT username, password_hash FROM "user"').fetchall())
        before = pw_enc()
        out = io.StringIO()
        with redirect_stdout(out):
            for q in (cred("admin", "original-pw"), cred("Brady", "brady-pw"), None):
                got = self.jcall("POST", "/api/users/admin/reset-password", q=q)
                unknown = self.jcall("POST", "/api/no-such-endpoint", q=q)
                self.assertEqual(got, unknown, q)       # same answer as any unknown path
            self.assertEqual(self.jcall("POST", "/api/users/admin/reset-password",
                                        q=cred("admin", "original-pw")),
                             (404, {"error": {"code": 70, "message": "no such API endpoint"}}))
        self.assertEqual(out.getvalue(), "")             # no block printed
        self.assertEqual(pw_enc(), before)               # nothing changed
        self.assertTrue(self.can_login(self.app, "admin", "original-pw"))
        self.assertFalse(hasattr(self.app, "reset_user_password"))

    def test_generated_passwords(self):
        seen = set()
        for _ in range(200):
            pw = neon_core.generate_password()
            self.assertGreaterEqual(len(pw), 16)
            for cls in neon_core._PW_CLASSES:
                self.assertTrue(any(c in cls for c in pw), pw)
            seen.add(pw)
        self.assertEqual(len(seen), 200)

    def test_request_log_redacts_credentials(self):
        line = '"GET /rest/ping?u=admin&p=hunter2&t=abc&s=def&apiKey=k HTTP/1.1" 200 -'
        red = neon_core._redact(line)
        for secret in ("hunter2", "=abc", "=def", "=k "):
            self.assertNotIn(secret, red)
        self.assertIn("u=admin", red)


# ---------------------------------------------------------------------------
RESET_CMD = "docker exec neon-core python3 /app/neon_core.py --reset-password"


class TestResetDirections(HttpBase):
    """The sign-in page's "Forgot the admin password?" directions must not silently disappear,
    and must match CUTOVER.md §6 word for word."""

    def directions(self):
        st, _, raw = self.call("GET", "/")
        self.assertEqual(st, 200)
        html = raw.decode()
        m = re.search(r"<!-- reset-directions:start.*?-->(.*?)<!-- reset-directions:end -->", html, re.S)
        self.assertIsNotNone(m, "reset directions block missing from the page")
        return m.group(1)

    def test_login_page_contains_the_verified_commands(self):
        block = self.directions()
        self.assertIn("<summary>Forgot the admin password?</summary>", block)
        self.assertNotIn("<details open", block)                       # collapsed by default
        self.assertIn(f"<pre>{RESET_CMD} admin</pre>", block)
        self.assertIn(f"<pre>{RESET_CMD}</pre>", block)
        self.assertIn("<pre>docker logs --tail 20 neon-core</pre>", block)
        self.assertIn("only way to reset a password", block)
        self.assertIn("access to the Docker host", block)
        self.assertIn("The web UI cannot reset a password without an emailed code.", block)
        self.assertIn('use "Forgot password?" above', block)        # the emailed-code path (SPEC §6.9a)
        # it sits inside the sign-in view
        html = self.call("GET", "/")[2].decode()
        login = html[html.index('<section id="vLogin"'):html.index("</section>", html.index('<section id="vLogin"'))]
        self.assertIn("reset-directions:start", login)

    def test_page_and_runbook_agree_word_for_word(self):
        lines = [re.sub(r"<[^>]+>", "", ln).strip() for ln in self.directions().splitlines()]
        lines = [ln for ln in lines if ln and ln != "Forgot the admin password?"]
        self.assertGreaterEqual(len(lines), 7)
        with open(os.path.join(os.path.dirname(HERE), "CUTOVER.md"), encoding="utf-8") as f:
            runbook = f.read()
        sec = runbook[runbook.index("## 6. Locked out"):]
        quoted = [ln[1:].strip() for ln in sec.splitlines() if ln.startswith(">")]
        quoted = [ln for ln in quoted if ln and ln != "```"]
        self.assertEqual(lines, quoted)

    def test_no_reset_button_left_in_the_page(self):
        html = self.call("GET", "/")[2].decode()
        self.assertNotIn("RESET PASSWORD", html)
        self.assertNotIn("/reset-password", html)
        self.assertIn("function resetCommand", html)


# ---------------------------------------------------------------------------
class TestBrowse(HttpBase):
    def setUp(self):
        super().setUp()
        self.root = os.path.join(self.tmp, "root")
        self.music = os.path.join(self.root, "music")
        os.makedirs(os.path.join(self.music, "Sub"))
        os.makedirs(os.path.join(self.root, "empty"))
        self.outside = os.path.join(self.tmp, "outside")
        os.makedirs(self.outside)
        for n in ("a.mp3", "b.FLAC", "c.Opus", "d.m4a", "e.ogg", "f.wav", "g.aac", "h.WMA",
                  "notes.txt", "cover.jpg", "x.mp3.part", ".hidden.mp3", "playlist.m3u"):
            with open(os.path.join(self.music, n), "wb") as f:
                f.write(b"SECRET-CONTENT-" + n.encode())
        os.makedirs(os.path.join(self.music, "folder.mp3"))   # a directory named like audio
        os.symlink(self.outside, os.path.join(self.root, "escape"))
        os.symlink(self.music, os.path.join(self.root, "music-link"))
        with self.app.db_lock, self.app.db:
            self.app.db.execute("UPDATE settings SET v = ? WHERE k = 'library.browse_root'",
                                (json.dumps(self.root),))

    def test_counter_counts_audio_extensions_only(self):
        self.assertEqual(scanner.count_audio(self.music), 8)
        self.assertEqual(scanner.count_audio(os.path.join(self.music, "Sub")), 0)
        self.assertIsNone(scanner.count_audio(os.path.join(self.tmp, "nope")))
        for n, want in (("x.MP3", True), ("x.opus", True), ("x.txt", False), ("x.mp3.part", False),
                        (".x.mp3", False), ("x.m4b", False), ("mp3", False)):
            self.assertEqual(scanner.is_audio_name(n), want, n)

    def test_lists_subdirectories_with_counts(self):
        d = scanner.browse(self.root, "")
        names = {e["name"]: e for e in d["directories"]}
        self.assertEqual(set(names), {"empty", "music", "music-link"})   # "escape" leaves the root
        self.assertEqual(names["music"]["audioCount"], 8)
        self.assertTrue(names["music-link"]["symlink"])
        self.assertIsNone(d["parent"])
        d = scanner.browse(self.root, self.music)
        self.assertEqual(d["total"], 8)
        self.assertEqual([e["name"] for e in d["directories"]], ["folder.mp3", "Sub"])
        self.assertEqual(d["parent"], os.path.realpath(self.root))
        self.assertIn("/music", d["hint"])

    def test_never_returns_file_names_or_contents(self):
        raw = json.dumps(scanner.browse(self.root, self.music))
        self.assertNotIn("SECRET-CONTENT", raw)
        for n in ("a.mp3", "notes.txt", "cover.jpg"):
            self.assertNotIn(n, raw)

    def test_rejects_escapes(self):
        cases = {"dotdot": (self.music + "/../..", 400), "dotdot-inside": (self.music + "/../music", 400),
                 "outside-abs": ("/etc", 403), "outside-tmp": (self.outside, 403),
                 "nul": (self.music + "\x00x", 400), "backslash": (self.music + "\\..\\..", 400),
                 "relative": ("music", 400), "symlink-out": (os.path.join(self.root, "escape"), 403),
                 "missing": (os.path.join(self.root, "nope"), 404)}
        for label, (path, http) in cases.items():
            with self.assertRaises(scanner.BrowseError, msg=label) as cm:
                scanner.browse(self.root, path)
            self.assertEqual(cm.exception.http, http, label)

    def test_truncates_long_listings(self):
        for i in range(7):
            os.makedirs(os.path.join(self.root, "empty", f"d{i}"))
        with mock.patch.object(scanner, "BROWSE_CAP", 5):
            d = scanner.browse(self.root, os.path.join(self.root, "empty"))
        self.assertEqual((len(d["directories"]), d["directoryCount"], d["truncated"]), (5, 7, True))

    def test_http_access_rules(self):
        q = {"path": self.music}
        st, d = self.jcall("GET", "/api/browse", q=q)                # no users yet: open
        self.assertEqual((st, d["total"]), (200, 8))
        st, d = self.jcall("GET", "/api/browse", q={"path": "/etc"})
        self.assertEqual((st, d["error"]["code"]), (403, 50))
        st, d = self.jcall("GET", "/api/browse", q={"path": self.music + "/.."})
        self.assertEqual(st, 400)
        self.app.onboard({"username": "admin", "password": "longenough"})
        self.add_user("Liam", "liam-pass")
        st, d = self.jcall("GET", "/api/browse", q=q)                # users exist: creds needed
        self.assertEqual((st, d["error"]["code"]), (401, 10))
        st, d = self.jcall("GET", "/api/browse", q={**q, **cred("Liam", "liam-pass")})
        self.assertEqual((st, d["error"]["code"]), (403, 50))
        st, d = self.jcall("GET", "/api/browse", q={**q, **cred("admin", "longenough")})
        self.assertEqual((st, d["total"]), (200, 8))

    def test_browse_root_setting_validated(self):
        with self.assertRaises(ValueError):
            neon_core.validate_setting("library.browse_root", "relative/path")
        with self.assertRaises(ValueError):
            neon_core.validate_setting("library.browse_root", os.path.join(self.tmp, "missing"))
        self.assertEqual(neon_core.validate_setting("library.browse_root", self.root + "/"), self.root)


# ---------------------------------------------------------------------------
class FakeScanner:
    def __init__(self):
        self.is_busy = False
        self.requests = []

    def busy(self):
        return self.is_busy

    def request(self, full=False, reason=""):
        self.requests.append((full, reason))


class TestWatcher(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="nc-watch-")
        self.lib = os.path.join(self.tmp, "music")
        os.makedirs(os.path.join(self.lib, "A"))
        with open(os.path.join(self.lib, "A", "one.mp3"), "wb") as f:
            f.write(b"x")
        self.cfg = {"scan.watch": True, "library.paths": [self.lib]}
        self.sc = FakeScanner()
        self.w = scanner.DirWatcher(None, self.sc, settings=lambda: self.cfg)
        self.t = 1_000_000_000

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def bump(self, d):
        """Change a directory's mtime deterministically (filesystem timestamp granularity)."""
        self.t += 10
        os.utime(d, (self.t, self.t))

    def test_detects_directory_change_and_requests_quick_scan(self):
        self.assertEqual(self.w.tick(), "baseline")
        self.assertEqual(self.w.tick(), "unchanged")
        with open(os.path.join(self.lib, "A", "two.mp3"), "wb") as f:
            f.write(b"y")
        self.bump(os.path.join(self.lib, "A"))
        self.assertEqual(self.w.tick(), "requested")
        self.assertEqual(self.sc.requests, [(False, "watch")])
        self.assertEqual(self.w.tick(), "unchanged")
        os.makedirs(os.path.join(self.lib, "B"))                  # a new folder is a new key
        self.assertEqual(self.w.tick(), "requested")
        self.assertEqual(len(self.sc.requests), 2)

    def test_does_not_fire_during_a_scan_then_fires_once(self):
        self.w.tick()
        self.sc.is_busy = True
        self.bump(os.path.join(self.lib, "A"))
        self.assertEqual(self.w.tick(), "deferred")
        self.assertEqual(self.w.tick(), "deferred")
        self.assertEqual(self.sc.requests, [])
        self.sc.is_busy = False
        self.assertEqual(self.w.tick(), "requested")
        self.assertEqual(self.w.tick(), "unchanged")
        self.assertEqual(self.sc.requests, [(False, "watch")])

    def test_off_by_default_and_when_disabled(self):
        self.assertFalse(neon_core.SETTINGS_SCHEMA["scan.watch"]["default"])
        self.cfg["scan.watch"] = False
        self.bump(os.path.join(self.lib, "A"))
        self.assertEqual(self.w.tick(), "off")
        self.assertEqual(self.sc.requests, [])

    def test_in_place_tag_edit_is_not_detected(self):
        """Documented limitation: rewriting an existing file leaves its directory mtime alone."""
        self.w.tick()
        d = os.path.join(self.lib, "A")
        before = os.stat(d).st_mtime_ns
        with open(os.path.join(d, "one.mp3"), "r+b") as f:
            f.write(b"z")
        self.assertEqual(os.stat(d).st_mtime_ns, before)
        self.assertEqual(self.w.tick(), "unchanged")

    def test_root_change_rebaselines_without_firing(self):
        self.w.tick()
        other = os.path.join(self.tmp, "other")
        os.makedirs(other)
        self.cfg["library.paths"] = [other]
        self.assertEqual(self.w.tick(), "baseline")
        self.assertEqual(self.sc.requests, [])

    def test_dot_folders_ignored(self):
        self.w.tick()
        os.makedirs(os.path.join(self.lib, ".cache"))
        self.bump(self.lib)       # the root's own mtime changed: that IS a change
        self.assertEqual(self.w.tick(), "requested")
        self.bump(os.path.join(self.lib, ".cache"))
        self.assertEqual(self.w.tick(), "unchanged")


if __name__ == "__main__":
    unittest.main()
