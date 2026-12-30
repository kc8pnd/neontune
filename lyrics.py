"""Synced lyrics from LRCLIB (https://lrclib.net), fetched and cached by Neon-Core.

The browser never talks to LRCLIB: it asks GET /api/lyrics?path=<library-relative path> on the
Core (signed-in users only), the Core looks the track up in its own DB, queries LRCLIB with the
track's artist / title / album / duration, parses the answer and caches it in neon-core.db
(table lyrics_cache, keyed by the track path).

Lookup order:
  1. GET /api/get?artist_name&track_name&album_name&duration  (exact; LRCLIB keys on duration)
  2. on 404: GET /api/search?artist_name&track_name, then ?q="<artist> <title>" if that is empty;
     take the result whose duration is closest to the track's (within MATCH_MAX_DIFF_S).

Parsing (both server-side, so the client only ever sees one shape):
  * lyricsfile (YAML with per-word timing; meaningful only when hasWordSync) is preferred;
  * syncedLyrics (LRC, line-level) is the fallback;
  * a malformed lyricsfile fails soft (→ the LRC path), it never raises.

The Core image is stdlib only, so the lyricsfile YAML is read by a small block-YAML reader
(parse_yaml) that covers what LRCLIB emits: block mappings and sequences, plain / single-quoted /
double-quoted scalars, | and > block scalars (LRCLIB ends the file with "plain: |"), empty
[] / {}. Anything else (anchors, tags, flow collections with content) makes it give up → None.

An LRCLIB failure (timeout, refused, 5xx, garbage) never raises out of Lyrics.lookup(): it is
logged and the caller gets {"found": false, "unavailable": true}, cached only briefly.
"""
import json
import logging
import re
import socket
import time
import urllib.error
import urllib.request
from urllib.parse import urlencode

log = logging.getLogger("neon-core.lyrics")

LRCLIB_URL = "https://lrclib.net"
USER_AGENT = "neon-core (self-hosted music server; lyrics via LRCLIB)"
TIMEOUT_S = 5
MAX_BODY = 4 * 1024 * 1024
FOUND_TTL_S = 30 * 86400        # lyrics for a released track do not change
NOT_FOUND_TTL_S = 3 * 86400     # LRCLIB is crowd-sourced: look again now and then
FAILED_TTL_S = 10 * 60          # LRCLIB unreachable: do not stall every play on a timeout
MATCH_MAX_DIFF_S = 10           # a search hit further off than this is a different recording
LAST_LINE_MS = 5000             # end of the last LRC line when the track duration is unknown
PATH_MAX = 4096


class FetchError(Exception):
    """LRCLIB could not be asked (timeout, refused, 5xx, not JSON)."""


# ---------------------------------------------------------------------------
# LRC (syncedLyrics)
# ---------------------------------------------------------------------------
_LRC_TIME = re.compile(r"\[(\d{1,3}):(\d{1,2})(?:[.:](\d{1,3}))?\]")
_LRC_OFFSET = re.compile(r"^\[offset:\s*([+-]?\d+)\s*\]\s*$", re.I)
_LRC_WORD_TAG = re.compile(r"<\d{1,3}:\d{1,2}(?:[.:]\d{1,3})?>")   # enhanced-LRC word stamps


def _lrc_ms(m):
    mins, secs, frac = int(m.group(1)), int(m.group(2)), m.group(3) or ""
    # ".5" is 500 ms, ".05" 50 ms, ".005" 5 ms: the fraction is a decimal, not a count
    ms = int((frac + "00")[:3]) if frac else 0
    return (mins * 60 + secs) * 1000 + ms


