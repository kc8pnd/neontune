#!/usr/bin/env python3
"""neontune-essentia: per-track audio descriptors (tempo, key, style, 1280-d style embedding).

Neon-Core (stdlib only) calls this over HTTP from its background analysis pass; nothing here
is on a request path the browser waits for.

Endpoints
  GET  /health   -> {"status":"ok","models":bool}
  GET  /status   -> {"status":"ok","models":bool,"model":str,"queue":int,"busy":bool,
                     "analysed":int,"errors":int,"roots":[...],"uptime":int}
  POST /analyze  {"path": "<absolute path inside this container>"}
                 -> {"bpm":float,"bpmConfidence":float,"key":str,"scale":str,"keyStrength":float,
                     "styles":[{"name":str,"p":float}, ...top 5],"danceability":float,
                     "embedding":"<base64 of float32 little-endian, mean-pooled, 1280-d>",
                     "dims":1280,"model":str,"duration":float,"analysedSeconds":float,"version":1}
  Errors: {"status":"error","error":msg} with 400 (bad body / path outside the library roots),
  404 (not an existing regular file), 422 (the file could not be decoded/analysed),
  503 (models not loaded).

The path must resolve (after symlinks) inside one of ESSENTIA_LIBRARY_ROOTS: this service reads
files, so nothing else is opened. The models are baked into the image at build time
(`python3 essentia_api.py --fetch-models DIR`) and loaded ONCE at process start; analyses run one
at a time (TensorFlow sessions are not shared across threads here, and the box has other work).

Auth: /status and /analyze need X-Neon-Internal equal to NEON_INTERNAL_TOKEN (the same shared
secret and rule as the fp-gate: at least 16 characters, no default; unset or shorter = both routes
answer 503, a wrong value 403). Neon-Core sends it. /health stays open.

Config by environment:
  ESSENTIA_API_PORT       listen port                    (default 9094)
  ESSENTIA_LIBRARY_ROOTS  allowed roots, ':'-separated    (default /music) — must mirror the paths
                          Neon-Core uses (its library.paths), since the Core sends ITS paths
  ESSENTIA_MODELS         model directory                (default /models)
  ESSENTIA_MAX_SECONDS    analyse at most this much audio per track (default 900; longer files
                          are analysed from the start, so a 2-hour mix cannot pin the CPU for long)
  NEON_INTERNAL_TOKEN     shared secret with Neon-Core (see Auth above)
"""
import base64
import hmac
import json
import os
import sys
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = int(os.environ.get("ESSENTIA_API_PORT") or "9094")
ROOTS = [r for r in (os.environ.get("ESSENTIA_LIBRARY_ROOTS") or "/music").split(":") if r.strip()]
MODELS_DIR = os.environ.get("ESSENTIA_MODELS") or "/models"
MAX_SECONDS = float(os.environ.get("ESSENTIA_MAX_SECONDS") or "900")
MAX_BODY = 64 * 1024
INTERNAL_HEADER = "X-Neon-Internal"       # same header, token and minimum as fp_gate.py
INTERNAL_TOKEN_MIN = 16
INTERNAL_TOKEN = (os.environ.get("NEON_INTERNAL_TOKEN") or "").strip()
VERSION = 1
TOP_STYLES = 5

MODEL_BASE = "https://essentia.upf.edu/models/"
MODEL_FILES = {
    "embedding": "feature-extractors/discogs-effnet/discogs-effnet-bs64-1.pb",
    "genre": "classification-heads/genre_discogs400/genre_discogs400-discogs-effnet-1.pb",
    "genre_json": "classification-heads/genre_discogs400/genre_discogs400-discogs-effnet-1.json",
    "dance": "classification-heads/danceability/danceability-discogs-effnet-1.pb",
    "dance_json": "classification-heads/danceability/danceability-discogs-effnet-1.json",
}
MODEL_NAME = "discogs-effnet-bs64-1"
EMBED_DIMS = 1280
# Node names MEASURED on these graphs. The documented defaults (model/Placeholder → model/Softmax)
# fail; they are kept only as the last fallback, tried at startup against a dummy embedding.
HEAD_NODES = (("serving_default_model_Placeholder", "PartitionedCall"),
              ("serving_default_model_Placeholder", "PartitionedCall:0"),
              ("model/Placeholder", "model/Softmax"))


def log(msg):
    print(msg, file=sys.stdout, flush=True)


# ── Models ───────────────────────────────────────────────────────────────────

def fetch_models(dest):
    """Build-time only: download the model files into dest (stdlib urllib: the image has no curl)."""
    os.makedirs(dest, exist_ok=True)
    for rel in MODEL_FILES.values():
        out = os.path.join(dest, os.path.basename(rel))
        if os.path.isfile(out) and os.path.getsize(out) > 0:
            continue
        tmp = out + ".part"
        log("fetch %s" % (MODEL_BASE + rel))
        urllib.request.urlretrieve(MODEL_BASE + rel, tmp)
        if os.path.getsize(tmp) == 0:
            raise SystemExit("empty download: %s" % rel)
        if out.endswith(".json"):
            with open(tmp, "r", encoding="utf-8") as f:
                json.load(f)                       # fail the build on a bad file, not at runtime
        os.replace(tmp, out)
        log("  -> %s (%d bytes)" % (out, os.path.getsize(out)))


