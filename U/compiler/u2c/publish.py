"""
u2c.publish — M-of-N signing and the transparency log (turn 29).

The signature threshold is DERIVED FROM THE CAPABILITY SET, not fixed. This
is the mechanism that makes capability inflation automatically expensive:

    default (no sensitive caps)   M=1, N=2
    c Auth.* / c Network.*        M=2, N=3   (authentication-critical)
    z Crypto.*                    M=3, N=5   (highest sensitivity)
    c *.public_methods (wildcard) M=4, N=7   (near-impossible, intentionally)

A logging module that quietly adds `c Auth.check_token` suddenly needs 2-of-3
signatures. That friction IS the security — a maintainer who wanted to slip a
capability past review now needs two more independent reviewers.

  u publish  → registry computes required M from the caps
  u cosign   → a reviewer adds a signature; when M is reached, the module goes live
  u audit    → static security linter over the cap set
  u verify   → CI checks hash + sig count + transparency log

Every publish and cosign lands in an append-only transparency log — an
immutable public record, so a silent registry substitution is detectable.
"""

import hashlib
import json

from u2c import pubsign


def required_threshold(capabilities: set) -> tuple:
    """Derive (M, N) — the required and total signature counts — from the
    capability set. More sensitive caps raise the threshold."""
    m, n = 1, 2  # default floor

    def bump(new_m: int, new_n: int):
        nonlocal m, n
        m = max(m, new_m)
        n = max(n, new_n)

    for cap in capabilities:
        # Wildcard — near-impossible by design
        if cap.endswith('.*') and cap.count('.') == 1 and cap.split('.')[0] == '*':
            bump(4, 7)
        elif cap == '*' or cap.endswith('*.public_methods'):
            bump(4, 7)
        # Crypto — highest sensitivity
        elif cap.startswith('Crypto.') or cap.startswith('z Crypto'):
            bump(3, 5)
        # Auth / Network — authentication-critical
        elif cap.startswith('Auth.') or cap.startswith('Network.'):
            bump(2, 3)
    return (m, n)


class TransparencyLog:
    """An append-only record of publishes and cosigns. Each entry is chained
    to the previous by hash, so any tampering with history is detectable."""

    def __init__(self):
        self.entries: list = []

    def _prev_hash(self) -> str:
        if not self.entries:
            return '0' * 64
        prev = json.dumps(self.entries[-1], sort_keys=True).encode('utf-8')
        return hashlib.sha256(prev).hexdigest()

    def append(self, action: str, module: str, detail: dict) -> str:
        """Append an entry; return its hash. Chained to the previous entry."""
        entry = {
            'seq': len(self.entries),
            'action': action,
            'module': module,
            'detail': detail,
            'prev': self._prev_hash(),
        }
        self.entries.append(entry)
        return hashlib.sha256(
            json.dumps(entry, sort_keys=True).encode('utf-8')).hexdigest()

    def verify_chain(self) -> bool:
        """Verify the hash chain is intact (no entry was altered or removed)."""
        prev = '0' * 64
        for entry in self.entries:
            if entry['prev'] != prev:
                return False
            prev = hashlib.sha256(
                json.dumps(entry, sort_keys=True).encode('utf-8')).hexdigest()
        return True


class Publication:
    """A module being published: tracks the required threshold and collected
    signatures, and goes live only when M is reached."""

    def __init__(self, module: str, capabilities: set, log: TransparencyLog,
                 module_hash: str = None):
        self.module: str = module
        self.capabilities: set = capabilities
        self.m, self.n = required_threshold(capabilities)
        # module_hash is the content hash that reviewers sign over. If not given,
        # derive a stable one from the module name + capability set so a cosign is
        # always bound to *something* content-specific rather than free-floating.
        self.module_hash: str = module_hash or hashlib.sha256(
            (module + '|' + ','.join(sorted(capabilities))).encode()).hexdigest()
        # reviewer_pubkey_hex -> signature_hex, for reviewers whose signature verified.
        self.signatures: dict = {}
        self.log: TransparencyLog = log
        self.log.append('publish', module,
                        {'caps': sorted(capabilities), 'M': self.m, 'N': self.n,
                         'module_hash': self.module_hash})

    def _signing_message(self) -> bytes:
        """The exact bytes a reviewer signs: binds the signature to this module and
        its content hash, so a signature for one module can't be replayed on another."""
        return ('cosign:' + self.module + ':' + self.module_hash).encode()

    def cosign(self, reviewer_pubkey: str, signature: str) -> bool:
        """A reviewer adds a REAL signature over the module's content hash, made with
        the secret key for reviewer_pubkey. The signature is verified before it counts
        — an invalid signature (or a bare name) is rejected and does not advance M.
        Returns True if the module is now live (M distinct valid signatures reached)."""
        ok = pubsign.verify(signature, self._signing_message(), reviewer_pubkey)
        if not ok:
            self.log.append('cosign-rejected', self.module,
                            {'reviewer': reviewer_pubkey[:16] + '…',
                             'reason': 'signature did not verify'})
            raise ValueError('cosign signature did not verify for the given public key')
        self.signatures[reviewer_pubkey] = signature
        self.log.append('cosign', self.module,
                        {'reviewer': reviewer_pubkey[:16] + '…',
                         'count': len(self.signatures), 'M': self.m})
        return self.is_live()

    def is_live(self) -> bool:
        """A module is live once it has M distinct *verified* signatures."""
        return len(self.signatures) >= self.m

    def verify_signatures(self) -> bool:
        """Re-verify every collected signature against the module's signing message.
        Used by `u verify` — catches any signature that was tampered with after the
        fact. Returns True only if all stored signatures still verify."""
        msg = self._signing_message()
        return all(pubsign.verify(sig, msg, pk)
                   for pk, sig in self.signatures.items())


def audit(capabilities: set) -> list:
    """Static security audit over a capability set. Flags cap combinations
    that warrant extra scrutiny (informational, not blocking)."""
    findings = []
    caps = set(capabilities)
    if any(c.startswith('Crypto.') for c in caps) and \
       any(c.startswith('Network.') for c in caps):
        findings.append(
            'module holds both Crypto.* and Network.* — it can both sign and '
            'exfiltrate; confirm this combination is intended')
    for c in caps:
        if c == '*' or c.endswith('.*'):
            findings.append(
                f"wildcard capability '{c}' grants everything under it — "
                f"prefer naming the specific capabilities needed")
    return findings
