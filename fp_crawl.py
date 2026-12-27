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
    conn = fp_lib.open_db(args.db)
    if args.rebuild:
        conn.execute("DELETE FROM track")
        conn.commit()
        print("rebuild: cleared index", flush=True)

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
            print("[%d/%d] indexed %s — %s  (%s)" % (i, total, artist, title, path), flush=True)
        except Exception as e:  # keep crawling; one bad file must not stop the index
            failed += 1
            print("[%d/%d] FAILED %s: %s" % (i, total, path, e), flush=True)

    seen = set(files)
    prefix = root.rstrip("/") + "/"
    stale = [(tid, p) for tid, p in conn.execute("SELECT id, path FROM track")
             if p.startswith(prefix) and p not in seen and not os.path.exists(p)]
    for tid, _ in stale:
        conn.execute("DELETE FROM track WHERE id=?", (tid,))
    conn.commit()

    print("done in %.0fs: %d files, %d indexed, %d unchanged, %d failed, %d stale removed, "
          "%d tracks in index" % (time.time() - t0, total, added, skipped, failed, len(stale),
                                  fp_lib.track_count(conn)), flush=True)
    return 1 if failed and not added and not skipped else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\ninterrupted — progress so far is committed; re-run to continue", flush=True)
        sys.exit(130)
