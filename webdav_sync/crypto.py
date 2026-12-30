"""Optional end-to-end encryption for remote snapshots.

Pure standard library implementation of ChaCha20-Poly1305 (RFC 8439) with a key derived from
the passphrase through scrypt. Snapshot blob layout:

    magic 4 bytes  b"WDS1"
    salt  16 bytes random
    nonce 12 bytes random
    ciphertext + 16-byte Poly1305 tag
"""

import hashlib
import hmac
import os
import struct

MAGIC = b"WDS1"
SALT_LEN = 16
NONCE_LEN = 12
TAG_LEN = 16
MASK32 = 0xFFFFFFFF


class CryptoError(Exception):
    pass


def _qr(x, a, b, c, d):
    xa = (x[a] + x[b]) & MASK32
    xd = x[d] ^ xa
    xd = ((xd << 16) & MASK32) | (xd >> 16)
    xc = (x[c] + xd) & MASK32
    xb = x[b] ^ xc
    xb = ((xb << 12) & MASK32) | (xb >> 20)
    xa = (xa + xb) & MASK32
    xd ^= xa
    xd = ((xd << 8) & MASK32) | (xd >> 24)
    xc = (xc + xd) & MASK32
    xb ^= xc
    xb = ((xb << 7) & MASK32) | (xb >> 25)
    x[a] = xa
    x[b] = xb
    x[c] = xc
    x[d] = xd


def _block(key_words, counter, nonce_words):
    state = [
        0x61707865,
        0x3320646E,
        0x79622D32,
        0x6B206574,
        key_words[0],
        key_words[1],
        key_words[2],
        key_words[3],
        key_words[4],
        key_words[5],
        key_words[6],
        key_words[7],
        counter & MASK32,
        nonce_words[0],
        nonce_words[1],
        nonce_words[2],
    ]
    x = list(state)
    for _ in range(10):
        _qr(x, 0, 4, 8, 12)
        _qr(x, 1, 5, 9, 13)
        _qr(x, 2, 6, 10, 14)
        _qr(x, 3, 7, 11, 15)
        _qr(x, 0, 5, 10, 15)
        _qr(x, 1, 6, 11, 12)
        _qr(x, 2, 7, 8, 13)
        _qr(x, 3, 4, 9, 14)
    return struct.pack("<16I", *((x[i] + state[i]) & MASK32 for i in range(16)))


def _words(key, nonce):
    key_words = struct.unpack("<8I", key)
    nonce_words = struct.unpack("<3I", nonce)
    return key_words, nonce_words


def chacha20_block(key, counter, nonce):
    """Return one 64-byte keystream block."""
    key_words, nonce_words = _words(key, nonce)
    return _block(key_words, counter, nonce_words)


def chacha20_xor(key, nonce, data, counter=1):
    """XOR data with the ChaCha20 keystream starting at counter."""
    if len(key) != 32 or len(nonce) != NONCE_LEN:
        raise ValueError("bad key or nonce size")
    key_words, nonce_words = _words(key, nonce)
    out = bytearray(len(data))
    position = 0
    length = len(data)
    while position < length:
        stream = _block(key_words, counter, nonce_words)
        counter = (counter + 1) & MASK32
        end = min(position + 64, length)
        piece = data[position:end]
        block = stream[: end - position]
        out[position:end] = bytes(a ^ b for a, b in zip(piece, block, strict=True))
        position = end
    return bytes(out)


def poly1305(key, message):
    """Compute the Poly1305 authenticator."""
    if len(key) != 32:
        raise ValueError("bad poly1305 key size")
    r = int.from_bytes(key[:16], "little") & 0x0FFFFFFC0FFFFFFC0FFFFFFC0FFFFFFF
    s = int.from_bytes(key[16:32], "little")
    prime = (1 << 130) - 5
    acc = 0
    for start in range(0, len(message), 16):
        chunk = message[start : start + 16]
        number = int.from_bytes(chunk + b"\x01", "little")
        acc = ((acc + number) * r) % prime
    acc = (acc + s) & ((1 << 128) - 1)
    return acc.to_bytes(16, "little")


def _pad16(length):
    return b"\x00" * ((16 - (length % 16)) % 16)


def _mac_data(aad, ciphertext):
    return aad + _pad16(len(aad)) + ciphertext + _pad16(len(ciphertext)) + struct.pack("<QQ", len(aad), len(ciphertext))


def aead_encrypt(key, nonce, plaintext, aad=b""):
    """ChaCha20-Poly1305 encryption; returns ciphertext followed by the 16-byte tag."""
    if len(nonce) != NONCE_LEN:
        raise ValueError("bad nonce size")
    one_time = chacha20_block(key, 0, nonce)[:32]
    ciphertext = chacha20_xor(key, nonce, plaintext, 1)
    tag = poly1305(one_time, _mac_data(aad, ciphertext))
    return ciphertext + tag


def aead_decrypt(key, nonce, sealed, aad=b""):
    """Inverse of aead_encrypt; raises CryptoError when the tag does not match."""
    if len(nonce) != NONCE_LEN:
        raise ValueError("bad nonce size")
    if len(sealed) < TAG_LEN:
        raise CryptoError("ciphertext too short")
    ciphertext, tag = sealed[:-TAG_LEN], sealed[-TAG_LEN:]
    one_time = chacha20_block(key, 0, nonce)[:32]
    expected = poly1305(one_time, _mac_data(aad, ciphertext))
    if not hmac.compare_digest(expected, tag):
        raise CryptoError("authentication failed")
    return chacha20_xor(key, nonce, ciphertext, 1)


def derive_key(passphrase, salt):
    """Derive a 32-byte key from a passphrase with scrypt."""
    return hashlib.scrypt(
        passphrase.encode("utf-8"),
        salt=salt,
        n=1 << 15,
        r=8,
        p=1,
        maxmem=64 * 1024 * 1024,
        dklen=32,
    )


def encrypt_blob(passphrase, data, aad=b""):
    salt = os.urandom(SALT_LEN)
    nonce = os.urandom(NONCE_LEN)
    key = derive_key(passphrase, salt)
    return MAGIC + salt + nonce + aead_encrypt(key, nonce, data, aad)


def decrypt_blob(passphrase, blob, aad=b""):
    if not blob.startswith(MAGIC) or len(blob) < 4 + SALT_LEN + NONCE_LEN + TAG_LEN:
        raise CryptoError("not an encrypted snapshot")
    salt = blob[4 : 4 + SALT_LEN]
    nonce = blob[4 + SALT_LEN : 4 + SALT_LEN + NONCE_LEN]
    sealed = blob[4 + SALT_LEN + NONCE_LEN :]
    key = derive_key(passphrase, salt)
    return aead_decrypt(key, nonce, sealed, aad)
