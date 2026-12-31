"""Self-service password reset by emailed code (SPEC §6.9a) and the smtp.* settings.

    python3 -m unittest discover -s tests -v        (from the repo root)

No real mail server is used: the "SMTP server" is a stub on 127.0.0.1 (plain SMTP, AUTH PLAIN) and
every credential is a random value made at run time. The mailer's TLS modes (starttls, ssl) are not
exercised against a real server here.
"""
import base64
import json
import logging
import os
import secrets
import socket
import sys
import threading
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)

import mailer  # noqa: E402
import neon_core  # noqa: E402
from neon_core import ApiError  # noqa: E402
from test_auth import SessionBase  # noqa: E402

logging.getLogger().addHandler(logging.NullHandler())


def rnd():
    return "t-" + secrets.token_hex(12)


class StubSmtp:
    """Just enough SMTP for smtplib: EHLO, AUTH PLAIN, MAIL, RCPT, DATA, QUIT. Records each message."""

    def __init__(self, user=None, password=None):
        self.user, self.password = user, password
        self.messages, self.logins = [], []
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(5)
        self.port = self.sock.getsockname()[1]
        threading.Thread(target=self._serve, daemon=True).start()

    def close(self):
        self.sock.close()

    def _serve(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self._session, args=(conn,), daemon=True).start()

    def _session(self, conn):
        f = conn.makefile("rb")
        send = lambda line: conn.sendall(line.encode() + b"\r\n")   # noqa: E731
        send("220 stub ESMTP")
        mail = {}
        try:
            while True:
                line = f.readline()
                if not line:
                    return
                cmd = line.decode().strip()
                up = cmd.upper()
                if up.startswith("EHLO"):
                    send("250-stub"); send("250 AUTH PLAIN")
                elif up.startswith("AUTH PLAIN"):
                    _, u, p = base64.b64decode(cmd.split()[2]).decode().split("\0")
                    self.logins.append(u)
                    send("235 ok" if (u, p) == (self.user, self.password) else "535 bad credentials")
                elif up.startswith("MAIL FROM"):
                    mail = {"from": cmd[10:].strip(), "to": []}; send("250 ok")
                elif up.startswith("RCPT TO"):
                    mail["to"].append(cmd[8:].strip()); send("250 ok")
                elif up == "DATA":
                    send("354 go")
                    data = []
                    while True:
                        ln = f.readline()
                        if ln in (b".\r\n", b""):
                            break
                        data.append(ln.decode())
                    mail["data"] = "".join(data)
                    self.messages.append(mail); send("250 queued")
                elif up == "QUIT":
                    send("221 bye"); return
                else:
                    send("250 ok")
        finally:
            conn.close()


class ResetBase(SessionBase):
    """dad (admin) and kid exist; kid has an email address. Mail is captured, sent synchronously."""

    def setUp(self):
        super().setUp()
        neon_core._reset_sends.clear()
        self.sent = []
        self.app.send_mail = lambda cfg, to, subject, text: self.sent.append((to, subject, text))
        self.app.run_mail = lambda fn: fn()
        with self.app.db_lock, self.app.db:
            self.app.db.execute('UPDATE "user" SET email = ? WHERE username = ?', ("kid@example.com", "kid"))
        self.enable_smtp()

    def enable_smtp(self, **over):
        vals = {"smtp.enabled": True, "smtp.host": "mail.example.com", "smtp.from_address": "neon@example.com"}
        vals.update(over)
        now = int(time.time())
        with self.app.db_lock, self.app.db:
            for k, v in vals.items():
                self.app.db.execute("UPDATE settings SET v = ?, updated = ? WHERE k = ?", (json.dumps(v), now, k))

    def post(self, path, body, csrf=True, cookie=None):
        st, h, raw = self.req("POST", path, body, csrf=csrf, cookie=cookie)
        return st, h, raw

    def jpost(self, path, body, **kw):
        st, _, raw = self.post(path, body, **kw)
        return st, json.loads(raw)

    def code_from_mail(self):
        self.assertTrue(self.sent, "no mail was sent")
        text = self.sent[-1][2]
        return text.split("Your reset code is:")[1].split()[0]

    def forgot(self, user="kid"):
        return self.post("/api/forgot", {"username": user})

    def get_ticket(self, user="kid"):
        self.forgot(user)
        st, doc = self.jpost("/api/reset/verify", {"username": user, "code": self.code_from_mail()})
        self.assertEqual(st, 200, doc)
        return doc["ticket"]

    def rows(self):
        return self.app.db.execute("SELECT * FROM password_reset").fetchall()


