#!/usr/bin/env python3
"""
slskd download flattener: incoming/ -> fp-gate staging root.

Reads the ID3 tags of each settled audio file in the incoming directories and moves it to the
fp-gate's staging ROOT as "Artist - Title.ext". The gate (neontune-fp-gate) then decodes it
once (waveform peaks + Chromaprint fingerprint), dedupes it against the library by content and
moves it to FP_LIBRARY/<relpath>. The gate keeps the relative path, so a file staged as
<staging>/Artist - Title.mp3 lands at <library>/Artist - Title.mp3, the same place this script
used to write it directly. Never write into a subdirectory of staging: it would reappear as a
subdirectory of the library.

Only the configured incoming directories are scanned (each must be named "incoming"); album
directories elsewhere in the library are never touched.

Order of checks for each file (tag key = its "Artist - Title.ext" name):
  * the library already has that name, same size or larger -> the incoming copy is deleted
    (as before);
  * the library has it but SMALLER -> staged anyway; the library file is NOT touched. The gate
    quarantines the newcomer (duplicate / exists), and an admin can pick "replace" in the
    quarantine view. This script used to delete the library file itself; it no longer writes to
    the library at all;
  * staging already holds that name (not yet taken by the gate) -> the larger copy wins;
  * otherwise -> staged.
Staging is atomic: the file is moved to a dot-prefixed ".part" name in the staging root (the
gate skips both) and then renamed into place.

Run via cron every 5 minutes on CT111:
  */5 * * * * root python3 /usr/local/bin/flatten_incoming.py >/dev/null 2>&1

Configuration, by environment (defaults in brackets):
  FLATTEN_SOURCE_DIRS   incoming dirs, ':'-separated
                        [/mnt/music/incoming/incoming:/mnt/music/media/incoming]
                        (the second is the legacy slskd path, kept while slskd is repointed)
  FLATTEN_STAGING_DIR   fp-gate staging root                    [/mnt/music/staging]
  FLATTEN_LIBRARY_DIR   library root, READ ONLY (tag-key check) [/mnt/music/media]
  FLATTEN_CONFIG        credential file, see below              [/etc/neontune/flatten-incoming.env]
  FLATTEN_LOG_FILE      log file                                [/var/log/flatten_incoming.log]
  FLATTEN_LOCK_FILE     single-run lock                         [/run/flatten_incoming.lock]

Credential file (FLATTEN_CONFIG): KEY=value lines, '#' comments, owned by root, mode 0600 (it
is refused when group/other can read it). Never commit it; the example in this repo is
tools/flatten-incoming.env.example. Keys:
  NEON_CORE_URL       [http://172.16.16.246:4533]
  NEON_CORE_USER      an admin account on Neon-Core
  NEON_CORE_PASSWORD  its password

Requires: python3 (stdlib). Optional: mutagen or ffprobe for non-ID3 tags.
"""

import fcntl
import json
import logging
import os
import shutil
import stat
import struct
import sys
import time
import urllib.request

# --- Configuration (environment; see the docstring) ---
DEFAULT_SOURCE_DIRS = "/mnt/music/incoming/incoming:/mnt/music/media/incoming"
SOURCE_DIRS = [d for d in os.environ.get("FLATTEN_SOURCE_DIRS", DEFAULT_SOURCE_DIRS).split(":") if d]
STAGING_DIR = os.environ.get("FLATTEN_STAGING_DIR", "/mnt/music/staging")
LIBRARY_DIR = os.environ.get("FLATTEN_LIBRARY_DIR", "/mnt/music/media")
CONFIG_FILE = os.environ.get("FLATTEN_CONFIG", "/etc/neontune/flatten-incoming.env")
LOG_FILE = os.environ.get("FLATTEN_LOG_FILE", "/var/log/flatten_incoming.log")
LOCK_FILE = os.environ.get("FLATTEN_LOCK_FILE", "/run/flatten_incoming.lock")
DEFAULT_CORE_URL = "http://172.16.16.246:4533"
STALE_SECONDS = 120       # Wait 2 min after last modified before moving
AUDIO_EXTENSIONS = {".mp3", ".flac", ".ogg", ".m4a", ".wav", ".opus"}
MIN_FILE_SIZE = 100_000    # 100KB minimum
# --- End Configuration ---

log = logging.getLogger("flatten_incoming")


def setup_logging():
    handlers = [logging.StreamHandler()]
    try:
        handlers.insert(0, logging.FileHandler(LOG_FILE))
    except OSError:
        pass
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s",
                        handlers=handlers)


# --- credential config ---

def parse_config(text):
    """KEY=value lines -> dict. Blank lines and '#' comments are skipped; one pair of matching
    surrounding quotes is stripped from the value. Lines without '=' are ignored."""
    out = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        key, sep, value = line.partition("=")
        if not sep:
            continue
        key, value = key.strip(), value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        if key:
            out[key] = value
    return out


def mode_is_private(mode):
    """True when neither group nor other has any permission bit."""
    return stat.S_IMODE(mode) & 0o077 == 0


