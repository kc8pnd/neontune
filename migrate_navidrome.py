#!/usr/bin/env python3
"""Migrate user data from Navidrome's navidrome.db into Neon-Core's neon-core.db.

    python3 migrate_navidrome.py --source /path/to/navidrome.db --target /data/neon-core.db \
        [--user admin] [--merge-users] [--password ...] [--dry-run]

What moves (SPEC §10.2, §10.5-§10.7): the user, annotations (stars / ratings / play
counts on media_file, album and artist), scrobbles, playlists and their entries.

Join key: the library-relative path. Neon-Core's track ID is deterministic,
ID("tr", relpath) (SPEC §3.7), so the migration can address tracks before the
first scan has run; the scanner assigns the same ID at first insert.

Safety:
  * The source is never opened in place. navidrome.db (+ -wal/-shm) is copied to a
    private temp dir, the copy is checkpointed and read from there.
  * Refuses any target under /mnt/music/navidrome-data (that dir is the rollback).
  * Idempotent: annotations and playlists are upserted by key, playlist entries
    and source='migrated' scrobbles are replaced wholesale. Re-running gives the
    same rows. Run it BEFORE cutover — it overwrites migrated keys.
  * --dry-run computes everything and writes nothing (no target file is created).
"""
import argparse
import base64
import hashlib
import json
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import time
import unicodedata
from collections import Counter, defaultdict
from datetime import datetime, timezone

FORBIDDEN_ROOT = "/mnt/music/navidrome-data"


# ---------------------------------------------------------------------------
# SPEC helpers: N, NK, ID (§3.4.2, §3.7) and the time converter (§10.1)
# ---------------------------------------------------------------------------
def N(s):
    s = unicodedata.normalize("NFC", s or "")
    return re.sub(r"\s+", " ", s).strip()


def NK(s):
    return unicodedata.normalize("NFKC", N(s)).casefold()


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


def to_epoch(v):
    """int epoch (ms if > 1e11) / ISO or 'YYYY-MM-DD HH:MM:SS[.frac][+tz]' → int seconds."""
    if v is None or v == "":
        return None
    if isinstance(v, (int, float)):
        return int(v / 1000) if v > 1e11 else int(v)
    s = str(v).strip()
    if re.fullmatch(r"-?\d+(\.\d+)?", s):
        return to_epoch(float(s))
    m = re.match(r"^(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2}:\d{2})(\.\d+)?\s*(Z|[+-]\d{2}:?\d{2})?$", s)
    if not m:
        try:
            return int(datetime.strptime(s[:10], "%Y-%m-%d")
                       .replace(tzinfo=timezone.utc).timestamp())
        except ValueError:
            return None
    dt = datetime.strptime(m.group(1) + " " + m.group(2), "%Y-%m-%d %H:%M:%S")
    tz = m.group(4)
    off = 0
    if tz and tz != "Z":
        tz = tz.replace(":", "")
        off = (int(tz[1:3]) * 3600 + int(tz[3:5]) * 60) * (1 if tz[0] == "+" else -1)
    return int(dt.replace(tzinfo=timezone.utc).timestamp()) - off


# ---------------------------------------------------------------------------
# Path hygiene. The source is read with surrogateescape so undecodable bytes
# never raise; a path is "bad" if it was not valid UTF-8 or carries mojibake
# markers (BOM / replacement char / control chars).
# ---------------------------------------------------------------------------
_BAD_CHARS = re.compile("[\ufeff\ufffd\x00-\x1f\x7f\ud800-\udfff]")


def path_problem(p):
    if p is None or p == "":
        return "empty path"
    if any("\udc80" <= ch <= "\udcff" for ch in p):
        return "not valid UTF-8"
    if _BAD_CHARS.search(p):
        return "mojibake (BOM/replacement/control characters)"
    return None


def safe_text(s):
    """Text safe to write to SQLite (no lone surrogates)."""
    if s is None:
        return ""
    return s.encode("utf-8", "surrogateescape").decode("utf-8", "replace")


