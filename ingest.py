"""Neon-Core ingest: arrivals in /incoming -> the library (or the quarantine), in-process.

Replaces the host-side cron flattener (tools/flatten_incoming.py, deleted). The Core owns this
job and the rights it needs (its own rw mounts); no host script, no cron, no credentials and no
API call to itself.

Per file, one at a time, from a background thread (App.start_background):

    settle      size + mtime unchanged for ingest.settle_seconds (and mtime that old); the
                settle clock is persisted (ingest-state.json in the data dir), so a restart does
                not restart every clock
    tags        read_tags(): stdlib ID3v2/ID3v1, FLAC/Ogg Vorbis comments (Vorbis, Opus), MP4
                atoms, WAV LIST/INFO + "id3 " chunk. Declared tag/block/atom sizes are followed
                (seeking past pictures), never a fixed window; then the filename "Artist - Title"
    name        "Artist - Title.ext", sanitised, a free name chosen without overwriting
    verdict     fp-gate POST /api/analyze (peaks + fingerprint + verdict), X-Neon-Internal
    ALLOW       fp-gate POST /api/index for the DESTINATION path (wave first), then the move
                into ingest.destination (fp_lib.move_file, no-overwrite)
    RELATED /   moved to ingest.quarantine_path with a <name>.reason.json sidecar (the fp-gate's
    DUPLICATE   sidecar format); no library entry
    scan        after a pass that placed anything: self.scanner.request(), in-process; the
                scanner's analysis pass then does LUFS and Essentia

The gate unreachable, refusing auth, or misconfigured -> the file stays exactly where it is
and is retried next poll; nothing is ever imported without its waveform step. Only a 422 from
/api/analyze (the gate is up but cannot decode THIS file) quarantines it as "error".

Stdlib only (plus fp_lib.move_file, which is stdlib and already in the Core image).
"""
import json
import logging
import os
import re
import struct
import threading
import time
import unicodedata
import urllib.error
import urllib.request

import fp_lib

log = logging.getLogger("neon-core.ingest")

EXTENSIONS = (".mp3", ".flac", ".ogg", ".opus", ".m4a", ".wav")
IGNORED_SUFFIXES = (".part", ".tmp", ".!ut", ".fptmp", ".incomplete")
INTERNAL_HEADER = "X-Neon-Internal"
SIDECAR = ".reason.json"

DEFAULTS = {"ingest.enabled": True, "ingest.path": "/incoming", "ingest.settle_seconds": 120,
            "ingest.quarantine_path": "/incoming/.quarantine", "ingest.poll_seconds": 30,
            "ingest.destination": "/music"}

# ---------------------------------------------------------------------------
# Tag reader. Every container format below states its own sizes: an ID3v2 tag its total size,
# a FLAC metadata block / MP4 atom / RIFF chunk its length. We follow them, reading at most
# these caps, and SEEK past what we do not need (APIC / PICTURE / covr / audio). A cover image
# of any size before the text frames can therefore not hide them — the 4 KB window the host
# script used could.
# ---------------------------------------------------------------------------
MAX_ID3_BYTES = 64 * 1024 * 1024     # a whole ID3v2 tag, pictures included
MAX_BLOCK_BYTES = 16 * 1024 * 1024   # one FLAC VORBIS_COMMENT / Ogg comment packet / MP4 item
MAX_OGG_PAGES = 4096


def _strip(v):
    if not isinstance(v, str):
        return ""
    v = v.split("\x00", 1)[0]            # ID3v2.4 multi-value: the first one
    return re.sub(r"\s+", " ", v).strip()


def _syncsafe(b):
    return (b[0] & 0x7F) << 21 | (b[1] & 0x7F) << 14 | (b[2] & 0x7F) << 7 | (b[3] & 0x7F)


def _unsync(b):
    return b.replace(b"\xff\x00", b"\xff")


def _id3_text(data):
    """ID3v2 text frame payload -> str."""
    if not data:
        return ""
    enc, body = data[0], data[1:]
    try:
        if enc == 0:
            return body.decode("latin-1")
        if enc == 1:                       # UTF-16 with BOM
            if body[:2] in (b"\xff\xfe", b"\xfe\xff"):
                return body.decode("utf-16")
            return body.decode("utf-16-le")
        if enc == 2:
            return body.decode("utf-16-be")
        if enc == 3:
            return body.decode("utf-8")
    except UnicodeDecodeError:
        return body.decode("latin-1", "replace")
    return body.decode("latin-1", "replace")


