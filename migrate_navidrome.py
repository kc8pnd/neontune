#!/usr/bin/env python3
"""Migrate every Navidrome user, with passwords, history and favorites, into neon-core.db.

    python3 migrate_navidrome.py --source /path/to/navidrome.db --target /data/neon-core.db \
        [--nd-password-key KEY] [--dry-run]

What moves (SPEC §10.2, §10.5-§10.7), PER USER: the user (name, email, admin flag,
password), annotations (stars / ratings / play counts on media_file, album and
artist), scrobbles, playlists and their entries. Nothing is collapsed across users.

Passwords (SPEC §6.4): Navidrome stores them AES-256-GCM encrypted under
SHA-256(PasswordEncryptionKey or "just for obfuscation"). They are decrypted with
that key and re-encrypted under Neon-Core's own NEON_CORE_PASSWORD_KEY (or the
target dir's password.key). The report proves the round trip per user without
printing any password: only truncated SHA-256 fingerprints of ciphertexts.

Join key: the library-relative path. Neon-Core's track ID is deterministic,
ID("tr", relpath) (SPEC §3.7), so the migration can address tracks before the
first scan has run; the scanner assigns the same ID at first insert.

Safety:
  * The source is never opened in place. navidrome.db (+ -wal/-shm) is copied to a
    private temp dir, the copy is checkpointed and read from there.
  * Refuses any target under /mnt/music/navidrome-data (that dir is the rollback).
  * Idempotent: users are upserted by username, annotations and playlists by key,
    playlist entries and source='migrated' scrobbles are replaced wholesale.
    Re-running gives the same rows (passwords get a fresh nonce, same plaintext).
    Run it BEFORE cutover — it overwrites migrated keys and admin flags.
  * --dry-run computes everything and writes nothing (no target file is created).
"""
import argparse
import hmac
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

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import aes_gcm  # noqa: E402  vendored pure-Python AES-256-GCM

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


def fp(s):
    """Fingerprint of a ciphertext string for the report (never of a plaintext)."""
    return hashlib.sha256(s.encode("ascii")).hexdigest()[:16]


class Report:
    def __init__(self):
        self.source = {}
        self.users = {}            # username -> dict of counters
        self.order = []
        self.pw = []               # (username, lines)
        self.notes = []
        self.bad_paths = []
        self.orphans = defaultdict(list)
        self.totals = Counter()

    def user(self, name):
        if name not in self.users:
            self.users[name] = Counter()
            self.order.append(name)
        return self.users[name]

    def print(self, dry_run, target):
        line = "=" * 78
        print(line)
        print("Navidrome → Neon-Core migration report" + ("  [DRY RUN — nothing written]" if dry_run else ""))
        print(f"target: {target}")
        print("-" * 78)
        print("SOURCE (navidrome.db)")
        for k, v in self.source.items():
            print(f"  {k:<46} {v}")
        print("-" * 78)
        print("TOTALS")
        for k in ("users", "admins", "scrobbles", "starred items", "playlists", "playlist entries"):
            print(f"  {k:<46} {self.totals[k]}")
        print("-" * 78)
        cols = [("admin", "admin"), ("ann media_file", "src media_file"),
                ("ann album", "src album"), ("ann artist", "src artist"),
                ("★ tracks", "starred track"), ("★ albums", "starred album"),
                ("★ artists", "starred artist"), ("scrobbles", "scrobble"),
                ("playlists", "playlist"), ("pl entries", "playlist_entry")]
        print("PER USER — source rows (Navidrome)")
        print("  " + f"{'user':<10}" + "".join(f"{c[0]:>15}" for c in cols))
        for u in self.order:
            c = self.users[u]
            print("  " + f"{u:<10}" + "".join(f"{c[k]:>15}" for _, k in cols))
        verb = "would write" if dry_run else "written"
        print(f"PER USER — Neon-Core rows ({verb})")
        cols2 = [("ann track", "w track"), ("ann album", "w album"), ("ann artist", "w artist"),
                 ("★ track", "w starred track"), ("★ album", "w starred album"),
                 ("scrobble", "w scrobble"), ("scr orphan", "w scrobble orphan"),
                 ("playlist", "w playlist"), ("pl entry", "w playlist_entry"),
                 ("password", "w password")]
        print("  " + f"{'user':<10}" + "".join(f"{c[0]:>12}" for c in cols2))
        for u in self.order:
            c = self.users[u]
            print("  " + f"{u:<10}" + "".join(f"{c[k]:>12}" for _, k in cols2))
        print("-" * 78)
        print("PASSWORD ROUND TRIP (fingerprints = sha256(ciphertext)[:16]; no plaintext printed)")
        for u, lines in self.pw:
            print(f"  {u}")
            for ln in lines:
                print(f"    {ln}")
        if self.bad_paths:
            print("-" * 78)
            print(f"SKIPPED: {len(self.bad_paths)} undecodable / mojibake path(s)")
            for mid, why, p, missing in self.bad_paths:
                print(f"  media_file {mid} (missing={missing}): {why}")
                print(f"    {printable(p)[:160]}")
        if self.orphans:
            print("-" * 78)
            print("ORPHANS (source rows with no present target)")
            for k, items in self.orphans.items():
                print(f"  {k}: {len(items)}")
                for it in items[:20]:
                    print(f"    {it}")
                if len(items) > 20:
                    print(f"    … {len(items) - 20} more")
        if self.notes:
            print("-" * 78)
            print("NOTES")
            for n in self.notes:
                print(f"  - {n}")
        print(line)