# ---------------------------------------------------------------------------
class TestForgot(ResetBase):
    def test_generic_response_existing_and_unknown_user(self):
        a = self.forgot("kid")
        neon_core._fails.clear()
        b = self.forgot("ghost-" + rnd())
        c = self.forgot("dad")                          # exists, but has no email address
        for st, h, raw in (a, b, c):
            self.assertEqual((st, raw), (200, b'{"ok": true}'))
            self.assertEqual(h["Content-Type"], "application/json")
            self.assertEqual(h["Cache-Control"], "no-store")
            self.assertIsNone(h.get("Set-Cookie"))
        self.assertEqual(a[1]["Content-Length"], b[1]["Content-Length"])
        self.assertEqual([s[0] for s in self.sent], ["kid@example.com"])   # only the real one mailed
        self.assertEqual([r["username"] for r in self.rows()], ["kid"])

    def test_code_is_six_digits_and_only_its_hash_is_stored(self):
        self.forgot()
        code = self.code_from_mail()
        self.assertRegex(code, r"^\d{6}$")
        self.assertIn("10 minutes", self.sent[-1][2])
        r = self.rows()[0]
        self.assertNotIn(code, json.dumps(dict(r)))
        self.assertEqual(r["code_hash"], neon_core.reset_code_hash("kid", code))
        self.assertEqual(len(r["code_hash"]), 64)
        self.assertAlmostEqual(r["expires"] - int(time.time()), neon_core.RESET_CODE_TTL_S, delta=5)

    def test_smtp_disabled_or_unconfigured_is_generic_and_sends_nothing(self):
        for over in ({"smtp.enabled": False}, {"smtp.host": ""}, {"smtp.from_address": ""}):
            self.enable_smtp(**over)
            neon_core._fails.clear()
            st, _, raw = self.forgot()
            self.assertEqual((st, raw), (200, b'{"ok": true}'), over)
            self.enable_smtp()
        self.assertEqual(self.sent, [])
        self.assertEqual(self.rows(), [])

    def test_send_failure_is_generic_and_logged(self):
        def boom(*a):
            raise mailer.MailError("mail.example.com:587 did not answer within 15s")
        self.app.send_mail = boom
        with self.assertLogs("neon-core", level="WARNING") as cm:
            st, _, raw = self.forgot()
        self.assertEqual((st, raw), (200, b'{"ok": true}'))
        self.assertTrue(any("could not email the code" in ln for ln in cm.output))
        self.app.send_mail = lambda *a: 1 / 0            # an unexpected exception too
        neon_core._reset_sends.clear()
        with self.assertLogs("neon-core", level="WARNING"):
            self.assertEqual(self.forgot()[2], b'{"ok": true}')

    def test_code_never_logged(self):
        with self.assertLogs(level="DEBUG") as cm:
            logging.getLogger("neon-core").info("marker")
            self.forgot()
            code = self.code_from_mail()
            self.jpost("/api/reset/verify", {"username": "kid", "code": code})
        self.assertNotIn(code, "\n".join(cm.output))

    def test_per_user_minimum_interval_and_hourly_cap(self):
        self.forgot()
        self.forgot()                                    # inside the interval: not sent again
        self.assertEqual(len(self.sent), 1)
        neon_core._fails.clear()
        old = neon_core.RESET_SEND_INTERVAL_S
        neon_core.RESET_SEND_INTERVAL_S = 0
        try:
            for _ in range(10):
                neon_core._fails.clear()
                self.assertEqual(self.forgot()[2], b'{"ok": true}')
        finally:
            neon_core.RESET_SEND_INTERVAL_S = old
        self.assertEqual(len(self.sent), neon_core.RESET_SENDS_PER_HOUR)

    def test_per_ip_cap_uses_the_auth_limiter(self):
        names = ["ghost-%d" % i for i in range(neon_core.AUTH_FAIL_LIMIT)]
        for n in names:
            self.forgot(n)
        self.assertTrue(neon_core._throttled(("127.0.0.1", "forgot")))
        self.assertEqual(self.forgot("kid")[2], b'{"ok": true}')   # still generic...
        self.assertEqual(self.sent, [])                              # ...but nothing was sent

    def test_needs_the_session_header_and_post(self):
        st, _, _ = self.post("/api/forgot", {"username": "kid"}, csrf=False)
        self.assertEqual(st, 403)
        st, _, _ = self.req("GET", "/api/forgot")
        self.assertEqual(st, 405)
        self.assertEqual(self.sent, [])
        self.assertEqual(self.jpost("/api/forgot", ["kid"])[0], 400)


