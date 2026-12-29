"""Pure-Python AES-256-GCM (stdlib only) — MIGRATION ONLY: reads Navidrome's passwords.

Since schema v6 Neon-Core stores passwords as one-way scrypt hashes (SPEC §6.4) and
this module is NOT on its storage or verification path; neon_core.py does not import
it at module level. It is used only to READ legacy ciphertexts once:
  * migrate_navidrome.py: decrypt Navidrome's user.password (NAVIDROME_DEFAULT_KEY or
    ND_PASSWORDENCRYPTIONKEY) so the plaintext can be hashed into neon-core.db;
  * neon_core.migrate_password_hashes(): open pre-v6 Neon-Core password_enc values
    (NEON_CORE_PASSWORD_KEY / password.key) so they can be hashed and NULLed.

Why vendored: the Python standard library has no AES, and the Neon-Core image is
stdlib-only by design (no pip installs). Tens of bytes per call; pure Python handles
that in well under a millisecond. It is NOT meant for bulk data.

Compatible with Go's crypto/cipher GCM as used by Navidrome (utils/encrypt.go):
12-byte nonce, 16-byte tag, no associated data, stored = base64_std(nonce || ct || tag).

Checked against NIST GCM test vectors (see _selftest) and, in the migration
dry-run, by re-sealing Navidrome's own ciphertexts byte-for-byte.
"""
import base64
import hashlib
import hmac
import os

_SBOX = bytes.fromhex(
    "637c777bf26b6fc53001672bfed7ab76ca82c97dfa5947f0add4a2af9ca472c0"
    "b7fd9326363ff7cc34a5e5f171d8311504c723c31896059a071280e2eb27b275"
    "09832c1a1b6e5aa0523bd6b329e32f8453d100ed20fcb15b6acbbe394a4c58cf"
    "d0efaafb434d338545f9027f503c9fa851a3408f929d38f5bcb6da2110fff3d2"
    "cd0c13ec5f974417c4a77e3d645d197360814fdc222a908846eeb814de5e0bdb"
    "e0323a0a4906245cc2d3ac629195e479e7c8376d8dd54ea96c56f4ea657aae08"
    "ba78252e1ca6b4c6e8dd741f4bbd8b8a703eb5664803f60e613557b986c11d9e"
    "e1f8981169d98e949b1e87e9ce5528df8ca1890dbfe6426841992d0fb054bb16")
_RCON = (0x01, 0x02, 0x04, 0x08, 0x10, 0x20, 0x40, 0x80, 0x1B, 0x36)


def _xtime(a):
    a <<= 1
    return (a ^ 0x11B) & 0xFF if a & 0x100 else a


