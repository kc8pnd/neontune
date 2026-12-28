#!/usr/bin/env python3
"""Self-contained HTTP smoke test: boots the REAL server process (`python3 neon_core.py`) against
the synthetic fixture DB and walks browse → album → song → stream, checking Range and headers.

    python3 tests/smoke_library_http.py          (exit 0 = all checks passed)

No audio, no ffmpeg: the fixture's "audio" files are deterministic bytes. Startup scan disabled.
"""
import hashlib
import json
import logging
import os
import secrets
import shutil
import socket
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
import neon_core  # noqa: E402

logging.getLogger().addHandler(logging.NullHandler())


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class Smoke:
    def __init__(self, out=print):
        self.out, self.ok, self.failed = out, 0, 0

    def check(self, label, cond, detail=""):
        if cond:
            self.ok += 1
            self.out(f"  PASS  {label}")
        else:
            self.failed += 1
            self.out(f"  FAIL  {label}  {detail}")

    def req(self, ep, headers=None, method="GET", **q):
        s = secrets.token_hex(8)
        auth = {"u": fx.USER, "t": hashlib.md5((fx.PASSWORD + s).encode()).hexdigest(), "s": s,
                "v": "1.16.1", "c": "smoke", "f": "json"}
        url = f"{self.base}/rest/{ep}.view?" + urllib.parse.urlencode({**auth, **q})
        r = urllib.request.Request(url, headers=headers or {}, method=method)
        try:
            with urllib.request.urlopen(r, timeout=10) as resp:
                return resp.status, resp.headers, resp.read()
        except urllib.error.HTTPError as e:
            return e.code, e.headers, e.read()

    def j(self, ep, **q):
        st, h, body = self.req(ep, **q)
        return json.loads(body)["subsonic-response"]

    def run(self):
        tmp = tempfile.mkdtemp(prefix="nc-smoke-")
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
            self.out(f"server booted: pid {proc.pid}, port {port}")

            self.out("browse:")
            r = self.j("getArtists")
            idx = r["artists"]["index"]
            self.check("getArtists ok, index letters #,A,B,O,X-Z",
                       r["status"] == "ok" and [g["name"] for g in idx] == ["#", "A", "B", "O", "X-Z"],
                       [g["name"] for g in idx])
            beatles = next(a for g in idx for a in g["artist"] if a["name"] == "The Beatles")
            ar = self.j("getArtist", id=beatles["id"])["artist"]
            self.check("getArtist albums in §3.6 order (year asc, 0 last)",
                       [a["name"] for a in ar["album"]] == ["Help!", "Abbey Road", "Rarities"])
            abbey = next(a for a in ar["album"] if a["name"] == "Abbey Road")
            al = self.j("getAlbum", id=abbey["id"])["album"]
            self.check("getAlbum songs in disc/track order",
                       [s["title"] for s in al["song"]] == ["Come Together", "Something", "Here Comes the Sun"])
            song = al["song"][0]
            self.check("song path is the real relative path", song["path"] == "flat/Beatles - Come Together.mp3",
                       song["path"])
            self.check("song replayGain = computed values",
                       song["replayGain"].get("trackGain") == -8.7, song["replayGain"])
            got = self.j("getSong", id=song["id"])["song"]
            self.check("getSong returns the same id/path", (got["id"], got["path"]) == (song["id"], song["path"]))
            sync = self.j("search3", query='""', songCount="100000", albumCount="0", artistCount="0")
            self.check("search3 query=\"\" returns the whole library (9 present tracks)",
                       len(sync["searchResult3"]["song"]) == 9)
            st, h, body = self.req("getCoverArt", id=song["coverArt"])
            self.check("getCoverArt: stored mime + bytes, immutable cache",
                       (st, h["Content-Type"], body, h["Cache-Control"])
                       == (200, "image/png", fx.ART, "public, max-age=31536000, immutable"))

            self.out("stream:")
            sid, size = song["id"], song["size"]
            full = fx.file_bytes(size)
            st, h, body = self.req("stream", id=sid)
            self.out(f"    200 headers: " + ", ".join(f"{k}: {h[k]}" for k in (
                "Content-Type", "Content-Length", "Accept-Ranges", "X-Content-Duration", "ETag",
                "Last-Modified", "Cache-Control")))
            self.check("200 whole file, Content-Length = size, Accept-Ranges: bytes",
                       st == 200 and body == full and h["Content-Length"] == str(size)
                       and h["Accept-Ranges"] == "bytes")
            self.check("ETag \"<id>-<size>-<mtime_ns>\" and Cache-Control private, max-age=0",
                       h["ETag"] == f'"{sid}-{size}-1700000000000000000"'
                       and h["Cache-Control"] == "private, max-age=0")
            self.check("X-Content-Duration and Last-Modified present",
                       h["X-Content-Duration"] == "200.00" and h["Last-Modified"].endswith("GMT"))
            st, h, body = self.req("stream", method="HEAD", id=sid)
            self.check("HEAD: same headers, no body", st == 200 and body == b"" and h["Content-Length"] == str(size))
            for rng, want_st, want_cr, want_body in (
                    ("bytes=0-99", 206, f"bytes 0-99/{size}", full[:100]),
                    ("bytes=99000-", 206, f"bytes 99000-{size - 1}/{size}", full[99000:]),
                    ("bytes=-50", 206, f"bytes {size - 50}-{size - 1}/{size}", full[-50:]),
                    ("bytes=999999-", 416, f"bytes */{size}", b""),
                    ("bytes=abc", 200, None, full),
                    ("bytes=10-19,40-49", 206, f"bytes 10-19/{size}", full[10:20])):
                st, h, body = self.req("stream", headers={"Range": rng}, id=sid)
                cl_ok = want_st != 206 or h["Content-Length"] == str(len(want_body))
                self.check(f"Range {rng:18} -> {st} {h.get('Content-Range') or ''}",
                           st == want_st and h.get("Content-Range") == want_cr and body == want_body and cl_ok,
                           (st, h.get("Content-Range"), len(body)))
            st, h, body = self.req("stream", headers={"Range": "bytes=0-9", "If-Range": '"stale"'}, id=sid)
            self.check("If-Range stale ETag -> 200 whole file", st == 200 and body == full)
            st, h, body = self.req("stream", id=sid, maxBitRate="128", format="opus", timeOffset="42")
            self.check("maxBitRate/format/timeOffset ignored -> ORIGINAL bytes", st == 200 and body == full)
            st, h, body = self.req("stream", id="no-such-id")
            self.check("unknown id -> error 70", json.loads(body)["subsonic-response"]["error"]["code"] == 70)
            # client disconnect mid-stream must not hurt the server
            s = socket.create_connection(("127.0.0.1", port))
            q = urllib.parse.urlencode({"u": fx.USER, "p": fx.PASSWORD, "v": "1", "c": "x", "id": sid})
            s.sendall(f"GET /rest/stream?{q} HTTP/1.1\r\nHost: x\r\n\r\n".encode())
            s.recv(100)
            s.close()
            time.sleep(0.2)
            self.check("server alive after a client disconnect mid-stream", self.j("ping")["status"] == "ok")
            st, _, _ = self.req("download", id=sid)
            self.check("an unimplemented endpoint (download) is still 501", st == 501)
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