def parse_lrc(text, duration_ms=None):
    """LRC → [{"text", "startMs", "endMs", "words": []}], sorted by start.

    One line may carry several stamps ("[00:12.00][01:30.00]chorus"). Metadata tags ([ar:...],
    [length:...]) and lines without a stamp are skipped; [offset:+N] shifts every line N ms EARLIER
    (the LRC convention). Empty lyric text is kept: it marks an instrumental gap, during which no
    line should stay lit. endMs = the next line's start; for the last line, the track's end."""
    if not isinstance(text, str) or not text.strip():
        return []
    offset, out = 0, []
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        mo = _LRC_OFFSET.match(line)
        if mo:
            offset = int(mo.group(1))
            continue
        stamps, pos = [], 0
        while True:
            m = _LRC_TIME.match(line, pos)
            if not m:
                break
            stamps.append(_lrc_ms(m))
            pos = m.end()
        if not stamps:
            continue                      # [ar:...], [ti:...], stray text
        body = _LRC_WORD_TAG.sub("", line[pos:]).strip()
        body = re.sub(r"\s{2,}", " ", body)
        for s in stamps:
            out.append({"text": body, "startMs": max(0, s - offset), "endMs": None, "words": []})
    out.sort(key=lambda ln: ln["startMs"])
    for i, ln in enumerate(out):
        if i + 1 < len(out):
            ln["endMs"] = out[i + 1]["startMs"]
        elif duration_ms and duration_ms > ln["startMs"]:
            ln["endMs"] = int(duration_ms)
        else:
            ln["endMs"] = ln["startMs"] + LAST_LINE_MS
    return out


# ---------------------------------------------------------------------------
# A small block-YAML reader (stdlib only) for LRCLIB's lyricsfile
# ---------------------------------------------------------------------------
class YamlError(ValueError):
    pass


_BLOCK_HEAD = re.compile(r"^([|>])([-+])?(\d)?([-+])?$")     # | |- |+ > >- |2 ...


def _strip_comment(s):
    """Drop a trailing " # comment" that is outside quotes."""
    q, i = None, 0
    while i < len(s):
        ch = s[i]
        if q:
            if q == "'" and ch == "'" and s[i + 1:i + 2] == "'":
                i += 2                    # '' is an escaped quote inside '...'
                continue
            if q == '"' and ch == "\\":
                i += 2
                continue
            if ch == q:
                q = None
        elif ch in "'\"" and (i == 0 or s[i - 1] in " :-[{,"):
            q = ch
        elif ch == "#" and (i == 0 or s[i - 1] in " \t"):
            return s[:i].rstrip()
        i += 1
    return s.rstrip()


def _split_key(s):
    """'key: value' → (key, value-or-None) when s is a mapping entry, else None."""
    if s[:1] in ("'", '"'):
        end = _quoted_end(s)
        if end is None:
            return None
        rest = s[end:]
        if rest == ":" or rest.startswith(": "):
            return _scalar(s[:end]), (rest[1:].strip() or None)
        return None
    m = re.match(r"^([^:#'\"\[\]{},][^:#]*?)\s*:(?:\s+(.*))?$", s)
    if not m:
        return None
    return m.group(1), (m.group(2).strip() if m.group(2) and m.group(2).strip() else None)


def _quoted_end(s):
    q, i = s[0], 1
    while i < len(s):
        if q == "'" and s[i] == "'":
            if s[i + 1:i + 2] == "'":
                i += 2
                continue
            return i + 1
        if q == '"':
            if s[i] == "\\":
                i += 2
                continue
            if s[i] == '"':
                return i + 1
        i += 1
    return None


_DQ_ESC = {"n": "\n", "t": "\t", "r": "\r", "0": "\0", '"': '"', "\\": "\\", "/": "/", " ": " ", "'": "'"}


