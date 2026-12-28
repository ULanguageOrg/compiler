"""u2c.pubsign is Ed25519: RFC 8032 vectors, a differential test against the
`cryptography` package (skipped if it is not installed), and the two places
verification is deliberately stricter than RFC 8032. Run as a script.
"""
import os, random, sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from u2c import pubsign

PASS = FAIL = SKIP = 0


def check(cond, label):
    global PASS, FAIL
    if cond:
        PASS += 1; print(f'  PASS  {label}')
    else:
        FAIL += 1; print(f'  FAIL  {label}')


# RFC 8032 section 7.1, TEST 1 and TEST 2: (secret, public, message, signature)
RFC = [
    ('9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60',
     'd75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a', '',
     'e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e065224901555fb8821590a33bacc61e39701cf9b46bd25bf5f0595bbe24655141438e7a100b'),
    ('4ccd089b28ff96da9db6c346ec114e0f5b8a319f35aba624da8cf6ed4fb8a6fb',
     '3d4017c3e843895a92b70aa74d1b7ebc9c982ccf2ec4968cc0cd55f12af4660c', '72',
     '92a009a9f0d4cab8720e820b5f642540a2b27b5416503f8fb3762223ebdb69da085ac1e43e15996e458f3613d0f11d8c387b2eaeb4302aeeb00d291612bb0c00'),
]


def main():
    global SKIP
    print('[1] RFC 8032 vectors')
    for i, (sk, pk, msg, sig) in enumerate(RFC, 1):
        _, got_pk = pubsign.keypair(bytes.fromhex(sk))
        got_sig = pubsign.sign(bytes.fromhex(msg), bytes.fromhex(sk))
        check(got_pk == pk, f'TEST {i}: public key')
        check(got_sig == sig, f'TEST {i}: signature')
        check(pubsign.verify(sig, bytes.fromhex(msg), pk), f'TEST {i}: verifies')

    print('[2] differential against the cryptography package')
    try:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
        from cryptography.hazmat.primitives import serialization
    except ImportError:
        SKIP += 1
        print('  SKIP  cryptography not installed')
    else:
        def ref_ok(sig, msg, pk):
            try:
                Ed25519PublicKey.from_public_bytes(pk).verify(sig, msg)
                return True
            except Exception:
                return False
        rng = random.Random(7)
        same = cross = 0
        N = 40
        mut_dis = mut_n = 0
        for _ in range(N):
            seed = bytes(rng.getrandbits(8) for _ in range(32))
            msg = bytes(rng.getrandbits(8) for _ in range(rng.randrange(0, 200)))
            sk = Ed25519PrivateKey.from_private_bytes(seed)
            pk = sk.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
            ref = sk.sign(msg)
            _, mine_pk = pubsign.keypair(seed)
            mine = pubsign.sign(msg, seed)
            same += (mine_pk == pk.hex() and mine == ref.hex())
            cross += (ref_ok(bytes.fromhex(mine), msg, pk) and pubsign.verify(ref.hex(), msg, pk.hex()))
            for target in range(3):
                s2, p2, m2 = bytearray(ref), bytearray(pk), bytearray(msg or b'\0')
                buf = (s2, p2, m2)[target]
                buf[rng.randrange(len(buf))] ^= 1 << rng.randrange(8)
                mut_n += 1
                mut_dis += pubsign.verify(bytes(s2).hex(), bytes(m2), bytes(p2).hex()) != ref_ok(bytes(s2), bytes(m2), bytes(p2))
        check(same == N, f'{N} random keys: public keys and signatures byte-identical')
        check(cross == N, f'{N} random keys: each side verifies the other')
        check(mut_dis == 0, f'{mut_n} single-bit mutations: identical accept/reject decisions')

    print('[3] stricter than RFC 8032, as libsodium is')
    ident = (1).to_bytes(32, 'little')
    universal = (ident + bytes(32)).hex()
    check(not pubsign.verify(universal, b'any message', ident.hex()),
          'identity public key with R = identity, S = 0 is rejected (RFC 8032 accepts it for every message)')
    noncanon = ((1 << 255) - 19 + 1).to_bytes(32, 'little')       # y = q + 1, i.e. y = 1 non-canonically
    check(not pubsign.verify(universal, b'm', noncanon.hex()), 'non-canonical public key encoding is rejected')
    # a small-order R with an honest key: take a real signature, swap R for a 2-torsion point
    _, pk = pubsign.keypair(bytes(range(32)))
    sig = pubsign.sign(b'hello', bytes(range(32)))
    order2 = ((1 << 255) - 19 - 1).to_bytes(32, 'little')         # (0, -1)
    check(not pubsign.verify(order2.hex() + sig[64:], b'hello', pk), 'small-order R is rejected')
    check(pubsign.verify(sig, b'hello', pk), 'and the honest signature still verifies')

    print(f'\n{PASS}/{PASS + FAIL} tests passed' + (f', {SKIP} skipped' if SKIP else ''))
    return 1 if FAIL else 0


if __name__ == '__main__':
    sys.exit(main())