def load_config(path):
    """The credential config, or {} (with a log line saying why) when it is missing or unsafe."""
    try:
        st = os.stat(path)
    except FileNotFoundError:
        log.warning("No credential config at %s", path)
        return {}
    except OSError as e:
        log.error("Cannot stat credential config %s: %s", path, e)
        return {}
    if not mode_is_private(st.st_mode):
        log.error("Refusing credential config %s: mode %o, must be 0600",
                  path, stat.S_IMODE(st.st_mode))
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            return parse_config(f.read())
    except OSError as e:
        log.error("Cannot read credential config %s: %s", path, e)
        return {}


# --- tags ---

def read_tags(filepath):
    """Extract artist and title from ID3v2 tags. Returns (artist, title) or (None, None)."""
    try:
        with open(filepath, "rb") as f:
            data = f.read(4096)
    except Exception:
        return None, None

    if data[:3] != b"ID3":
        return read_tags_fallback(filepath)

    artist = None
    title = None
    pos = 10
    while pos < len(data) - 10:
        frame_id = data[pos:pos+4]
        if frame_id == b"\x00\x00\x00\x00" or frame_id[0] == 0:
            break
        fid = frame_id.decode("latin-1", errors="replace")
        fsize = struct.unpack(">I", data[pos+4:pos+8])[0]
        if fsize > 0 and fsize < 1000:
            fd = data[pos+10:pos+10+fsize]
            try:
                if not fd:
                    pos += 10 + fsize; continue
                enc = fd[0]
                if enc == 0:
                    val = fd[1:].split(b"\x00")[0].decode("latin-1", errors="replace")
                elif enc in (1, 2):
                    val = fd[1:].decode("utf-16", errors="replace").strip("\x00")
                elif enc == 3:
                    val = fd[1:].decode("utf-8", errors="replace").strip("\x00")
                else:
                    val = fd[1:].decode("latin-1", errors="replace").strip("\x00")
                val = val.strip().strip("\x00").strip()
                if fid in ("TPE1", "TPE2") and not artist:
                    artist = val
                elif fid == "TIT2" and not title:
                    title = val
            except Exception:
                pass
        pos += 10 + fsize
    return artist, title


def read_tags_fallback(filepath):
    """Fallback tag readers: mutagen (preferred), then ffprobe."""
    try:
        import mutagen
        audio = mutagen.File(filepath, easy=True)
        if audio:
            return audio.get("artist", [None])[0], audio.get("title", [None])[0]
    except ImportError:
        pass
    except Exception:
        pass
    try:
        import subprocess
        r = subprocess.run(
            ["ffprobe", "-v", "quiet", "-print_format", "json",
             "-show_format", filepath],
            capture_output=True, text=True, timeout=10)
        if r.returncode == 0:
            tags = json.loads(r.stdout).get("format", {}).get("tags", {})
            return (tags.get("artist") or tags.get("TPE1"),
                    tags.get("title") or tags.get("TIT2"))
    except Exception:
        pass
    return None, None


def safe_name(artist, title, ext):
    """Create a safe filename from artist and title."""
    name = f"{artist} - {title}{ext}"
    for ch in ['/', '\\', '\0', ':']:
        name = name.replace(ch, '-')
    while "  " in name:
        name = name.replace("  ", " ")
    return name


# --- scanning ---

def valid_source_dirs(dirs, staging, library):
    """Keep only dirs named 'incoming' that are not the staging or library root itself (the
    incoming/-only rule: album directories are never scanned)."""
    out = []
    roots = {os.path.normpath(staging), os.path.normpath(library)}
    for d in dirs:
        n = os.path.normpath(d)
        if os.path.basename(n) != "incoming" or n in roots:
            log.error("Ignoring source dir %s: must be an 'incoming' directory", d)
            continue
        if n not in out:
            out.append(n)
    return out


def is_stable(path):
    """Check if file hasn't been modified recently (avoids partial downloads)."""
    try:
        return (time.time() - os.path.getmtime(path)) > STALE_SECONDS
    except Exception:
        return False


def scan_incoming(incoming_dir):
    """Find audio files in one incoming/ dir that need flattening."""
    files = []
    if not os.path.isdir(incoming_dir):
        log.info("Incoming dir %s does not exist", incoming_dir)
        return files
    for entry in os.scandir(incoming_dir):
        if entry.is_dir():
            # Handle subdirs created by slskd (e.g. "Metal - early 20's [N-Z]/")
            for root, _, dirfiles in os.walk(entry.path):
                for fname in dirfiles:
                    ext = os.path.splitext(fname)[1].lower()
                    if ext in AUDIO_EXTENSIONS:
                        fpath = os.path.join(root, fname)
                        if (os.path.getsize(fpath) > MIN_FILE_SIZE
                                and is_stable(fpath)):
                            files.append(fpath)
        elif entry.is_file():
            ext = os.path.splitext(entry.name)[1].lower()
            if (ext in AUDIO_EXTENSIONS
                    and entry.stat().st_size > MIN_FILE_SIZE
                    and is_stable(entry.path)):
                files.append(entry.path)
    return files