ID3_WANT = {"TIT2": "title", "TPE1": "artist", "TPE2": "albumartist",
            "TT2": "title", "TP1": "artist", "TP2": "albumartist"}


def parse_id3v2(tag):
    """`tag` = the whole ID3v2 tag (10-byte header + body). Returns {title, artist, albumartist}
    for the frames present. Handles v2.2/v2.3/v2.4, whole-tag and per-frame unsynchronisation,
    the extended header, the data-length indicator, and v2.4 tags written with plain (not
    syncsafe) frame sizes (a common tagger bug: retried with plain sizes)."""
    if len(tag) < 10 or tag[:3] != b"ID3":
        return {}
    major, flags = tag[3], tag[5]
    body = tag[10:10 + _syncsafe(tag[6:10])]
    if major < 4 and flags & 0x80:
        body = _unsync(body)
    pos = 0
    if flags & 0x40 and major >= 3:        # extended header
        if len(body) < 4:
            return {}
        pos = _syncsafe(body[:4]) if major == 4 else 4 + struct.unpack(">I", body[:4])[0]
    out = _id3_frames(body, pos, major, syncsafe=(major == 4))
    if major == 4 and not out:
        out = _id3_frames(body, pos, major, syncsafe=False)
    return out


def _id3_frames(body, pos, major, syncsafe):
    out = {}
    idlen, hdr = (3, 6) if major == 2 else (4, 10)
    while pos + hdr <= len(body):
        fid = body[pos:pos + idlen]
        if not fid.strip(b"\x00") or not all(48 <= c <= 57 or 65 <= c <= 90 for c in fid):
            break                           # padding, or garbage: end of frames
        if major == 2:
            size = int.from_bytes(body[pos + 3:pos + 6], "big")
            fflags = 0
        else:
            raw = body[pos + 4:pos + 8]
            size = _syncsafe(raw) if syncsafe else struct.unpack(">I", raw)[0]
            fflags = struct.unpack(">H", body[pos + 8:pos + 10])[0]
        start, end = pos + hdr, pos + hdr + size
        if end > len(body):
            break
        name = fid.decode("ascii")
        key = ID3_WANT.get(name)
        if key and key not in out:
            data = body[start:end]
            skip = False
            if major == 4:
                if fflags & 0x0001:         # data length indicator
                    data = data[4:]
                if fflags & 0x0002:         # unsynchronised frame
                    data = _unsync(data)
                skip = bool(fflags & 0x000C)    # compressed / encrypted
            elif major == 3:
                skip = bool(fflags & 0x00C0)
            if not skip:
                v = _strip(_id3_text(data))
                if v:
                    out[key] = v
        pos = end
    return out


def parse_id3v1(tail):
    """The last 128 bytes of a file. Returns {title, artist} when a TAG block is there."""
    if len(tail) < 128 or tail[-128:-125] != b"TAG":
        return {}
    t = tail[-128:]
    out = {}
    for key, a, b in (("title", 3, 33), ("artist", 33, 63)):
        v = _strip(t[a:b].rstrip(b"\x00 ").decode("latin-1"))
        if v:
            out[key] = v
    return out


def parse_vorbis_comment(data):
    """A Vorbis comment structure (FLAC VORBIS_COMMENT body, or an Ogg comment packet after
    its magic). Keys are case-insensitive; the first value of each wins."""
    out = {}
    try:
        n = struct.unpack("<I", data[:4])[0]
        pos = 4 + n
        count = struct.unpack("<I", data[pos:pos + 4])[0]
        pos += 4
        for _ in range(min(count, 100000)):
            ln = struct.unpack("<I", data[pos:pos + 4])[0]
            pos += 4
            item = data[pos:pos + ln]
            pos += ln
            if len(item) < ln:
                break
            k, sep, v = item.partition(b"=")
            if not sep:
                continue
            key = {"TITLE": "title", "ARTIST": "artist", "ALBUMARTIST": "albumartist",
                   "ALBUM ARTIST": "albumartist"}.get(k.decode("ascii", "replace").upper())
            if key and key not in out:
                val = _strip(v.decode("utf-8", "replace"))
                if val:
                    out[key] = val
    except struct.error:
        pass                                # truncated: keep what we have
    return out


def _read_id3v2_at(f, offset):
    """The whole ID3v2 tag at `offset` (capped), or b"" if there is none."""
    f.seek(offset)
    hdr = f.read(10)
    if len(hdr) < 10 or hdr[:3] != b"ID3":
        return b""
    size = _syncsafe(hdr[6:10]) + (10 if hdr[5] & 0x10 else 0)   # + footer
    return hdr + f.read(min(size, MAX_ID3_BYTES))


