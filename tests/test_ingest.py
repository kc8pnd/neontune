"""ingest.py: the stdlib tag reader (synthetic byte strings), naming, the settle logic, the
verdict branching against a fake gate, an unreachable gate, and one end-to-end run against a
real fp-gate HTTP handler (fp_lib.analyze stubbed: no ffmpeg / chromaprint).

    python3 -m unittest discover -s tests -v        (from the repo root)
"""
import base64
import json
import logging
import os
import shutil
import socket
import struct
import sys
import tempfile
import threading
import unittest
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

import fp_gate  # noqa: E402
import fp_lib  # noqa: E402
import ingest  # noqa: E402

logging.getLogger("neon-core.ingest").addHandler(logging.NullHandler())
logging.getLogger("neon-core.ingest").propagate = False

AUDIO = b"\xff\xfb\x90\x64" + b"\x00" * 2000    # stands in for MPEG frames; never decoded here


# ── synthetic tag builders ────────────────────────────────────────────────────
def syncsafe(n):
    return bytes([(n >> 21) & 0x7F, (n >> 14) & 0x7F, (n >> 7) & 0x7F, n & 0x7F])


def id3_frame(fid, payload, version=3, syncsafe_sizes=None):
    if version == 2:
        return fid.encode() + len(payload).to_bytes(3, "big") + payload
    ss = (version == 4) if syncsafe_sizes is None else syncsafe_sizes
    size = syncsafe(len(payload)) if ss else struct.pack(">I", len(payload))
    return fid.encode() + size + b"\x00\x00" + payload


def text(s, enc=3):
    if enc == 0:
        return b"\x00" + s.encode("latin-1")
    if enc == 1:
        return b"\x01" + s.encode("utf-16")          # with BOM
    return b"\x03" + s.encode("utf-8")