def clean_empty_dirs(incoming_dir):
    """Remove empty subdirs directly under incoming/ (never incoming/ itself)."""
    if not os.path.isdir(incoming_dir):
        return
    for entry in os.scandir(incoming_dir):
        if entry.is_dir():
            try:
                has_files = any(True for _ in os.scandir(entry.path))
                if not has_files:
                    os.rmdir(entry.path)
                    log.info("Cleaned empty dir: %s", entry.name)
            except OSError:
                pass


# --- the tag-key dedupe ---

def decide(new_size, library_size, staged_size):
    """Tag-key dedupe for one file whose "Artist - Title.ext" name is already decided.
    Sizes are None when no file of that name exists there. Returns:
      "drop"           the library has it at the same size or larger: delete the incoming copy
      "drop-staged"    staging holds it at the same size or larger: delete the incoming copy
      "replace-staged" staging holds a smaller one: the incoming copy replaces it
      "stage"          stage it (also when the library copy is smaller: the gate decides)"""
    if library_size is not None and library_size >= new_size:
        return "drop"
    if staged_size is not None:
        return "drop-staged" if staged_size >= new_size else "replace-staged"
    return "stage"


def _size(path):
    try:
        return os.path.getsize(path) if os.path.isfile(path) else None
    except OSError:
        return None


def stage_file(src, dest):
    """Move src to dest (in the staging root) so the gate never sees a partial file: first to a
    dot-prefixed .part name in the same directory (the gate skips both), then an atomic rename."""
    tmp = os.path.join(os.path.dirname(dest), ".flatten-%d-%s.part" % (os.getpid(), os.path.basename(dest)))
    shutil.move(src, tmp)   # rename(2) on one filesystem, copy+unlink across
    os.replace(tmp, dest)


def flatten_one(fpath):
    """Returns True when the file was staged."""
    artist, title = read_tags(fpath)
    if not artist or not title:
        log.warning("Skipping %s: no artist/title tags", os.path.basename(fpath))
        return False

    ext = os.path.splitext(fpath)[1].lower()
    new_name = safe_name(artist.strip(), title.strip(), ext)
    dest = os.path.join(STAGING_DIR, new_name)
    new_size = os.path.getsize(fpath)
    library_size = _size(os.path.join(LIBRARY_DIR, new_name))
    action = decide(new_size, library_size, _size(dest))

    if action == "drop":
        log.info("Skipping %s (duplicate, same or larger in the library)", new_name)
        os.remove(fpath)
        return False
    if action == "drop-staged":
        log.info("Skipping %s (duplicate, same or larger already staged)", new_name)
        os.remove(fpath)
        return False
    if action == "replace-staged":
        log.info("Replacing staged %s with larger version", new_name)
    elif library_size is not None:
        log.info("Staging %s although a smaller copy is in the library: the fp-gate will "
                 "quarantine it; choose 'replace' there to keep the larger one", new_name)

    stage_file(fpath, dest)
    log.info("Staged: %s -> %s", os.path.basename(fpath), dest)
    return True


# --- scan trigger ---

def trigger_scan(conf):
    """Trigger a full Navidrome scan via Subsonic API."""
    base = (conf.get("NEON_CORE_URL") or DEFAULT_CORE_URL).rstrip("/")
    user, password = conf.get("NEON_CORE_USER"), conf.get("NEON_CORE_PASSWORD")
    try:
        data = json.dumps({"username": user, "password": password}).encode()
        req = urllib.request.Request(f"{base}/auth/login", data=data,
                                     headers={"Content-Type": "application/json"})
        resp = json.loads(urllib.request.urlopen(req, timeout=10).read())
        salt, token = resp["subsonicSalt"], resp["subsonicToken"]
        url = (f"{base}/rest/startScan.view"
               f"?u={user}&t={token}&s={salt}"
               f"&v=1.16.1&c=hermes&f=json&fullScan=true")
        urllib.request.urlopen(url, timeout=10)
        log.info("Navidrome scan triggered")
    except Exception as e:
        log.error("Failed to trigger scan: %s", e)


def main():
    setup_logging()
    try:
        lock = open(LOCK_FILE, "w")
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        log.info("Another run is in progress; exiting")
        return 0
    except OSError as e:
        log.warning("No run lock (%s): %s", LOCK_FILE, e)

    if not os.path.isdir(STAGING_DIR):
        log.error("Staging dir %s does not exist; nothing moved", STAGING_DIR)
        return 1

    log.info("=== Scan incoming ===")
    sources = valid_source_dirs(SOURCE_DIRS, STAGING_DIR, LIBRARY_DIR)
    moved = 0
    for incoming in sources:
        for fpath in scan_incoming(incoming):
            try:
                if flatten_one(fpath):
                    moved += 1
            except OSError as e:
                log.error("Failed on %s: %s", fpath, e)
        clean_empty_dirs(incoming)

    if moved:
        trigger_scan(load_config(CONFIG_FILE))
    log.info("Done: %d files staged", moved)
    return 0


if __name__ == "__main__":
    sys.exit(main())