class TestVerify(ResetBase):
    def test_correct_code_gives_a_ticket_once(self):
        self.forgot()
        code = self.code_from_mail()
        st, doc = self.jpost("/api/reset/verify", {"username": "kid", "code": code})
        self.assertEqual(st, 200)
        self.assertTrue(doc["ok"])
        self.assertGreaterEqual(len(doc["ticket"]), 43)
        r = self.rows()[0]
        self.assertIsNone(r["code_hash"])                # the code is single-use
        self.assertEqual(r["ticket_hash"], neon_core._sha256(doc["ticket"]))
        self.assertNotIn(doc["ticket"], json.dumps(dict(r)))
        st, doc2 = self.jpost("/api/reset/verify", {"username": "kid", "code": code})
        self.assertEqual(st, 400)
        self.assertEqual(doc2["error"]["message"], neon_core.RESET_BAD_CODE)

    def test_code_with_spaces_accepted(self):
        self.forgot()
        code = self.code_from_mail()
        st, _ = self.jpost("/api/reset/verify", {"username": "kid", "code": code[:3] + " " + code[3:]})
        self.assertEqual(st, 200)

    def test_wrong_code_and_unknown_user_fail_alike(self):
        self.forgot()
        code = self.code_from_mail()
        wrong = "%06d" % ((int(code) + 1) % 1000000)
        a = self.jpost("/api/reset/verify", {"username": "kid", "code": wrong})
        neon_core._fails.clear()
        b = self.jpost("/api/reset/verify", {"username": "ghost", "code": wrong})
        neon_core._fails.clear()
        c = self.jpost("/api/reset/verify", {"username": "dad", "code": code})   # another user's code
        self.assertEqual(a, b)
        self.assertEqual(a, c)
        self.assertEqual(a[0], 400)
        self.assertNotIn("ticket", a[1])
        self.assertEqual(self.rows()[0]["attempts"], 1)

    def test_five_wrong_codes_burn_the_reset(self):
        self.forgot()
        code = self.code_from_mail()
        wrong = "%06d" % ((int(code) + 1) % 1000000)
        for i in range(neon_core.RESET_MAX_ATTEMPTS):
            neon_core._fails.clear()                     # isolate the per-code limit from the per-IP one
            self.assertEqual(self.jpost("/api/reset/verify", {"username": "kid", "code": wrong})[0], 400)
        self.assertEqual(self.rows(), [])
        neon_core._fails.clear()
        st, _ = self.jpost("/api/reset/verify", {"username": "kid", "code": code})   # now even the right one
        self.assertEqual(st, 400)

    def test_per_ip_wrong_code_limit(self):
        self.forgot()
        code = self.code_from_mail()
        for _ in range(neon_core.AUTH_FAIL_LIMIT):
            self.jpost("/api/reset/verify", {"username": "ghost", "code": "000000"})
        st, _ = self.jpost("/api/reset/verify", {"username": "kid", "code": code})
        self.assertEqual(st, 400)                        # throttled: refused without checking

    def test_expired_code_rejected(self):
        self.forgot()
        code = self.code_from_mail()
        with self.app.db_lock, self.app.db:
            self.app.db.execute("UPDATE password_reset SET expires = ?", (int(time.time()) - 1,))
        st, _ = self.jpost("/api/reset/verify", {"username": "kid", "code": code})
        self.assertEqual(st, 400)
        self.assertEqual(self.rows(), [])

    def test_new_forgot_replaces_the_old_code(self):
        self.forgot()
        first = self.code_from_mail()
        neon_core._reset_sends.clear()
        self.forgot()
        second = self.code_from_mail()
        self.assertEqual(len(self.rows()), 1)
        if first != second:
            self.assertEqual(self.jpost("/api/reset/verify", {"username": "kid", "code": first})[0], 400)
        self.assertEqual(self.jpost("/api/reset/verify", {"username": "kid", "code": second})[0], 200)