def _flac(f, offset):
    f.seek(offset + 4)
    while True:
        h = f.read(4)
        if len(h) < 4:
            return {}
        last, btype, ln = h[0] & 0x80, h[0] & 0x7F, int.from_bytes(h[1:4], "big")
        if btype == 4:
            return parse_vorbis_comment(f.read(min(ln, MAX_BLOCK_BYTES)))
        f.seek(ln, os.SEEK_CUR)              # STREAMINFO, PICTURE, PADDING, ...: skipped
        if last:
            return {}


def _ogg(f, offset):
    """Reassemble the first logical stream's packets until the comment header (packet 1)."""
    f.seek(offset)
    packets, cur, serial, total = [], b"", None, 0
    for _ in range(MAX_OGG_PAGES):
        h = f.read(27)
        if len(h) < 27 or h[:4] != b"OggS":
            break
        ser = h[14:18]
        segs = f.read(h[26])
        body = f.read(sum(segs))
        if serial is None:
            serial = ser
        if ser != serial:
            continue
        p = 0
        for s in segs:
            cur += body[p:p + s]
            p += s
            if s < 255:
                packets.append(cur)
                cur = b""
                if len(packets) >= 2:
                    break
        total += len(body)
        if len(packets) >= 2 or total > MAX_BLOCK_BYTES:
            break
    if len(packets) < 2:
        return {}
    pk = packets[1]
    if pk[:7] == b"\x03vorbis":
        return parse_vorbis_comment(pk[7:])
    if pk[:8] == b"OpusTags":
        return parse_vorbis_comment(pk[8:])
    return {}


def _atoms(f, start, end):
    """(type, content_start, content_end) for each atom in [start, end), by seeking."""
    pos = start
    while pos + 8 <= end:
        f.seek(pos)
        h = f.read(8)
        if len(h) < 8:
            return
        size, typ = struct.unpack(">I", h[:4])[0], h[4:8]
        hl = 8
        if size == 1:
            ext = f.read(8)
            if len(ext) < 8:
                return
            size, hl = struct.unpack(">Q", ext)[0], 16
        elif size == 0:
            size = end - pos
        if size < hl or pos + size > end:
            return
        yield typ, pos + hl, pos + size
        pos += size


MP4_WANT = {b"\xa9nam": "title", b"\xa9ART": "artist", b"aART": "albumartist"}


def _mp4(f, size):
    def child(start, end, name):
        for typ, a, b in _atoms(f, start, end):
            if typ == name:
                return a, b
        return None

    moov = child(0, size, b"moov")
    if not moov:
        return {}
    for path in ((b"udta", b"meta"), (b"meta",)):
        span = moov
        for name in path:
            span = child(span[0], span[1], name) if span else None
        if not span:
            continue
        a, b = span
        f.seek(a)
        probe = f.read(12)
        if probe[4:8] != b"hdlr":           # ISO full box: 4 bytes version/flags first
            a += 4
        ilst = child(a, b, b"ilst")
        if not ilst:
            continue
        out = {}
        for typ, ia, ib in _atoms(f, ilst[0], ilst[1]):
            key = MP4_WANT.get(typ)
            if not key or key in out:
                continue                    # covr and friends: never read
            for dtyp, da, db in _atoms(f, ia, ib):
                if dtyp != b"data" or db - da < 8:
                    continue
                f.seek(da)
                d = f.read(min(db - da, MAX_BLOCK_BYTES))
                kind = int.from_bytes(d[1:4], "big")
                enc = "utf-16-be" if kind == 2 else "utf-8"
                v = _strip(d[8:].decode(enc, "replace"))
                if v:
                    out[key] = v
                break
        if out:
            return out
    return {}


def _wav(f, size):
    out = {}
    pos = 12
    while pos + 8 <= size:
        f.seek(pos)
        h = f.read(8)
        if len(h) < 8:
            break
        cid, ln = h[:4], struct.unpack("<I", h[4:8])[0]
        if cid == b"LIST":
            data = f.read(min(ln, MAX_BLOCK_BYTES))
            if data[:4] == b"INFO":
                p = 4
                while p + 8 <= len(data):
                    sid, sl = data[p:p + 4], struct.unpack("<I", data[p + 4:p + 8])[0]
                    key = {b"INAM": "title", b"IART": "artist"}.get(sid)
                    raw = data[p + 8:p + 8 + sl]
                    if key and key not in out:
                        try:
                            v = raw.decode("utf-8")
                        except UnicodeDecodeError:
                            v = raw.decode("latin-1")
                        v = _strip(v)
                        if v:
                            out[key] = v
                    p += 8 + sl + (sl & 1)
        elif cid in (b"id3 ", b"ID3 "):
            for k, v in parse_id3v2(f.read(min(ln, MAX_ID3_BYTES))).items():
                out.setdefault(k, v)
        pos += 8 + ln + (ln & 1)             # the "data" chunk is seeked over, never read
    return out


