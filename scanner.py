"""Neon-Core library scanner (SPEC §3).

Two passes, in a background thread so the HTTP server keeps serving:

1. **Tag pass.** Walk every configured library root (`library.paths`), skip files
   whose (size, mtime_ns) are unchanged (unless the scan is full), run ffprobe on
   the rest through a bounded process pool, extract embedded art, then write
   tracks, artists, genres, album/artist rollups, missing flags and art
   reference counts in ONE transaction, so a client never sees an album whose
   song_count disagrees with its tracks.
2. **Analysis pass** (`analysis.peaks_enabled`, `analysis.loudness_enabled`). For each
   present track whose waveform peaks or loudness measurement is missing or stale:
   ONE ffmpeg decode with two outputs (fp_lib's mono 11025 Hz WAV for the peaks, and
   the ebur128 filter on the full-rate audio for integrated loudness / true peak /
   LRA), committed per track. Then the computed album gains are refreshed.
   Interrupting it loses nothing: the next pass picks up where this one stopped, and
   a track already measured is never measured again unless its file changes.
   With `analysis.sonic_enabled` and NEON_CORE_ESSENTIA_URL set, the same per-track step also
   asks the neontune-essentia sidecar (over HTTP: this module stays stdlib-only) for BPM, key,
   style and the 1280-d style embedding (`essentia_analyze`). The sidecar being down never stops
   the scan: the error is stored, the rest of this pass skips the sidecar, and the next pass
   (quick or full) retries.

ffprobe returns tag keys in the FILE's own case (`genre` in an MP3, `GENRE` in a
FLAC). Every lookup here goes through a lower-cased map. A case-sensitive lookup
silently loses genres and splits albums without raising any error.

The external tools are injectable (probe / extract_art / decode_peaks), which is
how tests/test_scanner.py runs without ffmpeg.
"""
import base64
import concurrent.futures
import hashlib
import json
import logging
import os
import re
import sqlite3
import subprocess
import threading
import time
import math
import struct
import unicodedata
import urllib.error
import urllib.request
from collections import Counter, defaultdict

log = logging.getLogger("neon-core.scanner")

AUDIO_EXTS = (".mp3", ".flac", ".m4a", ".ogg", ".opus", ".wav", ".aac", ".wma")
IGNORED_SUFFIXES = (".part", ".tmp", ".!ut")
CONTENT_TYPES = {"mp3": "audio/mpeg", "flac": "audio/flac", "m4a": "audio/mp4",
                 "ogg": "audio/ogg", "opus": "audio/ogg", "wav": "audio/wav",
                 "aac": "audio/aac", "wma": "audio/x-ms-wma"}
# Keys whose values ffprobe joins with ';' when a Vorbis comment repeats (SPEC §3.3).
MULTI_KEYS = {"artists", "albumartists", "genre", "isrc", "composer", "musicbrainz_artistid",
              "musicbrainz_albumartistid", "lyricist", "producer", "performer"}
# Formats whose tag mapping fills release_date from the year tag (ND-doc:
# "M4A or WMA files ... get a release date from their year tag"). UNKNOWN — verify the
# exact per-format alias table with SPEC §11.7 step 9 on the real library.
RELEASEDATE_FROM_DATE = {"m4a", "wma"}
ARTIST_SEPARATORS = (" feat. ", " Feat. ", " ft. ", " Ft. ", " featuring ", " / ", "; ")
CONTRIBUTOR_ROLES = ("composer", "lyricist", "conductor", "arranger", "producer", "engineer",
                     "mixer", "remixer", "djmixer", "director")
ARTICLES = ("the", "el", "la", "los", "las", "le", "les", "os", "as", "o", "a")
UNKNOWN_ALBUM, UNKNOWN_ARTIST, VARIOUS = "[Unknown Album]", "[Unknown Artist]", "Various Artists"
ARTIST_JOINER = " • "
SAFETY_MIN_RATIO = 0.5   # SPEC §3.2 safety valve, per root
# neontune-essentia sidecar (essentia_api.py). Unset = the tempo/style pass is off.
ESSENTIA_URL = os.environ.get("NEON_CORE_ESSENTIA_URL", "").strip().rstrip("/")
ESSENTIA_TIMEOUT = float(os.environ.get("NEON_CORE_ESSENTIA_TIMEOUT", "900"))
# the sidecar's /analyze and /status need X-Neon-Internal = NEON_INTERNAL_TOKEN (the fp-gate's secret)
INTERNAL_HEADER = "X-Neon-Internal"
ESSENTIA_TOKEN = os.environ.get("NEON_INTERNAL_TOKEN", "").strip()
EMBED_DIMS = 1280
SONIC_FIELDS = ("bpm", "musical_key", "style", "danceability", "embedding")   # parse_sonic() keys
SONIC_UNREACHABLE = "unreachable: "   # sonic_error prefix: retried by every pass, not only full


# ---------------------------------------------------------------------------
# Normalisation and IDs. These are SPEC §3.4.2 / §3.6 / §3.7 and are shared with
# migrate_navidrome.py, so the migration and the scanner derive identical IDs.
# ---------------------------------------------------------------------------
def N(s):
    s = unicodedata.normalize("NFC", s or "")
    return re.sub(r"\s+", " ", s).strip()


def NK(s):
    return unicodedata.normalize("NFKC", N(s)).casefold()


def OK(s):
    base = unicodedata.normalize("NFKD", s or "")
    base = "".join(ch for ch in base if not unicodedata.combining(ch))
    base = N(base.casefold())
    parts = base.split(" ", 1)
    if len(parts) == 2 and parts[0] in ARTICLES and parts[1]:
        base = parts[1]
    return base or NK(s)


def index_letter(order_key):
    c = (order_key[:1] or "#").upper()
    if c in "XYZ":
        return "X-Z"
    return c if "A" <= c <= "W" else "#"


def make_id(prefix, key):
    digest = hashlib.sha256((prefix + ":" + key).encode("utf-8")).digest()
    return prefix + base64.b32hexencode(digest).decode("ascii").lower()[:20]


_DATE_RE = re.compile(r"^(\d{4})(?:-(\d{2})(?:-(\d{2}))?)?")


def date_key(s):
    """Longest valid prefix of YYYY-MM-DD, else ''."""
    m = _DATE_RE.match((s or "").strip())
    if not m:
        return ""
    y, mo, d = m.groups()
    out = y
    if mo and 1 <= int(mo) <= 12:
        out += "-" + mo
        if d and 1 <= int(d) <= 31:
            out += "-" + d
    return out


def album_key_from(mbz_album_id, album_artist, album, albumversion, release_date, mode="legacy"):
    """Navidrome PID.Album (SPEC §3.4.2).
    legacy = 'musicbrainz_albumid|albumartistid,album,albumversion,releasedate' (this library)
    0.65   = 'musicbrainz_albumid|albumartistid,album,albumversion'."""
    mbz = (mbz_album_id or "").strip().lower()
    if mbz:
        return "pid1|mbz|" + mbz
    key = ("pid1|tag|" + NK(album_artist or UNKNOWN_ARTIST) + "\x1f" + NK(album or UNKNOWN_ALBUM)
           + "\x1f" + NK(albumversion or ""))
    if mode != "0.65":
        key += "\x1f" + (release_date or "").strip()
    return key


def track_id_for(folder_id, relpath):
    """Folder 1 keeps ID("tr", relpath), which the migration relies on. Other roots are prefixed."""
    return make_id("tr", relpath if folder_id == 1 else f"{folder_id}:{relpath}")


_BAD_NAME = re.compile("[\ufeff\ufffd\x00-\x1f\x7f]")


def name_problem(p):
    """Why a path cannot be used as a stable key, or None. Undecodable bytes arrive from
    os.walk as surrogate escapes; mojibake shows up as BOM/replacement/control chars."""
    if any("\udc80" <= ch <= "\udcff" for ch in p):
        return "file name is not valid UTF-8"
    if _BAD_NAME.search(p):
        return "file name contains BOM/replacement/control characters (mojibake)"
    return None


# ---------------------------------------------------------------------------
# Tag parsing — pure functions over ffprobe JSON (SPEC §3.3)
# ---------------------------------------------------------------------------
def tag_map(probe):
    """Case-INSENSITIVE tag map: lower-cased key -> list of values.
    format.tags first, then each audio stream's tags; the first occurrence wins."""
    out = {}
    sources = [(probe.get("format") or {}).get("tags") or {}]
    for s in probe.get("streams") or []:
        if s.get("codec_type") == "audio":
            sources.append(s.get("tags") or {})
    for src in sources:
        for k, v in src.items():
            lk = str(k).strip().lower()
            if lk in out or v is None:
                continue
            v = str(v)
            if lk in MULTI_KEYS or lk.startswith("musicbrainz"):
                vals = [x.strip() for x in v.split(";")]
            else:
                vals = [v.strip()]
            out[lk] = [x for x in vals if x != ""] or []
    return out


def _first(tags, *aliases):
    for a in aliases:
        v = tags.get(a)
        if v:
            return v[0]
    return ""


def _all(tags, *aliases):
    for a in aliases:
        v = tags.get(a)
        if v:
            return list(v)
    return []


def _leading_int(s):
    m = re.match(r"^\s*(\d+)", s or "")
    n = int(m.group(1)) if m else 0
    return n if 0 <= n <= 9999 else 0