def printable(s):
    return safe_text(s).encode("unicode_escape").decode("ascii")


# ---------------------------------------------------------------------------
def open_source_copy(src, workdir):
    """Copy navidrome.db (+wal/shm) into workdir, checkpoint the copy, open it read-only."""
    src = os.path.abspath(src)
    dst = os.path.join(workdir, "navidrome.db")
    shutil.copy2(src, dst)
    for suffix in ("-wal", "-shm"):
        if os.path.exists(src + suffix):
            shutil.copy2(src + suffix, dst + suffix)
    rw = sqlite3.connect(dst)
    rw.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    rw.close()
    conn = sqlite3.connect(f"file:{dst}?mode=ro", uri=True)
    conn.text_factory = lambda b: b.decode("utf-8", "surrogateescape")
    conn.row_factory = sqlite3.Row
    return conn


def strip_root(path, root):
    root = (root or "").rstrip("/")
    if root and path.startswith(root + "/"):
        return path[len(root) + 1:]
    return path


class Report:
    def __init__(self):
        self.source = {}
        self.moved = Counter()
        self.notes = []
        self.bad_paths = []
        self.orphans = defaultdict(list)

    def print(self, dry_run, target):
        out = sys.stdout
        print("=" * 72, file=out)
        print("Navidrome → Neon-Core migration report" + ("  [DRY RUN — nothing written]"
                                                         if dry_run else ""), file=out)
        print(f"target: {target}", file=out)
        print("-" * 72, file=out)
        print("SOURCE (navidrome.db, all users unless noted)", file=out)
        for k, v in self.source.items():
            print(f"  {k:<44} {v}", file=out)
        print("-" * 72, file=out)
        verb = "would write" if dry_run else "written"
        print(f"ROWS MOVED PER NEON-CORE TABLE ({verb})", file=out)
        for k in sorted(self.moved):
            print(f"  {k:<44} {self.moved[k]}", file=out)
        if self.bad_paths:
            print("-" * 72, file=out)
            print(f"SKIPPED: {len(self.bad_paths)} undecodable / mojibake path(s)", file=out)
            for mid, why, p, missing in self.bad_paths:
                print(f"  media_file {mid} (missing={missing}): {why}", file=out)
                print(f"    {printable(p)[:160]}", file=out)
        if self.orphans:
            print("-" * 72, file=out)
            print("ORPHANS (source rows with no present target)", file=out)
            for k, items in self.orphans.items():
                print(f"  {k}: {len(items)}", file=out)
                for it in items[:50]:
                    print(f"    {it}", file=out)
                if len(items) > 50:
                    print(f"    … {len(items) - 50} more", file=out)
        if self.notes:
            print("-" * 72, file=out)
            print("NOTES", file=out)
            for n in self.notes:
                print(f"  - {n}", file=out)
        print("=" * 72, file=out)


def migrate(args):
    rep = Report()
    target = os.path.abspath(args.target)
    if os.path.realpath(target).startswith(os.path.realpath(FORBIDDEN_ROOT) + "/") or \
            os.path.realpath(os.path.dirname(target)) == os.path.realpath(FORBIDDEN_ROOT):
        sys.exit(f"refusing to write under {FORBIDDEN_ROOT}: it is Navidrome's rollback data")

    workdir = tempfile.mkdtemp(prefix="nd-migrate-")
    try:
        nd = open_source_copy(args.source, workdir)
        return _migrate(nd, args, rep, target)
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


