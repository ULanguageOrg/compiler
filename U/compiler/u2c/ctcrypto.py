"""Constant-time cryptographic comparison primitives.

The classic timing-leak site in signature/MAC verification is a comparison that
returns early on the first differing byte: an attacker measures how long a
rejection takes and learns a prefix match, byte by byte. These helpers compare
in time that depends only on the LENGTH of the inputs, never on their contents.

SCOPE / HONESTY: these routines are constant-time in their own logic — no
secret-dependent branch, no secret-dependent memory index, no early exit. What
they CANNOT do is make CPython itself constant-time: Python's int operations,
bytes indexing, and garbage collector have data-dependent timing the language
does not let us control. So these are the correct, auditable building blocks
(and they port directly to constant-time C in the runtime), and they remove the
algorithmic O(prefix-length) leak; they are not a guarantee of wall-clock
constant-time under a CPython interpreter. Production constant-time execution
belongs in the compiled C runtime, where these same routines have no interpreter
floor. Named plainly rather than overclaimed.
"""


def ct_equal(a: bytes, b: bytes) -> bool:
    """Return whether two byte strings are equal, in time that depends only on
    len(a). No early exit: every byte is always examined. Unequal lengths return
    False without leaking WHERE they differ (a length mismatch is folded into the
    accumulator, not branched on for the content)."""
    if not isinstance(a, (bytes, bytearray)) or not isinstance(b, (bytes, bytearray)):
        raise TypeError("ct_equal requires bytes")
    # Fold the length difference in without an early content-dependent return.
    diff = len(a) ^ len(b)
    # Compare min-length bytes; pad the shorter conceptually with a fixed value
    # so timing tracks len(a), not the match position. We iterate over a fixed
    # length (len(a)) and index b modulo its length when b is non-empty; the
    # length difference already forces diff != 0, so the result is correct.
    n = len(a)
    if len(b) == 0:
        # Every byte of a XORed against a constant; diff already nonzero unless
        # a is also empty.
        for x in a:
            diff |= x ^ 0
    else:
        m = len(b)
        for i in range(n):
            diff |= a[i] ^ b[i % m]
    return diff == 0


def ct_select(cond: int, a: int, b: int) -> int:
    """Branchless select: return a if cond (0/1) else b, without a data-dependent
    branch. Used to avoid `if secret: ...` in verification paths."""
    cond = cond & 1
    mask = -cond  # 0 -> 0x000..., 1 -> 0xFFF... (two's complement)
    return (a & mask) | (b & ~mask)
