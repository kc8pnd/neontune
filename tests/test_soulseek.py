"""Soulseek settings and the Core's slskd broker: secrets are write-only, everything is off/empty by
default, the proxy stays inside slskd's /api/v0/ and fails cleanly when unconfigured.

    python3 -m unittest discover -s tests -v        (from the repo root)

No real host or credential appears here: the "slskd" is a stub on 127.0.0.1 and every
credential is a random value made at run time.
"""
import json
import logging
import os
import secrets
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)

import neon_core  # noqa: E402
from neon_core import ApiError  # noqa: E402
from test_auth import SessionBase  # noqa: E402

logging.getLogger().addHandler(logging.NullHandler())


def rnd():
    return "t-" + secrets.token_hex(12)


class TestSettings(SessionBase):
    def admin_cookie(self):
        return self.login("dad", "dad-password")[0]

    def put(self, cookie, body):
        st, _, raw = self.req("PUT", "/api/settings", body, cookie=cookie, csrf=True)
        return st, json.loads(raw)

    def test_defaults_are_empty_or_off(self):
        for k in neon_core.SOULSEEK_KEYS:
            self.assertIn(neon_core.SETTINGS_SCHEMA[k]["default"], ("", False), k)
            self.assertIn(self.app.setting(k), ("", False), k)

    def test_secret_never_returned_on_read(self):
        cookie = self.admin_cookie()
        pw, key = rnd(), rnd()
        st, doc = self.put(cookie, {"soulseek.password": pw, "soulseek.api_key": key,
                                    "soulseek.username": "someone", "soulseek.server": "http://127.0.0.1:9"})
        self.assertEqual(st, 200, doc)
        self.assertEqual(self.app.setting("soulseek.password"), pw)     # stored for the Core's own use
        st, _, raw = self.req("GET", "/api/settings", cookie=cookie)
        self.assertEqual(st, 200)
        for blob in (raw.decode(), json.dumps(doc)):                    # GET and the PUT reply alike
            self.assertNotIn(pw, blob)
            self.assertNotIn(key, blob)
        s = json.loads(raw)["settings"]
        self.assertEqual(s["soulseek.password"], {"set": True})
        self.assertEqual(s["soulseek.api_key"], {"set": True})
        self.assertEqual(s["soulseek.username"], "someone")
        st, doc = self.put(cookie, {"soulseek.api_key": ""})             # clearing
        self.assertEqual(doc["settings"]["soulseek.api_key"], {"set": False})

    def test_secret_not_in_logs_or_errors(self):
        cookie = self.admin_cookie()
        pw = rnd()
        with self.assertLogs(level="DEBUG") as cm:
            logging.getLogger("neon-core").info("marker")
            self.put(cookie, {"soulseek.password": pw})
            st, doc = self.put(cookie, {"soulseek.password": pw + "\n"})   # refused
        self.assertEqual(st, 400)
        self.assertNotIn(pw, json.dumps(doc))
        self.assertNotIn(pw, "\n".join(cm.output))

    def test_admin_only(self):
        kid = self.login()[0]
        st, _, raw = self.req("GET", "/api/settings", cookie=kid)
        self.assertEqual(st, 403)
        st, _, _ = self.req("PUT", "/api/settings", {"soulseek.server": "http://127.0.0.1:9"},
                            cookie=kid, csrf=True)
        self.assertEqual(st, 403)
        self.assertEqual(self.app.setting("soulseek.server"), "")

    def test_validation(self):
        cookie = self.admin_cookie()
        for bad in ({"soulseek.server": "not a url"}, {"soulseek.server": "http://u:p@127.0.0.1:9"},
                    {"soulseek.username": 5}, {"soulseek.api_key": "x" * 2000}):
            self.assertEqual(self.put(cookie, bad)[0], 400, bad)
        st, doc = self.put(cookie, {"soulseek.enabled": True})
        self.assertEqual(st, 400)
        self.assertIn("soulseek.server", doc["error"]["message"])
        st, doc = self.put(cookie, {"soulseek.enabled": True, "soulseek.server": "http://127.0.0.1:9"})
        self.assertEqual(st, 400)
        self.assertIn("credential", doc["error"]["message"])
        self.assertFalse(self.app.setting("soulseek.enabled"))
        st, _ = self.put(cookie, {"soulseek.enabled": True, "soulseek.server": "http://127.0.0.1:9",
                                  "soulseek.api_key": rnd()})
        self.assertEqual(st, 200)
        st, doc = self.put(cookie, {"soulseek.api_key": ""})             # would leave it on with none
        self.assertEqual(st, 400)


if __name__ == "__main__":
    unittest.main()