class TestReset(ResetBase):
    def hash_of(self, user):
        return self.app.db.execute('SELECT password_hash FROM "user" WHERE username = ?', (user,)).fetchone()[0]

    def test_without_a_valid_ticket_nothing_changes(self):
        before = self.hash_of("kid")
        self.forgot()
        code = self.code_from_mail()
        for body in ({"newPassword": "brand-new-pw"},
                     {"ticket": code, "newPassword": "brand-new-pw"},               # the code is not a ticket
                     {"ticket": secrets.token_urlsafe(32), "newPassword": "brand-new-pw"},
                     {"ticket": 5, "newPassword": "brand-new-pw"},
                     {"username": "kid", "newPassword": "brand-new-pw"}):
            st, doc = self.jpost("/api/reset", body)
            self.assertEqual(st, 400, body)
        self.assertEqual(self.hash_of("kid"), before)
        self.assertEqual(len(self.rows()), 1)            # the pending code is untouched
        self.assertEqual(self.req("POST", "/api/reset", {"ticket": "x"})[0], 403)   # no header

    def test_success_new_password_works_and_prior_sessions_end(self):
        old_cookie = self.login()[0]
        self.assertEqual(self.req("GET", "/api/profile", cookie=old_cookie)[0], 200)
        for _ in range(neon_core.AUTH_FAIL_LIMIT):       # a throttled account is cleared by the reset
            self.req("POST", "/api/login", {"username": "kid", "password": "nope"})
        ticket = self.get_ticket()
        st, doc = self.jpost("/api/reset", {"ticket": ticket, "newPassword": "brand-new-pw"})
        self.assertEqual((st, doc), (200, {"ok": True}))
        self.assertEqual(self.rows(), [])
        self.assertEqual(self.req("GET", "/api/profile", cookie=old_cookie)[0], 401)
        self.assertEqual(self.app.db.execute("SELECT count(*) FROM session").fetchone()[0], 0)
        self.login("kid", "brand-new-pw")
        st, _, _ = self.req("POST", "/api/login", {"username": "kid", "password": "kid-password-1"})
        self.assertEqual(st, 401)
        # single-use
        st, _ = self.jpost("/api/reset", {"ticket": ticket, "newPassword": "another-pw-2"})
        self.assertEqual(st, 400)
        self.login("kid", "brand-new-pw")

    def test_weak_password_refused_and_ticket_kept(self):
        ticket = self.get_ticket()
        before = self.hash_of("kid")
        for pw in ("short", "        ", None):
            st, doc = self.jpost("/api/reset", {"ticket": ticket, "newPassword": pw})
            self.assertEqual(st, 400, pw)
        self.assertEqual(self.hash_of("kid"), before)
        self.assertEqual(self.jpost("/api/reset", {"ticket": ticket, "newPassword": "long-enough"})[0], 200)

    def test_expired_ticket_rejected(self):
        ticket = self.get_ticket()
        before = self.hash_of("kid")
        with self.app.db_lock, self.app.db:
            self.app.db.execute("UPDATE password_reset SET ticket_expires = ?", (int(time.time()) - 1,))
        st, doc = self.jpost("/api/reset", {"ticket": ticket, "newPassword": "brand-new-pw"})
        self.assertEqual(st, 400)
        self.assertEqual(doc["error"]["message"], neon_core.RESET_BAD_TICKET)
        self.assertEqual(self.hash_of("kid"), before)

    def test_reset_goes_through_set_password(self):
        calls = []
        real = self.app.set_password
        self.app.set_password = lambda *a, **kw: (calls.append((a, kw)), real(*a, **kw))[1]
        ticket = self.get_ticket()
        self.jpost("/api/reset", {"ticket": ticket, "newPassword": "brand-new-pw"})
        self.assertEqual(calls, [(("kid", "brand-new-pw"), {"by": "email-reset", "keep_session": None})])

    def test_console_reset_and_profile_change_still_exist(self):
        self.assertTrue(callable(neon_core.cli_reset_password))
        self.assertTrue(callable(self.app.change_own_password))
        self.assertFalse(hasattr(self.app, "reset_user_password"))