def _year(*vals):
    for v in vals:
        m = re.search(r"(\d{4})", v or "")
        if m:
            return int(m.group(1))
    return 0


def _gain(s):
    m = re.match(r"^\s*([-+]?\d+(?:\.\d+)?)", s or "")
    return float(m.group(1)) if m else None


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _dedupe_nk(names):
    seen, out = set(), []
    for n in names:
        n = N(n)
        if n and NK(n) not in seen:
            seen.add(NK(n))
            out.append(n)
    return out


def split_artists(display, multi):
    if multi:
        return _dedupe_nk(multi) or [UNKNOWN_ARTIST]
    parts = [display]
    for sep in ARTIST_SEPARATORS:
        parts = [p for chunk in parts for p in chunk.split(sep)]
    return _dedupe_nk(parts) or [UNKNOWN_ARTIST]


def _split_light(values):
    out = []
    for v in values:
        for p in re.split(r" / |; ", v):
            out.append(p)
    return _dedupe_nk(out)


def pick_art_stream(probe):
    """The embedded-cover stream: a video stream flagged attached_pic (or an image codec).
    Prefer comment 'Cover (front)'. Never assume its index."""
    cands = []
    for s in probe.get("streams") or []:
        if s.get("codec_type") != "video":
            continue
        disp = s.get("disposition") or {}
        if disp.get("attached_pic") == 1 or s.get("codec_name") in ("mjpeg", "png", "bmp", "gif", "webp"):
            cands.append(s)
    if not cands:
        return None
    for s in cands:
        if str((s.get("tags") or {}).get("comment", "")).lower() == "cover (front)":
            return s
    return cands[0]


def parse_probe(probe, relpath, size=0):
    """ffprobe JSON → the track's derived fields (no DB, no IDs except keys)."""
    tags = tag_map(probe)
    fmt = probe.get("format") or {}
    audio = next((s for s in probe.get("streams") or [] if s.get("codec_type") == "audio"), {})
    suffix = os.path.splitext(relpath)[1].lower().lstrip(".")
    stem = os.path.splitext(os.path.basename(relpath))[0]

    title = N(_first(tags, "title")) or stem
    artists_multi = _all(tags, "artists")
    artist_display = N(_first(tags, "artist")) or (ARTIST_JOINER.join(artists_multi) if artists_multi
                                                     else UNKNOWN_ARTIST)
    compilation = 1 if _first(tags, "compilation", "tcmp").lower() in ("1", "true") else 0
    album_name = N(_first(tags, "album")) or UNKNOWN_ALBUM
    aa_tag = N(_first(tags, "album_artist", "albumartist", "album artist"))
    aa_multi = _all(tags, "albumartists")
    if aa_tag:
        album_artist_display = aa_tag
    elif aa_multi:
        album_artist_display = ARTIST_JOINER.join(N(x) for x in aa_multi)
    elif compilation:
        album_artist_display = VARIOUS
    else:
        album_artist_display = artist_display or UNKNOWN_ARTIST
    if aa_multi:
        album_artists = _dedupe_nk(aa_multi)
    elif not aa_tag and compilation:
        album_artists = [VARIOUS]
    else:
        album_artists = [album_artist_display]

    date = _first(tags, "date", "year")
    releasedate = _first(tags, "releasedate")
    originaldate = _first(tags, "originaldate", "original_year", "originalyear", "tdor")
    # `date` is the YEAR field. It fills release_date only for the formats whose tag
    # mapping does that (RELEASEDATE_FROM_DATE); everywhere else the two stay separate.
    release_src = releasedate or (date if suffix in RELEASEDATE_FROM_DATE else "")

    lyrics = _first(tags, "lyrics", "unsyncedlyrics")
    if not lyrics:
        for k, v in tags.items():
            if k.startswith("lyrics-") and v:
                lyrics = v[0]
                break

    contributors = []
    for role in CONTRIBUTOR_ROLES:
        names = _split_light(_all(tags, *(("lyricist", "text") if role == "lyricist" else (role,))))
        for pos, n in enumerate(names):
            contributors.append((role, "", n, pos))
    for pos, v in enumerate(_all(tags, "performer")):
        m = re.match(r"^(.*?)\s*\(([^)]*)\)\s*$", v)
        name, sub = (m.group(1), m.group(2)) if m else (v, "")
        if N(name):
            contributors.append(("performer", N(sub), N(name), pos))

    genres = []
    for g in _all(tags, "genre"):
        g = N(g)
        if g and g not in genres:
            genres.append(g)

    def br_kbps():
        for v in (audio.get("bit_rate"), fmt.get("bit_rate")):
            x = _num(v)
            if x:
                return int(round(x / 1000))
        dur = _num(fmt.get("duration")) or 0
        return int(round(size * 8 / dur / 1000)) if dur > 0 and size else 0

    rg = {"rg_track_gain": _gain(_first(tags, "replaygain_track_gain")),
          "rg_track_peak": _num(_first(tags, "replaygain_track_peak")),
          "rg_album_gain": _gain(_first(tags, "replaygain_album_gain")),
          "rg_album_peak": _num(_first(tags, "replaygain_album_peak"))}
    for k, r128 in (("rg_track_gain", "r128_track_gain"), ("rg_album_gain", "r128_album_gain")):
        if rg[k] is None and _first(tags, r128):
            v = _num(_first(tags, r128))
            if v is not None:   # Q7.8 at -23 LUFS → ReplayGain reference (-18): +5 dB
                rg[k] = round(v / 256.0 + 5.0, 2)

    art = pick_art_stream(probe)
    advisory = _first(tags, "itunesadvisory")
    return {
        "suffix": suffix, "content_type": CONTENT_TYPES.get(suffix, "application/octet-stream"),
        "codec": audio.get("codec_name") or "",
        "duration": _num(fmt.get("duration")) or 0.0,
        "bit_rate": br_kbps(),
        "sample_rate": int(_num(audio.get("sample_rate")) or 0),
        "bit_depth": int(_num(audio.get("bits_per_raw_sample")) or _num(audio.get("bits_per_sample")) or 0),
        "channels": int(_num(audio.get("channels")) or 0),
        "title": title, "title_sort_tag": N(_first(tags, "title-sort", "titlesort")),
        "subtitle": N(_first(tags, "subtitle", "tit3")),
        "album_name": album_name, "albumversion": N(_first(tags, "albumversion")),
        "album_sort_tag": N(_first(tags, "album-sort", "albumsort")),
        "artist_display": artist_display, "artists": split_artists(artist_display, artists_multi),
        "artist_sort_tag": N(_first(tags, "artist-sort", "artistsort")),
        "album_artist_display": album_artist_display, "album_artists": album_artists,
        "composer_display": N(" / ".join(_all(tags, "composer"))),
        "contributors": contributors,
        "track_no": _leading_int(_first(tags, "track", "tracknumber")),
        "disc_no": _leading_int(_first(tags, "disc", "discnumber")),
        "disc_subtitle": N(_first(tags, "discsubtitle", "setsubtitle")),
        "year": _year(date, releasedate, originaldate),
        "release_date": date_key(release_src),
        "original_date": date_key(originaldate),
        "compilation": compilation,
        "bpm": _leading_int(_first(tags, "bpm", "tbpm")),
        "comment": _first(tags, "comment"),
        "isrc": _all(tags, "isrc", "tsrc"),
        "explicit_status": {"1": "explicit", "2": "clean"}.get(advisory.strip(), ""),
        "lyrics_embedded": lyrics,
        "mbz_recording_id": _first(tags, "musicbrainz_trackid", "musicbrainz track id").lower(),
        "mbz_release_track_id": _first(tags, "musicbrainz_releasetrackid").lower(),
        "mbz_album_id": _first(tags, "musicbrainz_albumid", "musicbrainz album id").lower(),
        "mbz_artist_id": _first(tags, "musicbrainz_artistid").lower(),
        "genres": genres,
        "has_embedded_art": 1 if art else 0,
        "art_stream_index": art.get("index") if art else None,
        "tags_json": json.dumps(tags, ensure_ascii=False, sort_keys=True),
        **rg,
    }


def search_tokens(*texts):
    s = unicodedata.normalize("NFKD", " ".join(t for t in texts if t))
    s = "".join(ch for ch in s if not unicodedata.combining(ch)).casefold()
    s = re.sub(r"[^\w]+|_", " ", s)
    return " ".join(s.split())