def read_file_tags(path):
    """Tags from the file itself: {"title", "artist"[, "albumartist"]} for what was found."""
    size = os.path.getsize(path)
    with open(path, "rb") as f:
        head = f.read(12)
        offset, id3 = 0, {}
        if head[:3] == b"ID3":
            tag = _read_id3v2_at(f, 0)
            id3 = parse_id3v2(tag)
            offset = len(tag)               # a FLAC/whatever may follow a (non-standard) ID3
            f.seek(offset)
            head = f.read(12)
        out = {}
        if head[:4] == b"fLaC":
            out = _flac(f, offset)
        elif head[:4] == b"OggS":
            out = _ogg(f, offset)
        elif head[:4] == b"RIFF" and head[8:12] == b"WAVE":
            out = _wav(f, size)
        elif head[4:8] == b"ftyp":
            out = _mp4(f, size)
        for k, v in id3.items():
            out.setdefault(k, v)
        if not (out.get("title") and (out.get("artist") or out.get("albumartist"))) and size >= 128:
            f.seek(size - 128)
            for k, v in parse_id3v1(f.read(128)).items():
                out.setdefault(k, v)
    return out


_TRACKNO = re.compile(r"^\d{1,3}\s*(?:[.)_-]\s*|\s)")


def parse_filename(path):
    """'Artist - Title.ext' (optionally '01 - Artist - Title', '01. Artist - Title',
    'Artist_-_Title') -> (artist, title); ("", "") when the name has no ' - '."""
    stem = os.path.splitext(os.path.basename(path))[0]
    if " " not in stem and "_" in stem:
        stem = stem.replace("_", " ")
    stem = re.sub(r"\s+", " ", stem).strip()
    parts = stem.split(" - ")
    if len(parts) >= 3 and parts[0].strip().isdigit():
        parts = parts[1:]
    elif len(parts) >= 2:
        m = _TRACKNO.match(parts[0])
        if m and parts[0][m.end():].strip():
            parts[0] = parts[0][m.end():]
    if len(parts) < 2:
        return "", ""
    artist, title = parts[0].strip(), " - ".join(parts[1:]).strip()
    return (artist, title) if artist and title else ("", "")


def read_tags(path):
    """(artist, title, source): source is "tags", "tags+filename", "filename" or None (nothing
    usable: artist and title are then "")."""
    try:
        t = read_file_tags(path)
    except (OSError, ValueError, struct.error) as e:
        log.warning("ingest: cannot read tags of %s: %s", path, e)
        t = {}
    artist = t.get("artist") or t.get("albumartist") or ""
    title = t.get("title") or ""
    if artist and title:
        return artist, title, "tags"
    fa, ft = parse_filename(path)
    if fa and ft:
        src = "tags+filename" if (artist or title) else "filename"
        return artist or fa, title or ft, src
    return "", "", None


# ---------------------------------------------------------------------------
# Naming
# ---------------------------------------------------------------------------
NAME_MAX_BYTES = 200        # leaves room for " (NNN)" + ".ext" + a ".fptmp" temp under 255


def clean_part(s):
    """One name component: no path separators, no control/format characters, no leading dots."""
    s = unicodedata.normalize("NFC", s or "")
    s = "".join(" " if unicodedata.category(c) in ("Cc", "Cf", "Zl", "Zp") else c for c in s)
    s = s.replace("/", "-").replace("\\", "-")
    s = re.sub(r"\s+", " ", s).strip().lstrip(".").strip()
    return s


def safe_name(artist, title, ext):
    base = "%s - %s" % (clean_part(artist), clean_part(title))
    raw = base.encode("utf-8")
    if len(raw) > NAME_MAX_BYTES:
        base = raw[:NAME_MAX_BYTES].decode("utf-8", "ignore").rstrip()
    return base + ext.lower()


def free_path(directory, name):
    """directory/name, or 'name (2).ext', 'name (3).ext', ... — the first that does not exist."""
    base, ext = os.path.splitext(name)
    cand, n = os.path.join(directory, name), 1
    while os.path.lexists(cand):
        n += 1
        cand = os.path.join(directory, "%s (%d)%s" % (base, n, ext))
    return cand