def model_path(key):
    return os.path.join(MODELS_DIR, os.path.basename(MODEL_FILES[key]))


class Models:
    """Every Essentia object, constructed once and reused for every track."""

    def __init__(self):
        import numpy as np
        from essentia.standard import (KeyExtractor, MonoLoader, RhythmExtractor2013,
                                       TensorflowPredict2D, TensorflowPredictEffnetDiscogs)
        self.np = np
        self.MonoLoader = MonoLoader                # a loader is per-file (filename is a parameter)
        self.rhythm = RhythmExtractor2013(method="multifeature")
        self.key = KeyExtractor()
        self.embed = TensorflowPredictEffnetDiscogs(graphFilename=model_path("embedding"),
                                                    output="PartitionedCall:1")
        with open(model_path("genre_json"), "r", encoding="utf-8") as f:
            self.genre_labels = list(json.load(f)["classes"])
        with open(model_path("dance_json"), "r", encoding="utf-8") as f:
            dance_classes = [str(c).lower() for c in json.load(f).get("classes") or []]
        self.dance_index = dance_classes.index("danceable") if "danceable" in dance_classes else 0
        self.genre = self._head(TensorflowPredict2D, model_path("genre"), len(self.genre_labels))
        self.dance = self._head(TensorflowPredict2D, model_path("dance"), max(2, len(dance_classes)))

    def _head(self, cls, graph, n_out):
        """A classification head over the embedding, with the first node names that work."""
        dummy = self.np.zeros((1, EMBED_DIMS), dtype=self.np.float32)
        last = None
        for inp, out in HEAD_NODES:
            try:
                head = cls(graphFilename=graph, input=inp, output=out)
                res = head(dummy)
                if res.shape[-1] != n_out:
                    raise ValueError("output width %d, expected %d" % (res.shape[-1], n_out))
                log("head %s: input=%s output=%s" % (os.path.basename(graph), inp, out))
                return head
            except Exception as e:  # noqa: BLE001 - try the next node pair
                last = e
        raise RuntimeError("no working node names for %s: %s" % (os.path.basename(graph), last))

    def analyse(self, path):
        np = self.np
        a44 = self.MonoLoader(filename=path, sampleRate=44100)()   # RhythmExtractor wants 44.1 kHz
        duration = len(a44) / 44100.0
        if len(a44) < 44100:
            raise ValueError("less than one second of audio")
        a44 = a44[:int(MAX_SECONDS * 44100)]
        bpm, _beats, conf, _, _ = self.rhythm(a44)
        key, scale, strength = self.key(a44)
        del a44
        a16 = self.MonoLoader(filename=path, sampleRate=16000, resampleQuality=4)()   # models: 16 kHz
        a16 = a16[:int(MAX_SECONDS * 16000)]
        analysed = len(a16) / 16000.0
        emb = self.embed(a16)                                          # (N, 1280)
        del a16
        if emb.ndim != 2 or emb.shape[0] == 0 or emb.shape[1] != EMBED_DIMS:
            raise ValueError("unexpected embedding shape %r" % (emb.shape,))
        genre = self.genre(emb).mean(axis=0)                           # (400,) mean softmax
        dance = float(self.dance(emb).mean(axis=0)[self.dance_index])
        mean = emb.mean(axis=0).astype("<f4")
        if not np.all(np.isfinite(mean)):
            raise ValueError("non-finite embedding")
        top = np.argsort(genre)[::-1][:TOP_STYLES]
        return {
            "bpm": round(float(bpm), 2), "bpmConfidence": round(float(conf), 3),
            "key": str(key), "scale": str(scale), "keyStrength": round(float(strength), 3),
            "styles": [{"name": self.genre_labels[i], "p": round(float(genre[i]), 4)} for i in top],
            "danceability": round(dance, 4),
            "embedding": base64.b64encode(mean.tobytes()).decode("ascii"),
            "dims": EMBED_DIMS, "model": MODEL_NAME,
            "duration": round(duration, 2), "analysedSeconds": round(analysed, 2), "version": VERSION,
        }


# ── State ────────────────────────────────────────────────────────────────────

_models = None
_models_error = None
_work = threading.Lock()          # one analysis at a time
_state_lock = threading.Lock()
_state = {"queue": 0, "busy": False, "analysed": 0, "errors": 0}
_started = time.time()


def load_models():
    global _models, _models_error
    t0 = time.monotonic()
    try:
        _models = Models()
        log("models loaded in %.1fs (%s, %d styles)" % (time.monotonic() - t0, MODEL_NAME,
                                                        len(_models.genre_labels)))
    except Exception as e:  # noqa: BLE001 - served as 503, the process stays up for /health
        _models_error = "%s: %s" % (type(e).__name__, e)
        log("ERROR  models not loaded: %s" % _models_error)


