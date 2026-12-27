#!/usr/bin/env python3
"""Fingerprint arrival gate: staging -> library (ALLOW) or quarantine.

Polls FP_STAGING for audio files. Once a file has stopped growing it is fingerprinted
(full file) and looked up in the index:

    score >= FP_DUP                 -> quarantine, reason "duplicate"
    FP_RELATED <= score < FP_DUP    -> quarantine, reason "related"  (never deleted)
    score <  FP_RELATED             -> ALLOW: move into FP_LIBRARY/<relpath>

Staging, the library and the quarantine may be separate mounts (in the container /staging and
/music are two bind mounts, even though they come from one host filesystem), and rename(2)
returns EXDEV across mount points. So moves go through move_file(): a plain os.replace() when
it works, otherwise copy to a dot-prefixed temp in the destination directory, fsync, then an
atomic os.replace() into place and unlink the source. A crash never leaves a half-written file
under its final name.

Destination already exists -> quarantine "exists". Any exception -> quarantine "error"
(never deleted). Every decision goes to the `decisions` table and one line on stdout.

    python3 fp_gate.py [--once]
"""
import argparse
import errno
import json
import os
import shutil
import sys
import time
import traceback

import fp_lib

IGNORED_SUFFIXES = (".part", ".tmp", ".!ut")


def env_bool(name, default=False):
    v = os.environ.get(name)
    if v is None:
        return default
    return v.strip().lower() in ("1", "true", "yes", "on")


class Config:
    def __init__(self):
        e = os.environ.get
        self.staging = os.path.abspath(e("FP_STAGING", "/staging"))
        self.library = os.path.abspath(e("FP_LIBRARY", "/music"))
        self.db = e("FP_DB", "/data/fingerprints.db")
        self.quarantine = os.path.abspath(e("FP_QUARANTINE", "/staging/.quarantine"))
        self.dup = float(e("FP_DUP", "0.50"))
        self.related = float(e("FP_RELATED", "0.15"))
        self.settle = float(e("FP_SETTLE", "10"))
        self.poll = float(e("FP_POLL", "5"))
        self.delete_duplicates = env_bool("FP_DELETE_DUPLICATES", False)


def move_file(src, dst):
    """Move src to dst, surviving a cross-mount rename.

    os.replace() is atomic only within one mount. /staging and /music are separate bind
    mounts, so rename returns EXDEV there. Fall back to copy-into-place:
      1. copy to a dot-prefixed temp in the DESTINATION directory (same mount as dst)
      2. flush + fsync, then os.replace() temp -> dst   (atomic, same mount)
      3. unlink the source
    A crash mid-copy leaves only a dot-prefixed temp, never a half-written file at dst.
    Only EXDEV triggers the fallback; any other OSError propagates. Like os.replace(), an
    existing dst is overwritten, so callers must check for it first.
    """
    try:
        os.replace(src, dst)
        return
    except OSError as e:
        if e.errno != errno.EXDEV:
            raise
    ddir = os.path.dirname(os.path.abspath(dst))
    tmp = os.path.join(ddir, "." + os.path.basename(dst) + ".fptmp")
    try:
        with open(src, "rb") as fi, open(tmp, "wb") as fo:
            shutil.copyfileobj(fi, fo, 1024 * 1024)
            fo.flush()
            shutil.copystat(src, tmp)  # mtime/atime/mode; before fsync so it is durable too
            os.fsync(fo.fileno())
        os.replace(tmp, dst)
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


def log(msg):
    print("%s %s" % (time.strftime("%Y-%m-%dT%H:%M:%S"), msg), flush=True)