# ---------------------------------------------------------------------------
class TestSmtpSettings(ResetBase):
    def admin_cookie(self):
        return self.login("dad", "dad-password")[0]

    def put(self, cookie, body):
        st, _, raw = self.req("PUT", "/api/settings", body, cookie=cookie, csrf=True)
        return st, json.loads(raw)

    def test_defaults_are_empty_or_off(self):
        for k in neon_core.SMTP_KEYS:
            d = neon_core.SETTINGS_SCHEMA[k]["default"]
            self.assertIn(d, ("", False, 587, "starttls"), k)
        self.assertEqual(neon_core.SETTINGS_SCHEMA["smtp.security"]["allowed"], ["starttls", "ssl", "none"])
        self.assertIn("smtp.password", neon_core.SECRET_KEYS)

    def test_check_smtp_refuses_enabled_without_host_or_from(self):
        base = {"enabled": True, "host": "mail.example.com", "from_address": "neon@example.com"}
        neon_core.check_smtp(dict(base))
        neon_core.check_smtp({**base, "enabled": False, "host": "", "from_address": ""})
        for missing, word in (("host", "smtp.host"), ("from_address", "smtp.from_address")):
            with self.assertRaises(ApiError) as cm:
                neon_core.check_smtp({**base, missing: ""})
            self.assertIn(word, cm.exception.message)
        with self.assertRaises(ApiError):
            neon_core.check_smtp({**base, "from_address": "not-an-address"})

    def test_settings_put_wires_check_smtp(self):
        self.enable_smtp(**{"smtp.enabled": False, "smtp.host": "", "smtp.from_address": ""})
        cookie = self.admin_cookie()
        st, doc = self.put(cookie, {"smtp.enabled": True})
        self.assertEqual(st, 400)
        self.assertIn("smtp.host", doc["error"]["message"])
        st, doc = self.put(cookie, {"smtp.enabled": True, "smtp.host": "mail.example.com"})
        self.assertEqual(st, 400)
        self.assertIn("smtp.from_address", doc["error"]["message"])
        self.assertFalse(self.app.setting("smtp.enabled"))
        st, doc = self.put(cookie, {"smtp.enabled": True, "smtp.host": "mail.example.com",
                                    "smtp.from_address": "neon@example.com", "smtp.port": 465,
                                    "smtp.security": "ssl"})
        self.assertEqual(st, 200, doc)
        st, doc = self.put(cookie, {"smtp.host": ""})    # would leave it on with no server
        self.assertEqual(st, 400)
        for bad in ({"smtp.port": 0}, {"smtp.port": 70000}, {"smtp.security": "tls"},
                    {"smtp.from_name": "x" * 129}, {"smtp.host": "a\nb"}):
            self.assertEqual(self.put(cookie, bad)[0], 400, bad)

    def test_password_is_write_only(self):
        cookie = self.admin_cookie()
        pw = rnd()
        st, doc = self.put(cookie, {"smtp.password": pw, "smtp.username": "mailer"})
        self.assertEqual(st, 200, doc)
        self.assertEqual(self.app.setting("smtp.password"), pw)
        st, _, raw = self.req("GET", "/api/settings", cookie=cookie)
        for blob in (raw.decode(), json.dumps(doc)):
            self.assertNotIn(pw, blob)
        s = json.loads(raw)["settings"]
        self.assertEqual(s["smtp.password"], {"set": True})
        self.assertEqual(s["smtp.username"], "mailer")
        self.assertEqual(self.put(cookie, {"smtp.password": ""})[1]["settings"]["smtp.password"], {"set": False})

    def test_smtp_test_is_admin_only(self):
        kid = self.login()[0]
        self.assertEqual(self.req("POST", "/api/smtp/test", cookie=kid, csrf=True)[0], 403)
        self.assertEqual(self.req("POST", "/api/smtp/test")[0], 401)
        self.assertEqual(self.sent, [])