# ---------------------------------------------------------------------------
# The fp-gate client
# ---------------------------------------------------------------------------
class GateUnavailable(Exception):
    """Unreachable, refused auth, misconfigured, or a malformed reply: retry later, touch nothing."""


class GateRefused(Exception):
    """The gate is up but cannot process THIS file (HTTP 422 from /api/analyze)."""


class GateClient:
    def __init__(self, url, token, analyze_timeout=900, index_timeout=60):
        self.url = (url or "").strip().rstrip("/")
        self.token = (token or "").strip()
        self.analyze_timeout, self.index_timeout = analyze_timeout, index_timeout

    def problem(self):
        if not self.url:
            return "NEON_CORE_FP_GATE_URL is not set"
        if not self.token:
            return "NEON_INTERNAL_TOKEN is not set"
        return None

    def _post(self, route, body, timeout):
        p = self.problem()
        if p:
            raise GateUnavailable(p)
        req = urllib.request.Request(self.url + route, data=json.dumps(body).encode("utf-8"),
                                     method="POST", headers={"Content-Type": "application/json",
                                                             INTERNAL_HEADER: self.token})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                doc = json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            try:
                msg = json.loads(e.read().decode("utf-8")).get("error")
            except Exception:
                msg = None
            msg = "HTTP %d%s" % (e.code, ": %s" % msg if msg else "")
            if e.code == 422:
                raise GateRefused(msg)
            raise GateUnavailable(msg)
        except (urllib.error.URLError, OSError, ValueError) as e:
            raise GateUnavailable("%s: %s" % (type(e).__name__, e))
        if not isinstance(doc, dict):
            raise GateUnavailable("malformed reply")
        return doc

    def analyze(self, path):
        doc = self._post("/api/analyze", {"path": path}, self.analyze_timeout)
        if doc.get("verdict") not in ("ALLOW", "RELATED", "DUPLICATE") or \
                not isinstance(doc.get("peaks"), str) or not isinstance(doc.get("fingerprint"), str):
            raise GateUnavailable("malformed /api/analyze reply")
        return doc

    def index(self, body):
        doc = self._post("/api/index", body, self.index_timeout)
        if doc.get("status") != "ok":
            raise GateUnavailable("malformed /api/index reply")
        return doc


# ---------------------------------------------------------------------------
# The pass
# ---------------------------------------------------------------------------
def _inside(root, path, strict=True):
    r, p = os.path.realpath(root), os.path.realpath(path)
    try:
        common = os.path.commonpath([r, p]) == r
    except ValueError:
        return False
    return common and (p != r or not strict)