def _migrate(nd, args, rep, target):
    now = int(time.time())
    q = lambda sql, *a: nd.execute(sql, a).fetchall()

    # ---- users (§10.2) --------------------------------------------------
    users = q("SELECT id, user_name, name, email, is_admin, created_at FROM user ORDER BY user_name")
    rep.source["users"] = len(users)
    for u in users:
        rep.source[f"  user {u['user_name']} ({u['id']})"] = "admin" if u["is_admin"] else "user"
    if args.user:
        sel = [u for u in users if u["user_name"] == args.user]
        if not sel:
            sys.exit(f"--user {args.user!r} not found; have {[u['user_name'] for u in users]}")
    else:
        # default: the admin that owns playlists, else the first admin
        owners = {r[0] for r in q("SELECT DISTINCT owner_id FROM playlist")}
        sel = [u for u in users if u["is_admin"] and u["id"] in owners] or \
              [u for u in users if u["is_admin"]] or users[:1]
    me = sel[0]
    src_uids = [u["id"] for u in users] if args.merge_users else [me["id"]]
    rep.notes.append(f"Neon-Core user 1 = Navidrome user {me['user_name']!r} ({me['id']}).")
    if args.merge_users:
        rep.notes.append("--merge-users: annotations and scrobbles of ALL Navidrome users are "
                         "merged into user 1 (earliest star, max rating, summed plays).")
    else:
        others = [u["user_name"] for u in users if u["id"] != me["id"]]
        rep.notes.append(f"Neon-Core is single-user (SPEC §2.12): data of {others} is NOT "
                         "migrated. Use --merge-users to fold it in.")
    uid_ph = ",".join("?" * len(src_uids))

    # ---- media_file → path map (§10.3) ----------------------------------
    roots = {r["id"]: r["path"] for r in q("SELECT id, path FROM library")}
    mf = {}
    bad_ids = set()
    total = missing = 0
    for r in q("SELECT id, path, library_id, missing, title, artist, album, album_artist, "
               "album_id, release_date FROM media_file"):
        total += 1
        missing += 1 if r["missing"] else 0
        rel = strip_root(r["path"] or "", roots.get(r["library_id"], ""))
        why = path_problem(rel)
        if why:
            bad_ids.add(r["id"])
            rep.bad_paths.append((r["id"], why, rel, r["missing"]))
        mf[r["id"]] = dict(r, rel=rel)
    present = {k: v for k, v in mf.items() if not v["missing"] and k not in bad_ids}
    present_paths = {v["rel"] for v in present.values()}
    present_nfc = {unicodedata.normalize("NFC", p) for p in present_paths}
    rep.source["media_file rows"] = total
    rep.source["media_file missing=1 (stale, never migrated)"] = missing
    rep.source["media_file missing=0 (present)"] = total - missing
    rep.source["media_file bad paths (skipped)"] = len(bad_ids)

    def track_for(mid):
        """→ (track_id, status) with status in present|returned|orphan|bad|unknown."""
        if mid in bad_ids:
            return None, "bad"
        m = mf.get(mid)
        if m is None:
            return None, "unknown"
        if not m["missing"]:
            return make_id("tr", m["rel"]), "present"
        if m["rel"] in present_paths or unicodedata.normalize("NFC", m["rel"]) in present_nfc:
            return make_id("tr", m["rel"]), "returned"  # file came back at the same path
        return make_id("tr", m["rel"]), "orphan"

    # ---- album keys per present track (§3.4.2, from Navidrome's tag values) ----
    groups = defaultdict(list)
    for m in present.values():
        aname = N(m["album"]) or "[Unknown Album]"
        aa = N(m["album_artist"]) or N(m["artist"]) or "[Unknown Artist]"
        gk = NK(aa) + "|" + NK(aname)
        groups[gk].append((m, aname, aa, date_key(m["release_date"])))
    track_album_key = {}
    for gk, items in groups.items():
        D = {d for _, _, _, d in items if d}
        for m, aname, aa, d in items:
            if aname == "[Unknown Album]":
                k = "v2|" + NK(aa) + "|[unknown album]"
            elif len(D) == 0:
                k = "v2|" + gk + "|"
            elif len(D) == 1:
                k = "v2|" + gk + "|" + next(iter(D))
            else:
                k = "v2|" + gk + "|" + d
            track_album_key[m["id"]] = k
    nd_album_tracks = defaultdict(list)
    for mid, k in track_album_key.items():
        nd_album_tracks[present[mid]["album_id"]].append(make_id("al", k))

    def album_for(nd_album_id):
        ids = nd_album_tracks.get(nd_album_id)
        if not ids:
            return None
        c = Counter(ids)
        best = max(c.values())
        return min(i for i, n in c.items() if n == best)

    artists = {r["id"]: r for r in q("SELECT id, name, missing FROM artist")}
    albums = {r["id"]: r for r in q("SELECT id, name, album_artist, release_date FROM album")}

    # ---- annotations (§10.5) --------------------------------------------
    for r in q("SELECT item_type, count(*) n, sum(starred) s, sum(play_count > 0) p, "
               "sum(rating > 0) r FROM annotation GROUP BY item_type ORDER BY item_type"):
        rep.source[f"annotation {r['item_type']}"] = (f"{r['n']} rows, {r['s']} starred, "
                                                     f"{r['p']} played, {r['r']} rated")
    for r in q("SELECT user_id, item_type, count(*) n, sum(starred) s FROM annotation "
               "GROUP BY 1, 2 ORDER BY 1, 2"):
        uname = next((u["user_name"] for u in users if u["id"] == r["user_id"]), r["user_id"])
        rep.source[f"  annotation {r['item_type']} / {uname}"] = f"{r['n']} rows, {r['s']} starred"

    merged = {}  # (item_type, item_id) → dict

    def merge(key, starred_at, rating, play_count, play_date, rated_at):
        cur = merged.get(key)
        if cur is None:
            merged[key] = dict(starred_at=starred_at, rating=rating, play_count=play_count,
                               play_date=play_date, rated_at=rated_at)
            return
        mn = lambda a, b: b if a is None else a if b is None else min(a, b)
        mx = lambda a, b: b if a is None else a if b is None else max(a, b)
        cur["starred_at"] = mn(cur["starred_at"], starred_at)
        cur["rating"] = max(cur["rating"], rating)
        cur["play_count"] += play_count
        cur["play_date"] = mx(cur["play_date"], play_date)
        cur["rated_at"] = mx(cur["rated_at"], rated_at)

    ann_rows = q(f"SELECT user_id, item_type, item_id, play_count, play_date, rating, rated_at, "
                 f"starred, starred_at FROM annotation WHERE user_id IN ({uid_ph}) "
                 f"AND (starred = 1 OR rating > 0 OR play_count > 0)", *src_uids)
    skipped_types = Counter()
    for a in ann_rows:
        st = (to_epoch(a["starred_at"]) or now) if a["starred"] else None
        vals = (st, int(a["rating"] or 0), int(a["play_count"] or 0),
                to_epoch(a["play_date"]), to_epoch(a["rated_at"]))
        it, iid = a["item_type"], a["item_id"]
        if it == "media_file":
            tid, status = track_for(iid)
            if tid is None:
                rep.orphans["annotation media_file skipped (bad path)"].append(iid)
                continue
            if status == "orphan":
                rep.orphans["annotation media_file → stale file (kept by path ID)"].append(
                    f"{'★ ' if st else ''}{printable(mf[iid]['rel'])[:100]}")
            merge(("track", tid), *vals)
            rep.moved["annotation[track] source rows"] += 1
        elif it == "album":
            alid = album_for(iid)
            al = albums.get(iid)
            if alid is None:
                label = f"{al['album_artist']} — {al['name']} [{al['release_date']}]" if al else iid
                rep.orphans["annotation album dropped (no present tracks)"].append(
                    f"{'★ ' if st else ''}{printable(label)[:100]}")
                continue
            merge(("album", alid), *vals)
            rep.moved["annotation[album] source rows"] += 1
        elif it == "artist":
            ar = artists.get(iid)
            if ar is None or ar["missing"] or not N(ar["name"]):
                rep.orphans["annotation artist dropped (missing artist)"].append(
                    f"{'★ ' if st else ''}{printable(ar['name']) if ar else iid}")
                continue
            merge(("artist", make_id("ar", NK(ar["name"]))), *vals)
            rep.moved["annotation[artist] source rows"] += 1
        elif it == "playlist":
            merge(("playlist", iid), *vals)
            rep.moved["annotation[playlist] source rows"] += 1
        else:
            skipped_types[it] += 1
    for it, n in skipped_types.items():
        rep.notes.append(f"annotation item_type {it!r}: {n} rows skipped (unknown type)")
    for (it, _), v in merged.items():
        rep.moved[f"annotation[{it}]"] += 1
        if v["starred_at"] is not None:
            rep.moved[f"annotation[{it}] starred"] += 1

    # ---- playlists (§10.6) ----------------------------------------------
    rep.source["playlists"] = q("SELECT count(*) FROM playlist")[0][0]
    rep.source["playlist_tracks"] = q("SELECT count(*) FROM playlist_tracks")[0][0]
    rep.source["playlist_tracks → missing=1 media_file"] = q(
        "SELECT count(*) FROM playlist_tracks pt JOIN media_file m ON m.id = pt.media_file_id "
        "WHERE m.missing = 1")[0][0]
    rep.source["playlist_tracks → no media_file row"] = q(
        "SELECT count(*) FROM playlist_tracks pt LEFT JOIN media_file m "
        "ON m.id = pt.media_file_id WHERE m.id IS NULL")[0][0]
    pls = q("SELECT id, name, comment, public, created_at, updated_at, song_count, path, sync, "
            "rules, uploaded_image, external_image_url FROM playlist "
            f"WHERE owner_id IN ({uid_ph}) ORDER BY name", *src_uids)
    pl_out, pe_out = [], []
    for pl in pls:
        comment = pl["comment"] or ""
        if pl["rules"] and pl["rules"].strip() not in ("", "null", "{}"):
            comment = (comment + " [static copy]").strip()
            rep.notes.append(f"smart playlist {pl['name']!r} imported as a static copy")
        if pl["path"] and pl["sync"]:
            rep.notes.append(f"file-backed playlist {pl['name']!r} ({pl['path']}) imported static")
        if pl["uploaded_image"] or pl["external_image_url"]:
            rep.notes.append(f"playlist {pl['name']!r}: custom image not migrated")
        pl_out.append((pl["id"], safe_text(pl["name"]), safe_text(comment),
                       1 if pl["public"] else 0,
                       to_epoch(pl["created_at"]) or now, to_epoch(pl["updated_at"]) or now))
        pos = visible = 0
        for e in q("SELECT media_file_id FROM playlist_tracks WHERE playlist_id = ? ORDER BY id",
                   pl["id"]):
            tid, status = track_for(e["media_file_id"])
            if tid is None:
                rep.orphans["playlist entry skipped (bad/unknown path)"].append(
                    f"{pl['name']}: {e['media_file_id']}")
                continue
            if status == "orphan":
                rep.orphans["playlist entry → stale file (kept, hidden until it returns)"].append(
                    f"{pl['name']}: {printable(mf[e['media_file_id']]['rel'])[:90]}")
            else:
                visible += 1
            pe_out.append((pl["id"], pos, tid))
            pos += 1
        if pos != pl["song_count"]:
            rep.notes.append(f"playlist {pl['name']!r}: {pos} entries stored vs "
                             f"song_count {pl['song_count']}")
        rep.notes.append(f"playlist {pl['name']!r}: {pos} stored, {visible} visible")
    rep.moved["playlist"] = len(pl_out)
    rep.moved["playlist_entry"] = len(pe_out)

    # ---- scrobbles (§10.7) ----------------------------------------------
    rep.source["scrobbles"] = q("SELECT count(*) FROM scrobbles")[0][0]
    sc_out = []
    for s in q("SELECT s.id, s.media_file_id, s.submission_time FROM scrobbles s "
               f"WHERE s.user_id IN ({uid_ph}) ORDER BY s.submission_time, s.id", *src_uids):
        tid, status = track_for(s["media_file_id"])
        m = mf.get(s["media_file_id"]) or {}
        sc_out.append((tid if status in ("present", "returned") else None,
                       to_epoch(s["submission_time"]) or now,
                       safe_text(m.get("title")), safe_text(m.get("artist")),
                       safe_text(m.get("album"))))
    rep.moved["scrobble"] = len(sc_out)
    rep.moved["scrobble (orphan, track_id NULL)"] = sum(1 for r in sc_out if r[0] is None)

    rep.moved["user"] = 1
    rep.notes.append("Album IDs are derived from Navidrome's tag values with the SPEC §3.4.2 "
                     "key rule, not from a Neon-Core scan; re-check against the first scan.")

    if args.dry_run:
        rep.print(True, target)
        return 0

    # ---- write ----------------------------------------------------------
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from neon_core import init_db  # same schema the server creates
    os.makedirs(os.path.dirname(target), exist_ok=True)
    out = init_db(target)
    password = args.password or os.environ.get("NEONCORE_PASSWORD", "")
    with out:  # one transaction
        existing = out.execute('SELECT id FROM "user" WHERE id = 1').fetchone()
        if existing:
            out.execute('UPDATE "user" SET username = ?, email = ? WHERE id = 1',
                        (safe_text(me["user_name"]), safe_text(me["email"])))
            if password:
                out.execute('UPDATE "user" SET password = ? WHERE id = 1', (password,))
        else:
            if not password:
                raise SystemExit("no Neon-Core user yet: pass --password or set NEONCORE_PASSWORD "
                                 "(must be the password neontune/Symfonium use today, §10.2)")
            out.execute('INSERT INTO "user"(id, username, password, email, is_admin, created) '
                        'VALUES (1, ?, ?, ?, 1, ?)',
                        (safe_text(me["user_name"]), password, safe_text(me["email"]),
                         to_epoch(me["created_at"]) or now))
        for (it, iid), v in merged.items():
            out.execute(
                "INSERT INTO annotation(user_id, item_type, item_id, starred_at, rating, "
                "play_count, play_date, rated_at) VALUES (1, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(user_id, item_type, item_id) DO UPDATE SET "
                "starred_at = excluded.starred_at, rating = excluded.rating, "
                "play_count = excluded.play_count, play_date = excluded.play_date, "
                "rated_at = excluded.rated_at",
                (it, iid, v["starred_at"], v["rating"], v["play_count"], v["play_date"],
                 v["rated_at"]))
        for row in pl_out:
            out.execute(
                "INSERT INTO playlist(id, owner_id, name, comment, public, created, changed) "
                "VALUES (?, 1, ?, ?, ?, ?, ?) ON CONFLICT(id) DO UPDATE SET name = excluded.name, "
                "comment = excluded.comment, public = excluded.public, "
                "created = excluded.created, changed = excluded.changed", row)
            out.execute("DELETE FROM playlist_entry WHERE playlist_id = ?", (row[0],))
        out.executemany("INSERT INTO playlist_entry(playlist_id, position, track_id) "
                        "VALUES (?, ?, ?)", pe_out)
        out.execute("DELETE FROM scrobble WHERE source = 'migrated'")
        out.executemany("INSERT INTO scrobble(user_id, track_id, submitted_at, source, snap_title, "
                        "snap_artist, snap_album) VALUES (1, ?, ?, 'migrated', ?, ?, ?)", sc_out)
        out.execute("INSERT OR REPLACE INTO meta(k, v) VALUES ('migrated_from_navidrome', ?)",
                    (json.dumps({"at": now, "user": me["user_name"],
                                 "merge_users": bool(args.merge_users)}),))
    out.close()
    rep.print(False, target)
    return 0


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--source", required=True, help="path to navidrome.db (copied, never modified)")
    ap.add_argument("--target", default="/data/neon-core.db", help="neon-core.db to write")
    ap.add_argument("--user", help="Navidrome user_name to migrate (default: the playlist-owning admin)")
    ap.add_argument("--merge-users", action="store_true",
                    help="fold every Navidrome user's annotations/scrobbles into Neon-Core user 1")
    ap.add_argument("--password", help="password for Neon-Core user 1 (or NEONCORE_PASSWORD)")
    ap.add_argument("--dry-run", action="store_true", help="report only; write nothing")
    sys.exit(migrate(ap.parse_args()))


if __name__ == "__main__":
    main()