def _scalar(s):
    s = s.strip()
    if s == "":
        return None
    if s[0] == "'":
        if _quoted_end(s) != len(s):
            raise YamlError(f"bad single-quoted scalar: {s[:40]!r}")
        return s[1:-1].replace("''", "'")
    if s[0] == '"':
        if _quoted_end(s) != len(s):
            raise YamlError(f"bad double-quoted scalar: {s[:40]!r}")
        out, i, body = [], 0, s[1:-1]
        while i < len(body):
            ch = body[i]
            if ch == "\\" and i + 1 < len(body):
                nxt = body[i + 1]
                if nxt == "u" and re.match(r"[0-9a-fA-F]{4}", body[i + 2:i + 6]):
                    out.append(chr(int(body[i + 2:i + 6], 16)))
                    i += 6
                    continue
                if nxt == "x" and re.match(r"[0-9a-fA-F]{2}", body[i + 2:i + 4]):
                    out.append(chr(int(body[i + 2:i + 4], 16)))
                    i += 4
                    continue
                out.append(_DQ_ESC.get(nxt, nxt))
                i += 2
                continue
            out.append(ch)
            i += 1
        return "".join(out)
    if s == "[]":
        return []
    if s == "{}":
        return {}
    if s[0] in "[{&*!|>%@`":
        raise YamlError(f"unsupported YAML construct: {s[:40]!r}")
    low = s.lower()
    if low in ("null", "~"):
        return None
    if low == "true":
        return True
    if low == "false":
        return False
    if re.fullmatch(r"[-+]?\d+", s):
        return int(s)
    if re.fullmatch(r"[-+]?(\d+\.\d*|\.\d+)([eE][-+]?\d+)?", s):
        return float(s)
    return s


def parse_yaml(text):
    """Block YAML → Python objects; raises YamlError on anything it does not understand."""
    if not isinstance(text, str):
        raise YamlError("not a string")
    raws = text.splitlines()
    lines = []                            # [indent, stripped text, index into raws]
    in_block = None                       # indent of the key that opened a | / > block scalar
    for n, raw in enumerate(raws):
        ind = len(raw) - len(raw.lstrip(" "))
        if in_block is not None:
            if not raw.strip() or ind > in_block:
                continue                  # block scalar content: read raw by block_scalar()
            in_block = None
        if "\t" in raw[:len(raw) - len(raw.lstrip())]:
            raise YamlError("tab indentation")
        body = _strip_comment(raw)
        if not body.strip() or body.strip() in ("---", "..."):
            continue
        lines.append([ind, body.strip(), n])
        entry, col = body.strip(), ind
        while entry == "-" or entry.startswith("- "):          # "- key: |": the key's own column
            rest = entry[1:].lstrip(" ")
            col += len(entry) - len(rest)
            entry = rest
        kv = _split_key(entry) if entry else None
        if kv and kv[1] is not None and _BLOCK_HEAD.match(kv[1]):
            in_block = col
    if not lines:
        raise YamlError("empty document")
    pos = [0]

    def block(indent):
        ind, s = lines[pos[0]][:2]
        if ind != indent:
            raise YamlError("bad indentation")
        if s == "-" or s.startswith("- "):
            return seq(indent)
        if _split_key(s) is not None:
            return mapping(indent)
        if len(lines) == 1:
            pos[0] += 1
            return _scalar(s)
        raise YamlError(f"not a mapping or sequence: {s[:40]!r}")

    def block_scalar(head, key_indent, raw_idx):
        """'|' / '>' (+ chomping '-' / '+'): the raw lines below the key, more indented than it."""
        m = _BLOCK_HEAD.match(head)
        style, chomp = m.group(1), m.group(2) or m.group(4) or ""
        body, n = [], raw_idx + 1
        while n < len(raws) and (not raws[n].strip() or len(raws[n]) - len(raws[n].lstrip(" ")) > key_indent):
            body.append(raws[n])
            n += 1
        if chomp != "+":                  # clip / strip: trailing blank lines are not content
            while body and not body[-1].strip():
                body.pop()
        ind = min((len(b) - len(b.lstrip(" ")) for b in body if b.strip()), default=0)
        rows = [b[ind:] if b.strip() else "" for b in body]
        if style == ">":
            out, para = [], []
            for r_ in rows:
                if r_:
                    para.append(r_)
                else:
                    out.append(" ".join(para))
                    para = []
            out.append(" ".join(para))
            txt = "\n".join(out)
        else:
            txt = "\n".join(rows)
        return txt if chomp == "-" else txt + "\n" if txt else txt

    def value_after(indent, inline, allow_seq_same_indent, raw_idx=None):
        if inline is not None and raw_idx is not None and _BLOCK_HEAD.match(inline):
            return block_scalar(inline, indent, raw_idx)
        if inline is not None:
            return _scalar(inline)
        if pos[0] >= len(lines):
            return None
        ind, s = lines[pos[0]][:2]
        if ind > indent:
            return block(ind)
        if allow_seq_same_indent and ind == indent and (s == "-" or s.startswith("- ")):
            return seq(indent)            # "key:\n- item" — a sequence may sit at the key's indent
        return None

    def mapping(indent):
        out = {}
        while pos[0] < len(lines):
            ind, s = lines[pos[0]][:2]
            if ind < indent:
                break
            if ind > indent:
                raise YamlError("bad indentation in mapping")
            if s == "-" or s.startswith("- "):
                break                    # the parent sequence's next item
            kv = _split_key(s)
            if kv is None:
                raise YamlError(f"expected 'key: value', got {s[:40]!r}")
            raw_idx = lines[pos[0]][2]
            pos[0] += 1
            out[kv[0]] = value_after(indent, kv[1], True, raw_idx)
        return out

    def seq(indent):
        out = []
        while pos[0] < len(lines):
            ind, s = lines[pos[0]][:2]
            if ind != indent or not (s == "-" or s.startswith("- ")):
                if ind > indent:
                    raise YamlError("bad indentation in sequence")
                break
            rest = s[1:].lstrip(" ")
            if not rest:
                pos[0] += 1
                out.append(value_after(indent, None, False))
                continue
            col = indent + (len(s) - len(rest))
            if rest.startswith("- ") or _split_key(rest) is not None:
                lines[pos[0]] = [col, rest, lines[pos[0]][2]]   # "- key: v": a mapping at the key's column
                out.append(block(col))
            else:
                pos[0] += 1
                out.append(_scalar(rest))
        return out

    doc = block(lines[0][0])
    if pos[0] != len(lines):
        raise YamlError("trailing content")
    return doc