class Gate:
    def __init__(self, cfg):
        self.cfg = cfg
        self.conn = None
        self.index = None
        self.index_sig = None
        # path -> {"size", "mtime", "since"}: since = when (size, mtime) was first seen as-is
        self.seen = {}
        # path -> (size, mtime) of a file we failed to even quarantine; skip until it changes
        self.stuck = {}

    # ── index ────────────────────────────────────────────────────────────────
    def _sig(self):
        return self.conn.execute("SELECT count(*), max(id), max(indexed_at) FROM track").fetchone()

    def open(self):
        """Open the index. Returns False (and logs loudly) when it is missing or empty."""
        if not os.path.exists(self.cfg.db):
            log("FATAL: fingerprint index %s does not exist — refusing to run. With no index "
                "every arrival would be ALLOWed into the library. Build it first: "
                "python3 /app/fp_crawl.py %s" % (self.cfg.db, self.cfg.library))
            return False
        self.conn = fp_lib.open_db(self.cfg.db)
        n = fp_lib.track_count(self.conn)
        if n == 0:
            log("FATAL: fingerprint index %s is EMPTY — refusing to run. With no index every "
                "arrival would be ALLOWed into the library. Build it first: "
                "python3 /app/fp_crawl.py %s" % (self.cfg.db, self.cfg.library))
            return False
        self.reload_index(force=True)
        return True

    def reload_index(self, force=False):
        """Rebuild the in-memory index if the table changed under us (e.g. a crawl ran)."""
        sig = self._sig()
        if force or sig != self.index_sig:
            t0 = time.time()
            self.index = fp_lib.build_index(self.conn)
            self.index_sig = sig
            log("index loaded: %d tracks, %d hashes (%.1fs)" % (sig[0], len(self.index), time.time() - t0))
        return sig[0]

    # ── scanning ─────────────────────────────────────────────────────────────
    def candidates(self):
        q = os.path.realpath(self.cfg.quarantine)
        for dirpath, dirnames, filenames in os.walk(self.cfg.staging):
            dirnames[:] = [d for d in dirnames if not d.startswith(".")
                           and os.path.realpath(os.path.join(dirpath, d)) != q]
            for f in filenames:
                if f.startswith(".") or f.lower().endswith(IGNORED_SUFFIXES):
                    continue
                if fp_lib.is_audio(f):
                    yield os.path.join(dirpath, f)

    def ready(self, path, now, once):
        """True once size+mtime have been unchanged for FP_SETTLE seconds and mtime is older
        than FP_SETTLE. A half-written file fingerprints as garbage, so this is strict."""
        try:
            st = os.stat(path)
        except OSError:
            self.seen.pop(path, None)
            return False
        key = (st.st_size, st.st_mtime)
        if self.stuck.get(path) == key:
            return False
        prev = self.seen.get(path)
        if prev is None or (prev["size"], prev["mtime"]) != key:
            # first sighting, or it grew / was touched: (re)start the settle clock.
            # With --once there is no earlier poll to compare against, so the only evidence
            # of "stopped growing" is the mtime age; start the clock at the mtime instead.
            since = min(now, st.st_mtime) if once else now
            self.seen[path] = {"size": st.st_size, "mtime": st.st_mtime, "since": since}
            prev = self.seen[path]
        s = self.cfg.settle
        return (now - prev["since"] >= s) and (now - st.st_mtime >= s)

    def run_pass(self, once=False):
        if self.reload_index() == 0:
            log("FATAL: fingerprint index became EMPTY — not deciding anything this pass")
            return 0
        now = time.time()
        present = set()
        decided = 0
        for path in sorted(self.candidates()):
            present.add(path)
            if self.ready(path, now, once):
                self.process(path)
                decided += 1
        for p in list(self.seen):
            if p not in present:
                self.seen.pop(p, None)
        for p in list(self.stuck):
            if p not in present:
                self.stuck.pop(p, None)
        return decided

    # ── decisions ────────────────────────────────────────────────────────────
    def process(self, path):
        rel = os.path.relpath(path, self.cfg.staging)
        try:
            st0 = os.stat(path)
            info = fp_lib.analyze(path)
            st1 = os.stat(path)
            if (st0.st_size, st0.st_mtime) != (st1.st_size, st1.st_mtime):
                # it changed while we were decoding it: not settled after all, retry later
                log("RESET   %s changed during analysis; waiting for it to settle again" % rel)
                self.seen.pop(path, None)
                return
            matches = fp_lib.lookup(info["fingerprint"], self.index, self.conn)
            top = matches[0] if matches else None
            score = top["score"] if top else 0.0
            v = fp_lib.verdict(score, self.cfg.dup, self.cfg.related)
            if v == "DUPLICATE":
                if self.cfg.delete_duplicates:
                    os.remove(path)
                    self.record(path, "delete", "duplicate", score, top)
                    self.cleanup_dirs(path)
                else:
                    self.quarantine(path, "duplicate", score, top, st1.st_size)
            elif v == "RELATED":
                self.quarantine(path, "related", score, top, st1.st_size)
            else:
                self.allow(path, rel, score, top, info, st1.st_size)
        except Exception as e:
            msg = "%s: %s" % (type(e).__name__, e)
            stderr = getattr(e, "stderr", None)
            if stderr:
                msg += " | " + (stderr.decode("utf-8", "replace") if isinstance(stderr, bytes)
                                else str(stderr)).strip()[-500:]
            try:
                size = os.stat(path).st_size
            except OSError:
                size = None
            try:
                self.quarantine(path, "error", None, None, size, message=msg)
            except Exception as e2:
                # could not even quarantine: leave the file exactly where it is, don't retry
                # until it changes, and never delete.
                log("STUCK   %s: %s; quarantine also failed: %s" % (rel, msg, e2))
                traceback.print_exc()
                try:
                    st = os.stat(path)
                    self.stuck[path] = (st.st_size, st.st_mtime)
                except OSError:
                    pass
                try:
                    self.record(path, "stuck", "error", None, None, message="%s; %s" % (msg, e2))
                except Exception:
                    pass
        finally:
            if not os.path.exists(path):
                self.seen.pop(path, None)

    def allow(self, path, rel, score, top, info, size):
        dest = os.path.join(self.cfg.library, rel)
        if os.path.lexists(dest):
            self.quarantine(path, "exists", score, top, size,
                            message="destination already exists: %s" % dest)
            return
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        move_file(path, dest)  # rename, or copy+fsync+rename across mounts
        self.record(path, "allow", "new", score, top, dest=dest)
        self.cleanup_dirs(path)
        # index the new arrival immediately, so a second copy arriving next is caught
        try:
            artist, title = fp_lib.read_tags(dest)
            tid = fp_lib.upsert(self.conn, dest, artist, title, info)
            fp_lib.add_to_index(self.index, tid, info["fingerprint"])
            self.index_sig = self._sig()
        except Exception as e:
            log("WARN    allowed %s but could not add it to the index: %s" % (dest, e))

    def quarantine(self, path, reason, score, top, size, message=None):
        os.makedirs(self.cfg.quarantine, exist_ok=True)
        rel = os.path.relpath(path, self.cfg.staging)
        flat = rel.replace(os.sep, "__")
        base, ext = os.path.splitext(flat)
        name, n = flat, 1
        while os.path.lexists(os.path.join(self.cfg.quarantine, name)) or \
                os.path.lexists(os.path.join(self.cfg.quarantine, name + ".reason.json")):
            n += 1
            name = "%s (%d)%s" % (base, n, ext)
        dest = os.path.join(self.cfg.quarantine, name)
        move_file(path, dest)
        side = {
            "reason": reason,
            "score": None if score is None else round(score, 4),
            "matched": None if not top else {
                "artist": top["artist"], "title": top["title"], "path": top["path"],
                "exists": os.path.exists(top["path"])},
            "original_path": path,
            "quarantined_as": dest,
            "size": size,
            "decided_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        }
        if message:
            side["message"] = message
        tmp = dest + ".reason.json.tmp"
        with open(tmp, "w") as fh:
            json.dump(side, fh, indent=2)
        os.replace(tmp, dest + ".reason.json")
        self.record(path, "quarantine", reason, score, top, dest=dest, message=message)
        self.cleanup_dirs(path)

    def record(self, path, action, reason, score, top, dest=None, message=None):
        matched = top["path"] if top else None
        try:
            fp_lib.log_decision(self.conn, path, action, reason, score, matched, dest, message)
        except Exception as e:
            log("WARN    could not write decision row: %s" % e)
        line = "%-10s %-9s score=%s  %s" % (
            action.upper(), reason, "  -  " if score is None else "%.3f" % score,
            os.path.relpath(path, self.cfg.staging))
        if dest:
            line += "  ->  %s" % dest
        if top:
            line += "  [match: %s — %s | %s]" % (top["artist"], top["title"], top["path"])
        if message:
            line += "  (%s)" % message
        log(line)

    def cleanup_dirs(self, path):
        """Remove now-empty parent dirs inside staging (never staging itself or quarantine)."""
        root = os.path.realpath(self.cfg.staging)
        q = os.path.realpath(self.cfg.quarantine)
        d = os.path.realpath(os.path.dirname(path))
        while d != root and d.startswith(root + os.sep) and d != q:
            try:
                os.rmdir(d)  # fails if not empty
            except OSError:
                break
            d = os.path.dirname(d)


def main(argv=None):
    ap = argparse.ArgumentParser(description="fingerprint arrival gate")
    ap.add_argument("--once", action="store_true", help="one pass over what is ready, then exit")
    args = ap.parse_args(argv)
    cfg = Config()
    log("fp-gate: staging=%s library=%s quarantine=%s db=%s dup=%.2f related=%.2f settle=%ss "
        "poll=%ss delete_duplicates=%s%s" % (
            cfg.staging, cfg.library, cfg.quarantine, cfg.db, cfg.dup, cfg.related, cfg.settle,
            cfg.poll, cfg.delete_duplicates, " (once)" if args.once else ""))
    if not (cfg.related < cfg.dup):
        log("FATAL: FP_RELATED (%s) must be < FP_DUP (%s)" % (cfg.related, cfg.dup))
        return 2
    if os.path.realpath(cfg.staging) == os.path.realpath(cfg.library) or \
            os.path.realpath(cfg.staging).startswith(os.path.realpath(cfg.library) + os.sep):
        log("FATAL: staging %s must be outside the library %s" % (cfg.staging, cfg.library))
        return 2
    if not os.path.isdir(cfg.staging):
        log("FATAL: staging dir %s does not exist" % cfg.staging)
        return 2
    gate = Gate(cfg)
    if not gate.open():
        if not args.once:
            time.sleep(60)  # don't hot-loop the container restart policy
        return 2
    if args.once:
        n = gate.run_pass(once=True)
        log("once: %d file(s) decided" % n)
        return 0
    while True:
        try:
            gate.run_pass()
        except Exception:
            log("ERROR   pass failed; continuing")
            traceback.print_exc()
        time.sleep(cfg.poll)


if __name__ == "__main__":
    sys.exit(main())