def image_mime(b):
    if b[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if b[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if b[:4] == b"RIFF" and b[8:12] == b"WEBP":
        return "image/webp"
    if b[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    return None


# ---------------------------------------------------------------------------
# External tools (default implementations; injectable for tests)
# ---------------------------------------------------------------------------
def ffprobe(path, timeout=60):
    out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format:stream", "-of", "json",
                          path], capture_output=True, timeout=timeout, check=True, stdin=subprocess.DEVNULL)
    return json.loads(out.stdout.decode("utf-8", "replace"))


def ffmpeg_extract_art(path, stream_index, timeout=60):
    out = subprocess.run(["ffmpeg", "-v", "error", "-i", path, "-map", f"0:{stream_index}",
                          "-c", "copy", "-f", "image2pipe", "-"],
                         capture_output=True, timeout=timeout, check=True, stdin=subprocess.DEVNULL)
    return out.stdout


def fp_lib_peaks(path):
    """One decode with fp_lib's decoder, peaks with fp_lib.peaks_from_wav (byte-identical
    to what fp_gate served, SPEC §9.1). No fingerprint here: that is the analysis pass."""
    import tempfile
    import fp_lib
    fd, wav = tempfile.mkstemp(suffix=".wav")
    os.close(fd)
    try:
        fp_lib.decode(path, wav)
        return fp_lib.peaks_from_wav(wav, fp_lib.PEAK_BUCKETS), fp_lib.PEAK_BUCKETS
    finally:
        try:
            os.remove(wav)
        except OSError:
            pass


# ---------------------------------------------------------------------------
# Loudness (SPEC §8.5): ebur128 over the decoded audio → computed ReplayGain
# ---------------------------------------------------------------------------
RG_REFERENCE_LUFS = -18.0       # ReplayGain 2.0 reference; what matched the library's loudgain tags
SILENCE_LUFS = -70.0            # ebur128's absolute gate: I == -70 means "nothing measured"

_EBU_NUM = r"(-?(?:\d+(?:\.\d+)?|inf))"


def parse_ebur128(stderr):
    """Parse ffmpeg's ebur128 SUMMARY block. Returns (lufs, true_peak_dbfs, lra).

    The trap: ebur128 also prints one progress line per frame, and the `I:` on the early
    ones is the -70 LUFS floor before any audio is measured. A search for the first `I:`
    returns -70 for every file. So this anchors on the LAST `Summary:` and reads the values
    after it. Raises ValueError when there is no summary (ffmpeg failed or was cut short).
    A peak of `-inf` (digital silence) comes back as None."""
    if isinstance(stderr, bytes):
        stderr = stderr.decode("utf-8", "replace")
    at = stderr.rfind("Summary:")
    if at < 0:
        raise ValueError("no ebur128 Summary block in ffmpeg output")
    tail = stderr[at:]

    def grab(label):
        m = re.search(r"^\s*" + label + r":\s*" + _EBU_NUM, tail, re.M)
        if not m:
            return None
        v = float(m.group(1))
        return None if v in (float("inf"), float("-inf")) else v
    lufs = grab("I")
    if lufs is None:
        raise ValueError("ebur128 Summary has no integrated loudness (I:)")
    return lufs, grab("Peak"), grab("LRA")


def track_gain_from_lufs(lufs):
    """ReplayGain 2.0 track gain in dB: -18 - LUFS, rounded to 0.01. None for silence/unmeasured."""
    if lufs is None or lufs <= SILENCE_LUFS:
        return None
    return round(RG_REFERENCE_LUFS - lufs, 2)


def linear_peak(dbfs):
    """ReplayGain stores peak as a LINEAR ratio (1.0 = full scale), not dB."""
    if dbfs is None:
        return None
    return round(10 ** (dbfs / 20.0), 6)


def album_lufs(tracks):
    """Duration-weighted ENERGY mean of track loudness: E_i = 10^(L_i/10),
    L = 10*log10(sum(E_i*d_i)/sum(d_i)). An approximation of measuring the album as one stream
    (BS.1770 gating is applied per track, not over the album). `tracks` = [(lufs, duration)].
    Tracks without a measurement, silent ones and zero durations are left out."""
    num = den = 0.0
    for lufs, dur in tracks:
        if lufs is None or lufs <= SILENCE_LUFS or not dur or dur <= 0:
            continue
        num += (10 ** (lufs / 10.0)) * dur
        den += dur
    if den <= 0:
        return None
    return 10 * __import__("math").log10(num / den)


EBUR128_ARGS = ["-af", "ebur128=peak=true", "-f", "null", "-"]


def ffmpeg_loudness(path, timeout=600):
    """ebur128 over the file on its own (used only when peaks are not also wanted)."""
    out = subprocess.run(["ffmpeg", "-hide_banner", "-nostats", "-v", "info", "-i", path,
                          "-map", "0:a:0", *EBUR128_ARGS],
                         capture_output=True, timeout=timeout, check=True, stdin=subprocess.DEVNULL)
    return parse_ebur128(out.stderr)


def fp_lib_analyze(path, want_peaks, want_loudness, timeout=900):
    """The default analysis: ONE decode of the file. With both wanted, one ffmpeg run has two
    outputs: (1) fp_lib's WAV, with exactly fp_lib.decode's options (mono, 11025 Hz, s16le), for
    byte-identical peaks; (2) ebur128 on the full-rate, all-channel audio. ebur128 does NOT run on
    the 11025 Hz mono WAV: a mono downmix and the lost high band (which K-weighting boosts) would
    shift the loudness. Returns {"peaks": (bytes, buckets) | None, "loudness": (lufs, tp, lra) | None}."""
    import tempfile
    import fp_lib
    if want_loudness and not want_peaks:
        return {"peaks": None, "loudness": ffmpeg_loudness(path)}
    if want_peaks and not want_loudness:
        return {"peaks": fp_lib_peaks(path), "loudness": None}
    fd, wav = tempfile.mkstemp(suffix=".wav")
    os.close(fd)
    try:
        out = subprocess.run(
            ["ffmpeg", "-hide_banner", "-nostats", "-v", "info", "-y", "-i", path,
             "-map", "0:a:0", "-ac", "1", "-ar", str(fp_lib.SR), "-c:a", "pcm_s16le", wav,
             "-map", "0:a:0", *EBUR128_ARGS],
            capture_output=True, timeout=timeout, check=True, stdin=subprocess.DEVNULL)
        return {"peaks": (fp_lib.peaks_from_wav(wav, fp_lib.PEAK_BUCKETS), fp_lib.PEAK_BUCKETS),
                "loudness": parse_ebur128(out.stderr)}
    finally:
        try:
            os.remove(wav)
        except OSError:
            pass


# ---------------------------------------------------------------------------
# Tempo / style / embedding: the neontune-essentia sidecar, over HTTP
# ---------------------------------------------------------------------------
class SonicUnavailable(Exception):
    """The sidecar could not be reached (or is not ready): not this track's fault."""


def parse_sonic(doc):
    """The sidecar's /analyze reply → the track_analysis values, validated. ValueError if bad."""
    if not isinstance(doc, dict):
        raise ValueError("reply is not an object")
    try:
        emb = base64.b64decode(doc.get("embedding") or "", validate=True)
    except (ValueError, TypeError):
        raise ValueError("embedding is not base64")
    if len(emb) != EMBED_DIMS * 4:
        raise ValueError(f"embedding has {len(emb)} bytes, expected {EMBED_DIMS * 4}")
    vec = struct.unpack(f"<{EMBED_DIMS}f", emb)
    if not all(math.isfinite(x) for x in vec) or not any(vec):
        raise ValueError("embedding is not finite or all zero")
    bpm = doc.get("bpm")
    bpm = float(bpm) if isinstance(bpm, (int, float)) and math.isfinite(bpm) and bpm > 0 else None
    key, scale = doc.get("key"), doc.get("scale")
    mkey = " ".join(str(x).strip() for x in (key, scale) if isinstance(x, str) and x.strip()) or None
    styles = []
    for st in doc.get("styles") or []:
        if isinstance(st, dict) and isinstance(st.get("name"), str) and isinstance(st.get("p"), (int, float)):
            styles.append({"name": st["name"][:100], "p": round(float(st["p"]), 4)})
    dance = doc.get("danceability")
    dance = float(dance) if isinstance(dance, (int, float)) and math.isfinite(dance) else None
    return {"bpm": round(bpm, 2) if bpm else None, "musical_key": mkey,
            "style": json.dumps(styles[:5], separators=(",", ":")), "danceability": dance,
            "embedding": emb}


def essentia_analyze(path, url=None, timeout=None, token=None):
    """POST {path} to the sidecar's /analyze with X-Neon-Internal = token (default ESSENTIA_TOKEN).
    Returns parse_sonic(reply).
    SonicUnavailable: cannot connect, 401/403 (token missing or wrong: a configuration problem,
    not this track's), or 502/503/504 (models not loaded, token unset on the sidecar, proxy down).
    ValueError: this track failed (bad file, other 4xx/422, timeout reading the reply, bad reply)."""
    base = (url if url is not None else ESSENTIA_URL).rstrip("/")
    if not base:
        raise SonicUnavailable("NEON_CORE_ESSENTIA_URL is not set")
    headers = {"Content-Type": "application/json"}
    token = ESSENTIA_TOKEN if token is None else token
    if token:
        headers[INTERNAL_HEADER] = token
    req = urllib.request.Request(base + "/analyze", data=json.dumps({"path": path}).encode("utf-8"),
                                 headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout or ESSENTIA_TIMEOUT) as r:
            body = r.read()
    except urllib.error.HTTPError as e:
        try:
            msg = json.loads(e.read().decode("utf-8", "replace")).get("error") or e.reason
        except (ValueError, AttributeError, OSError):
            msg = e.reason
        if e.code in (401, 403, 502, 503, 504):
            raise SonicUnavailable(f"HTTP {e.code}: {msg}")
        raise ValueError(f"HTTP {e.code}: {msg}")
    except TimeoutError:
        raise ValueError(f"no reply within {timeout or ESSENTIA_TIMEOUT:.0f}s")
    except (urllib.error.URLError, ConnectionError, OSError) as e:
        raise SonicUnavailable(str(getattr(e, "reason", e)))
    try:
        doc = json.loads(body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        raise ValueError("reply is not JSON")
    return parse_sonic(doc)


# ---------------------------------------------------------------------------
# Settings and folders
# ---------------------------------------------------------------------------
DEFAULTS = {"library.paths": ["/music"], "library.follow_symlinks": False,
            "library.ignore_dot_folders": True, "scanner.workers": 4, "album.pid": "legacy",
            "analysis.peaks_enabled": True, "analysis.loudness_enabled": True, "analysis.sonic_enabled": True,
            "scan.watch": False, "scan.watch_interval": 60,
            "library.browse_root": "/"}


def read_settings(conn):
    out = dict(DEFAULTS)
    try:
        for k, v in conn.execute("SELECT k, v FROM settings"):
            if not k.startswith("soulseek."):     # the scanner has no use for the slskd login
                out[k] = json.loads(v)
    except sqlite3.OperationalError:
        pass
    return out


def sync_folders(conn, paths):
    """music_folder row per configured root, matched by path. New roots get max(id)+1;
    a removed root keeps its row (and its ID) so re-adding it restores the same track IDs."""
    rows = {r[1]: r[0] for r in conn.execute("SELECT id, path FROM music_folder")}
    out = []
    for p in paths:
        p = os.path.normpath(p)
        fid = rows.get(p)
        if fid is None:
            fid = (conn.execute("SELECT coalesce(max(id), 0) + 1 FROM music_folder").fetchone()[0])
            conn.execute("INSERT INTO music_folder(id, name, path) VALUES (?, ?, ?)",
                         (fid, os.path.basename(p) or "Music", p))
            rows[p] = fid
        out.append((fid, p))
    return out


def walk(root, follow_symlinks, ignore_dot_folders, stats, on_progress=None):
    """Yield (relpath, abs_path, stat) for audio files under root. Skipped names are
    appended to stats['skipped_names']; directories counted in stats['folders']."""
    visited = set()
    for dirpath, dirnames, filenames in os.walk(root, followlinks=follow_symlinks,
                                                onerror=lambda e: stats["walk_errors"].append(str(e))):
        try:
            st = os.stat(dirpath)
            key = (st.st_dev, st.st_ino)
            if key in visited:          # symlink loop
                dirnames[:] = []
                continue
            visited.add(key)
        except OSError:
            pass
        stats["folders"] += 1
        keep = []
        for d in sorted(dirnames):
            if ignore_dot_folders and d.startswith("."):
                continue
            if not follow_symlinks and os.path.islink(os.path.join(dirpath, d)):
                continue
            keep.append(d)
        dirnames[:] = keep
        for fn in sorted(filenames):
            if fn.startswith(".") or fn.lower().endswith(IGNORED_SUFFIXES):
                continue
            if os.path.splitext(fn)[1].lower() not in AUDIO_EXTS:
                continue
            full = os.path.join(dirpath, fn)
            rel = os.path.relpath(full, root).replace(os.sep, "/")
            why = name_problem(rel)
            if why:
                stats["skipped_names"].append((rel.encode("utf-8", "surrogateescape")
                                               .decode("utf-8", "replace"), why))
                continue
            if not follow_symlinks and os.path.islink(full):
                continue
            try:
                st = os.stat(full)
            except OSError as e:
                stats["walk_errors"].append(f"{rel}: {e}")
                continue
            if on_progress:
                on_progress()
            yield rel, full, st


# ---------------------------------------------------------------------------
# The scanner
# ---------------------------------------------------------------------------
class ScanAborted(Exception):
    pass


class Scanner:
    def __init__(self, db_path, probe=None, extract_art=None, decode_peaks=None, clock=time.time,
                 measure_loudness=None, analyze=None, analyze_sonic=None):
        self.db_path = db_path
        self.probe = probe or ffprobe
        self.extract_art = extract_art or ffmpeg_extract_art
        self.decode_peaks = decode_peaks or fp_lib_peaks
        self.measure_loudness = measure_loudness or ffmpeg_loudness
        if analyze is not None:
            self.analyze = analyze
        elif decode_peaks is None and measure_loudness is None:
            self.analyze = fp_lib_analyze           # one decode for both (production)
        else:                                       # tests: compose the injected tools
            self.analyze = self._composed_analyze
        # tempo/style/embedding: injectable; production uses the sidecar only when its URL is set
        self.analyze_sonic = analyze_sonic or (essentia_analyze if ESSENTIA_URL else None)
        self._sonic_down = False      # set for the rest of one pass once the sidecar is unreachable
        self.clock = clock
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._queued = None          # None, or {"full": bool, "reason": str}
        self._thread = None
        self._stop = False
        self.status = {"scanning": False, "count": 0, "folderCount": 0, "scanType": "quick",
                       "started_mono": None, "queued": False, "phase": "idle",
                       "analysisPending": 0, "analysisDone": 0, "reason": "",
                       # the analysis pass's live position (Neon-Core's /api/processing view)
                       "analysisCurrent": None, "analysisStarted": None, "analysisStartedMono": None}
        self.last_result = None

    # --- DB --------------------------------------------------------------
    def _connect(self):
        conn = sqlite3.connect(self.db_path, timeout=30, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=30000")
        return conn

    # --- background control ----------------------------------------------
    def request(self, full=False, reason="startScan"):
        """Queue a scan (merging with a queued one) and make sure the worker runs.
        Sets scanning=True synchronously so the startScan response already shows it."""
        with self._lock:
            if self._queued:
                self._queued["full"] = self._queued["full"] or full
                self._queued["reason"] = self._queued["reason"] or reason
            else:
                self._queued = {"full": full, "reason": reason}
            self.status["queued"] = True
            if not self.status["scanning"] and self.status["phase"] in ("idle", "peaks"):
                self.status.update(scanning=True, scanType="full" if full else "quick", count=0,
                                   folderCount=0, started_mono=time.monotonic(), reason=reason)
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(target=self._worker, name="neon-core-scanner",
                                                daemon=True)
                self._thread.start()
        self._wake.set()

    def busy(self):
        with self._lock:
            return self.status["scanning"] or self._queued is not None

    def wait_idle(self, timeout=60):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            with self._lock:
                idle = (self._queued is None and not self.status["scanning"]
                        and self.status["phase"] == "idle")
            if idle:
                return True
            time.sleep(0.02)
        return False

    def _take(self):
        with self._lock:
            q, self._queued = self._queued, None
            self.status["queued"] = False
            return q

    def _worker(self):
        while not self._stop:
            q = self._take()
            if q is None:
                with self._lock:
                    if self._queued is None:
                        self.status["phase"] = "idle"
                        self._thread = None
                        return
                continue
            try:
                self.run(full=q["full"], reason=q["reason"])
            except Exception:  # never let the thread die silently
                log.exception("scan failed")

    def snapshot(self):
        with self._lock:
            st = dict(self.status)
        if st["scanning"] and st["started_mono"] is not None:
            st["elapsedTime"] = int((time.monotonic() - st["started_mono"]) * 1e9)
        return st

    def _set(self, **kw):
        with self._lock:
            self.status.update(kw)

    def _interrupt_requested(self):
        with self._lock:
            return self._queued is not None or self._stop

    # --- one complete scan (tag pass + peaks pass) -------------------------
    def run(self, full=False, reason="manual"):
        conn = self._connect()
        try:
            self._set(scanning=True, phase="tags", scanType="full" if full else "quick", count=0,
                      folderCount=0, started_mono=time.monotonic(), reason=reason)
            result = self._tag_pass(conn, full, reason)
            self.last_result = result
            self._set(scanning=False, phase="peaks")
            settings = read_settings(conn)
            want_p = bool(settings.get("analysis.peaks_enabled", True))
            want_l = bool(settings.get("analysis.loudness_enabled", True))
            want_s = bool(settings.get("analysis.sonic_enabled", True)) and self.analyze_sonic is not None
            if want_p or want_l or want_s:
                self._analysis_pass(conn, full, want_p, want_l, want_s)
            return result
        finally:
            self._set(scanning=False, phase="idle")
            conn.close()

    # --- tag pass ------------------------------------------------------------
    def _tag_pass(self, conn, full, reason):
        started = int(self.clock())
        stype = "full" if full else "quick"
        settings = read_settings(conn)
        paths = settings.get("library.paths") or ["/music"]
        follow = bool(settings.get("library.follow_symlinks"))
        ignore_dot = bool(settings.get("library.ignore_dot_folders", True))
        workers = max(1, int(settings.get("scanner.workers") or 4))
        mode = settings.get("album.pid") or "legacy"
        conn.execute("BEGIN IMMEDIATE")
        roots = sync_folders(conn, paths)
        run_id = conn.execute("INSERT INTO scan_run(started, type) VALUES (?, ?)",
                              (started, stype)).lastrowid
        for k, v in (("last_scan_started", str(started)), ("last_scan_type", stype)):
            conn.execute("INSERT OR REPLACE INTO meta(k, v) VALUES (?, ?)", (k, v))
        conn.execute("COMMIT")
        stats = {"folders": 0, "skipped_names": [], "walk_errors": [], "probe_errors": []}
        try:
            res = self._tag_pass_inner(conn, full, roots, follow, ignore_dot, workers, mode, stats)
            err = res.pop("error", None)
        except Exception as e:  # noqa: BLE001 — recorded, reported via getScanStatus
            log.exception("tag pass failed")
            try:
                conn.execute("ROLLBACK")
            except sqlite3.OperationalError:
                pass
            res, err = {"files_seen": 0, "added": 0, "updated": 0, "missing": 0}, f"scan failed: {e}"
        finished = int(self.clock())
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("UPDATE scan_run SET finished=?, files_seen=?, added=?, updated=?, renamed=0, "
                     "missing=?, error=? WHERE id=?",
                     (finished, res["files_seen"], res["added"], res["updated"], res["missing"], err,
                      run_id))
        for k, v in (("last_scan_finished", str(finished)), ("last_scan_error", err or ""),
                     ("last_scan_reason", reason)):
            conn.execute("INSERT OR REPLACE INTO meta(k, v) VALUES (?, ?)", (k, v))
        conn.execute("COMMIT")
        res.update(error=err, skipped_names=stats["skipped_names"], walk_errors=stats["walk_errors"],
                   probe_errors=stats["probe_errors"], folders=stats["folders"])
        for rel, why in stats["skipped_names"]:
            log.warning("skipped %r: %s", rel, why)
        log.info("scan (%s, %s) done: %s", stype, reason,
                 {k: (len(v) if isinstance(v, list) else v) for k, v in res.items()})
        return res

    def _tag_pass_inner(self, conn, full, roots, follow, ignore_dot, workers, mode, stats):
        now = int(self.clock())
        active_fids = {fid for fid, _ in roots}
        existing = {}
        for r in conn.execute("SELECT seq, id, folder_id, path, size, mtime_ns, missing, album_id "
                              "FROM track"):
            existing[(r["folder_id"], r["path"])] = r
        seen, todo, per_root_seen, unavailable = set(), [], Counter(), set()

        def progress():
            with self._lock:
                self.status["count"] += 1
                self.status["folderCount"] = stats["folders"]

        for fid, root in roots:
            if not os.path.isdir(root):
                unavailable.add(fid)
                stats["walk_errors"].append(f"library root {root} is not a readable directory")
                continue
            for rel, full_path, st in walk(root, follow, ignore_dot, stats, progress):
                seen.add((fid, rel))
                per_root_seen[fid] += 1
                row = existing.get((fid, rel))
                if (full or row is None or row["missing"] or row["size"] != st.st_size
                        or row["mtime_ns"] != st.st_mtime_ns):
                    todo.append((fid, rel, full_path, st))
        self._set(folderCount=stats["folders"])

        # probe in a bounded pool; embedded art extracted in the same worker
        def work(item):
            fid, rel, full_path, st = item
            probe = self.probe(full_path)
            info = parse_probe(probe, rel, st.st_size)
            art = None
            if info["art_stream_index"] is not None:
                try:
                    data = self.extract_art(full_path, info["art_stream_index"])
                    mime = image_mime(data or b"")
                    if data and mime:
                        art = (hashlib.sha1(data).hexdigest(), mime, data)
                except Exception as e:  # noqa: BLE001 — art failure is never fatal
                    log.warning("art extraction failed for %s: %s", rel, e)
            return item, info, art

        results = []
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            for fut_item, fut in [(it, pool.submit(work, it)) for it in todo]:
                try:
                    item, info, art = fut.result()
                except Exception as e:  # noqa: BLE001
                    stats["probe_errors"].append(f"{fut_item[1]}: {e}")
                    continue
                if art:
                    sha, mime, data = art
                    conn.execute("INSERT OR IGNORE INTO art_blob(sha1, mime, bytes, data, ref_count) "
                                 "VALUES (?, ?, ?, ?, 0)", (sha, mime, len(data), data))
                    info["art_sha1"] = sha
                else:
                    info["art_sha1"] = None
                results.append((item, info))

        # ---- one write transaction: tracks, missing flags, rollups -----------------
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("PRAGMA defer_foreign_keys=ON")
        added = updated = 0
        old_album = {}
        for (fid, rel, full_path, st), info in results:
            row = existing.get((fid, rel))
            if row is None:
                added += 1
            else:
                updated += 1
                old_album[row["id"]] = row["album_id"]
            self._write_track(conn, fid, rel, st, info, mode, now)

        # missing: unseen paths in active roots (with the safety valve), all tracks of removed roots
        missing = 0
        error = None
        present_by_root = Counter(r["folder_id"] for r in existing.values() if not r["missing"])
        for fid in active_fids:
            if fid in unavailable:
                continue
            known = present_by_root.get(fid, 0)
            if known and per_root_seen[fid] < known * SAFETY_MIN_RATIO:
                error = (f"safety valve: root {dict(roots)[fid]} has {per_root_seen[fid]} files, "
                         f"fewer than {int(SAFETY_MIN_RATIO * 100)}% of {known} known; "
                         "nothing marked missing for it")
                continue
            for (rfid, path), r in existing.items():
                if rfid == fid and not r["missing"] and (rfid, path) not in seen:
                    conn.execute("UPDATE track SET missing=1, missing_since=? WHERE seq=?", (now, r["seq"]))
                    missing += 1
        cur = conn.execute("UPDATE track SET missing=1, missing_since=? WHERE missing=0 AND folder_id "
                           f"NOT IN ({','.join('?' * len(active_fids)) or 'NULL'})", (now, *active_fids))
        missing += cur.rowcount
        if unavailable and not error:
            error = "; ".join(stats["walk_errors"][:3])
        if stats["probe_errors"] and not error:
            error = (f"{len(stats['probe_errors'])} file(s) could not be read by ffprobe, "
                     f"e.g. {stats['probe_errors'][0][:200]}")

        self._aggregate(conn, now, mode)
        self._move_album_annotations(conn, old_album)
        conn.execute("UPDATE art_blob SET ref_count = (SELECT count(*) FROM track t WHERE t.art_sha1 = "
                     "art_blob.sha1) + (SELECT count(*) FROM album a WHERE a.art_sha1 = art_blob.sha1) + "
                     "(SELECT count(*) FROM artist r WHERE r.art_sha1 = art_blob.sha1)")
        conn.execute("DELETE FROM art_blob WHERE ref_count = 0")
        if added or updated or missing:
            conn.execute("INSERT OR REPLACE INTO meta(k, v) VALUES ('library_last_modified_ms', ?)",
                         (str(int(self.clock() * 1000)),))
        conn.execute("COMMIT")
        return {"files_seen": len(seen), "added": added, "updated": updated, "missing": missing,
                "probed": len(todo), "error": error}

    def _upsert_artist(self, conn, name, sort_tag, mbz, now):
        key = NK(name)
        aid = make_id("ar", key)
        ok = OK(name)
        conn.execute("INSERT INTO artist(id, artist_key, name, sort_tag, order_key, index_letter, "
                     "mbz_artist_id, created, updated) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
                     "ON CONFLICT(id) DO UPDATE SET "
                     "sort_tag = CASE WHEN excluded.sort_tag <> '' THEN excluded.sort_tag ELSE sort_tag END, "
                     "mbz_artist_id = CASE WHEN excluded.mbz_artist_id <> '' THEN excluded.mbz_artist_id "
                     "ELSE mbz_artist_id END",
                     (aid, key, name, sort_tag or "", ok, index_letter(ok), mbz or "", now, now))
        return aid

    def _write_track(self, conn, fid, rel, st, info, mode, now):
        tid = track_id_for(fid, rel)
        artist_ids = [self._upsert_artist(conn, n, info["artist_sort_tag"] if i == 0 else "",
                                          info["mbz_artist_id"] if i == 0 else "", now)
                      for i, n in enumerate(info["artists"])]
        aa_ids = [self._upsert_artist(conn, n, "", "", now) for n in info["album_artists"]]
        akey = album_key_from(info["mbz_album_id"], info["album_artist_display"], info["album_name"],
                              info["albumversion"], info["release_date"], mode)
        album_id = make_id("al", akey)
        group_key = NK(info["album_artist_display"]) + "|" + NK(info["album_name"])
        cols = {
            "id": tid, "folder_id": fid, "path": rel, "size": st.st_size, "mtime_ns": st.st_mtime_ns,
            "birth": now, "updated": now, "missing": 0, "missing_since": None,
            "suffix": info["suffix"], "content_type": info["content_type"], "codec": info["codec"],
            "duration": info["duration"], "bit_rate": info["bit_rate"],
            "sample_rate": info["sample_rate"], "bit_depth": info["bit_depth"],
            "channels": info["channels"], "title": info["title"],
            "title_sort_tag": info["title_sort_tag"], "title_order_key": OK(info["title"]),
            "subtitle": info["subtitle"], "album_id": album_id, "group_key": group_key,
            "date_key": info["release_date"], "album_name": info["album_name"],
            "artist_display": info["artist_display"], "artist_id": artist_ids[0],
            "album_artist_display": info["album_artist_display"],
            "composer_display": info["composer_display"], "track_no": info["track_no"],
            "disc_no": info["disc_no"], "disc_subtitle": info["disc_subtitle"], "year": info["year"],
            "release_date": info["release_date"], "original_date": info["original_date"],
            "compilation": info["compilation"], "bpm": info["bpm"], "comment": info["comment"],
            "isrc": json.dumps(info["isrc"]), "explicit_status": info["explicit_status"],
            "lyrics_embedded": info["lyrics_embedded"], "mbz_recording_id": info["mbz_recording_id"],
            "mbz_release_track_id": info["mbz_release_track_id"], "mbz_album_id": info["mbz_album_id"],
            "rg_track_gain": info["rg_track_gain"], "rg_track_peak": info["rg_track_peak"],
            "rg_album_gain": info["rg_album_gain"], "rg_album_peak": info["rg_album_peak"],
            "has_embedded_art": info["has_embedded_art"], "art_sha1": info.get("art_sha1"),
            "tags_json": info["tags_json"],
            "search_text": search_tokens(info["title"], info["album_name"], info["artist_display"],
                                         info["album_artist_display"], info["composer_display"]),
        }
        keep_on_update = {"id", "folder_id", "path", "birth"}
        names = list(cols)
        sets = ", ".join(f"{c} = excluded.{c}" for c in names if c not in keep_on_update)
        conn.execute(f"INSERT INTO track({', '.join(names)}) VALUES ({', '.join('?' * len(names))}) "
                     f"ON CONFLICT(folder_id, path) DO UPDATE SET {sets}", [cols[c] for c in names])
        conn.execute("DELETE FROM track_artist WHERE track_id = ?", (tid,))
        rows = [(tid, aid, "artist", "", i) for i, aid in enumerate(artist_ids)]
        rows += [(tid, aid, "albumartist", "", i) for i, aid in enumerate(aa_ids)]
        for role, sub, name, pos in info["contributors"]:
            rows.append((tid, self._upsert_artist(conn, name, "", "", now), role, sub, pos))
        conn.executemany("INSERT OR IGNORE INTO track_artist(track_id, artist_id, role, sub_role, position) "
                         "VALUES (?, ?, ?, ?, ?)", rows)
        conn.execute("DELETE FROM track_genre WHERE track_id = ?", (tid,))
        for pos, g in enumerate(info["genres"]):
            conn.execute("INSERT OR IGNORE INTO genre(name) VALUES (?)", (g,))
            gid = conn.execute("SELECT id FROM genre WHERE name = ?", (g,)).fetchone()[0]
            conn.execute("INSERT OR IGNORE INTO track_genre(track_id, genre_id, position) VALUES (?, ?, ?)",
                         (tid, gid, pos))

    # --- aggregation (SPEC §3.9): full recompute inside the scan transaction ------
    def _aggregate(self, conn, now, mode):
        tracks = conn.execute(
            "SELECT t.*, (SELECT g.name FROM track_genre tg JOIN genre g ON g.id = tg.genre_id "
            "WHERE tg.track_id = t.id ORDER BY tg.position LIMIT 1) AS first_genre "
            "FROM track t WHERE t.missing = 0 "
            "ORDER BY t.album_id, t.disc_no, t.track_no, t.title_order_key, t.path").fetchall()
        aa_rows = defaultdict(list)
        for r in conn.execute("SELECT ta.track_id, ta.artist_id FROM track_artist ta JOIN track t "
                              "ON t.id = ta.track_id WHERE t.missing = 0 AND ta.role = 'albumartist' "
                              "ORDER BY ta.position"):
            aa_rows[r[0]].append(r[1])
        by_album = defaultdict(list)
        for t in tracks:
            by_album[t["album_id"]].append(t)

        def most_common(vals):
            vals = [v for v in vals if v]
            if not vals:
                return ""
            c = Counter(vals)
            best = max(c.values())
            return min(v for v, n in c.items() if n == best)

        present_albums = set()
        conn.execute("DELETE FROM album_artist")
        for alid, ts in by_album.items():
            present_albums.add(alid)
            first = ts[0]
            mode_key = None
            row = conn.execute("SELECT album_key FROM album WHERE id = ?", (alid,)).fetchone()
            if row:
                mode_key = row[0]
            aas = []
            for t in ts:
                for a in aa_rows.get(t["id"], []):
                    if a not in aas:
                        aas.append(a)
            aa_id = aas[0] if aas else first["artist_id"]
            years = [t["year"] for t in ts if t["year"]]
            cover = next((t for t in ts if t["art_sha1"]), None)
            discs = sorted({(t["disc_no"], t["disc_subtitle"]) for t in ts if t["disc_subtitle"]})
            sort_tag = ""
            try:
                sort_tag = json.loads(first["tags_json"]).get("albumsort", [""])[0]
            except (ValueError, IndexError, AttributeError):
                pass
            vals = {
                "id": alid,
                "album_key": mode_key or alid,   # replaced below when new
                "group_key": first["group_key"], "name": first["album_name"], "sort_tag": sort_tag,
                "order_key": OK(first["album_name"]), "album_artist": first["album_artist_display"],
                "album_artist_id": aa_id, "album_artist_order_key": OK(first["album_artist_display"]),
                "compilation": 1 if any(t["compilation"] for t in ts) else 0,
                "min_year": min(years) if years else 0, "max_year": max(years) if years else 0,
                "release_date": most_common(t["release_date"] for t in ts),
                "original_date": most_common(t["original_date"] for t in ts),
                "genre": most_common(t["first_genre"] for t in ts),
                "song_count": len(ts), "duration": sum(t["duration"] for t in ts),
                "size": sum(t["size"] for t in ts),
                "disc_titles": json.dumps([{"disc": d, "title": s} for d, s in discs]),
                "mbz_album_id": most_common(t["mbz_album_id"] for t in ts),
                "cover_track_id": cover["id"] if cover else None,
                "art_sha1": cover["art_sha1"] if cover else None,
                "created": min(t["birth"] for t in ts), "updated": max(t["updated"] for t in ts),
                "missing": 0,
            }
            if not mode_key:
                vals["album_key"] = self._album_key_of(first, mode)
            names = list(vals)
            sets = ", ".join(f"{c} = excluded.{c}" for c in names if c not in ("id", "album_key"))
            conn.execute(f"INSERT INTO album({', '.join(names)}) VALUES ({', '.join('?' * len(names))}) "
                         f"ON CONFLICT(id) DO UPDATE SET {sets}", [vals[c] for c in names])
            conn.executemany("INSERT OR IGNORE INTO album_artist(album_id, artist_id, position) "
                             "VALUES (?, ?, ?)", [(alid, a, i) for i, a in enumerate(aas)])
        # albums without present tracks: keep the row and its ID, flag missing
        for (alid,) in conn.execute("SELECT id FROM album WHERE missing = 0").fetchall():
            if alid not in present_albums:
                conn.execute("UPDATE album SET missing = 1, song_count = 0, duration = 0, size = 0 "
                             "WHERE id = ?", (alid,))

        # artists
        song_count = Counter()
        roles = defaultdict(set)
        for r in conn.execute("SELECT ta.artist_id, ta.role, ta.track_id FROM track_artist ta JOIN track t "
                              "ON t.id = ta.track_id WHERE t.missing = 0"):
            roles[r[0]].add(r[1])
        for r in conn.execute("SELECT ta.artist_id, count(DISTINCT ta.track_id) FROM track_artist ta "
                              "JOIN track t ON t.id = ta.track_id WHERE t.missing = 0 GROUP BY 1"):
            song_count[r[0]] = r[1]
        album_count = Counter()
        art = {}
        for r in conn.execute("SELECT aa.artist_id, a.id, a.art_sha1 FROM album_artist aa JOIN album a "
                              "ON a.id = aa.album_id WHERE a.missing = 0 "
                              "ORDER BY a.max_year = 0, a.max_year, a.order_key, a.id"):
            album_count[r[0]] += 1
            if r[2] and r[0] not in art:
                art[r[0]] = r[2]
        for (aid,) in conn.execute("SELECT id FROM artist").fetchall():
            present = song_count.get(aid, 0) > 0
            conn.execute("UPDATE artist SET album_count = ?, song_count = ?, roles = ?, art_sha1 = ?, "
                         "missing = ?, updated = CASE WHEN missing <> ? THEN ? ELSE updated END WHERE id = ?",
                         (album_count.get(aid, 0), song_count.get(aid, 0),
                          json.dumps(sorted(roles.get(aid, ()))), art.get(aid),
                          0 if present else 1, 0 if present else 1, now, aid))

    @staticmethod
    def _album_key_of(t, mode):
        try:
            av = (json.loads(t["tags_json"]).get("albumversion") or [""])[0]
        except (ValueError, AttributeError):
            av = ""
        return album_key_from(t["mbz_album_id"], t["album_artist_display"], t["album_name"], av,
                              t["date_key"], mode)

    def _move_album_annotations(self, conn, old_album):
        """SPEC §3.4.2: an album that lost all its tracks to exactly one other album passes its
        annotations (every user's) to it, merged per user."""
        if not old_album:
            return
        dest = defaultdict(set)
        for tid, old in old_album.items():
            r = conn.execute("SELECT album_id FROM track WHERE id = ? AND missing = 0", (tid,)).fetchone()
            if r and r[0] != old:
                dest[old].add(r[0])
        for old, news in dest.items():
            still = conn.execute("SELECT count(*) FROM track WHERE album_id = ? AND missing = 0",
                                 (old,)).fetchone()[0]
            if still or len(news) != 1:
                continue
            new = next(iter(news))
            for a in conn.execute("SELECT * FROM annotation WHERE item_type = 'album' AND item_id = ?",
                                  (old,)).fetchall():
                conn.execute(
                    "INSERT INTO annotation(user_id, item_type, item_id, starred_at, rating, play_count, "
                    "play_date, rated_at) VALUES (?, 'album', ?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(user_id, item_type, item_id) DO UPDATE SET "
                    "starred_at = CASE WHEN starred_at IS NULL THEN excluded.starred_at "
                    "  WHEN excluded.starred_at IS NULL THEN starred_at "
                    "  ELSE min(starred_at, excluded.starred_at) END, "
                    "rating = max(rating, excluded.rating), play_count = play_count + excluded.play_count, "
                    "play_date = max(coalesce(play_date, 0), coalesce(excluded.play_date, 0)), "
                    "rated_at = max(coalesce(rated_at, 0), coalesce(excluded.rated_at, 0))",
                    (a["user_id"], new, a["starred_at"], a["rating"], a["play_count"], a["play_date"],
                     a["rated_at"]))
                conn.execute("DELETE FROM annotation WHERE user_id = ? AND item_type = 'album' AND item_id = ?",
                             (a["user_id"], old))

    # --- analysis pass: peaks + loudness (resumable) ----------------------
    def _composed_analyze(self, path, want_peaks, want_loudness):
        out = {"peaks": None, "loudness": None, "errors": {}}
        if want_peaks:
            try:
                out["peaks"] = self.decode_peaks(path)
            except Exception as e:  # noqa: BLE001
                out["errors"]["peaks"] = str(e)[:500]
        if want_loudness:
            try:
                out["loudness"] = self.measure_loudness(path)
            except Exception as e:  # noqa: BLE001
                out["errors"]["loudness"] = str(e)[:500]
        return out

    def _analysis_pass(self, conn, full, want_peaks, want_loudness, want_sonic=False):
        """Per present track, work out what is missing and do only that:
        - stale (size/mtime differ from the analysed ones): everything is redone;
        - peaks wanted and NULL (and no stored error, or a full scan): peaks;
        - loudness wanted and never measured (and no stored error, or a full scan): loudness;
        - sonic (tempo/style/embedding) wanted and never measured (and no stored error, or a full
          scan, or the stored error is only "sidecar unreachable"): the sidecar.
        A measured track is never measured again until its file changes. Each track commits on
        its own (autocommit connection), so an interrupted pass resumes where it stopped."""
        roots = {r[0]: r[1] for r in conn.execute("SELECT id, path FROM music_folder")}
        f = 1 if full else 0
        self._sonic_down = False
        todo = conn.execute(
            "SELECT t.id, t.folder_id, t.path, t.size, t.mtime_ns, a.track_id AS have, "
            " a.analyzed_size, a.analyzed_mtime_ns, a.peaks IS NOT NULL AS has_peaks, a.error, "
            " a.loudness_at, a.loudness_error, a.sonic_at, a.sonic_error FROM track t "
            "LEFT JOIN track_analysis a ON a.track_id = t.id WHERE t.missing = 0 AND ("
            " a.track_id IS NULL OR a.analyzed_size IS NOT t.size OR a.analyzed_mtime_ns IS NOT t.mtime_ns"
            " OR (? AND a.peaks IS NULL AND (a.error IS NULL OR ?))"
            " OR (? AND a.loudness_at IS NULL AND (a.loudness_error IS NULL OR ?))"
            " OR (? AND a.sonic_at IS NULL AND (a.sonic_error IS NULL OR ? OR substr(a.sonic_error, 1, ?) = ?)))"
            " ORDER BY t.seq",
            (int(want_peaks), f, int(want_loudness), f, int(want_sonic), f,
             len(SONIC_UNREACHABLE), SONIC_UNREACHABLE)).fetchall()
        self._set(analysisPending=len(todo), analysisDone=0, analysisCurrent=None,
                  analysisStarted=int(self.clock()), analysisStartedMono=time.monotonic())
        done = 0
        try:
            for r in todo:
                if self._interrupt_requested():
                    log.info("analysis pass interrupted with %d left; it resumes after the next scan",
                             len(todo) - done)
                    return
                self._set(analysisCurrent=r["id"])
                self._analyze_one(conn, r, roots, full, want_peaks, want_loudness, want_sonic)
                done += 1
                self._set(analysisPending=len(todo) - done, analysisDone=done)
        finally:
            self._set(analysisCurrent=None)
            if want_loudness:
                self._album_loudness(conn)

    def _analyze_one(self, conn, r, roots, full, want_peaks, want_loudness, want_sonic=False):
        stale = (r["have"] is None or r["analyzed_size"] != r["size"]
                 or r["analyzed_mtime_ns"] != r["mtime_ns"])
        do_p = want_peaks and (stale or (not r["has_peaks"] and (r["error"] is None or full)))
        do_l = want_loudness and (stale or (r["loudness_at"] is None
                                            and (r["loudness_error"] is None or full)))
        s_err, s_at = r["sonic_error"], r["sonic_at"]
        do_s = want_sonic and not self._sonic_down and (
            stale or (s_at is None and (s_err is None or full or s_err.startswith(SONIC_UNREACHABLE))))
        if not (stale or do_p or do_l or do_s):
            return          # only the sidecar was wanted and it is down: stays NULL, next pass retries
        path = os.path.join(roots.get(r["folder_id"], ""), r["path"])
        res, errs = {"peaks": None, "loudness": None}, {}
        if do_p or do_l:
            try:
                res = self.analyze(path, do_p, do_l)
                errs = res.get("errors") or {}
            except Exception as e:  # noqa: BLE001 — stored, retried on the next full scan
                msg = str(e)[:500]
                errs = {k: msg for k, on in (("peaks", do_p), ("loudness", do_l)) if on}
        sonic, sonic_err = None, None
        if do_s:
            try:
                sonic = self.analyze_sonic(path)
            except SonicUnavailable as e:
                sonic_err = (SONIC_UNREACHABLE + str(e))[:500]
                self._sonic_down = True
                log.warning("essentia sidecar unavailable (%s); tempo/style resumes on the next pass", e)
            except Exception as e:  # noqa: BLE001 — stored, retried on the next full scan
                sonic_err = (str(e) or type(e).__name__)[:500]
        now = int(self.clock())
        cur = conn.execute("SELECT * FROM track_analysis WHERE track_id = ?", (r["id"],)).fetchone()
        row = dict(cur) if cur is not None and not stale else {}
        row.update(track_id=r["id"], analyzed_size=r["size"], analyzed_mtime_ns=r["mtime_ns"])
        if stale:   # the file changed: nothing measured on the old bytes survives
            row.update(peaks=None, buckets=1000, fingerprint=None, fp_duration=None, sonic_code=None,
                       error=None, loudness_lufs=None, true_peak_dbfs=None, loudness_range=None,
                       loudness_at=None, loudness_error=None, rg_track_gain_c=None,
                       rg_track_peak_c=None, rg_album_gain_c=None, rg_album_peak_c=None,
                       bpm=None, musical_key=None, style=None, danceability=None, embedding=None,
                       sonic_at=None, sonic_error=None)
        if do_p:
            pk = res.get("peaks")
            row["peaks"], row["buckets"] = (pk if pk else (None, row.get("buckets") or 1000))
            row["error"] = errs.get("peaks")
            row["analyzed_at"] = now
        if do_l:
            ld = res.get("loudness")
            if ld and "loudness" not in errs:
                lufs, tp, lra = ld
                row.update(loudness_lufs=lufs, true_peak_dbfs=tp, loudness_range=lra, loudness_at=now,
                           loudness_error=None, rg_track_gain_c=track_gain_from_lufs(lufs),
                           rg_track_peak_c=linear_peak(tp))
            else:
                row.update(loudness_error=errs.get("loudness") or "no measurement", loudness_at=None)
        if do_s:
            if sonic is not None:
                row.update({k: sonic.get(k) for k in SONIC_FIELDS}, sonic_at=now, sonic_error=None)
            else:
                row.update(sonic_error=sonic_err or "no measurement", sonic_at=None, embedding=None)
        cols = list(row)
        conn.execute(
            f"INSERT INTO track_analysis({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))}) "
            f"ON CONFLICT(track_id) DO UPDATE SET "
            + ", ".join(f"{c} = excluded.{c}" for c in cols if c != "track_id"),
            [row[c] for c in cols])

    def _album_loudness(self, conn):
        """rg_album_gain_c / rg_album_peak_c for every album from its present, measured tracks
        (SPEC §8.5: duration-weighted energy mean — an approximation). One transaction."""
        rows = conn.execute(
            "SELECT t.album_id, t.duration, a.track_id, a.loudness_lufs, a.rg_track_peak_c "
            "FROM track t JOIN track_analysis a ON a.track_id = t.id "
            "WHERE t.missing = 0 AND a.loudness_at IS NOT NULL").fetchall()
        by_album = defaultdict(list)
        for r in rows:
            by_album[r["album_id"]].append(r)
        conn.execute("BEGIN IMMEDIATE")
        try:
            for album, rs in by_album.items():
                L = album_lufs([(r["loudness_lufs"], r["duration"]) for r in rs])
                gain = track_gain_from_lufs(L) if L is not None else None
                peaks = [r["rg_track_peak_c"] for r in rs if r["rg_track_peak_c"] is not None]
                peak = max(peaks) if peaks else None
                conn.executemany("UPDATE track_analysis SET rg_album_gain_c = ?, rg_album_peak_c = ? "
                                 "WHERE track_id = ?", [(gain, peak, r["track_id"]) for r in rs])
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise

    # kept for callers/tests that name the old pass
    def _peaks_pass(self, conn, full):
        return self._analysis_pass(conn, full, True, False)

def validate_library_paths(value):
    """library.paths: non-empty list of absolute, existing, readable directories, no duplicate,
    none nested inside another. Returns the normalised list or raises ValueError."""
    if not isinstance(value, list) or not value:
        raise ValueError("library.paths must be a non-empty JSON array of directory paths")
    out, real = [], []
    for p in value:
        if not isinstance(p, str) or not p:
            raise ValueError("library.paths entries must be non-empty strings")
        if not os.path.isabs(p):
            raise ValueError(f"library.paths: {p!r} is not an absolute path")
        if not os.path.exists(p):
            raise ValueError(f"library.paths: {p!r} does not exist")
        if not os.path.isdir(p):
            raise ValueError(f"library.paths: {p!r} is not a directory")
        if not os.access(p, os.R_OK | os.X_OK):
            raise ValueError(f"library.paths: {p!r} is not readable")
        n, r = os.path.normpath(p), os.path.realpath(p)
        for prev_n, prev_r in zip(out, real):
            if r == prev_r:
                raise ValueError(f"library.paths: {p!r} duplicates {prev_n!r}")
            if os.path.commonpath([r, prev_r]) in (r, prev_r):
                inner, outer = (p, prev_n) if os.path.commonpath([r, prev_r]) == prev_r else (prev_n, p)
                raise ValueError(f"library.paths: {inner!r} is nested inside {outer!r}")
        out.append(n)
        real.append(r)
    return out


# ---------------------------------------------------------------------------
# Directory browser (SPEC §6.8.3): read-only, subdirectories only, confined to a root
# ---------------------------------------------------------------------------
BROWSE_CAP = 500
CONTAINER_HINT = ("Neon-Core runs in a container and only sees what is mounted into it. "
                  "The host folder /mnt/music/media is mounted at /music; /data is Neon-Core's "
                  "own data folder. Host paths such as /mnt/music/media do not exist in here.")


class BrowseError(Exception):
    def __init__(self, message, code=0, http=400):
        super().__init__(message)
        self.code, self.http = code, http


def is_audio_name(name):
    return not name.startswith(".") and os.path.splitext(name)[1].lower() in AUDIO_EXTS


def count_audio(directory):
    """Audio files DIRECTLY in `directory` (not recursive), by extension, case-insensitive.
    Dot-files are not counted (the scanner skips them too). Never opens a file."""
    n = 0
    try:
        with os.scandir(directory) as it:
            for e in it:
                try:
                    if is_audio_name(e.name) and e.is_file():
                        n += 1
                except OSError:
                    continue
    except OSError:
        return None
    return n


def _inside(path_real, root_real):
    return path_real == root_real or os.path.commonpath([path_real, root_real]) == root_real


def _visible_mounts(root_real):
    """Best effort: the mount points the container sees under the browse root, so the UI can
    say "these are your mounts". System mounts are left out."""
    out = set()
    try:
        with open("/proc/self/mountinfo", encoding="utf-8", errors="replace") as f:
            for line in f:
                parts = line.split()
                if len(parts) < 5:
                    continue
                mp = parts[4].replace("\\040", " ")
                if mp == "/" or mp.split("/")[1] in ("proc", "sys", "dev", "etc", "run", "tmp"):
                    continue
                if os.path.isdir(mp) and _inside(os.path.realpath(mp), root_real):
                    out.add(mp)
    except OSError:
        pass
    return sorted(out)


def browse(root, path=""):
    """List the subdirectories of `path` (default: the root). Raises BrowseError on a malformed
    path (400), a path outside the root (403, code 50) or a missing directory (404, code 70).
    Returns names, paths, readability and DIRECT audio-file counts, never file names or bytes."""
    root = root or "/"
    if not isinstance(path, str):
        raise BrowseError("path must be a string")
    if "\x00" in path or "\x00" in root:
        raise BrowseError("path must not contain NUL")
    if "\\" in path:
        raise BrowseError("path must not contain a backslash")
    if path and not path.startswith("/"):
        raise BrowseError("path must be absolute")
    if ".." in path.split("/"):
        raise BrowseError("path must not contain '..'")
    root_real = os.path.realpath(root)
    target = path or root
    real = os.path.realpath(target)           # resolves every symlink in the request
    if not _inside(real, root_real):
        raise BrowseError(f"{path!r} is outside the browse root {root!r}", code=50, http=403)
    if not os.path.isdir(real):
        raise BrowseError(f"{path!r} is not a directory", code=70, http=404)
    if not os.access(real, os.R_OK | os.X_OK):
        raise BrowseError(f"{path!r} is not readable", code=50, http=403)

    entries, seen = [], 0
    with os.scandir(real) as it:
        raw = sorted(it, key=lambda e: e.name.casefold())
    for e in raw:
        try:
            link = e.is_symlink()
            if link:
                dest = os.path.realpath(e.path)
                if not _inside(dest, root_real) or not os.path.isdir(dest):
                    continue                  # never follow a symlink out of the root
            elif not e.is_dir(follow_symlinks=False):
                continue
        except OSError:
            continue
        seen += 1
        if len(entries) >= BROWSE_CAP:
            continue
        try:
            e.name.encode("utf-8")
            name, usable = e.name, True
        except UnicodeEncodeError:            # undecodable bytes in the directory name
            name, usable = e.name.encode("utf-8", "surrogateescape").decode("utf-8", "replace"), False
        readable = usable and os.access(e.path, os.R_OK | os.X_OK)
        entries.append({"name": name, "path": e.path if usable else None, "readable": readable,
                        "audioCount": count_audio(e.path) if readable else None,
                        "hidden": e.name.startswith("."), "symlink": link})
    parent = None if real == root_real else os.path.dirname(real)
    return {"root": root_real, "path": real, "parent": parent, "total": count_audio(real) or 0,
            "directories": entries, "directoryCount": seen, "truncated": seen > len(entries),
            "cap": BROWSE_CAP, "mounts": _visible_mounts(root_real), "hint": CONTAINER_HINT}


# ---------------------------------------------------------------------------
# Folder watcher (SPEC §3.2, scan.watch): a directory-mtime poller, no inotify
# ---------------------------------------------------------------------------
class DirWatcher:
    """Every scan.watch_interval seconds, stat every DIRECTORY under each library root and
    compare mtimes. A directory's mtime changes when an entry is added, removed or renamed in
    it, so that is what this catches. Rewriting an existing file's tags in place does NOT change
    its directory's mtime and is not caught; the scheduled scan picks that up.
    On a change it requests a QUICK scan. While a scan runs it only remembers the change and
    fires once the scanner is idle."""

    def __init__(self, db_path, scanner_obj, settings=None):
        self.db_path = db_path
        self.scanner = scanner_obj
        self._settings = settings          # tests may inject a callable returning a dict
        self.baseline = None
        self.baseline_key = None
        self.pending = False
        self.stop = threading.Event()

    def settings(self):
        if self._settings:
            return {**DEFAULTS, **self._settings()}
        conn = sqlite3.connect(self.db_path, timeout=30)
        try:
            return read_settings(conn)
        finally:
            conn.close()

    @staticmethod
    def snapshot(roots, ignore_dot=True, follow=False):
        snap = {}
        for root in roots:
            for dirpath, dirnames, _ in os.walk(root, followlinks=follow, onerror=lambda e: None):
                try:
                    snap[dirpath] = os.stat(dirpath).st_mtime_ns
                except OSError:
                    continue
                dirnames[:] = [d for d in dirnames
                               if not (ignore_dot and d.startswith("."))
                               and (follow or not os.path.islink(os.path.join(dirpath, d)))]
        return snap

    def tick(self):
        """One poll. Returns 'off', 'baseline', 'unchanged', 'deferred' or 'requested'."""
        cfg = self.settings()
        if not cfg.get("scan.watch"):
            self.baseline, self.pending = None, False
            return "off"
        roots = list(cfg.get("library.paths") or [])
        key = (tuple(roots), bool(cfg.get("library.ignore_dot_folders")),
               bool(cfg.get("library.follow_symlinks")))
        snap = self.snapshot(roots, key[1], key[2])
        if self.baseline is None or key != self.baseline_key:
            # first poll, or the roots changed (the settings change already queued a scan)
            self.baseline, self.baseline_key = snap, key
            return "baseline"
        if snap != self.baseline:
            self.pending = True
        self.baseline = snap
        if not self.pending:
            return "unchanged"
        if self.scanner.busy():
            return "deferred"
        self.scanner.request(full=False, reason="watch")
        self.pending = False
        return "requested"

    def loop(self):
        while not self.stop.is_set():
            interval = 60
            try:
                interval = int(self.settings().get("scan.watch_interval") or 60)
                r = self.tick()
                if r == "requested":
                    log.info("watch: library folders changed, quick scan requested")
            except Exception:
                log.exception("watch: poll failed")
            self.stop.wait(max(10, interval))