class TestMailerAgainstStub(ResetBase):
    """mailer.send_mail over a real socket to the stub (security "none")."""

    def setUp(self):
        super().setUp()
        self.user, self.pw = "mailer-" + secrets.token_hex(4), rnd()
        self.smtp = StubSmtp(self.user, self.pw)
        self.app.send_mail = mailer.send_mail            # the real one, this time
        self.enable_smtp(**{"smtp.host": "127.0.0.1", "smtp.port": self.smtp.port, "smtp.security": "none",
                            "smtp.username": self.user, "smtp.password": self.pw,
                            "smtp.from_name": "Neon Core"})

    def tearDown(self):
        self.smtp.close()
        super().tearDown()

    def test_forgot_sends_a_real_message(self):
        self.forgot()
        self.assertEqual(self.smtp.logins, [self.user])
        m = self.smtp.messages[0]
        self.assertEqual(m["to"], ["<kid@example.com>"])
        self.assertEqual(m["from"], "<neon@example.com>")
        self.assertIn("Subject: Your Neon-Core password reset code", m["data"])
        self.assertIn("From: Neon Core <neon@example.com>", m["data"])
        self.assertIn("text/plain", m["data"])
        self.assertNotIn("text/html", m["data"])
        code = m["data"].split("Your reset code is:")[1].split()[0]
        st, _ = self.jpost("/api/reset/verify", {"username": "kid", "code": code})
        self.assertEqual(st, 200)

    def test_admin_test_endpoint_ok(self):
        cookie = self.login("dad", "dad-password")[0]
        st, doc = self.jpost("/api/smtp/test", None, cookie=cookie)
        self.assertEqual((st, doc["ok"]), (200, True))
        self.assertEqual(self.smtp.messages[-1]["to"], ["<neon@example.com>"])

    def test_admin_test_endpoint_reports_failures_without_the_password(self):
        cookie = self.login("dad", "dad-password")[0]
        self.enable_smtp(**{"smtp.host": "127.0.0.1", "smtp.password": "wrong-" + self.pw})
        st, doc = self.jpost("/api/smtp/test", None, cookie=cookie)
        self.assertEqual(st, 502)
        self.assertIn("refused the login", doc["error"]["message"])
        self.assertNotIn(self.pw, json.dumps(doc))
        dead = socket.socket(); dead.bind(("127.0.0.1", 0)); port = dead.getsockname()[1]; dead.close()
        self.enable_smtp(**{"smtp.host": "127.0.0.1", "smtp.port": port})
        st, doc = self.jpost("/api/smtp/test", None, cookie=cookie)
        self.assertEqual(st, 502)
        self.assertIn("could not send", doc["error"]["message"])
        self.enable_smtp(**{"smtp.host": ""})
        st, doc = self.jpost("/api/smtp/test", None, cookie=cookie)
        self.assertEqual(st, 400)

    def test_starttls_required_but_not_offered(self):
        cfg = dict(self.app.smtp_config(), security="starttls")
        with self.assertRaises(mailer.MailError) as cm:
            mailer.send_mail(cfg, "kid@example.com", "s", "t")
        self.assertIn("STARTTLS", cm.exception.message)


if __name__ == "__main__":
    unittest.main()