def _expand_key(key):
    if len(key) != 32:
        raise ValueError("AES-256 needs a 32-byte key")
    w = [list(key[i:i + 4]) for i in range(0, 32, 4)]
    for i in range(8, 60):
        t = list(w[i - 1])
        if i % 8 == 0:
            t = t[1:] + t[:1]
            t = [_SBOX[b] for b in t]
            t[0] ^= _RCON[i // 8 - 1]
        elif i % 8 == 4:
            t = [_SBOX[b] for b in t]
        w.append([a ^ b for a, b in zip(w[i - 8], t)])
    return [sum(w[r * 4:r * 4 + 4], []) for r in range(15)]


def _encrypt_block(rk, block):
    s = [b ^ k for b, k in zip(block, rk[0])]
    for rnd in range(1, 15):
        s = [_SBOX[b] for b in s]
        # ShiftRows (state is column-major: index = col*4 + row)
        s = [s[(c * 4 + r + 4 * r) % 16] for c in range(4) for r in range(4)]
        if rnd != 14:
            out = []
            for c in range(4):
                a = s[c * 4:c * 4 + 4]
                x = a[0] ^ a[1] ^ a[2] ^ a[3]
                out += [a[i] ^ x ^ _xtime(a[i] ^ a[(i + 1) % 4]) for i in range(4)]
            s = out
        s = [b ^ k for b, k in zip(s, rk[rnd])]
    return bytes(s)


_R = 0xE1 << 120


def _gf_mul(x, y):
    z = 0
    for i in range(127, -1, -1):
        if (y >> i) & 1:
            z ^= x
        x = (x >> 1) ^ _R if x & 1 else x >> 1
    return z


def _ghash(h, data):
    y = 0
    for i in range(0, len(data), 16):
        blk = data[i:i + 16].ljust(16, b"\0")
        y = _gf_mul(y ^ int.from_bytes(blk, "big"), h)
    return y


def _ctr(rk, j0, data):
    out = bytearray()
    ctr = int.from_bytes(j0, "big")
    for i in range(0, len(data), 16):
        ctr = (ctr & ~0xFFFFFFFF) | ((ctr + 1) & 0xFFFFFFFF)
        ks = _encrypt_block(rk, ctr.to_bytes(16, "big"))
        out += bytes(a ^ b for a, b in zip(data[i:i + 16], ks))
    return bytes(out)


def _tag(rk, h, j0, ct, aad=b""):
    def pad(b):
        return b + b"\0" * (-len(b) % 16)
    s = _ghash(h, pad(aad) + pad(ct) + (len(aad) * 8).to_bytes(8, "big")
               + (len(ct) * 8).to_bytes(8, "big"))
    return bytes(a ^ b for a, b in zip(s.to_bytes(16, "big"), _encrypt_block(rk, j0)))


def seal(key, nonce, plaintext, aad=b""):
    """AES-256-GCM encrypt → ciphertext || 16-byte tag."""
    if len(nonce) != 12:
        raise ValueError("nonce must be 12 bytes")
    rk = _expand_key(key)
    h = int.from_bytes(_encrypt_block(rk, b"\0" * 16), "big")
    j0 = nonce + b"\0\0\0\1"
    ct = _ctr(rk, j0, plaintext)
    return ct + _tag(rk, h, j0, ct, aad)


def open_(key, nonce, sealed, aad=b""):
    """AES-256-GCM decrypt; raises ValueError when the tag does not verify."""
    if len(nonce) != 12 or len(sealed) < 16:
        raise ValueError("malformed input")
    rk = _expand_key(key)
    h = int.from_bytes(_encrypt_block(rk, b"\0" * 16), "big")
    j0 = nonce + b"\0\0\0\1"
    ct, tag = sealed[:-16], sealed[-16:]
    if not hmac.compare_digest(_tag(rk, h, j0, ct, aad), tag):
        raise ValueError("authentication tag mismatch (wrong key or corrupted value)")
    return _ctr(rk, j0, ct)


# --- the Navidrome-compatible password envelope ------------------------------
NAVIDROME_DEFAULT_KEY = "just for obfuscation"   # consts.DefaultEncryptionKey


def derive_key(passphrase):
    """Navidrome keyTo32Bytes: SHA-256 of the configured key string."""
    return hashlib.sha256(passphrase.encode("utf-8")).digest()


def encrypt_password(key32, plaintext, nonce=None):
    nonce = nonce if nonce is not None else os.urandom(12)
    return base64.b64encode(nonce + seal(key32, nonce, plaintext.encode("utf-8"))).decode("ascii")


def decrypt_password(key32, stored):
    raw = base64.b64decode(stored, validate=True)
    return open_(key32, raw[:12], raw[12:]).decode("utf-8")


def _selftest():
    # NIST SP 800-38D / McGrew-Viega GCM spec, Test Case 14 and 16 (AES-256).
    k = bytes(32)
    assert seal(k, bytes(12), bytes(16)).hex() == (
        "cea7403d4d606b6e074ec5d3baf39d18" "d0d1c8a799996bf0265b98b5d48ab919")
    k = bytes.fromhex("feffe9928665731c6d6a8f9467308308feffe9928665731c6d6a8f9467308308")
    iv = bytes.fromhex("cafebabefacedbaddecaf888")
    pt = bytes.fromhex(
        "d9313225f88406e5a55909c5aff5269a86a7a9531534f7da2e4c303d8a318a72"
        "1c3c0c95956809532fcf0e2449a6b525b16aedf5aa0de657ba637b39")
    aad = bytes.fromhex("feedfacedeadbeeffeedfacedeadbeefabaddad2")
    out = seal(k, iv, pt, aad)
    assert out[-16:].hex() == "76fc6ece0f4e1768cddf8853bb2d551b", out[-16:].hex()
    assert open_(k, iv, out, aad) == pt
    return True


if __name__ == "__main__":
    print("selftest", _selftest())