def resolve_path(path, roots=None):
    """(real_path, None) when path is an absolute path to an existing regular file inside one of
    the roots (after symlinks), else (None, (http_status, reason))."""
    roots = ROOTS if roots is None else roots
    if not isinstance(path, str) or not path.strip():
        return None, (400, "missing path")
    if "\x00" in path or not os.path.isabs(path):
        return None, (400, "path must be absolute")
    real = os.path.realpath(path)
    inside = False
    for root in roots:
        rr = os.path.realpath(root)
        try:
            if os.path.commonpath([rr, real]) == rr and real != rr:
                inside = True
                break
        except ValueError:
            continue
    if not inside:
        return None, (400, "path outside the library root")
    if not os.path.isfile(real):
        return None, (404, "not an existing regular file")
    return real, None


def status_doc():
    with _state_lock:
        st = dict(_state)
    return {"status": "ok", "models": _models is not None, "modelError": _models_error,
            "model": MODEL_NAME, "queue": st["queue"], "busy": st["busy"],
            "analysed": st["analysed"], "errors": st["errors"], "roots": ROOTS,
            "maxSeconds": MAX_SECONDS, "uptime": int(time.time() - _started)}


def analyse(real):
    with _state_lock:
        _state["queue"] += 1                      # waiting for the single analysis slot
    with _work:
        with _state_lock:
            _state["queue"] -= 1
            _state["busy"] = True
        try:
            t0 = time.monotonic()
            out = _models.analyse(real)
            log("ANALYSE %.1fs bpm=%s key=%s %s %r" % (time.monotonic() - t0, out["bpm"], out["key"],
                                                      out["scale"], os.path.basename(real)))
            with _state_lock:
                _state["analysed"] += 1
            return out
        except Exception:
            with _state_lock:
                _state["errors"] += 1
            raise
        finally:
            with _state_lock:
                _state["busy"] = False


# ── HTTP ─────────────────────────────────────────────────────────────────────

class Handler(BaseHTTPRequestHandler):
    server_version = "neontune-essentia/1.0"
    protocol_version = "HTTP/1.1"

    def _send(self, code, obj):
        body = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _error(self, code, msg):
        self._send(code, {"status": "error", "error": msg})

    def log_message(self, fmt, *args):
        log("%s %s" % (self.address_string(), fmt % args))

    def _internal_ok(self):
        """fp_gate.internal_auth's token rule (no session alternative here): NEON_INTERNAL_TOKEN
        must be set (>= 16 chars) or the route answers 503 — never an open fallback, no default;
        X-Neon-Internal must equal it (constant-time) or 403. False = already answered (and the
        connection closed: a refused POST's body is never read)."""
        token = INTERNAL_TOKEN
        if not token or len(token) < INTERNAL_TOKEN_MIN:
            self.close_connection = True
            self._error(503, "NEON_INTERNAL_TOKEN is not set on neontune-essentia (or is shorter than "
                             "%d characters): /status and /analyze are disabled" % INTERNAL_TOKEN_MIN)
            return False
        sent = self.headers.get(INTERNAL_HEADER)
        if sent is None or not hmac.compare_digest(sent.strip().encode("utf-8"), token.encode("utf-8")):
            self.close_connection = True
            self._error(403, "invalid or missing %s token" % INTERNAL_HEADER)
            return False
        return True

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path == "/health":
            self._send(200, {"status": "ok", "models": _models is not None})
        elif path == "/status":
            if self._internal_ok():
                self._send(200, status_doc())
        else:
            self._error(404, "not found")

    def do_POST(self):
        if self.path.split("?", 1)[0] != "/analyze":
            self._error(404, "not found")
            return
        if not self._internal_ok():
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0 or length > MAX_BODY:
            self._error(400, "missing or oversized body")
            return
        try:
            req = json.loads(self.rfile.read(length).decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            self._error(400, "invalid JSON")
            return
        if not isinstance(req, dict):
            self._error(400, "invalid JSON")
            return
        real, err = resolve_path(req.get("path"))
        if err:
            log("REJECT %r: %s" % (req.get("path"), err[1]))
            self._error(*err)
            return
        if _models is None:
            self._error(503, "models not loaded: %s" % (_models_error or "starting"))
            return
        try:
            out = analyse(real)
        except Exception as e:  # noqa: BLE001 - a bad file is this request's problem only
            log("ERROR  %r: %s: %s" % (os.path.basename(real), type(e).__name__, e))
            self._error(422, "analysis failed: %s: %s" % (type(e).__name__, str(e)[:300]))
            return
        try:
            self._send(200, out)
        except (BrokenPipeError, ConnectionResetError):
            pass


def main():
    if len(sys.argv) == 3 and sys.argv[1] == "--fetch-models":
        fetch_models(sys.argv[2])
        return
    load_models()
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    server.daemon_threads = True
    log("neontune-essentia listening on :%d (roots=%s, models=%s, loaded=%s)"
        % (PORT, ":".join(ROOTS), MODELS_DIR, _models is not None))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
