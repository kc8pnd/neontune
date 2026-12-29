"""Synthetic library fixture for the browse-and-play layer (no audio, no ffmpeg).

`build(app, lib_dir)` fills app.db with a small library through the same ID/order-key functions the
scanner uses (scanner.make_id / OK / index_letter), and writes fake "audio" files (deterministic
bytes) under lib_dir so `stream` has something to serve. Paths are deliberately NOT
`Artist/Album/NN - Title.ext`: the real library is flat, and `path` must come back verbatim.
"""
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

import library  # noqa: E402
import neon_core  # noqa: E402
import scanner  # noqa: E402
from scanner import OK, index_letter, make_id  # noqa: E402

USER, PASSWORD = "dad", "fixture-password"
OTHER = "kid"
ART = library._png(4, 4, 0x80)                 # a real PNG, 4×4
ART_SHA = __import__("hashlib").sha1(ART).hexdigest()

# name, sort_tag
ARTISTS = {
    "beatles": ("The Beatles", ""), "abba": ("ABBA", ""), "zed": ("Zed", ""),
    "olafur": ("Ólafur Arnalds", ""), "tencc": ("10cc", ""), "composer": ("Carl Composer", ""),
    "gone": ("Gone Artist", ""), "emptyar": ("Empty Artist", ""),
}
# key: (name, artist key, max_year, created, art?, missing)
ALBUMS = {
    "abbey": ("Abbey Road", "beatles", 1969, 1000, True, 0),
    "help": ("Help!", "beatles", 1965, 3000, False, 0),
    "noyear": ("Rarities", "beatles", 0, 2000, False, 0),
    "arrival": ("Arrival", "abba", 1976, 1500, False, 0),
    "zebra": ("The Zebra", "zed", 2001, 2500, False, 0),
    "ola": ("Été", "olafur", 2010, 500, False, 0),
    "tour": ("Bloody Tourist", "tencc", 1978, 4000, False, 0),
    "goneal": ("Gone Album", "gone", 1990, 100, False, 1),
}
# Inserted in this order (= seq). key: (title, album, artist, disc, track, path, suffix, size,
#   rg tags (gain, peak) or None, rg computed (gain, peak) or None, missing, genre)
TRACKS = [
    ("t_ct", "Come Together", "abbey", "beatles", 1, 1, "flat/Beatles - Come Together.mp3", "mp3", 100_000,
     (-8.75, 1.21566), (-8.70, 1.30), 0, "Rock"),
    ("t_sun", "Here Comes the Sun", "abbey", "beatles", 2, 1, "flat/here comes the sun (remaster).mp3", "mp3", 4096,
     (-6.0, 0.9), None, 0, "Rock"),
    ("t_some", "Something", "abbey", "beatles", 1, 2, "flat/Something.flac", "flac", 5000,
     None, (-3.21, 0.98), 0, ""),
    ("t_help", "Help!", "help", "beatles", 0, 1, "flat/help.mp3", "mp3", 3000, None, None, 0, ""),
    ("t_rar", "Rare One", "noyear", "beatles", 0, 0, "deep/nested/dir/rare one.m4a", "m4a", 2000,
     None, None, 0, ""),
    ("t_arr", "When I Kissed the Teacher", "arrival", "abba", 1, 1, "flat/ABBA - Teacher.mp3", "mp3", 2500,
     None, None, 0, "Pop"),
    ("t_zeb", "Zebra Song", "zebra", "zed", 1, 1, "flat/zebra.mp3", "mp3", 2500, None, None, 0, ""),
    ("t_ola", "Árbakkinn", "ola", "olafur", 1, 1, "flat/arbakkinn.mp3", "mp3", 2500, None, None, 0, ""),
    ("t_tour", "Dreadlock Holiday", "tour", "tencc", 1, 1, "flat/10cc - Dreadlock.mp3", "mp3", 2500,
     None, None, 0, ""),
    ("t_gone", "Ghost Track", "goneal", "gone", 1, 1, "flat/ghost.mp3", "mp3", 2500, None, None, 1, ""),
]
TRACK_IDS = {}


def aid(k):
    return make_id("ar", scanner.NK(ARTISTS[k][0]))


def alid(k):
    return make_id("al", "fixture|" + k)


def tid(k):
    return TRACK_IDS[k]


def file_bytes(size):
    return bytes((i * 7 + 3) % 251 for i in range(size))


_HASHES = {}


def fixture_hash(password):
    """scrypt at n=2^10: verifies like a default-cost hash (parameters are in the string), faster."""
    if password not in _HASHES:
        _HASHES[password] = neon_core.hash_password(password, n=1024)
    return _HASHES[password]


