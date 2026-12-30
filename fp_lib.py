"""Neon Tune audio fingerprinting — core.

One decode produces both artifacts:
  * waveform peaks  -> for the now-playing UI
  * chromaprint     -> the track's identity

Library and query both go through the SAME decode (11025 Hz mono, Chromaprint's internal
rate) so their fingerprints are directly comparable.

Used by fp_crawl.py (build/refresh the index) and fp_gate.py (staging arrival gate). Neon-Core
imports it too (scanner.py: the peaks decode; ingest.py: move_file) — keep it stdlib-only
(numpy is optional).
"""
import array
import errno
import itertools
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import wave

try:  # optional: py3-numpy makes peaks fast; the pure-Python path is byte-identical
    import numpy as _np
except ImportError:  # pragma: no cover - depends on image
    _np = None

SR = 11025              # chromaprint's internal sample rate
PEAK_BUCKETS = 1000     # 1 byte per bucket -> ~1 KB per track
TOLERANCE = 2           # allowed bit errors when matching a query hash

# Calibrated on 94 real probes against the full 1,025-track library: any cut 10-50% scored
# 42/42 caught with 0 false positives; the valley between 6.8% and 56.6% is empty.
DUP = 0.50              # >= this = same recording
RELATED = 0.15          # >= this = same song, different version (live take, remaster, ...)
DUP_THRESHOLD = DUP           # aliases kept for callers of the reference implementation
RELATED_THRESHOLD = RELATED

AUDIO_EXTS = (".mp3", ".flac", ".m4a", ".ogg", ".opus", ".wav", ".aac")


# ── decode / analyse ──────────────────────────────────────────────────────────

def decode(path, wav_path):
    """Decode anything ffmpeg reads to mono 11025 Hz 16-bit PCM."""
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-i", path,
         "-ac", "1", "-ar", str(SR), "-c:a", "pcm_s16le", wav_path],
        check=True, capture_output=True)