def migrate(args):
    rep = Report()
    target = os.path.abspath(args.target)
    forbidden = os.path.realpath(FORBIDDEN_ROOT)
    real_target_dir = os.path.realpath(os.path.dirname(target))
    if real_target_dir == forbidden or real_target_dir.startswith(forbidden + "/"):
        sys.exit(f"refusing to write under {FORBIDDEN_ROOT}: it is Navidrome's rollback data")
    workdir = tempfile.mkdtemp(prefix="nd-migrate-")
    try:
        nd = open_source_copy(args.source, workdir)
        return _migrate(nd, args, rep, target)
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


def _nc_key_for(args, target):
    """The Neon-Core password key. Write mode: the real one (created if needed).
    Dry run: env or an existing key file, else an ephemeral key (nothing is created)."""
    from neon_core import PasswordKey, load_password_key
    data_dir = os.path.dirname(target)
    if not args.dry_run:
        return None  # loaded after init_db so the key check lands in meta
    if os.environ.get("NEON_CORE_PASSWORD_KEY"):
        return load_password_key(data_dir, None, create=False)
    if os.path.exists(os.path.join(data_dir, "password.key")):
        return load_password_key(data_dir, None, create=False)
    return PasswordKey(aes_gcm.os.urandom(32).hex(), "ephemeral (dry run; no key configured)")