def _ms(v):
    if isinstance(v, bool) or not isinstance(v, (int, float)) or v < 0:
        raise YamlError(f"bad time {v!r}")
    return int(v)


def parse_lyricsfile(text):
    """LRCLIB lyricsfile → [{"text", "startMs", "endMs", "words": [{"text", "startMs"}]}], or None
    when it is missing or malformed (fail soft: the caller falls back to syncedLyrics).

    Word text keeps its trailing space ('When ') so the client can render words side by side
    without reflowing. A line without words gets them from nowhere: words stays []."""
    if not isinstance(text, str) or not text.strip():
        return None
    try:
        doc = parse_yaml(text)
        if not isinstance(doc, dict) or not isinstance(doc.get("lines"), list):
            raise YamlError("no lines")
        out = []
        for ln in doc["lines"]:
            if not isinstance(ln, dict):
                raise YamlError("line is not a mapping")
            words = []
            for w in ln.get("words") or []:
                if not isinstance(w, dict) or "start_ms" not in w:
                    raise YamlError("word without start_ms")
                wt = w.get("text")
                words.append({"text": "" if wt is None else str(wt), "startMs": _ms(w["start_ms"])})
            start = _ms(ln["start_ms"]) if "start_ms" in ln else (words[0]["startMs"] if words else None)
            if start is None:
                raise YamlError("line without start_ms")
            end = _ms(ln["end_ms"]) if ln.get("end_ms") is not None else None
            text_ = ln.get("text")
            if text_ is None:
                text_ = "".join(w["text"] for w in words)
            words.sort(key=lambda w: w["startMs"])
            out.append({"text": str(text_).strip(), "startMs": start, "endMs": end, "words": words})
        out.sort(key=lambda ln: ln["startMs"])
        for i, ln in enumerate(out):
            if ln["endMs"] is None or ln["endMs"] < ln["startMs"]:
                ln["endMs"] = out[i + 1]["startMs"] if i + 1 < len(out) else ln["startMs"] + LAST_LINE_MS
        return out
    except (YamlError, KeyError, TypeError, ValueError, RecursionError) as e:
        log.info("lyrics: lyricsfile not usable (%s); falling back to syncedLyrics", e)
        return None


