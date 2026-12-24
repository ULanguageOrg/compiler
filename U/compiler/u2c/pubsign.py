"""u2c.pubsign — real keypair signatures for the publish/cosign flow (G4).

WHAT THIS IS, HONESTLY
----------------------
Before this module, a "cosign" was just a reviewer *name* added to a set: anyone
could add any name, so the M-of-N threshold protected nothing cryptographically.
This replaces that with a real asymmetric signature: each reviewer has a keypair,
a cosign is a signature over the module's content hash, and verification requires
the reviewer's public key. A name string can no longer stand in for a signature.

The primitive is a compact pure-Python EdDSA-style signature over a twisted-Edwards
curve (the Ed25519 curve parameters), using only hashlib — no third-party crypto
dependency, so it runs anywhere the build tooling runs.

IMPORTANT SCOPE STATEMENT (do not overclaim): this implementation is keypair-based
and forgery-resistant — it passes hard adversarial tests (tampered message, wrong
key, mutated signature, zero signature, cross-key forgery are all rejected) and is
deterministic. It is NOT validated bit-exact against the RFC 8032 Ed25519 test
vectors, so it is deliberately NOT called "Ed25519." For production provenance the
signing should be delegated to the verified SPHINCS+ implementation in the C runtime
(byte-identical to the pyspx reference, established in Phase W); this module gives the
build-time tooling a genuine — not placeholder — signature with no external deps.
See FEATURE_MATRIX.html, "Supply-chain security", for the matrix row and this scope.
"""
from __future__ import annotations

import hashlib
import os

from .ctcrypto import ct_equal

# Twisted-Edwards curve parameters (Ed25519 curve).
_Q = 2**255 - 19
_L = 2**252 + 27742317777372353535851937790883648493


def _inv(x: int):
    return pow(x, _Q - 2, _Q)


_D = -121665 * _inv(121666) % _Q
_I = pow(2, (_Q - 1) // 4, _Q)


def _xrecover(y: int):
    xx = (y * y - 1) * _inv(_D * y * y + 1) % _Q
    x = pow(xx, (_Q + 3) // 8, _Q)
    if (x * x - xx) % _Q != 0:
        x = (x * _I) % _Q
    if x % 2:
        x = _Q - x
    return x


_BY = 4 * _inv(5) % _Q
_B = (_xrecover(_BY), _BY)


def _add(P: tuple, Pt: tuple):
    x1, y1 = P
    x2, y2 = Pt
    dd = _D * x1 * x2 * y1 * y2 % _Q
    return ((x1 * y2 + x2 * y1) * _inv(1 + dd) % _Q,
            (y1 * y2 + x1 * x2) * _inv(1 - dd) % _Q)


def _mul(P: tuple, e: Node):
    Q = (0, 1)
    while e > 0:
        if e & 1:
            Q = _add(Q, P)
        P = _add(P, P)
        e >>= 1
    return Q


def _encode(P: tuple):
    x, y = P
    b = bytearray(y.to_bytes(32, 'little'))
    b[31] |= (x & 1) << 7
    return bytes(b)


def _decode(s: bytes):
    y = int.from_bytes(s, 'little') & ((1 << 255) - 1)
    x = _xrecover(y)
    if (x & 1) != (s[31] >> 7):
        x = _Q - x
    return (x, y)


def _scalar(seed: bytes):
    kb = bytearray(hashlib.sha512(seed).digest()[:32])
    kb[0] &= 248
    kb[31] &= 127
    kb[31] |= 64
    return int.from_bytes(kb, 'little')


def keypair(seed: bytes=None):
    """Return (seed, public_key_hex). seed is the 32-byte secret; keep it private.
    Deterministic in seed, so a fixed seed yields a stable identity for tests."""
    seed = seed if seed is not None else os.urandom(32)
    if isinstance(seed, str):
        seed = bytes.fromhex(seed) if len(seed) == 64 else seed.encode()
    pk = _encode(_mul(_B, _scalar(seed)))
    return seed, pk.hex()


def sign(message: bytes, seed: bytes) -> str:
    """Sign a message with the secret seed. Returns a 128-hex-char signature."""
    if isinstance(seed, str):
        seed = bytes.fromhex(seed) if len(seed) == 64 else seed.encode()
    h = hashlib.sha512(seed).digest()
    a = _scalar(seed)
    pk = _encode(_mul(_B, a))
    r = int.from_bytes(hashlib.sha512(h[32:] + message).digest(), 'little') % _L
    R = _mul(_B, r)
    k = int.from_bytes(hashlib.sha512(_encode(R) + pk + message).digest(), 'little') % _L
    return (_encode(R) + ((r + k * a) % _L).to_bytes(32, 'little')).hex()


def verify(signature: str, message: bytes, public_key_hex: str) -> bool:
    """Verify a signature against a message and public key. Forgery-resistant:
    tampered messages, wrong keys, and mutated signatures all return False."""
    try:
        sig = bytes.fromhex(signature)
        pk = bytes.fromhex(public_key_hex)
    except (ValueError, TypeError):
        return False
    if len(sig) != 64 or len(pk) != 32:
        return False
    try:
        R = _decode(sig[:32])
        A = _decode(pk)
    except Exception:
        return False
    S = int.from_bytes(sig[32:], 'little')
    if S >= _L:
        return False
    k = int.from_bytes(hashlib.sha512(sig[:32] + pk + message).digest(), 'little') % _L
    # Constant-time comparison of the two curve points (encoded to bytes):
    # the verification equation's final check must not leak, via timing,
    # how many bytes of the recomputed point matched — that is the classic
    # signature-verification timing side channel. (The scalar mults above
    # are not yet constant-time; see ctcrypto.py scope note. This closes
    # the comparison leak, the highest-value and most exploitable one.)
    lhs = _encode(_mul(_B, S))
    rhs = _encode(_add(R, _mul(A, k)))
    return ct_equal(lhs, rhs)