def apic(nbytes):
    # a JPEG-ish blob full of 0xFF and ASCII that could look like frame IDs if misparsed
    img = (b"\xff\xd8\xff\xe0" + b"TIT2TPE1\xff\x00" * (nbytes // 10))[:nbytes]
    return b"\x00image/jpeg\x00\x03cover\x00" + img


def id3v2(frames, version=3, flags=0, padding=256):
    body = b"".join(frames) + b"\x00" * padding
    return b"ID3" + bytes([version, 0, flags]) + syncsafe(len(body)) + body


def id3v1(title, artist):
    return (b"TAG" + title.encode("latin-1").ljust(30, b"\x00") + artist.encode("latin-1").ljust(30, b"\x00")
            + b"\x00" * 30 + b"2020" + b"\x00" * 30 + b"\x00")


def vorbis_comment(pairs, vendor=b"synthetic"):
    out = struct.pack("<I", len(vendor)) + vendor + struct.pack("<I", len(pairs))
    for k, v in pairs:
        item = k.encode() + b"=" + (v if isinstance(v, bytes) else v.encode("utf-8"))
        out += struct.pack("<I", len(item)) + item
    return out


def flac(pairs, picture_bytes=0, leading_id3=b""):
    def block(t, data, last=False):
        return bytes([(0x80 if last else 0) | t]) + len(data).to_bytes(3, "big") + data
    blocks = block(0, b"\x00" * 34)
    if picture_bytes:
        blocks += block(6, b"\x00\x00\x00\x03" + b"\xff" * picture_bytes)
    blocks += block(1, b"\x00" * 1000)                       # PADDING
    blocks += block(4, vorbis_comment(pairs), last=True)
    return leading_id3 + b"fLaC" + blocks + AUDIO


def ogg_pages(packets, serial=b"\x01\x02\x03\x04"):
    """Lace packets into pages (max 255 segments each, so a big packet spans several)."""
    out, seq = b"", 0
    segs, data = [], b""

    def flush(cont):
        nonlocal out, seq, segs, data
        out += (b"OggS\x00" + bytes([1 if cont else 0]) + b"\x00" * 8 + serial + struct.pack("<I", seq)
                + b"\x00" * 4 + bytes([len(segs)]) + bytes(segs) + data)
        seq += 1
        segs, data = [], b""

    cont = False
    for pk in packets:
        lac = [255] * (len(pk) // 255) + [len(pk) % 255]
        p = 0
        for s in lac:
            if len(segs) == 255:
                flush(cont)
                cont = True
            segs.append(s)
            data += pk[p:p + s]
            p += s
        flush(cont)
        cont = False
    return out


def mp4(items, covr_bytes=0, mdat_bytes=50000):
    def atom(t, data):
        return struct.pack(">I", 8 + len(data)) + t + data

    def item(t, s):
        return atom(t, atom(b"data", b"\x00\x00\x00\x01" + b"\x00" * 4 + s.encode("utf-8")))
    ilst = b""
    if covr_bytes:
        ilst += atom(b"covr", atom(b"data", b"\x00\x00\x00\x0d" + b"\x00" * 4 + b"\xff" * covr_bytes))
    for t, s in items:
        ilst += item(t, s)
    meta = atom(b"meta", b"\x00\x00\x00\x00" + atom(b"hdlr", b"\x00" * 25) + atom(b"ilst", ilst))
    moov = atom(b"moov", atom(b"mvhd", b"\x00" * 100) + atom(b"udta", meta))
    return atom(b"ftyp", b"M4A \x00\x00\x00\x00") + atom(b"mdat", b"\x00" * mdat_bytes) + moov


def wav(info=None, id3=None):
    def chunk(cid, data):
        return cid + struct.pack("<I", len(data)) + data + (b"\x00" if len(data) & 1 else b"")
    body = chunk(b"fmt ", b"\x01\x00\x01\x00\x44\xac\x00\x00\x88\x58\x01\x00\x02\x00\x10\x00")
    body += chunk(b"data", b"\x00" * 30001)
    if info:
        sub = b"".join(chunk(k, v.encode() + b"\x00") for k, v in info)
        body += chunk(b"LIST", b"INFO" + sub)
    if id3:
        body += chunk(b"id3 ", id3)
    return b"RIFF" + struct.pack("<I", 4 + len(body)) + b"WAVE" + body


class TagBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ingest-tags-")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def write(self, name, data):
        p = os.path.join(self.tmp, name)
        with open(p, "wb") as f:
            f.write(data)
        return p


class TestId3(TagBase):
    def test_large_apic_before_text_frames(self):
        """The bug that stranded two real files: a cover pushed TIT2/TPE1 past a 4 KB window."""
        tag = id3v2([id3_frame("APIC", apic(300_000)), id3_frame("TIT2", text("Song Title")),
                     id3_frame("TPE1", text("The Artist"))])
        p = self.write("whatever.mp3", tag + AUDIO)
        self.assertEqual(ingest.read_tags(p), ("The Artist", "Song Title", "tags"))
        # and the old behaviour really failed on this file: nothing in the first 4096 bytes
        self.assertEqual(ingest.parse_id3v2(tag[:4096]), {})

    def test_v24_syncsafe_utf8_with_big_apic(self):
        tag = id3v2([id3_frame("APIC", apic(200_000), 4), id3_frame("TPE1", text("Björk"), 4),
                     id3_frame("TIT2", text("Jóga"), 4)], version=4)
        p = self.write("x.mp3", tag + AUDIO)
        self.assertEqual(ingest.read_tags(p)[:2], ("Björk", "Jóga"))

    def test_v24_with_plain_frame_sizes(self):
        """iTunes-style bug: a v2.4 tag whose frame sizes are plain 32-bit, not syncsafe."""
        tag = id3v2([id3_frame("APIC", apic(5000), 4, syncsafe_sizes=False),
                     id3_frame("TIT2", text("T"), 4, syncsafe_sizes=False),
                     id3_frame("TPE1", text("A"), 4, syncsafe_sizes=False)], version=4)
        self.assertEqual(ingest.parse_id3v2(tag), {"title": "T", "artist": "A"})

    def test_v22(self):
        tag = id3v2([id3_frame("PIC", b"\x00JPG\x03\x00" + b"\xff" * 9000, 2),
                     id3_frame("TT2", text("Old", 0), 2), id3_frame("TP1", text("Format", 0), 2)],
                    version=2)
        self.assertEqual(ingest.parse_id3v2(tag), {"title": "Old", "artist": "Format"})

    def test_utf16_bom_and_multivalue(self):
        tag = id3v2([id3_frame("TIT2", text("Título", 1)),
                     id3_frame("TPE1", b"\x03First\x00Second", 4)], version=4)
        self.assertEqual(ingest.parse_id3v2(tag), {"title": "Título", "artist": "First"})

    def test_v23_whole_tag_unsynchronisation(self):
        frames = id3_frame("TIT2", text("Uns")) + id3_frame("TPE1", text("Ync"))
        body = frames.replace(b"\xff", b"\xff\x00") + b"\x00" * 10
        tag = b"ID3\x03\x00\x80" + syncsafe(len(body)) + body
        self.assertEqual(ingest.parse_id3v2(tag), {"title": "Uns", "artist": "Ync"})

    def test_extended_header_v23(self):
        ext = struct.pack(">I", 6) + b"\x00" * 6
        frames = ext + id3_frame("TIT2", text("E")) + id3_frame("TPE1", text("H"))
        tag = b"ID3\x03\x00\x40" + syncsafe(len(frames)) + frames
        self.assertEqual(ingest.parse_id3v2(tag), {"title": "E", "artist": "H"})

    def test_album_artist_when_no_artist(self):
        tag = id3v2([id3_frame("TIT2", text("T")), id3_frame("TPE2", text("Band"))])
        self.assertEqual(ingest.read_tags(self.write("q.mp3", tag + AUDIO))[:2], ("Band", "T"))

    def test_id3v1_only(self):
        p = self.write("q.mp3", AUDIO + id3v1("V1 Title", "V1 Artist"))
        self.assertEqual(ingest.read_tags(p), ("V1 Artist", "V1 Title", "tags"))

    def test_id3v2_without_text_falls_back_to_id3v1(self):
        tag = id3v2([id3_frame("APIC", apic(10_000))])
        p = self.write("q.mp3", tag + AUDIO + id3v1("From V1", "Someone"))
        self.assertEqual(ingest.read_tags(p)[:2], ("Someone", "From V1"))

    def test_truncated_tag_does_not_raise(self):
        tag = id3v2([id3_frame("APIC", apic(50_000)), id3_frame("TIT2", text("T"))])
        p = self.write("Art - Name.mp3", tag[:20_000])
        self.assertEqual(ingest.read_tags(p), ("Art", "Name", "filename"))


class TestOtherFormats(TagBase):
    def test_flac_picture_before_comment(self):
        p = self.write("f.flac", flac([("ARTIST", "Flac Artist"), ("title", "Flac Title")],
                                      picture_bytes=500_000))
        self.assertEqual(ingest.read_tags(p), ("Flac Artist", "Flac Title", "tags"))

    def test_flac_with_leading_id3(self):
        lead = id3v2([id3_frame("TXXX", b"\x00x\x00y")])
        p = self.write("f.flac", flac([("ARTIST", "A"), ("TITLE", "T")], leading_id3=lead))
        self.assertEqual(ingest.read_tags(p)[:2], ("A", "T"))

    def test_ogg_vorbis_comment_spanning_pages(self):
        big = base64.b64encode(b"\xff" * 120_000)           # METADATA_BLOCK_PICTURE first
        comment = b"\x03vorbis" + vorbis_comment([("METADATA_BLOCK_PICTURE", big),
                                                  ("TITLE", "Ogg T"), ("ARTIST", "Ogg A")]) + b"\x01"
        data = ogg_pages([b"\x01vorbis" + b"\x00" * 23, comment, b"\x05vorbis" + b"\x00" * 100])
        p = self.write("o.ogg", data + AUDIO)
        self.assertEqual(ingest.read_tags(p), ("Ogg A", "Ogg T", "tags"))

    def test_opus(self):
        data = ogg_pages([b"OpusHead" + b"\x01\x02" + b"\x00" * 9,
                          b"OpusTags" + vorbis_comment([("artist", "Op A"), ("title", "Op T")])])
        self.assertEqual(ingest.read_tags(self.write("o.opus", data))[:2], ("Op A", "Op T"))

    def test_mp4_covr_before_name_and_moov_after_mdat(self):
        p = self.write("m.m4a", mp4([(b"\xa9nam", "Mp4 T"), (b"\xa9ART", "Mp4 A")], covr_bytes=400_000))
        self.assertEqual(ingest.read_tags(p), ("Mp4 A", "Mp4 T", "tags"))

    def test_mp4_album_artist(self):
        p = self.write("m.m4a", mp4([(b"\xa9nam", "T"), (b"aART", "AA")]))
        self.assertEqual(ingest.read_tags(p)[:2], ("AA", "T"))

    def test_wav_info(self):
        p = self.write("w.wav", wav(info=[(b"IART", "Wav A"), (b"INAM", "Wav T")]))
        self.assertEqual(ingest.read_tags(p)[:2], ("Wav A", "Wav T"))

    def test_wav_id3_chunk(self):
        tag = id3v2([id3_frame("APIC", apic(20_000)), id3_frame("TIT2", text("WT")),
                     id3_frame("TPE1", text("WA"))])
        self.assertEqual(ingest.read_tags(self.write("w.wav", wav(id3=tag)))[:2], ("WA", "WT"))


class TestFallback(TagBase):
    def test_no_tags_uses_filename(self):
        p = self.write("Some Artist - Some Title.mp3", AUDIO)
        self.assertEqual(ingest.read_tags(p), ("Some Artist", "Some Title", "filename"))

    def test_partial_tags_completed_by_filename(self):
        tag = id3v2([id3_frame("TIT2", text("Tagged Title"))])
        p = self.write("Name Artist - Name Title.mp3", tag + AUDIO)
        self.assertEqual(ingest.read_tags(p), ("Name Artist", "Tagged Title", "tags+filename"))

    def test_no_tags_no_usable_name(self):
        p = self.write("track01.mp3", AUDIO)
        self.assertEqual(ingest.read_tags(p), ("", "", None))

    def test_parse_filename_variants(self):
        cases = {"A - B.mp3": ("A", "B"), "01 - A - B.flac": ("A", "B"), "01. A - B.mp3": ("A", "B"),
                 "A - B - C (Remix).mp3": ("A", "B - C (Remix)"), "Artist_-_Title.mp3": ("Artist", "Title"),
                 "10cc - Rubber Bullets.mp3": ("10cc", "Rubber Bullets"), "Title.mp3": ("", ""),
                 " - B.mp3": ("", ""), "A - .mp3": ("", "")}
        for name, want in cases.items():
            self.assertEqual(ingest.parse_filename(name), want, name)


class TestNaming(TagBase):
    def test_sanitise(self):
        self.assertEqual(ingest.safe_name("AC/DC", "Back\\In\x00 Black\n", ".MP3"),
                         "AC-DC - Back-In Black.mp3")
        self.assertEqual(ingest.safe_name("..hidden", "x\u200b\u2028y", ".flac"), "hidden - x y.flac")
        long = ingest.safe_name("é" * 300, "t", ".mp3")
        self.assertLessEqual(len(long.encode()), ingest.NAME_MAX_BYTES + 4)
        self.assertNotIn("/", long)

    def test_collisions_never_overwrite(self):
        self.write("A - B.mp3", b"1")
        self.write("A - B (2).mp3", b"2")
        self.assertEqual(os.path.basename(ingest.free_path(self.tmp, "A - B.mp3")), "A - B (3).mp3")

    def test_move_file_no_clobber(self):
        a, b = self.write("a.mp3", b"new"), self.write("b.mp3", b"old")
        with self.assertRaises(FileExistsError):
            fp_lib.move_file(a, b, overwrite=False)
        with open(b, "rb") as f:
            self.assertEqual(f.read(), b"old")
        self.assertTrue(os.path.exists(a))
        fp_lib.move_file(a, os.path.join(self.tmp, "c.mp3"), overwrite=False)
        self.assertFalse(os.path.exists(a))


# ── the pass ──────────────────────────────────────────────────────────────────
PEAKS_B64 = base64.b64encode(bytes(range(100)) * 10).decode()


class FakeGate:
    def __init__(self, test):
        self.t = test
        self.verdict, self.best = "ALLOW", None
        self.down = False          # GateUnavailable from analyze
        self.index_down = False
        self.refuse = False        # 422
        self.calls = []

    def problem(self):
        return None

    def analyze(self, path):
        self.calls.append(("analyze", path))
        if self.down:
            raise ingest.GateUnavailable("URLError: connection refused")
        if self.refuse:
            raise ingest.GateRefused("HTTP 422: undecodable")
        return {"peaks": PEAKS_B64, "fingerprint": "AQAAAA==", "duration": 200.0,
                "bestMatch": self.best, "verdict": self.verdict}

    def index(self, body):
        # Wave before Library: when the gate indexes, the file is NOT in the library yet
        self.calls.append(("index", body["path"]))
        self.t.assertFalse(os.path.exists(body["path"]), "indexed after the move")
        self.t.index_bodies.append(body)
        if self.index_down:
            raise ingest.GateUnavailable("HTTP 503")
        return {"status": "ok"}


class FakeScanner:
    def __init__(self):
        self.requests = []

    def request(self, full=False, reason=""):
        self.requests.append((full, reason))


class IngestBase(unittest.TestCase):
    SETTLE = 120

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ingest-")
        self.lib = os.path.join(self.tmp, "music")
        self.inc = os.path.join(self.tmp, "incoming")
        self.q = os.path.join(self.inc, ".quarantine")
        os.makedirs(self.lib)
        os.makedirs(self.inc)
        self.state = os.path.join(self.tmp, "ingest-state.json")
        self.now = 1_000_000.0
        self.gate = FakeGate(self)
        self.scanner = FakeScanner()
        self.index_bodies = []
        self.cfg = {"ingest.enabled": True, "ingest.path": self.inc, "ingest.settle_seconds": self.SETTLE,
                    "ingest.quarantine_path": self.q, "ingest.poll_seconds": 30,
                    "ingest.destination": self.lib, "library.paths": [self.lib]}
        self.ing = self.make()

    def make(self, gate=None):
        return ingest.Ingester(self.state, self.scanner, lambda: dict(self.cfg),
                               gate or self.gate, clock=lambda: self.now)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def arrive(self, rel, data=None, age=10_000):
        p = os.path.join(self.inc, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "wb") as f:
            f.write(data if data is not None else
                    id3v2([id3_frame("APIC", apic(30_000)), id3_frame("TIT2", text("Title")),
                           id3_frame("TPE1", text("Artist"))]) + AUDIO)
        os.utime(p, (self.now - age, self.now - age))
        return p

    def settle(self):
        """First sighting, then a poll settle_seconds later."""
        r1 = self.ing.tick()
        self.now += self.SETTLE
        return r1, self.ing.tick()

    def lib_files(self):
        return sorted(os.listdir(self.lib))

    def q_files(self):
        return sorted(os.listdir(self.q)) if os.path.isdir(self.q) else []


class TestSettle(IngestBase):
    def test_not_touched_until_settled(self):
        p = self.arrive("user/album/01 - x.mp3")
        r1 = self.ing.tick()
        self.assertEqual(self.gate.calls, [])
        self.assertTrue(os.path.exists(p))
        self.now += self.SETTLE - 1
        self.ing.tick()
        self.assertEqual(self.gate.calls, [])
        self.now += 1
        self.ing.tick()
        self.assertEqual(self.lib_files(), ["Artist - Title.mp3"])
        self.assertEqual(r1["ingested"], 0)

    def test_growing_file_resets_the_clock(self):
        p = self.arrive("a.mp3")
        self.ing.tick()
        self.now += self.SETTLE
        with open(p, "ab") as f:                       # still being written
            f.write(b"more")
        os.utime(p, (self.now - 10_000, self.now - 10_000))
        self.ing.tick()
        self.assertEqual(self.gate.calls, [])
        self.now += self.SETTLE
        self.ing.tick()
        self.assertEqual(self.lib_files(), ["Artist - Title.mp3"])

    def test_recent_mtime_is_not_settled(self):
        self.arrive("a.mp3", age=0)
        self.ing.tick()
        self.now += 60
        self.ing.tick()
        self.assertEqual(self.gate.calls, [])

    def test_restart_keeps_the_settle_clock(self):
        self.arrive("a.mp3")
        self.ing.tick()
        self.now += self.SETTLE
        restarted = self.make()                        # a new process reading ingest-state.json
        restarted.tick()
        self.assertEqual(self.lib_files(), ["Artist - Title.mp3"])

    def test_partials_and_dotfiles_and_other_types_ignored(self):
        for rel in ("x.mp3.part", ".hidden.mp3", "cover.jpg", "notes.nfo", "y.incomplete"):
            self.arrive(rel)
        self.settle()
        self.assertEqual(self.gate.calls, [])


class TestVerdicts(IngestBase):
    def test_allow_indexes_first_then_moves_then_scans(self):
        p = self.arrive("user/album/a.mp3")
        _, r = self.settle()
        self.assertEqual(r["ingested"], 1)
        dest = os.path.join(self.lib, "Artist - Title.mp3")
        self.assertEqual([c[0] for c in self.gate.calls], ["analyze", "index"])
        self.assertEqual(self.gate.calls[1][1], dest)
        b = self.index_bodies[0]
        self.assertEqual((b["artist"], b["title"], b["peaks"], b["fingerprint"]),
                         ("Artist", "Title", PEAKS_B64, "AQAAAA=="))
        self.assertTrue(os.path.exists(dest))
        self.assertFalse(os.path.exists(p))
        self.assertAlmostEqual(os.stat(dest).st_mtime, b["mtime"])  # the row's mtime is the file's
        self.assertEqual(self.scanner.requests, [(False, "ingest")])
        self.assertEqual(self.ing.snapshot()["ingested"], 1)

    def test_duplicate_and_related_go_to_quarantine(self):
        for verdict in ("DUPLICATE", "RELATED"):
            self.gate.verdict = verdict
            self.gate.best = {"path": os.path.join(self.lib, "Old.mp3"), "score": 0.9, "title": "Old"}
            self.arrive("u/%s.mp3" % verdict)
            self.settle()
        self.assertEqual(self.lib_files(), [])
        self.assertNotIn("index", [c[0] for c in self.gate.calls])
        names = self.q_files()
        self.assertEqual(names, ["u__DUPLICATE.mp3", "u__DUPLICATE.mp3.reason.json",
                                 "u__RELATED.mp3", "u__RELATED.mp3.reason.json"])
        with open(os.path.join(self.q, "u__RELATED.mp3.reason.json")) as f:
            side = json.load(f)
        self.assertEqual((side["reason"], side["score"], side["matched"]["path"]),
                         ("related", 0.9, os.path.join(self.lib, "Old.mp3")))
        self.assertEqual(self.scanner.requests, [])
        self.assertEqual(self.ing.snapshot()["quarantined"], 2)

    def test_gate_unreachable_leaves_the_file_untouched(self):
        p = self.arrive("u/a.mp3")
        with open(p, "rb") as f:
            before = f.read()
        st = os.stat(p)
        self.gate.down = True
        _, r = self.settle()
        self.now += 3600
        self.ing.tick()                               # and again: still untouched
        self.assertEqual(r["waiting"], 1)
        with open(p, "rb") as f:
            self.assertEqual(f.read(), before)
        self.assertEqual((os.stat(p).st_size, os.stat(p).st_mtime), (st.st_size, st.st_mtime))
        self.assertEqual(self.lib_files(), [])
        self.assertEqual(self.q_files(), [])
        self.assertEqual(self.index_bodies, [])
        self.assertEqual(self.scanner.requests, [])
        snap = self.ing.snapshot()
        self.assertEqual((snap["ingested"], snap["quarantined"], snap["errored"], snap["waiting"]),
                         (0, 0, 0, 1))
        # the gate comes back: imported on the next poll, nothing lost
        self.gate.down = False
        self.now += 30
        self.ing.tick()
        self.assertEqual(self.lib_files(), ["Artist - Title.mp3"])

    def test_real_client_against_a_closed_port(self):
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        gate = ingest.GateClient("http://127.0.0.1:%d" % port, "x" * 32, analyze_timeout=2)
        self.ing = self.make(gate)
        p = self.arrive("a.mp3")
        _, r = self.settle()
        self.assertEqual(r["waiting"], 1)
        self.assertTrue(os.path.exists(p))
        self.assertEqual(self.lib_files(), [])
        self.assertIn("unavailable", self.ing.snapshot()["gate"])

    def test_token_unset_moves_nothing(self):
        self.ing = self.make(ingest.GateClient("http://127.0.0.1:9", ""))
        p = self.arrive("a.mp3")
        _, r = self.settle()
        self.assertTrue(os.path.exists(p))
        self.assertEqual((r["waiting"], self.lib_files()), (1, []))
        self.assertEqual(self.ing.snapshot()["gate"], "NEON_INTERNAL_TOKEN is not set")

    def test_index_failure_does_not_move(self):
        self.gate.index_down = True
        p = self.arrive("a.mp3")
        self.settle()
        self.assertTrue(os.path.exists(p))
        self.assertEqual(self.lib_files(), [])

    def test_undecodable_is_quarantined_as_error(self):
        self.gate.refuse = True
        self.arrive("a.mp3")
        self.settle()
        self.assertEqual(self.q_files(), ["a.mp3", "a.mp3.reason.json"])
        self.assertEqual(self.ing.snapshot()["errored"], 1)

    def test_untagged_with_bad_name_is_quarantined_without_asking_the_gate(self):
        self.arrive("track01.mp3", data=AUDIO)
        with self.assertLogs("neon-core.ingest", "ERROR") as cm:
            self.settle()
        self.assertIn("NO TAGS", cm.output[0])
        self.assertEqual(self.gate.calls, [])
        self.assertEqual(self.q_files(), ["track01.mp3", "track01.mp3.reason.json"])

    def test_untagged_with_good_name_is_ingested(self):
        self.arrive("x/Name Artist - Name Title.flac", data=b"\x00" * 100)
        self.settle()
        self.assertEqual(self.lib_files(), ["Name Artist - Name Title.flac"])

    def test_collision_takes_a_free_name(self):
        with open(os.path.join(self.lib, "Artist - Title.mp3"), "wb") as f:
            f.write(b"existing")
        self.arrive("a.mp3")
        self.settle()
        self.assertEqual(self.lib_files(), ["Artist - Title (2).mp3", "Artist - Title.mp3"])
        with open(os.path.join(self.lib, "Artist - Title.mp3"), "rb") as f:
            self.assertEqual(f.read(), b"existing")

    def test_own_pending_row_is_not_a_duplicate(self):
        """An earlier attempt indexed the destination but never moved: that match is itself."""
        self.gate.verdict = "DUPLICATE"
        self.gate.best = {"path": os.path.join(self.lib, "Artist - Title.mp3"), "score": 1.0}
        self.arrive("a.mp3")
        self.settle()
        self.assertEqual(self.lib_files(), ["Artist - Title.mp3"])

    def test_empty_download_dirs_are_swept_after_settle(self):
        self.arrive("user/album/a.mp3")
        self.settle()
        self.assertTrue(os.path.isdir(os.path.join(self.inc, "user", "album")))
        self.now += self.SETTLE + 1
        os.utime(os.path.join(self.inc, "user", "album"), (self.now - 500, self.now - 500))
        os.utime(os.path.join(self.inc, "user"), (self.now - 500, self.now - 500))
        self.ing.tick()
        self.assertEqual(sorted(os.listdir(self.inc)), [".quarantine"] if os.path.isdir(self.q) else [])

    def test_disabled_and_misconfigured(self):
        self.arrive("a.mp3")
        self.cfg["ingest.enabled"] = False
        self.assertEqual(self.settle()[1]["skipped"], "disabled")
        self.cfg["ingest.enabled"] = True
        self.cfg["ingest.path"] = self.lib                       # arrivals == the library
        self.assertEqual(self.ing.tick()["skipped"], "misconfigured")
        self.cfg["ingest.path"] = self.inc
        self.cfg["ingest.destination"] = self.tmp                # outside library.paths
        self.assertEqual(self.ing.tick()["skipped"], "misconfigured")
        self.cfg["ingest.destination"] = self.lib
        self.cfg["ingest.quarantine_path"] = os.path.join(self.lib, "q")
        self.assertEqual(self.ing.tick()["skipped"], "misconfigured")
        self.assertEqual(self.gate.calls, [])


class TestEndToEnd(IngestBase):
    """The Core's real GateClient against a real fp-gate HTTP handler and sqlite index."""

    def setUp(self):
        super().setUp()
        self.db = os.path.join(self.tmp, "fingerprints.db")
        fp_lib.open_db(self.db).close()
        env = {"FP_LIBRARY": self.lib, "FP_DB": self.db, "FP_HTTP_PORT": "0",
               "FP_ANALYZE_ROOTS": self.inc, "NEON_INTERNAL_TOKEN": "s" * 32}
        self._env = {k: os.environ.get(k) for k in env}
        os.environ.update(env)
        cfg = fp_gate.Config()
        self._saved = (fp_lib.analyze, fp_gate.valid_user)
        fp_lib.analyze = lambda path, buckets=0: {"peaks": b"\x07" * 1000, "fingerprint": [9, 8, 7, 6],
                                                  "duration": 180.0}
        fp_gate.valid_user = lambda *a, **k: True
        handler = type("H", (fp_gate.QuarantineHandler,),
                       {"cfg": cfg, "crawler": None, "matcher": fp_gate.Matcher()})
        self.server = fp_gate.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = "http://127.0.0.1:%d" % self.server.server_address[1]
        self.ing = self.make(ingest.GateClient(self.url, "s" * 32))

    def tearDown(self):
        fp_lib.analyze, fp_gate.valid_user = self._saved
        self.server.shutdown()
        self.server.server_close()
        for k, v in self._env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        super().tearDown()

    def test_first_copy_in_with_waveform_second_copy_quarantined(self):
        self.arrive("u/one.mp3")
        self.settle()
        self.assertEqual(self.lib_files(), ["Artist - Title.mp3"])
        with urllib.request.urlopen(self.url + "/api/waveform?path=" +
                                    urllib.request.quote("Artist - Title.mp3"), timeout=10) as r:
            wf = json.loads(r.read())
        self.assertEqual(base64.b64decode(wf["peaks"]), b"\x07" * 1000)
        self.arrive("u/two.mp3")
        self.now += 1
        self.settle()
        self.assertEqual(self.lib_files(), ["Artist - Title.mp3"])
        self.assertEqual(self.q_files(), ["u__two.mp3", "u__two.mp3.reason.json"])
        with open(os.path.join(self.q, "u__two.mp3.reason.json")) as f:
            side = json.load(f)
        self.assertEqual((side["reason"], side["matched"]["path"]),
                         ("duplicate", os.path.join(self.lib, "Artist - Title.mp3")))

    def test_wrong_token_moves_nothing(self):
        self.ing = self.make(ingest.GateClient(self.url, "w" * 32))
        p = self.arrive("a.mp3")
        _, r = self.settle()
        self.assertEqual(r["waiting"], 1)
        self.assertTrue(os.path.exists(p))
        self.assertIn("403", self.ing.snapshot()["gate"])


class TestCoreWiring(unittest.TestCase):
    """neon_core: the ingest.* settings, the App's Ingester (settings from the DB, the scanner
    as its scan hook) and the ingest block in GET /api/processing."""

    def setUp(self):
        import neon_core
        self.nc = neon_core
        self.tmp = tempfile.mkdtemp(prefix="ingest-core-")
        self.lib = os.path.join(self.tmp, "library")
        self.data = os.path.join(self.tmp, "data")
        os.makedirs(self.lib)
        os.makedirs(self.data)
        self.app = neon_core.App(self.lib, self.data, 0)

    def tearDown(self):
        self.app.db.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_defaults(self):
        cfg = self.app._ingest_settings()
        self.assertEqual({k: cfg[k] for k in self.nc.INGEST_KEYS}, {
            "ingest.enabled": True, "ingest.path": "/incoming", "ingest.settle_seconds": 120,
            "ingest.quarantine_path": "/incoming/.quarantine", "ingest.poll_seconds": 30,
            "ingest.destination": self.lib})        # the library root, not a hardcoded /music
        self.assertEqual(cfg["library.paths"], [self.lib])

    def test_validation(self):
        v = self.nc.validate_setting
        self.assertEqual(v("ingest.settle_seconds", 300), 300)
        for k, bad in (("ingest.settle_seconds", 1), ("ingest.poll_seconds", "30"),
                       ("ingest.enabled", "yes"), ("ingest.path", "relative"),
                       ("ingest.destination", os.path.join(self.tmp, "nope"))):
            with self.assertRaises(ValueError, msg=k):
                v(k, bad)
        self.assertEqual(v("ingest.destination", self.lib + "/"), self.lib)

    def test_scan_goes_through_the_scanner_object_and_no_credential(self):
        self.assertIs(self.app.ingest.scanner, self.app.scanner)
        src = open(ingest.__file__, encoding="utf-8").read()
        for word in ("startScan", "/rest/", "password", "NEON_CORE_USER"):
            self.assertNotIn(word, src)

    def test_processing_has_ingest_status(self):
        doc = self.app.processing({}, None)
        ing = doc["ingest"]
        for k in ("ingested", "quarantined", "errored", "current", "waiting", "enabled", "gate"):
            self.assertIn(k, ing)
        self.assertEqual((ing["ingested"], ing["quarantined"], ing["errored"]), (0, 0, 0))


if __name__ == "__main__":
    unittest.main()