# ---------------------------------------------------------------------------
# Matching and the response document
# ---------------------------------------------------------------------------
def pick_closest(results, duration_s):
    """The search hit to use: closest duration, within MATCH_MAX_DIFF_S; among equals, the one
    with timing (lyricsfile > syncedLyrics > plain). duration_s 0/None (unknown): the first hit
    with lyrics. None when nothing qualifies."""
    cands = [r for r in (results or []) if isinstance(r, dict)
             and (r.get("instrumental") or r.get("syncedLyrics") or r.get("plainLyrics") or r.get("lyricsfile"))]
    if not cands:
        return None

    def richness(r):
        return 0 if (r.get("hasWordSync") and r.get("lyricsfile")) else 1 if r.get("syncedLyrics") else 2

    if not duration_s:
        return min(cands, key=richness)
    scored = []
    for i, r in enumerate(cands):
        try:
            diff = abs(float(r.get("duration")) - float(duration_s))
        except (TypeError, ValueError):
            continue
        if diff <= MATCH_MAX_DIFF_S:
            scored.append((diff, richness(r), i, r))
    return min(scored, key=lambda t: t[:3])[3] if scored else None


def empty_doc(unavailable=False):
    return {"found": False, "instrumental": False, "hasWordSync": False, "plainLyrics": "",
            "syncedLyrics": "", "words": [], "lines": [], "unavailable": bool(unavailable)}


def build_doc(rec, duration_s):
    """One LRCLIB record → the flat /api/lyrics document (without "cached")."""
    doc = empty_doc()
    doc["found"] = True
    doc["instrumental"] = bool(rec.get("instrumental"))
    for k in ("plainLyrics", "syncedLyrics"):
        v = rec.get(k)
        doc[k] = v if isinstance(v, str) else ""
    if doc["instrumental"]:
        return doc
    lines = parse_lyricsfile(rec.get("lyricsfile")) if rec.get("lyricsfile") else None
    if lines and any(ln["words"] for ln in lines):
        doc["hasWordSync"] = True        # what we actually parsed, not just LRCLIB's flag
    elif lines and not doc["syncedLyrics"]:
        pass                              # a lyricsfile with line timing only is still timing
    else:
        lines = parse_lrc(doc["syncedLyrics"], int(duration_s * 1000) if duration_s else None)
    doc["lines"] = lines or []
    doc["words"] = [w for ln in doc["lines"] for w in ln["words"]]
    if not doc["lines"] and not doc["plainLyrics"]:
        doc["found"] = False
    return doc


def clean_path(path):
    """Validate a library-relative track path like the other path-taking routes (scanner.browse):
    a string, no NUL, no backslash, no '..' segment. Returns it or raises ValueError."""
    if not isinstance(path, str) or not path:
        raise ValueError("path is required")
    if len(path) > PATH_MAX:
        raise ValueError("path is too long")
    if "\x00" in path:
        raise ValueError("path must not contain NUL")
    if "\\" in path:
        raise ValueError("path must not contain a backslash")
    if path.startswith("/"):
        raise ValueError("path must be library-relative (the song's 'path' field)")
    if ".." in path.split("/"):
        raise ValueError("path must not contain '..'")
    return path


# ---------------------------------------------------------------------------
# LRCLIB client + DB cache
# ---------------------------------------------------------------------------
def http_get_json(url, timeout=TIMEOUT_S):
    """GET url → (status, parsed JSON) for 2xx/4xx; raises FetchError on timeout, refused, 5xx,
    or a body that is not JSON. Redirects and environment proxies are not used."""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    try:
        with opener.open(req, timeout=timeout) as r:
            status, raw = r.status, r.read(MAX_BODY + 1)
    except urllib.error.HTTPError as e:
        if e.code >= 500:
            raise FetchError(f"LRCLIB answered HTTP {e.code}")
        try:
            raw = e.read(MAX_BODY + 1)
        except OSError:
            raw = b""
        status = e.code
    except (urllib.error.URLError, socket.timeout, TimeoutError, OSError) as e:
        raise FetchError(f"LRCLIB unreachable: {e}")
    if len(raw) > MAX_BODY:
        raise FetchError("LRCLIB answer too large")
    if status >= 400:
        return status, None
    try:
        return status, json.loads(raw.decode("utf-8"))
    except ValueError:
        raise FetchError("LRCLIB answer is not JSON")


