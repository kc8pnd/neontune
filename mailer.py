"""Outgoing email for Neon-Core: the self-service password-reset code and the admin's test message.

Stdlib only (smtplib + email.message): the image installs no packages.

Configuration is the admin's smtp.* settings, passed in as a dict with the "smtp." prefix removed:
    enabled, host, port, security ("starttls" | "ssl" | "none"), username, password,
    from_address, from_name
Every failure comes back as MailError with a message that names the problem and never contains the
password. TLS (starttls and ssl) verifies the server's certificate against the system trust store.
"""
import smtplib
import socket
import ssl
from email.message import EmailMessage
from email.utils import formataddr, make_msgid

TIMEOUT_S = 15
SECURITY_MODES = ("starttls", "ssl", "none")


class MailError(Exception):
    """A send failed. `message` is safe to show to an admin and to log: it never quotes the password."""

    def __init__(self, message):
        super().__init__(message)
        self.message = message


def configured(cfg):
    """True when outgoing mail is switched on and has the minimum it needs to send."""
    return bool(cfg.get("enabled") and cfg.get("host") and cfg.get("from_address"))


def build_message(cfg, to_addr, subject, text):
    msg = EmailMessage()
    msg["From"] = formataddr((cfg.get("from_name") or "", cfg["from_address"]))
    msg["To"] = to_addr
    msg["Subject"] = subject
    domain = cfg["from_address"].rpartition("@")[2] or None
    msg["Message-ID"] = make_msgid(domain=domain)
    msg.set_content(text)            # text/plain only, no HTML part
    return msg


def send_mail(cfg, to_addr, subject, text, timeout=TIMEOUT_S):
    """Connect, (optionally) authenticate and send one plain-text message. Raises MailError."""
    host, port = cfg.get("host") or "", int(cfg.get("port") or 0)
    security = cfg.get("security") or "starttls"
    if not host or not cfg.get("from_address"):
        raise MailError("outgoing mail is not configured: set smtp.host and smtp.from_address")
    if security not in SECURITY_MODES:
        raise MailError(f"smtp.security must be one of {list(SECURITY_MODES)}")
    try:
        msg = build_message(cfg, to_addr, subject, text)
    except (ValueError, TypeError) as e:     # e.g. a header the email package refuses
        raise MailError(f"could not build the message: {e}")
    where = f"{host}:{port}"
    ctx = ssl.create_default_context()
    try:
        if security == "ssl":
            s = smtplib.SMTP_SSL(host, port, timeout=timeout, context=ctx)
        else:
            s = smtplib.SMTP(host, port, timeout=timeout)
        try:
            s.ehlo()
            if security == "starttls":
                if not s.has_extn("starttls"):
                    raise MailError(f"{where} does not offer STARTTLS: choose security \"ssl\" or \"none\"")
                s.starttls(context=ctx)
                s.ehlo()
            if cfg.get("username"):
                s.login(cfg["username"], cfg.get("password") or "")
            s.send_message(msg)
        finally:
            try:
                s.quit()
            except Exception:
                s.close()
    except MailError:
        raise
    except smtplib.SMTPAuthenticationError as e:
        raise MailError(f"{where} refused the login for smtp.username ({e.smtp_code})")
    except smtplib.SMTPNotSupportedError:
        raise MailError(f"{where} does not support authentication on this connection: "
                        "check smtp.security, or leave smtp.username empty")
    except smtplib.SMTPRecipientsRefused:
        raise MailError(f"{where} refused the recipient address")
    except smtplib.SMTPSenderRefused as e:
        raise MailError(f"{where} refused smtp.from_address as sender ({e.smtp_code})")
    except smtplib.SMTPResponseException as e:
        raise MailError(f"{where} answered {e.smtp_code}: {_reply(e.smtp_error)}")
    except ssl.SSLError as e:
        raise MailError(f"TLS with {where} failed ({e.reason or e}): check smtp.security and smtp.port")
    except socket.timeout:
        raise MailError(f"{where} did not answer within {timeout}s")
    except (smtplib.SMTPException, OSError) as e:
        raise MailError(f"could not send through {where}: {e}")


def _reply(raw):
    s = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw)
    return " ".join(s.split())[:200]


def reset_code_text(username, code, ttl_minutes):
    return (f"Someone asked to reset the Neon-Core password for the account \"{username}\".\n\n"
            f"Your reset code is:  {code}\n\n"
            f"Type it into the sign-in screen where you asked for it. It expires in {ttl_minutes} "
            f"minutes and works once.\n\n"
            f"If you did not ask for this, ignore this email: your password has not changed.\n")


def send_reset_code(cfg, to_addr, username, code, ttl_minutes, send=send_mail):
    send(cfg, to_addr, "Your Neon-Core password reset code", reset_code_text(username, code, ttl_minutes))


def send_test(cfg, send=send_mail):
    """The admin's "Send test email": to smtp.from_address itself."""
    send(cfg, cfg["from_address"], "Neon-Core test email",
         "This is a test message from Neon-Core. Outgoing email works: users with an email address "
         "on their profile can now reset a forgotten password with an emailed code.\n")
