"""X-Forwarded-Prefix: the admin UI served under a path prefix (the client's nginx proxies /core/ -> :4533/).

    python3 -m unittest discover -s tests -v        (from the repo root)

The header is attacker-controlled (the Core is reachable directly), so only a validated single segment
is honoured; with no header (direct access on :4533) everything must be exactly as before.
"""
import json
import os
import sys
import unittest
import urllib.error
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)

import neon_core  # noqa: E402
from test_onboarding import HttpBase, cred  # noqa: E402
from test_profile import PNG, b64  # noqa: E402

PINNED = "https://music.example/"
HOSTILE = ['/core"*/<script>', "//evil.example", "../../x", "http://evil.example",
           "/core/../evil.example", "/core evil.example", "/" + "a" * 64, "/..", "/core/x"]


class PrefixBase(HttpBase):
    def setUp(self):
        super().setUp()
        self.add_user("boss", "boss-password", admin=True)
        self.add_user("kid", "kid-password-1")
        self.app.put_settings({"ui.client_url": PINNED}, {"username": "boss"})   # a configured link

    def hcall(self, method, path, prefix=None, body=None, q=None):
        url = self.base + path + ("?" + urllib.parse.urlencode(q) if q else "")
        data = json.dumps(body).encode() if body is not None else None
        headers = {"Content-Type": "application/json"} if data else {}
        if prefix is not None:
            headers["X-Forwarded-Prefix"] = prefix
        req = urllib.request.Request(url, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode()

    def page(self, prefix=None, path="/settings"):
        st, html = self.hcall("GET", path, prefix)
        self.assertEqual(st, 200)
        return html

    def profile(self, prefix=None):
        st, raw = self.hcall("GET", "/api/profile", prefix, q=cred("kid", "kid-password-1"))
        self.assertEqual(st, 200, raw)
        return json.loads(raw)

    def give_avatar(self):
        st, raw = self.hcall("POST", "/api/profile/avatar", body={"mime": "image/png", "data": b64(PNG)},
                             q=cred("kid", "kid-password-1"))
        self.assertEqual(st, 200, raw)


class TestCleanPrefix(unittest.TestCase):
    def test_accepts_one_segment(self):
        for raw, want in (("/core", "/core"), ("/core/", "/core"), (" /core ", "/core"),
                          ("/core, /other", "/core"), ("/a.b_c-1", "/a.b_c-1"), ("/", ""), ("", ""), (None, "")):
            self.assertEqual(neon_core.clean_prefix(raw), want, raw)

    def test_rejects_hostile(self):
        for raw in HOSTILE + ["/co re", "javascript:alert(1)", "/co%2Fre", "/core'", "core"]:
            self.assertEqual(neon_core.clean_prefix(raw), "", raw)

    def test_base_script_cannot_break_out(self):
        s = neon_core.base_script('</script><script>alert(1)</script>')
        self.assertEqual(s.count("</script>"), 1)
        self.assertNotIn("<script>alert", s)


class TestWithPrefix(PrefixBase):
    def test_page_carries_base(self):
        for path in ("/", "/settings", "/profile"):
            html = self.page("/core", path)
            self.assertIn('<script>window.NEON_BASE = "/core";</script>', html)
            self.assertNotIn("<!--base-->", html)

    def test_client_link_is_site_root(self):
        html = self.page("/core")
        self.assertIn('<a href="/" rel="noopener noreferrer">', html)
        self.assertNotIn(f'<a href="{PINNED}"', html)

    def test_avatar_url_is_prefixed(self):
        self.assertEqual(self.profile("/core")["avatarUrl"], "")      # no avatar: nothing to prefix
        self.give_avatar()
        doc = self.profile("/core")
        self.assertTrue(doc["avatarUrl"].startswith("/core/api/avatar/kid?v="), doc["avatarUrl"])
        # the server's own routing is unprefixed (nginx strips /core): the emitted path minus the
        # prefix must fetch the picture
        path = doc["avatarUrl"][len("/core"):] + "&" + urllib.parse.urlencode(cred("kid", "kid-password-1"))
        st, _ = self.hcall("GET", path, "/core")
        self.assertEqual(st, 200)

    def test_avatar_change_responses_are_prefixed(self):
        st, raw = self.hcall("POST", "/api/profile/avatar", "/core",
                             body={"mime": "image/png", "data": b64(PNG)}, q=cred("kid", "kid-password-1"))
        self.assertEqual(st, 200, raw)
        self.assertTrue(json.loads(raw)["avatarUrl"].startswith("/core/api/avatar/"))
        st, raw = self.hcall("PUT", "/api/profile", "/core", body={"name": "Kid"}, q=cred("kid", "kid-password-1"))
        self.assertEqual(st, 200, raw)
        self.assertTrue(json.loads(raw)["avatarUrl"].startswith("/core/api/avatar/"))


class TestClientLinkAuto(PrefixBase):
    """ui.client_url unset = automatic; with a prefix the link stays "/"."""
    def setUp(self):
        super().setUp()
        self.app.put_settings({"ui.client_url": ""}, {"username": "boss"})

    def test_prefix_still_site_root_when_unset(self):
        html = self.page("/core")
        self.assertIn('<a href="/" rel="noopener noreferrer">', html)

    def test_off_hides_link_even_with_prefix(self):
        self.app.put_settings({"ui.client_url": "off"}, {"username": "boss"})
        self.assertNotIn('id="clientLink"', self.page("/core"))


class TestNoPrefixRegression(PrefixBase):
    def test_page_base_is_empty(self):
        html = self.page()
        self.assertIn('<script>window.NEON_BASE = "";</script>', html)
        self.assertIn(f'<a href="{PINNED}"', html)   # configured absolute link kept

    def test_avatar_url_unchanged(self):
        self.give_avatar()
        self.assertTrue(self.profile()["avatarUrl"].startswith("/api/avatar/kid?v="))


class TestHostilePrefix(PrefixBase):
    def test_hostile_values_yield_empty(self):
        self.give_avatar()
        for bad in HOSTILE:
            html = self.page(bad)
            self.assertIn('<script>window.NEON_BASE = "";</script>', html, bad)
            self.assertNotIn("evil.example", html, bad)
            self.assertIn(f'<a href="{PINNED}"', html, bad)
            doc = self.profile(bad)
            self.assertTrue(doc["avatarUrl"].startswith("/api/avatar/kid?v="), (bad, doc["avatarUrl"]))
            self.assertNotIn("evil.example", json.dumps(doc), bad)


if __name__ == "__main__":
    unittest.main()