def _migrate(nd, args, rep, target):
    now = int(time.time())
    q = lambda sql, *a: nd.execute(sql, a).fetchall()

    # ---- users + passwords (§10.2, §6.4) --------------------------------
    nd_pass = args.nd_password_key or os.environ.get("ND_PASSWORDENCRYPTIONKEY") \
        or aes_gcm.NAVIDROME_DEFAULT_KEY
    nd_key = aes_gcm.derive_key(nd_pass)
    rep.notes.append("Navidrome password key: " + ("default 'just for obfuscation'"
                     if nd_pass == aes_gcm.NAVIDROME_DEFAULT_KEY else "custom (from option/env)"))
    nc_key = _nc_key_for(args, target)
    users = q("SELECT id, user_name, name, email, password, is_admin, created_at FROM user "
              "ORDER BY created_at, user_name")
    uname = {u["id"]: u["user_name"] for u in users}
    plain = {}   # nd uid -> plaintext, kept in memory only
    for u in users:
        c = rep.user(u["user_name"])
        c["admin"] = 1 if u["is_admin"] else 0
        stored = u["password"] or ""
        try:
            raw = base64.b64decode(stored, validate=True)
            pw = aes_gcm.decrypt_password(nd_key, stored)
            plain[u["id"]] = pw
            resealed = aes_gcm.encrypt_password(nd_key, pw, nonce=raw[:12])
            rep.pw.append((u["user_name"], [
                f"navidrome stored      {fp(stored)}  (GCM tag verified under the Navidrome key)",
                f"re-sealed, same nonce {fp(resealed)}  identical: {hmac.compare_digest(resealed, stored)}",
            ]))
        except (ValueError, UnicodeDecodeError) as e:
            rep.pw.append((u["user_name"], [f"FAILED to decrypt ({e}); imported with no password"]))
            rep.notes.append(f"user {u['user_name']!r}: password did not decrypt; password_enc = NULL")
    rep.source["users"] = len(users)
    rep.totals["users"] = len(users)
    rep.totals["admins"] = sum(1 for u in users if u["is_admin"])

    # ---- media_file → path map (§10.3) ----------------------------------
    roots = {r["id"]: r["path"] for r in q("SELECT id, path FROM library")}
    mf, bad_ids = {}, set()
    total = missing = 0
    for r in q("SELECT id, path, library_id, missing, title, artist, album, album_artist, "
               "album_id, release_date, mbz_album_id, tags FROM media_file"):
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
        if mid in bad_ids:
            return None, "bad"
        m = mf.get(mid)
        if m is None:
            return None, "unknown"
        if not m["missing"]:
            return make_id("tr", m["rel"]), "present"
        if m["rel"] in present_paths or unicodedata.normalize("NFC", m["rel"]) in present_nfc:
            return make_id("tr", m["rel"]), "returned"
        return make_id("tr", m["rel"]), "orphan"

    # ---- album keys: ALBUM_PID=legacy (SPEC §3.4.2) ---------------------
    def albumversion(m):
        try:
            v = json.loads(m["tags"] or "{}").get("albumversion") or [""]
            return v[0] if isinstance(v, list) else str(v)
        except (ValueError, AttributeError):
            return ""

    def album_key(m):
        mbz = (m["mbz_album_id"] or "").strip().lower()
        if mbz:
            return "pid1|mbz|" + mbz
        aname = N(m["album"]) or "[Unknown Album]"
        aa = N(m["album_artist"]) or N(m["artist"]) or "[Unknown Artist]"
        return ("pid1|tag|" + NK(aa) + "\x1f" + NK(aname) + "\x1f" + NK(albumversion(m))
                + "\x1f" + (m["release_date"] or "").strip())

    nd_album_tracks = defaultdict(list)
    nc_from_nd = defaultdict(set)
    for m in present.values():
        alid = make_id("al", album_key(m))
        nd_album_tracks[m["album_id"]].append(alid)
        nc_from_nd[alid].add(m["album_id"])
    split = sum(1 for v in nd_album_tracks.values() if len(set(v)) > 1)
    merged_nc = sum(1 for v in nc_from_nd.values() if len(v) > 1)
    rep.notes.append(f"album grouping (ALBUM_PID=legacy): {len(nd_album_tracks)} ND albums with present "
                     f"tracks → {len(nc_from_nd)} Neon-Core albums; ND albums split: {split}, "
                     f"Neon-Core albums merging several ND albums: {merged_nc}"
                     + ("  (bijective)" if not split and not merged_nc else "  (NOT bijective — check)"))

    def album_for(nd_album_id):
        ids = nd_album_tracks.get(nd_album_id)
        if not ids:
            return None
        cnt = Counter(ids)
        best = max(cnt.values())
        return min(i for i, n in cnt.items() if n == best)

    artists = {r["id"]: r for r in q("SELECT id, name, missing FROM artist")}
    albums = {r["id"]: r for r in q("SELECT id, name, album_artist, release_date FROM album")}

    # ---- annotations, per user (§10.5) ----------------------------------
    for r in q("SELECT item_type, count(*) n, sum(starred) s FROM annotation GROUP BY 1 ORDER BY 1"):
        rep.source[f"annotation {r['item_type']}"] = f"{r['n']} rows, {r['s']} starred"
    merged = {}   # (nd uid, item_type, item_id) -> values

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

    skipped_types = Counter()
    for a in q("SELECT user_id, item_type, item_id, play_count, play_date, rating, rated_at, "
               "starred, starred_at FROM annotation ORDER BY user_id, item_type, item_id"):
        who = uname.get(a["user_id"])
        if who is None:
            rep.orphans["annotation of an unknown user id"].append(a["user_id"])
            continue
        c = rep.user(who)
        it, iid = a["item_type"], a["item_id"]
        if it in ("media_file", "album", "artist"):
            c["src " + it] += 1
            if a["starred"]:
                c["starred " + {"media_file": "track"}.get(it, it)] += 1
                rep.totals["starred items"] += 1
        if not (a["starred"] or (a["rating"] or 0) > 0 or (a["play_count"] or 0) > 0):
            continue
        st = (to_epoch(a["starred_at"]) or now) if a["starred"] else None
        vals = (st, int(a["rating"] or 0), int(a["play_count"] or 0),
                to_epoch(a["play_date"]), to_epoch(a["rated_at"]))
        if it == "media_file":
            tid, status = track_for(iid)
            if tid is None:
                rep.orphans["annotation media_file skipped (bad path)"].append(f"{who}: {iid}")
                continue
            if status == "orphan":
                rep.orphans["annotation media_file → stale file (kept by path ID)"].append(
                    f"{who}: {'★ ' if st else ''}{printable(mf[iid]['rel'])[:90]}")
            merge((a["user_id"], "track", tid), *vals)
        elif it == "album":
            alid = album_for(iid)
            if alid is None:
                al = albums.get(iid)
                label = f"{al['album_artist']} — {al['name']} [{al['release_date']}]" if al else iid
                rep.orphans["annotation album dropped (no present tracks)"].append(
                    f"{who}: {'★ ' if st else ''}{printable(label)[:90]}")
                continue
            merge((a["user_id"], "album", alid), *vals)
        elif it == "artist":
            ar = artists.get(iid)
            if ar is None or ar["missing"] or not N(ar["name"]):
                rep.orphans["annotation artist dropped (missing artist)"].append(
                    f"{who}: {'★ ' if st else ''}{printable(ar['name']) if ar else iid}")
                continue
            merge((a["user_id"], "artist", make_id("ar", NK(ar["name"]))), *vals)
        elif it == "playlist":
            merge((a["user_id"], "playlist", iid), *vals)
        else:
            skipped_types[it] += 1
    for it, n in skipped_types.items():
        rep.notes.append(f"annotation item_type {it!r}: {n} rows skipped (unknown type)")
    for (uid, it, _), v in merged.items():
        c = rep.user(uname[uid])
        c["w " + it] += 1
        if v["starred_at"] is not None:
            c["w starred " + it] += 1

    # ---- playlists, per owner (§10.6) -----------------------------------
    rep.source["playlists"] = q("SELECT count(*) FROM playlist")[0][0]
    rep.source["playlist_tracks"] = q("SELECT count(*) FROM playlist_tracks")[0][0]
    rep.source["playlist_tracks → missing=1 media_file"] = q(
        "SELECT count(*) FROM playlist_tracks pt JOIN media_file m ON m.id = pt.media_file_id "
        "WHERE m.missing = 1")[0][0]
    pl_out, pe_out = [], []
    for pl in q("SELECT id, name, comment, public, created_at, updated_at, song_count, path, sync, "
                "rules, uploaded_image, external_image_url, owner_id FROM playlist ORDER BY owner_id, name"):
        who = uname.get(pl["owner_id"])
        if who is None:
            rep.orphans["playlist with unknown owner (skipped)"].append(pl["name"])
            continue
        c = rep.user(who)
        c["playlist"] += 1
        c["w playlist"] += 1
        comment = pl["comment"] or ""
        if pl["rules"] and pl["rules"].strip() not in ("", "null", "{}"):
            comment = (comment + " [static copy]").strip()
            rep.notes.append(f"smart playlist {pl['name']!r} ({who}) imported as a static copy")
        if pl["path"] and pl["sync"]:
            rep.notes.append(f"file-backed playlist {pl['name']!r} ({pl['path']}) imported static")
        if pl["uploaded_image"] or pl["external_image_url"]:
            rep.notes.append(f"playlist {pl['name']!r}: custom image not migrated")
        pl_out.append((pl["id"], pl["owner_id"], safe_text(pl["name"]), safe_text(comment),
                       1 if pl["public"] else 0,
                       to_epoch(pl["created_at"]) or now, to_epoch(pl["updated_at"]) or now))
        pos = visible = 0
        for e in q("SELECT media_file_id FROM playlist_tracks WHERE playlist_id = ? ORDER BY id", pl["id"]):
            c["playlist_entry"] += 1
            tid, status = track_for(e["media_file_id"])
            if tid is None:
                rep.orphans["playlist entry skipped (bad/unknown path)"].append(
                    f"{pl['name']}: {e['media_file_id']}")
                continue
            if status == "orphan":
                rep.orphans["playlist entry → stale file (kept, hidden until it returns)"].append(
                    f"{pl['name']}: {printable(mf[e['media_file_id']]['rel'])[:80]}")
            else:
                visible += 1
            pe_out.append((pl["id"], pos, tid))
            pos += 1
        c["w playlist_entry"] += pos
        if pos != pl["song_count"]:
            rep.notes.append(f"playlist {pl['name']!r}: {pos} stored vs song_count {pl['song_count']}")
    rep.totals["playlists"] = len(pl_out)
    rep.totals["playlist entries"] = len(pe_out)

    # ---- scrobbles, per user (§10.7) ------------------------------------
    sc_out = []
    for srow in q("SELECT id, media_file_id, user_id, submission_time FROM scrobbles "
                  "ORDER BY submission_time, id"):
        who = uname.get(srow["user_id"])
        if who is None:
            rep.orphans["scrobble of an unknown user id (skipped)"].append(srow["id"])
            continue
        c = rep.user(who)
        c["scrobble"] += 1
        tid, status = track_for(srow["media_file_id"])
        m = mf.get(srow["media_file_id"]) or {}
        keep = tid if status in ("present", "returned") else None
        sc_out.append((srow["user_id"], keep, to_epoch(srow["submission_time"]) or now,
                       safe_text(m.get("title")), safe_text(m.get("artist")), safe_text(m.get("album"))))
        c["w scrobble"] += 1
        if keep is None:
            c["w scrobble orphan"] += 1
    rep.source["scrobbles"] = q("SELECT count(*) FROM scrobbles")[0][0]
    rep.totals["scrobbles"] = len(sc_out)

    # ---- passwords under the Neon-Core key ------------------------------
    def nc_roundtrip(pk):
        enc = {}
        for u in users:
            if u["id"] not in plain:
                rep.user(u["user_name"])["w password"] = 0
                continue
            e = pk.seal(plain[u["id"]])
            back = aes_gcm.decrypt_password(pk.key, e)
            ok = hmac.compare_digest(back.encode(), plain[u["id"]].encode())
            # re-seal under the Navidrome key with the original nonce: must equal the ND value
            raw = base64.b64decode(u["password"])
            again = aes_gcm.encrypt_password(nd_key, back, nonce=raw[:12])
            for name, lines in rep.pw:
                if name == u["user_name"]:
                    lines.append(f"neon-core sealed      {fp(e)}  opens to the same plaintext: {ok}")
                    lines.append(f"neon-core → re-sealed under ND key, ND nonce {fp(again)}  "
                                 f"== navidrome stored: {hmac.compare_digest(again, u['password'])}")
            rep.user(u["user_name"])["w password"] = 1 if ok else 0
            enc[u["id"]] = e
        return enc

    if args.dry_run:
        nc_roundtrip(nc_key)
        rep.notes.append(f"Neon-Core password key for the dry run: {nc_key.source}")
        rep.print(True, target)
        return 0

    # ---- write ----------------------------------------------------------
    from neon_core import init_db, load_password_key
    os.makedirs(os.path.dirname(target), exist_ok=True)
    out = init_db(target)
    pk = load_password_key(os.path.dirname(target), out)
    rep.notes.append(f"Neon-Core password key: {pk.source}")
    enc = nc_roundtrip(pk)
    with out:  # one transaction
        nc_uid = {}
        for u in users:
            out.execute(
                'INSERT INTO "user"(username, name, password_enc, email, is_admin, nd_user_id, created) '
                'VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT(username) DO UPDATE SET name = excluded.name, '
                'password_enc = excluded.password_enc, email = excluded.email, '
                'is_admin = excluded.is_admin, nd_user_id = excluded.nd_user_id',
                (safe_text(u["user_name"]), safe_text(u["name"]), enc.get(u["id"]),
                 safe_text(u["email"]), 1 if u["is_admin"] else 0, u["id"],
                 to_epoch(u["created_at"]) or now))
            nc_uid[u["id"]] = out.execute('SELECT id FROM "user" WHERE username = ?',
                                          (safe_text(u["user_name"]),)).fetchone()[0]
        for (uid, it, iid), v in merged.items():
            out.execute(
                "INSERT INTO annotation(user_id, item_type, item_id, starred_at, rating, play_count, "
                "play_date, rated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(user_id, item_type, item_id) DO UPDATE SET starred_at = excluded.starred_at, "
                "rating = excluded.rating, play_count = excluded.play_count, "
                "play_date = excluded.play_date, rated_at = excluded.rated_at",
                (nc_uid[uid], it, iid, v["starred_at"], v["rating"], v["play_count"], v["play_date"],
                 v["rated_at"]))
        for (pid, owner, name, comment, public, created, changed) in pl_out:
            out.execute(
                "INSERT INTO playlist(id, owner_id, name, comment, public, created, changed) "
                "VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT(id) DO UPDATE SET owner_id = excluded.owner_id, "
                "name = excluded.name, comment = excluded.comment, public = excluded.public, "
                "created = excluded.created, changed = excluded.changed",
                (pid, nc_uid[owner], name, comment, public, created, changed))
            out.execute("DELETE FROM playlist_entry WHERE playlist_id = ?", (pid,))
        out.executemany("INSERT INTO playlist_entry(playlist_id, position, track_id) VALUES (?, ?, ?)",
                        pe_out)
        out.execute("DELETE FROM scrobble WHERE source = 'migrated'")
        out.executemany("INSERT INTO scrobble(user_id, track_id, submitted_at, source, snap_title, "
                        "snap_artist, snap_album) VALUES (?, ?, ?, 'migrated', ?, ?, ?)",
                        [(nc_uid[r[0]],) + r[1:] for r in sc_out])
        out.execute("INSERT OR REPLACE INTO meta(k, v) VALUES ('migrated_from_navidrome', ?)",
                    (json.dumps({"at": now, "users": [u["user_name"] for u in users]}),))
    out.close()
    rep.print(False, target)
    return 0


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--source", required=True, help="path to navidrome.db (copied, never modified)")
    ap.add_argument("--target", default="/data/neon-core.db", help="neon-core.db to write")
    ap.add_argument("--nd-password-key",
                    help="Navidrome PasswordEncryptionKey (default: env ND_PASSWORDENCRYPTIONKEY, "
                         "else Navidrome's built-in default)")
    ap.add_argument("--dry-run", action="store_true", help="report only; write nothing")
    sys.exit(migrate(ap.parse_args()))


if __name__ == "__main__":
    main()
