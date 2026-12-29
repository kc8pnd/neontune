"""essentia_api.py without Essentia: the path guard, the HTTP surface and the reply shape, with
the model object stubbed (the real models need the essentia-tensorflow image).

    python3 -m unittest discover -s tests -v        (from the repo root)
"""
import base64
import json
import os
import struct
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

import essentia_api  # noqa: E402


class StubModels:
    genre_labels = ["Electronic---House"]

    def __init__(self):
        self.calls = []

    def analyse(self, path):
        self.calls.append(path)
        if path.endswith("bad.mp3"):
            raise ValueError("cannot decode")
        emb = struct.pack("<1280f", *([0.5] * 1280))
        return {"bpm": 124.0, "key": "A", "scale": "minor", "styles": [{"name": "Electronic---House", "p": 0.9}],
                "danceability": 0.8, "embedding": base64.b64encode(emb).decode(), "dims": 1280,
                "model": essentia_api.MODEL_NAME, "version": 1}


class TestEssentiaApi(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.root = os.path.join(cls.tmp.name, "music")
        os.makedirs(os.path.join(cls.root, "a"))
        for name in ("a/song.mp3", "a/bad.mp3"):
            with open(os.path.join(cls.root, name), "wb") as f:
                f.write(b"x")
        with open(os.path.join(cls.tmp.name, "secret.txt"), "w") as f:
            f.write("no")
        os.symlink(os.path.join(cls.tmp.name, "secret.txt"), os.path.join(cls.root, "a", "link.mp3"))
        cls._roots = essentia_api.ROOTS
        essentia_api.ROOTS = [cls.root]
        cls.models = StubModels()
        essentia_api._models = cls.models
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), essentia_api.Handler)
        cls.srv.daemon_threads = True
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.base = "http://127.0.0.1:%d" % cls.srv.server_address[1]

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()
        essentia_api.ROOTS = cls._roots
        essentia_api._models = None
        cls.tmp.cleanup()

    def call(self, method, path, body=None):
        data = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(self.base + path, data=data, method=method,
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def test_path_guard(self):
        ok, err = essentia_api.resolve_path(os.path.join(self.root, "a/song.mp3"))
        self.assertIsNone(err)
        for bad, code in (("", 400), ("a/song.mp3", 400), (self.root, 400),
                          (os.path.join(self.root, "../secret.txt"), 400),
                          (os.path.join(self.root, "a/link.mp3"), 400),     # symlink out of the root
                          (os.path.join(self.root, "a/nope.mp3"), 404),
                          (os.path.join(self.root, "a"), 404), (None, 400), ("/x\x00y", 400)):
            real, err = essentia_api.resolve_path(bad)
            self.assertIsNone(real, bad)
            self.assertEqual(err[0], code, bad)

    def test_health_and_status(self):
        self.assertEqual(self.call("GET", "/health"), (200, {"status": "ok", "models": True}))
        st, d = self.call("GET", "/status")
        self.assertEqual(st, 200)
        for k in ("models", "queue", "analysed", "errors", "busy", "model"):
            self.assertIn(k, d)

    def test_analyze(self):
        st, d = self.call("POST", "/analyze", {"path": os.path.join(self.root, "a/song.mp3")})
        self.assertEqual(st, 200)
        self.assertEqual(len(base64.b64decode(d["embedding"])), 1280 * 4)
        self.assertEqual((d["bpm"], d["key"], d["version"]), (124.0, "A", 1))

    def test_analyze_errors_never_read_outside(self):
        before = len(self.models.calls)
        for body, code in (({"path": "/etc/passwd"}, 400), ({"path": os.path.join(self.root, "a/link.mp3")}, 400),
                           ({}, 400), ({"path": os.path.join(self.root, "a/missing.mp3")}, 404)):
            st, d = self.call("POST", "/analyze", body)
            self.assertEqual((st, d["status"]), (code, "error"), body)
        self.assertEqual(len(self.models.calls), before)              # the model never saw them
        st, d = self.call("POST", "/analyze", {"path": os.path.join(self.root, "a/bad.mp3")})
        self.assertEqual(st, 422)
        self.assertIn("cannot decode", d["error"])
        self.assertEqual(self.call("POST", "/nope", {})[0], 404)

    def test_models_not_loaded_is_503(self):
        essentia_api._models = None
        try:
            st, d = self.call("POST", "/analyze", {"path": os.path.join(self.root, "a/song.mp3")})
            self.assertEqual(st, 503)
        finally:
            essentia_api._models = self.models


if __name__ == "__main__":
    unittest.main()
