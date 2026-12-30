#!/usr/bin/env python3
"""Build / refresh the fingerprint index from the library.

    python3 fp_crawl.py [ROOT] [--db PATH] [--rebuild]

Walks ROOT (default /music), fingerprints every audio file whose (size, mtime) changed since
it was last indexed, and commits per file — so it is safe to interrupt and re-run. Excludes
/staging (and $FP_STAGING) and every dot-directory. After a full walk, index rows for files
that no longer exist under ROOT are dropped (stale rows would quarantine re-downloads of
deleted tracks as "duplicates" of nothing).
"""
import argparse
import os
import sys
import time

import fp_lib

FRESH_S = 600  # see the stale-row sweep in crawl()


def excluded_dirs():
    out = {"/staging"}
    if os.environ.get("FP_STAGING"):
        out.add(os.environ["FP_STAGING"])
    return {os.path.realpath(p) for p in out}


def walk(root):
    skip = excluded_dirs()
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames
                             if not d.startswith(".")
                             and os.path.realpath(os.path.join(dirpath, d)) not in skip)
        for f in sorted(filenames):
            if not f.startswith(".") and fp_lib.is_audio(f):
                yield os.path.join(dirpath, f)


def crawl(root, db_path, rebuild=False, out=None):
    """One incremental crawl of `root` into the index at `db_path`. Returns a stats dict:
    {"files", "added", "unchanged", "failed", "removed", "indexed", "seconds"}.

    Opens its own connection and closes it at the end, so it can run from a background thread
    of another process (fp_gate.py's scheduled re-crawl). No transaction is open while a file is
    decoded: fp_lib.upsert() commits each file on its own, and the stale-row sweep is one short
    transaction at the end, so readers (the gate's /api/waveform) never wait behind a decode.
    `out(line)` receives one line per indexed/failed file (default: print)."""
    out = out or (lambda line: print(line, flush=True))
    root = os.path.abspath(root)
    conn = fp_lib.open_db(db_path)
    try:
        if rebuild:
            conn.execute("DELETE FROM track")
            conn.commit()
            out("rebuild: cleared index")
        t0 = time.time()
        files = list(walk(root))
        total = len(files)
        added = skipped = failed = 0
        for i, path in enumerate(files, 1):
            if fp_lib.unchanged(conn, path):
                skipped += 1
                continue
            try:
                info = fp_lib.analyze(path)
                artist, title = fp_lib.read_tags(path)
                fp_lib.upsert(conn, path, artist, title, info)
                added += 1
                out("[%d/%d] indexed %s — %s  (%s)" % (i, total, artist, title, path))
            except Exception as e:  # keep crawling; one bad file must not stop the index
                failed += 1
                out("[%d/%d] FAILED %s: %s" % (i, total, path, e))

        seen = set(files)
        prefix = root.rstrip("/") + "/"
        # fp_gate's /api/index writes a row for a FUTURE library path a moment before Neon-Core
        # moves the file in; such a row (an "index" decision younger than FRESH_S) is not stale.
        pending = {r[0] for r in conn.execute(
            "SELECT path FROM decisions WHERE action='index' AND decided_at >= ?",
            (time.time() - FRESH_S,))}
        stale = [(tid, p) for tid, p in conn.execute("SELECT id, path FROM track")
                 if p.startswith(prefix) and p not in seen and not os.path.exists(p)
                 and p not in pending]
        for tid, _ in stale:
            conn.execute("DELETE FROM track WHERE id=?", (tid,))
        conn.commit()
        return {"files": total, "added": added, "unchanged": skipped, "failed": failed,
                "removed": len(stale), "indexed": fp_lib.track_count(conn),
                "seconds": time.time() - t0}
    finally:
        conn.close()


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("root", nargs="?", default=os.environ.get("FP_LIBRARY", "/music"))
    ap.add_argument("--db", default=os.environ.get("FP_DB", "/data/fingerprints.db"))
    ap.add_argument("--rebuild", action="store_true", help="drop all indexed tracks first")
    args = ap.parse_args(argv)

    root = os.path.abspath(args.root)
    if os.path.realpath(root) in excluded_dirs():
        print("refusing to index the staging directory %s" % root, file=sys.stderr)
        return 2
    st = crawl(root, args.db, rebuild=args.rebuild)
    print("done in %.0fs: %d files, %d indexed, %d unchanged, %d failed, %d stale removed, "
          "%d tracks in index" % (st["seconds"], st["files"], st["added"], st["unchanged"],
                                  st["failed"], st["removed"], st["indexed"]), flush=True)
    return 1 if st["failed"] and not st["added"] and not st["unchanged"] else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\ninterrupted — progress so far is committed; re-run to continue", flush=True)
        sys.exit(130)