def build(app, lib_dir, now=10_000):
    db = app.db
    with app.db_lock, db:
        for name in (USER, OTHER):
            db.execute('INSERT INTO "user"(username, password_hash, is_admin, created) VALUES (?, ?, ?, ?)',
                       (name, fixture_hash(PASSWORD), int(name == USER), now))
        uid = db.execute('SELECT id FROM "user" WHERE username = ?', (USER,)).fetchone()[0]
        kid = db.execute('SELECT id FROM "user" WHERE username = ?', (OTHER,)).fetchone()[0]
        db.execute("UPDATE music_folder SET path = ? WHERE id = 1", (lib_dir,))
        db.execute("INSERT INTO art_blob(sha1, mime, width, height, bytes, data, ref_count) "
                   "VALUES (?, 'image/png', 4, 4, ?, ?, 1)", (ART_SHA, len(ART), ART))
        album_count = {}
        for k, (name, ark, year, created, art, missing) in ALBUMS.items():
            if not missing:
                album_count[ark] = album_count.get(ark, 0) + 1
        for k, (name, sort) in ARTISTS.items():
            ok = OK(name)
            missing = 1 if k in ("gone",) else 0
            roles = ["composer"] if k == "composer" else (["albumartist", "artist"] if k != "emptyar" else [])
            db.execute("INSERT INTO artist(id, artist_key, name, sort_tag, order_key, index_letter, album_count, "
                       "song_count, roles, art_sha1, missing, created, updated) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                       (aid(k), scanner.NK(name), name, sort, ok, index_letter(ok), album_count.get(k, 0), 1,
                        json.dumps(roles), ART_SHA if k == "beatles" else None, missing, now, now))
        for k, (name, ark, year, created, art, missing) in ALBUMS.items():
            db.execute("INSERT INTO album(id, album_key, group_key, name, order_key, album_artist, album_artist_id, "
                       "album_artist_order_key, min_year, max_year, release_date, genre, song_count, duration, "
                       "art_sha1, created, updated, missing) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                       (alid(k), "fixture|" + k, k, name, OK(name), ARTISTS[ark][0], aid(ark),
                        OK(ARTISTS[ark][0]), year, year, f"{year}-09-26" if year else "",
                        "Rock" if k == "abbey" else "", 0, 0.0, ART_SHA if art else None, created, now, missing))
            db.execute("INSERT INTO album_artist(album_id, artist_id, position) VALUES (?, ?, 0)",
                       (alid(k), aid(ark)))
        genre_ids = {}
        for i, (k, title, al, ar, disc, trk, path, suffix, size, rg, rgc, missing, genre) in enumerate(TRACKS):
            t = scanner.track_id_for(1, path)
            TRACK_IDS[k] = t
            full = os.path.join(lib_dir, path)
            os.makedirs(os.path.dirname(full), exist_ok=True)
            if not missing:
                with open(full, "wb") as f:
                    f.write(file_bytes(size))
                os.utime(full, ns=(1_700_000_000_000_000_000, 1_700_000_000_000_000_000))
            db.execute(
                "INSERT INTO track(id, folder_id, path, size, mtime_ns, birth, updated, missing, suffix, content_type, "
                "codec, duration, bit_rate, sample_rate, channels, title, title_order_key, album_id, group_key, "
                "album_name, artist_display, artist_id, album_artist_display, track_no, disc_no, year, "
                "rg_track_gain, rg_track_peak, rg_album_gain, rg_album_peak, art_sha1, has_embedded_art, search_text) "
                "VALUES (?,1,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (t, path, size, 1_700_000_000_000_000_000, now + i, now, missing, suffix,
                 scanner.CONTENT_TYPES[suffix], suffix, 200.0 + i, 320, 44100, 2, title, OK(title), alid(al), al,
                 ALBUMS[al][0], ARTISTS[ar][0], aid(ar), ARTISTS[ar][0], trk, disc, ALBUMS[al][2],
                 rg[0] if rg else None, rg[1] if rg else None, rg[0] - 0.5 if rg else None, rg[1] if rg else None,
                 ART_SHA if k == "t_ct" else None, int(k == "t_ct"),
                 scanner.search_tokens(title, ALBUMS[al][0], ARTISTS[ar][0], ARTISTS[ar][0])))
            for role in ("artist", "albumartist"):
                db.execute("INSERT INTO track_artist(track_id, artist_id, role, position) VALUES (?, ?, ?, 0)",
                           (t, aid(ar), role))
            if rgc:
                db.execute("INSERT INTO track_analysis(track_id, rg_track_gain_c, rg_track_peak_c, "
                           "rg_album_gain_c, rg_album_peak_c, loudness_at) VALUES (?, ?, ?, ?, ?, ?)",
                           (t, rgc[0], rgc[1], rgc[0] - 1, rgc[1], now))
            if genre:
                if genre not in genre_ids:
                    genre_ids[genre] = db.execute("INSERT INTO genre(name) VALUES (?)", (genre,)).lastrowid
                db.execute("INSERT INTO track_genre(track_id, genre_id, position) VALUES (?, ?, 0)",
                           (t, genre_ids[genre]))
        db.execute("INSERT INTO track_artist(track_id, artist_id, role, position) VALUES (?, ?, 'composer', 0)",
                   (TRACK_IDS["t_some"], aid("composer")))
        db.execute("UPDATE album SET song_count = (SELECT count(*) FROM track t WHERE t.album_id = album.id "
                   "AND t.missing = 0), duration = (SELECT coalesce(sum(duration), 0) FROM track t "
                   "WHERE t.album_id = album.id AND t.missing = 0)")
        # a star on a track that is now missing: kept, but never returned
        db.execute("INSERT INTO annotation(user_id, item_type, item_id, starred_at) VALUES (?, 'track', ?, ?)",
                   (uid, TRACK_IDS["t_gone"], now))
        # playlists: one of dad's with a missing entry, one private of kid's, one public of kid's
        for pid, owner, name, public in (("pl_dad", uid, "Road Trip", 0), ("pl_kid", kid, "Secret", 0),
                                         ("pl_pub", kid, "Shared", 1)):
            db.execute("INSERT INTO playlist(id, owner_id, name, public, created, changed) VALUES (?,?,?,?,?,?)",
                       (pid, owner, name, public, now, now))
        for i, k in enumerate(("t_help", "t_gone", "t_ct", "t_help")):
            db.execute("INSERT INTO playlist_entry(playlist_id, position, track_id) VALUES ('pl_dad', ?, ?)",
                       (i, TRACK_IDS[k]))
        db.execute("INSERT INTO meta(k, v) VALUES ('library_last_modified_ms', '1700000000000') "
                   "ON CONFLICT(k) DO UPDATE SET v = excluded.v")
    return uid