def _read_pcm(wav_path):
    with wave.open(wav_path, "rb") as w:
        raw = w.readframes(w.getnframes())
    return raw[:len(raw) // 2 * 2]


def _peaks_numpy(raw, buckets):
    a = _np.frombuffer(raw, dtype="<i2").astype(_np.float32)
    if a.size == 0:
        return bytes(buckets)
    per = max(1, a.size // buckets)
    n = min(buckets, a.size // per)
    a = a[:per * n].reshape(-1, per)
    pk = _np.maximum(_np.abs(a.min(axis=1)), _np.abs(a.max(axis=1)))
    # x/32768*255 is exact in float32 for every int16 x (< 2**24 significant bits), so
    # truncating here gives the same bytes as the float64 pure-Python path.
    pk = _np.clip(pk / 32768.0, 0, 1) * 255.0
    out = pk.astype(_np.uint8).tobytes()
    return out + bytes(buckets - len(out))


def _peaks_py(raw, buckets):
    a = array.array("h")
    a.frombytes(raw)
    if sys.byteorder != "little":  # PCM is little-endian  # pragma: no cover
        a.byteswap()
    if len(a) == 0:
        return bytes(buckets)
    per = max(1, len(a) // buckets)
    n = min(buckets, len(a) // per)
    out = bytearray()
    for i in range(0, per * n, per):
        ch = a[i:i + per]
        out.append(min(255, int(max(abs(min(ch)), abs(max(ch))) / 32768.0 * 255)))
    return bytes(out) + bytes(buckets - len(out))


def peaks_from_wav(wav_path, buckets=PEAK_BUCKETS):
    """Downsample to `buckets` amplitude peaks, scaled to 0..255 (1 byte each).

    numpy when available (fast); pure-Python fallback so a bare Alpine image without
    py3-numpy still works. Both paths return exactly `buckets` bytes and are
    byte-identical (audio shorter than `buckets` samples is zero-padded).
    """
    raw = _read_pcm(wav_path)
    if _np is not None:
        return _peaks_numpy(raw, buckets)
    return _peaks_py(raw, buckets)


def fingerprint(wav_path):
    """Chromaprint raw fingerprint (list of 32-bit ints)."""
    out = subprocess.run(["fpcalc", "-json", "-raw", wav_path],
                         check=True, capture_output=True, text=True)
    d = json.loads(out.stdout)
    return d["fingerprint"], d.get("duration", 0.0)


def analyze(path, buckets=PEAK_BUCKETS):
    """Full per-file pipeline: one decode -> peaks + fingerprint."""
    with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tf:
        wav = tf.name
    try:
        decode(path, wav)
        peaks = peaks_from_wav(wav, buckets)
        fp, dur = fingerprint(wav)
    finally:
        try:
            os.remove(wav)
        except OSError:
            pass
    if not fp:
        raise ValueError("empty fingerprint (silent/too short/undecodable audio)")
    return {"peaks": peaks, "fingerprint": fp, "duration": dur}


def read_tags(path):
    """(artist, title) from the file's tags via ffprobe; falls back to 'Artist - Title' filename."""
    artist = title = ""
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format_tags:stream_tags",
             "-of", "json", path], check=True, capture_output=True, text=True, timeout=60)
        d = json.loads(out.stdout or "{}")
        tags = {}
        for src in [d.get("format", {})] + d.get("streams", []):
            for k, v in (src.get("tags") or {}).items():
                tags.setdefault(k.lower(), v)
        artist, title = tags.get("artist", ""), tags.get("title", "")
    except (OSError, subprocess.SubprocessError, ValueError):
        pass
    if not (artist and title):
        stem = os.path.splitext(os.path.basename(path))[0]
        if " - " in stem:
            a, t = stem.split(" - ", 1)
            artist, title = artist or a.strip(), title or t.strip()
        else:
            title = title or stem
    return artist, title


def _place(src, dst, overwrite):
    """Rename src -> dst on ONE mount. overwrite=False never replaces an existing dst: a hard
    link fails with EEXIST if dst exists (atomic), then src is unlinked. On a filesystem without
    hard links it falls back to an exists-check + os.replace (a tiny race, documented)."""
    if overwrite:
        os.replace(src, dst)
        return
    try:
        os.link(src, dst)
    except FileExistsError:
        raise
    except OSError as e:
        if e.errno == errno.EXDEV:
            raise
        # EPERM / ENOTSUP / EMLINK ...: no hard links here
        if os.path.lexists(dst):
            raise FileExistsError(errno.EEXIST, "destination exists", dst)
        os.replace(src, dst)
        return
    os.unlink(src)


def move_file(src, dst, overwrite=True):
    """Move src to dst, surviving a cross-mount rename.

    os.replace() is atomic only within one mount. /staging and /music are separate bind
    mounts, so rename returns EXDEV there. Fall back to copy-into-place:
      1. copy to a dot-prefixed temp in the DESTINATION directory (same mount as dst)
      2. flush + fsync, then os.replace() temp -> dst   (atomic, same mount)
      3. unlink the source
    A crash mid-copy leaves only a dot-prefixed temp, never a half-written file at dst.
    Only EXDEV triggers the fallback; any other OSError propagates. Like os.replace(), an
    existing dst is overwritten, so callers must check for it first — unless
    overwrite=False (Neon-Core's ingest): then an existing dst raises FileExistsError and
    neither file is touched.
    """
    try:
        _place(src, dst, overwrite)
        return
    except OSError as e:
        if e.errno != errno.EXDEV:
            raise
    if not overwrite and os.path.lexists(dst):
        raise FileExistsError(errno.EEXIST, "destination exists", dst)
    ddir = os.path.dirname(os.path.abspath(dst))
    tmp = os.path.join(ddir, "." + os.path.basename(dst) + ".fptmp")
    try:
        with open(src, "rb") as fi, open(tmp, "wb") as fo:
            shutil.copyfileobj(fi, fo, 1024 * 1024)
            fo.flush()
            shutil.copystat(src, tmp)  # mtime/atime/mode; before fsync so it is durable too
            os.fsync(fo.fileno())
        _place(tmp, dst, overwrite)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    try:
        dfd = os.open(ddir, os.O_RDONLY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    except OSError:
        pass  # best effort: some filesystems refuse fsync on a directory
    os.unlink(src)


def is_audio(name):
    return name.lower().endswith(AUDIO_EXTS)


# ── index store ───────────────────────────────────────────────────────────────

SCHEMA = """
CREATE TABLE IF NOT EXISTS track (
  id          INTEGER PRIMARY KEY,
  path        TEXT UNIQUE,
  title       TEXT,
  artist      TEXT,
  duration    REAL,
  size        INTEGER,
  mtime       REAL,
  peaks       BLOB,
  fingerprint TEXT,
  indexed_at  REAL
);
CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS decisions (
  id           INTEGER PRIMARY KEY,
  path         TEXT,
  action       TEXT,
  reason       TEXT,
  score        REAL,
  matched_path TEXT,
  dest         TEXT,
  message      TEXT,
  decided_at   REAL
);
"""


def open_db(path):
    conn = sqlite3.connect(path, timeout=30)
    conn.executescript(SCHEMA)
    return conn


def track_count(conn):
    return conn.execute("SELECT count(*) FROM track").fetchone()[0]


def upsert(conn, path, artist, title, info, size_mtime=None):
    """Write (or refresh) one track row. `size_mtime` = (size, mtime) for a path that does not
    exist YET (fp_gate's /api/index: the row is written before the file is moved into place);
    either may be None. Default: stat the file."""
    if size_mtime is None:
        st = os.stat(path)
        size, mtime = st.st_size, st.st_mtime
    else:
        size, mtime = size_mtime
    cur = conn.execute(
        """INSERT INTO track (path, title, artist, duration, size, mtime, peaks, fingerprint, indexed_at)
           VALUES (?,?,?,?,?,?,?,?,strftime('%s','now'))
           ON CONFLICT(path) DO UPDATE SET
             title=excluded.title, artist=excluded.artist, duration=excluded.duration,
             size=excluded.size, mtime=excluded.mtime, peaks=excluded.peaks,
             fingerprint=excluded.fingerprint, indexed_at=excluded.indexed_at""",
        (path, title, artist, info["duration"], size, mtime,
         info["peaks"], json.dumps(info["fingerprint"])))
    conn.commit()
    row = conn.execute("SELECT id FROM track WHERE path=?", (path,)).fetchone()
    return row[0] if row else cur.lastrowid


def unchanged(conn, path):
    """Incremental crawl: skip if (size, mtime) match what we already indexed."""
    try:
        st = os.stat(path)
    except OSError:
        return False
    row = conn.execute("SELECT size, mtime FROM track WHERE path=?", (path,)).fetchone()
    return bool(row) and row[0] == st.st_size and abs((row[1] or 0) - st.st_mtime) < 1


def log_decision(conn, path, action, reason, score, matched_path, dest=None, message=None):
    conn.execute(
        "INSERT INTO decisions (path, action, reason, score, matched_path, dest, message, decided_at)"
        " VALUES (?,?,?,?,?,?,?,?)",
        (path, action, reason, score, matched_path, dest, message, time.time()))
    conn.commit()


# ── matching ──────────────────────────────────────────────────────────────────

def variants(h, bits=TOLERANCE):
    """The hash itself plus every value within `bits` bit flips (32-bit)."""
    yield h
    if bits >= 1:
        for i in range(32):
            yield h ^ (1 << i)
    if bits >= 2:
        for i, j in itertools.combinations(range(32), 2):
            yield h ^ (1 << i) ^ (1 << j)


def add_to_index(idx, tid, fp):
    """Add one track's hashes. Value is a bare int for a single owner (the common case,
    saves a set per hash across ~2M hashes) and a set once a hash is shared."""
    for h in set(fp):
        cur = idx.get(h)
        if cur is None:
            idx[h] = tid
        elif isinstance(cur, set):
            cur.add(tid)
        elif cur != tid:
            idx[h] = {cur, tid}


def build_index(conn):
    """hash -> track_id | set(track_id). Reference hashes indexed exactly; variants come
    from the query."""
    idx = {}
    for tid, fp in conn.execute("SELECT id, fingerprint FROM track"):
        add_to_index(idx, tid, json.loads(fp))
    return idx


def lookup(query_fp, index, conn, tolerance=TOLERANCE, top=5):
    """Score every candidate track: fraction of query hashes that hit it.

    Each query hash counts AT MOST ONCE per track — otherwise a single hash that hits via
    several bit-flip variants is counted repeatedly and the score can exceed 100%, which
    would push a wrong track over the DUPLICATE threshold.
    """
    hits = {}
    for h in query_fp:
        seen = set()
        for v in variants(h, tolerance):
            got = index.get(v)
            if got is None:
                continue
            if isinstance(got, set):
                seen.update(got)
            else:
                seen.add(got)
        for tid in seen:
            hits[tid] = hits.get(tid, 0) + 1
    n = len(query_fp) or 1
    scored = sorted(((c / n, tid) for tid, c in hits.items()), reverse=True)[:top]
    out = []
    for score, tid in scored:
        row = conn.execute("SELECT path, artist, title FROM track WHERE id=?", (tid,)).fetchone()
        if row is None:  # row deleted since the index was built
            continue
        out.append({"score": score, "id": tid, "path": row[0], "artist": row[1], "title": row[2]})
    return out


def verdict(score, dup=DUP, related=RELATED):
    if score >= dup:
        return "DUPLICATE"
    if score >= related:
        return "RELATED"
    return "ALLOW"