class Lyrics:
    """lookup(db, db_lock, path) → the /api/lyrics document. db access is short and under the
    caller's lock; the LRCLIB requests run outside it."""

    def __init__(self, base=LRCLIB_URL, fetch=None, clock=time.time):
        self.base = base.rstrip("/")
        self.fetch = fetch or http_get_json
        self.clock = clock

    def _track(self, db, lock, path):
        with lock:
            return db.execute("SELECT artist_display, title, album_name, duration FROM track "
                              "WHERE path = ? AND missing = 0 ORDER BY folder_id LIMIT 1", (path,)).fetchone()

    @staticmethod
    def query_key(row):
        return "\x1f".join([row["artist_display"] or "", row["title"] or "", row["album_name"] or "",
                            str(int(round(row["duration"] or 0)))])

    def lookup(self, db, lock, path):
        """None when the path is not a (present) library track; else the document."""
        row = self._track(db, lock, path)
        if row is None:
            return None
        key = self.query_key(row)
        now = int(self.clock())
        with lock:
            hit = db.execute("SELECT doc, expires, query FROM lyrics_cache WHERE path = ?", (path,)).fetchone()
        if hit and hit["expires"] > now and hit["query"] == key:     # retagged track = miss
            try:
                doc = json.loads(hit["doc"])
                doc["cached"] = True
                return doc
            except ValueError:
                pass
        doc, ttl = self._fetch(row)
        with lock, db:
            db.execute("INSERT OR REPLACE INTO lyrics_cache(path, query, found, fetched, expires, doc) "
                       "VALUES (?, ?, ?, ?, ?, ?)", (path, key, int(doc["found"]), now, now + ttl, json.dumps(doc)))
        doc = dict(doc, cached=False)
        return doc

    def _fetch(self, row):
        artist, title = row["artist_display"] or "", row["title"] or ""
        album, dur = row["album_name"] or "", int(round(row["duration"] or 0))
        try:
            q = {"artist_name": artist, "track_name": title}
            if album:
                q["album_name"] = album
            if dur:
                q["duration"] = dur
            st, rec = self.fetch(f"{self.base}/api/get?{urlencode(q)}")
            if st == 200 and isinstance(rec, dict):
                return self._ttl(build_doc(rec, dur))
            # 404 (or any other 4xx): the exact key missed — LRCLIB keys on duration, and a library
            # duration a second or two off is enough. Search and take the closest duration.
            hit = None
            for sq in ({"artist_name": artist, "track_name": title}, {"q": f"{artist} {title}".strip()}):
                st, res = self.fetch(f"{self.base}/api/search?{urlencode(sq)}")
                if st == 200 and isinstance(res, list):
                    hit = pick_closest(res, dur)
                    if hit:
                        break
            if hit is None:
                return empty_doc(), NOT_FOUND_TTL_S
            return self._ttl(build_doc(hit, dur))
        except FetchError as e:
            log.warning("lyrics: %s — %s / %s: %s", "LRCLIB failed", artist, title, e)
            return empty_doc(unavailable=True), FAILED_TTL_S
        except Exception as e:           # never let a lyrics problem reach playback
            log.exception("lyrics: unexpected error for %s / %s: %s", artist, title, e)
            return empty_doc(unavailable=True), FAILED_TTL_S

    @staticmethod
    def _ttl(doc):
        return doc, (FOUND_TTL_S if doc["found"] else NOT_FOUND_TTL_S)
