"""tools/flatten_incoming.py: pure logic only (config parsing, the tag-key dedupe decision, the
source-dir rule, file naming). No filesystem pipeline, no network.

    python3 -m unittest discover -s tests -v        (from the repo root)
"""
import logging
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "tools"))

import flatten_incoming as fi  # noqa: E402

logging.getLogger("flatten_incoming").addHandler(logging.NullHandler())
logging.getLogger("flatten_incoming").propagate = False


class TestDefaults(unittest.TestCase):
    def test_default_paths(self):
        self.assertEqual(fi.DEFAULT_SOURCE_DIRS.split(":"),
                         ["/mnt/music/incoming/incoming", "/mnt/music/media/incoming"])
        if "FLATTEN_STAGING_DIR" not in os.environ:
            self.assertEqual(fi.STAGING_DIR, "/mnt/music/staging")
        if "FLATTEN_CONFIG" not in os.environ:
            self.assertEqual(fi.CONFIG_FILE, "/etc/neontune/flatten-incoming.env")

    def test_no_credentials_in_module(self):
        with open(fi.__file__, encoding="utf-8") as f:
            src = f.read()
        self.assertNotIn("NAVIDROME_PASS", src)
        self.assertNotIn("NAVIDROME_USER", src)


class TestParseConfig(unittest.TestCase):
    def test_pairs_comments_quotes(self):
        text = ("# comment\n\nNEON_CORE_USER=admin\n  NEON_CORE_PASSWORD = 'p=w#x'  \n"
                'NEON_CORE_URL="http://h:4533"\nnot a pair\n=novalue\n')
        self.assertEqual(fi.parse_config(text), {"NEON_CORE_USER": "admin",
                                                 "NEON_CORE_PASSWORD": "p=w#x",
                                                 "NEON_CORE_URL": "http://h:4533"})

    def test_empty_value(self):
        self.assertEqual(fi.parse_config("NEON_CORE_USER=\n"), {"NEON_CORE_USER": ""})

    def test_mode_is_private(self):
        self.assertTrue(fi.mode_is_private(0o100600))
        self.assertTrue(fi.mode_is_private(0o100400))
        self.assertFalse(fi.mode_is_private(0o100640))
        self.assertFalse(fi.mode_is_private(0o100604))
        self.assertFalse(fi.mode_is_private(0o100644))


class TestDecide(unittest.TestCase):
    def test_new(self):
        self.assertEqual(fi.decide(500, None, None), "stage")

    def test_library_same_or_larger_drops(self):
        self.assertEqual(fi.decide(500, 500, None), "drop")
        self.assertEqual(fi.decide(500, 900, 100), "drop")

    def test_library_smaller_still_staged_never_replaced(self):
        self.assertEqual(fi.decide(500, 100, None), "stage")

    def test_staged(self):
        self.assertEqual(fi.decide(500, None, 500), "drop-staged")
        self.assertEqual(fi.decide(500, None, 100), "replace-staged")
        self.assertEqual(fi.decide(500, 100, 900), "drop-staged")


class TestSourceDirs(unittest.TestCase):
    def test_incoming_only(self):
        got = fi.valid_source_dirs(["/mnt/music/incoming/incoming", "/mnt/music/media/incoming/",
                                    "/mnt/music/media", "/mnt/music/media/Some Album",
                                    "/mnt/music/staging", "/mnt/music/media/incoming"],
                                   "/mnt/music/staging", "/mnt/music/media")
        self.assertEqual(got, ["/mnt/music/incoming/incoming", "/mnt/music/media/incoming"])


class TestSafeName(unittest.TestCase):
    def test_naming_unchanged(self):
        self.assertEqual(fi.safe_name("AC/DC", "Back:In  Black", ".mp3"), "AC-DC - Back-In Black.mp3")


class TestSessionHelpers(unittest.TestCase):
    def test_session_token(self):
        self.assertEqual(fi.session_token(["other=1; Path=/",
                                           "neon_session=abc-_XYZ; HttpOnly; SameSite=Strict"]),
                         "abc-_XYZ")
        self.assertIsNone(fi.session_token(["neon_session=; Max-Age=0"]))
        self.assertIsNone(fi.session_token([]))
        self.assertIsNone(fi.session_token(None))

    def test_envelope_error(self):
        self.assertIsNone(fi.envelope_error({"subsonic-response": {"status": "ok"}}))
        self.assertEqual(fi.envelope_error({"subsonic-response": {
            "status": "failed", "error": {"code": 50, "message": "User not authorized"}}}),
            "error 50: User not authorized")
        self.assertEqual(fi.envelope_error({}), "not a subsonic-response")
        self.assertEqual(fi.envelope_error([]), "not a subsonic-response")

    def test_no_credentials_no_call(self):
        self.assertFalse(fi.trigger_scan({}))
        self.assertFalse(fi.trigger_scan({"NEON_CORE_USER": "admin"}))


# The trigger against the real Neon-Core HTTP handler (tests/test_auth.py's in-process server):
# this is the Core's own auth code, not a stand-in.
sys.path.insert(0, HERE)
from test_auth import SessionBase  # noqa: E402


class TestTriggerAgainstCore(SessionBase):
    def conf(self, user, pw):
        return {"NEON_CORE_URL": self.base, "NEON_CORE_USER": user, "NEON_CORE_PASSWORD": pw}

    def sessions(self):
        return self.app.db.execute("SELECT count(*) FROM session").fetchone()[0]

    def test_admin_starts_scan_and_signs_out(self):
        self.assertTrue(fi.trigger_scan(self.conf("dad", "dad-password")))
        self.assertEqual(self.sessions(), 0)      # /api/logout ended the session

    def test_non_admin_refused(self):
        self.assertFalse(fi.trigger_scan(self.conf("kid", "kid-password-1")))
        self.assertEqual(self.sessions(), 0)

    def test_wrong_password(self):
        self.assertFalse(fi.trigger_scan(self.conf("dad", "nope")))
        self.assertEqual(self.sessions(), 0)


if __name__ == "__main__":
    unittest.main()