class Ingester:
    """One instance per App. `settings()` returns the ingest.* keys plus library.paths;
    `gate` is a GateClient (tests inject a fake); `scanner_obj.request()` is the scan hook."""

    def __init__(self, state_path, scanner_obj=None, settings=None, gate=None, clock=time.time):
        self.state_path = state_path
        self.scanner = scanner_obj
        self._settings = settings or (lambda: dict(DEFAULTS))
        self.gate = gate
        self.clock = clock
        self.stop = threading.Event()
        self._lock = threading.Lock()
        self.seen = {}       # path -> {"size", "mtime", "since"}  (wall clock: survives restarts)
        self.stuck = {}      # path -> [size, mtime]: failed even to quarantine; skip until changed
        self.totals = {"ingested": 0, "quarantined": 0, "errored": 0}
        self.status = {"enabled": None, "current": None, "waiting": 0, "lastPass": None,
                       "gate": None, "problem": None, "lastError": None}
        self._dirty = False
        self._said = set()   # one-shot log lines (misconfiguration), so a poll does not spam
        self._load()

    # --- persisted state ------------------------------------------------
    def _load(self):
        try:
            with open(self.state_path, encoding="utf-8") as f:
                doc = json.load(f)
        except FileNotFoundError:
            return
        except (OSError, ValueError) as e:
            log.warning("ingest: ignoring unreadable state %s: %s", self.state_path, e)
            return
        if isinstance(doc, dict):
            self.seen = {k: v for k, v in (doc.get("seen") or {}).items() if isinstance(v, dict)}
            self.stuck = {k: v for k, v in (doc.get("stuck") or {}).items() if isinstance(v, list)}
            for k in self.totals:
                if isinstance((doc.get("totals") or {}).get(k), int):
                    self.totals[k] = doc["totals"][k]

    def _save(self):
        if not self._dirty:
            return
        tmp = self.state_path + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"version": 1, "seen": self.seen, "stuck": self.stuck,
                           "totals": self.totals}, f)
            os.replace(tmp, self.state_path)
            self._dirty = False
        except OSError as e:
            log.warning("ingest: cannot write state %s: %s", self.state_path, e)

    # --- status (GET /api/processing) ------------------------------------
    def snapshot(self):
        with self._lock:
            return dict(self.status, **self.totals)

    def _set(self, **kw):
        with self._lock:
            self.status.update(kw)

    def _count(self, key):
        with self._lock:
            self.totals[key] += 1
        self._dirty = True

    def _once(self, key, level, msg, *args):
        if key not in self._said:
            self._said.add(key)
            log.log(level, msg, *args)

    # --- configuration --------------------------------------------------
    def settings(self):
        return {**DEFAULTS, **(self._settings() or {})}

    @staticmethod
    def config_problem(cfg):
        """A reason the pass must not run, or None. The library and the arrivals must not
        overlap, and placed files must land where the scanner looks."""
        src, dst, q = cfg["ingest.path"], cfg["ingest.destination"], cfg["ingest.quarantine_path"]
        libs = [p for p in (cfg.get("library.paths") or []) if isinstance(p, str)]
        for p in (src, dst, q):
            if not isinstance(p, str) or not os.path.isabs(p):
                return "ingest paths must be absolute"
        if not os.path.isdir(src):
            return "ingest.path %s does not exist (is the /incoming mount there?)" % src
        if not os.path.isdir(dst):
            return "ingest.destination %s does not exist" % dst
        for lib in libs:
            if _inside(lib, src, strict=False) or _inside(src, lib, strict=False):
                return "ingest.path %s overlaps the library root %s" % (src, lib)
            if _inside(lib, q, strict=False):
                return "ingest.quarantine_path %s is inside the library root %s" % (q, lib)
        if libs and not any(_inside(lib, dst, strict=False) for lib in libs):
            return "ingest.destination %s is not inside library.paths %s" % (dst, libs)
        return None

    # --- scanning -------------------------------------------------------
    @staticmethod
    def candidates(root, quarantine):
        q = os.path.realpath(quarantine)
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = sorted(d for d in dirnames if not d.startswith(".")
                                 and os.path.realpath(os.path.join(dirpath, d)) != q
                                 and not os.path.islink(os.path.join(dirpath, d)))
            for f in sorted(filenames):
                low = f.lower()
                if f.startswith(".") or low.endswith(IGNORED_SUFFIXES) or not low.endswith(EXTENSIONS):
                    continue
                p = os.path.join(dirpath, f)
                if not os.path.islink(p):
                    yield p

    def ready(self, path, now, settle):
        """True once size + mtime have been unchanged for `settle` seconds AND the mtime is that
        old. The settle clock (since) is wall-clock and persisted: a restart keeps it."""
        try:
            st = os.stat(path)
        except OSError:
            self.seen.pop(path, None)
            return False
        key = [st.st_size, st.st_mtime]
        if self.stuck.get(path) == key:
            return False
        if path in self.stuck:                 # it changed: give it another chance
            self.stuck.pop(path)
            self._dirty = True
        prev = self.seen.get(path)
        if prev is None or [prev.get("size"), prev.get("mtime")] != key:
            prev = self.seen[path] = {"size": st.st_size, "mtime": st.st_mtime, "since": now}
            self._dirty = True
        return now - prev["since"] >= settle and now - st.st_mtime >= settle

    def tick(self):
        """One poll. Returns a summary dict (tests); the state is persisted at the end."""
        cfg = self.settings()
        summary = {"ingested": 0, "quarantined": 0, "errored": 0, "waiting": 0, "skipped": None}
        if not cfg["ingest.enabled"]:
            self._set(enabled=False, current=None, waiting=0, problem=None)
            summary["skipped"] = "disabled"
            return summary
        problem = self.config_problem(cfg)
        if problem:
            self._once(("cfg", problem), logging.ERROR, "ingest: not running: %s", problem)
            self._set(enabled=True, problem=problem, current=None)
            summary["skipped"] = "misconfigured"
            return summary
        self._set(enabled=True, problem=None)
        root, settle = cfg["ingest.path"], int(cfg["ingest.settle_seconds"])
        now = self.clock()
        present, ready = set(), []
        for p in self.candidates(root, cfg["ingest.quarantine_path"]):
            present.add(p)
            if self.ready(p, now, settle):
                ready.append(p)
        self.sweep_empty_dirs(root, cfg["ingest.quarantine_path"], settle, now)
        for d in (self.seen, self.stuck):
            for p in [p for p in d if p not in present]:
                d.pop(p, None)
                self._dirty = True
        gate_problem = self.gate.problem() if self.gate is not None else "no fp-gate client"
        if gate_problem:
            if ready:
                self._once(("gate", gate_problem), logging.ERROR,
                           "ingest: %s — %d file(s) wait in %s, nothing is moved", gate_problem,
                           len(ready), root)
            self._set(gate=gate_problem, waiting=len(ready), current=None, lastPass=int(now))
            summary["waiting"] = len(ready)
            self._save()
            return summary
        placed = 0
        for i, p in enumerate(ready):
            if self.stop.is_set():
                break
            r = self.process(p, cfg)
            if r in summary:
                summary[r] += 1
            if r == "ingested":
                placed += 1
            elif r == "waiting":                  # the gate went away: stop hammering it
                summary["waiting"] = len(ready) - i
                break
        self._set(current=None, waiting=summary["waiting"], lastPass=int(self.clock()))
        self._save()
        if placed and self.scanner is not None:
            # in-process scan request through the scanner object: no API, no credential
            self.scanner.request(full=False, reason="ingest")
        return summary

    # --- one file -------------------------------------------------------
    def process(self, path, cfg):
        """Returns "ingested", "quarantined", "errored", "waiting" or "reset"."""
        rel = os.path.relpath(path, cfg["ingest.path"])
        self._set(current={"name": rel, "stage": "tags", "since": int(self.clock())})
        try:
            st0 = os.stat(path)
            artist, title, source = read_tags(path)
            if source is None:
                log.error("ingest: NO TAGS: %s has no usable artist/title tags and its name is not "
                          "'Artist - Title' — quarantined as untagged", rel)
                return self._quarantine(path, cfg, "untagged", st0.st_size,
                                        message="no usable artist/title tags and no 'Artist - Title' "
                                                "filename")
            ext = os.path.splitext(path)[1].lower()
            dest = free_path(cfg["ingest.destination"], safe_name(artist, title, ext))
            self._set(current={"name": rel, "stage": "fingerprint", "since": int(self.clock())})
            try:
                doc = self.gate.analyze(path)
            except GateUnavailable as e:
                log.warning("ingest: fp-gate unavailable (%s): %s stays in place, retried next poll",
                            e, rel)
                self._set(gate="unavailable: %s" % e, lastError=str(e))
                return "waiting"
            except GateRefused as e:
                log.error("ingest: fp-gate cannot process %s (%s): quarantined as error", rel, e)
                return self._quarantine(path, cfg, "error", st0.st_size, message=str(e), errored=True)
            self._set(gate="ok")
            st1 = os.stat(path)
            if (st0.st_size, st0.st_mtime) != (st1.st_size, st1.st_mtime):
                log.info("ingest: %s changed while it was analysed; waiting for it to settle again", rel)
                self.seen.pop(path, None)
                self._dirty = True
                return "reset"
            verdict, bm = doc["verdict"], doc.get("bestMatch")
            bm = bm if isinstance(bm, dict) else None
            score = bm.get("score") if bm else None
            if verdict != "ALLOW" and bm and bm.get("path") == dest and not os.path.lexists(dest):
                # our own row from an attempt that indexed but never moved (crash, failed move)
                log.info("ingest: %s matches its own pending index row %s; continuing", rel, dest)
                verdict = "ALLOW"
            if verdict == "ALLOW":
                return self._allow(path, rel, dest, doc, artist, title, source, st1)
            return self._quarantine(path, cfg, verdict.lower(), st1.st_size, score=score, match=bm)
        except Exception as e:
            log.exception("ingest: %s failed", rel)
            self._set(lastError="%s: %s" % (type(e).__name__, e))
            self._mark_stuck(path)
            self._count("errored")
            return "errored"
        finally:
            self._set(current=None)

    def _allow(self, path, rel, dest, doc, artist, title, source, st):
        self._set(current={"name": rel, "stage": "wave", "since": int(self.clock())})
        body = {"path": dest, "peaks": doc["peaks"], "fingerprint": doc["fingerprint"],
                "duration": doc.get("duration") or 0, "artist": artist, "title": title,
                "size": st.st_size, "mtime": st.st_mtime}
        try:
            self.gate.index(body)                  # Wave BEFORE Library: strict
        except (GateUnavailable, GateRefused) as e:
            log.warning("ingest: fp-gate could not index %s (%s): %s stays in place, retried next "
                        "poll", dest, e, rel)
            self._set(gate="index failed: %s" % e, lastError=str(e))
            return "waiting"
        self._set(current={"name": rel, "stage": "library", "since": int(self.clock())})
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        try:
            fp_lib.move_file(path, dest, overwrite=False)
        except FileExistsError:
            log.warning("ingest: %s appeared while %s was processed; retried next poll", dest, rel)
            return "waiting"
        self.seen.pop(path, None)
        self._dirty = True
        self._count("ingested")
        log.info("ingest: ALLOW %s -> %s (%s; %s)", rel, dest, source,
                 "best match %.3f" % doc["bestMatch"]["score"]
                 if isinstance(doc.get("bestMatch"), dict) else "no match")
        return "ingested"

    def _quarantine(self, path, cfg, reason, size, score=None, match=None, message=None,
                    errored=False):
        rel = os.path.relpath(path, cfg["ingest.path"])
        qdir = cfg["ingest.quarantine_path"]
        self._set(current={"name": rel, "stage": "quarantine", "since": int(self.clock())})
        try:
            os.makedirs(qdir, exist_ok=True)
            flat = rel.replace(os.sep, "__")
            base, ext = os.path.splitext(flat)
            name, n = flat, 1
            while os.path.lexists(os.path.join(qdir, name)) or \
                    os.path.lexists(os.path.join(qdir, name + SIDECAR)):
                n += 1
                name = "%s (%d)%s" % (base, n, ext)
            dest = os.path.join(qdir, name)
            fp_lib.move_file(path, dest, overwrite=False)
        except OSError as e:
            log.error("ingest: STUCK %s: %s; quarantine failed too (%s) — left in place until it "
                      "changes", rel, reason, e)
            self._mark_stuck(path)
            self._count("errored")
            return "errored"
        side = {"reason": reason, "score": None if score is None else round(float(score), 4),
                "matched": None if not match else {
                    "artist": match.get("artist"), "title": match.get("title"),
                    "path": match.get("path"),
                    "exists": bool(isinstance(match.get("path"), str) and os.path.exists(match["path"]))},
                "original_path": path, "quarantined_as": dest, "size": size,
                "decided_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "decided_by": "neon-core ingest"}
        if message:
            side["message"] = message
        try:
            with open(dest + SIDECAR + ".tmp", "w", encoding="utf-8") as fh:
                json.dump(side, fh, indent=2)
            os.replace(dest + SIDECAR + ".tmp", dest + SIDECAR)
        except OSError as e:
            log.warning("ingest: quarantined %s but could not write its sidecar: %s", dest, e)
        self.seen.pop(path, None)
        self._dirty = True
        self._count("errored" if errored or reason in ("untagged", "error") else "quarantined")
        log.info("ingest: QUARANTINE %s %s -> %s%s%s", reason.upper(), rel, dest,
                 "" if score is None else " score=%.3f" % float(score),
                 " [match: %s]" % match.get("path") if match else "")
        return "errored" if errored or reason in ("untagged", "error") else "quarantined"

    def _mark_stuck(self, path):
        try:
            st = os.stat(path)
            self.stuck[path] = [st.st_size, st.st_mtime]
            self._dirty = True
        except OSError:
            pass

    @staticmethod
    def sweep_empty_dirs(root, quarantine, settle, now):
        """Remove empty sub-directories of ingest.path (never it, never the quarantine) that have
        been untouched for `settle` seconds — a downloader may have only just created one.
        Bottom-up, so an emptied tree goes in one pass. Returns how many were removed."""
        q = os.path.realpath(quarantine)
        n, emptied = 0, set()      # parents whose mtime WE just bumped by removing a child
        for dirpath, dirnames, filenames in os.walk(root, topdown=False):
            real = os.path.realpath(dirpath)
            if real == os.path.realpath(root) or real == q or real.startswith(q + os.sep) or \
                    os.path.basename(dirpath).startswith("."):
                continue
            try:
                if os.listdir(dirpath):
                    continue
                if dirpath not in emptied and now - os.stat(dirpath).st_mtime < settle:
                    continue
                os.rmdir(dirpath)
                emptied.add(os.path.dirname(dirpath))
                n += 1
            except OSError:
                continue
        return n

    def loop(self):
        while not self.stop.is_set():
            interval = DEFAULTS["ingest.poll_seconds"]
            try:
                interval = int(self.settings().get("ingest.poll_seconds") or interval)
                self.tick()
            except Exception:
                log.exception("ingest: pass failed")
            self.stop.wait(max(5, interval))

