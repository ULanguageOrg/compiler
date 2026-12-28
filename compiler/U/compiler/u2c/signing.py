"""
u2c.signing — M-of-N capability endorsement.

Three artifacts, three different jobs:

  .u.meta   the CLAIM     — what the compiler derived. Emitted at compile time,
                            covered by the image hash. Says what the code CAN do.

  .u.sig    the ENDORSEMENTS — who vouched for that claim. Appended after the
                            fact, EXCLUDED from the image hash (otherwise adding
                            a signature would invalidate every prior signature).

  manifest  the EXTERNAL CLAIM — a detached, signed statement ABOUT a hash, made
                            by someone who need not have built the binary. Same
                            shape as .u.sig, distributed separately.

Hashing discipline
------------------
    meta_hash  = sha256(.u.meta section bytes)
    image_hash = sha256(binary with .u.sig stripped)

Signatures cover  b"u-endorse-v1\\0" || meta_hash || image_hash || canonical(grant)

Adding an endorsement changes neither hash, so endorsements accumulate
independently and in any order. Editing the metadata breaks meta_hash; editing
the code breaks image_hash; either invalidates every signature at once.

Thresholds are PER CAPABILITY, not global. Reading a template is not the same
risk as opening a socket, and one M-of-N number for both is either too strict
for the first or too loose for the second.
"""

import json
import hashlib
import subprocess
import tempfile
import os
import base64
from datetime import datetime, timezone

from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey, Ed25519PublicKey,
)
from cryptography.hazmat.primitives import serialization
from cryptography.exceptions import InvalidSignature

DOMAIN = b"u-endorse-v1\x00"

META_SECTION = ".u.meta"
SIG_SECTION = ".u.sig"


# ── section I/O ───────────────────────────────────────────────────────

def read_section(binary_path: str, section: str, strip_nulls: bool=True):
    """Return raw bytes of an ELF section, or None if absent.

    strip_nulls trims the trailing NUL that objcopy round-trips add; the
    hash path needs the exact bytes, so it passes False.
    """
    with tempfile.NamedTemporaryFile(delete=False) as tf:
        tmp = tf.name
    try:
        r = subprocess.run(
            ['objcopy', '--dump-section', f'{section}={tmp}', binary_path],
            capture_output=True)
        if r.returncode != 0:
            return None
        with open(tmp, 'rb') as f:
            data = f.read()
        return data.rstrip(b'\x00') if strip_nulls else data
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def write_section(binary_path: str, section: str, data: dict, out_path: str=None):
    """Add or replace a section. Returns the written path."""
    out = out_path or binary_path
    with tempfile.NamedTemporaryFile(delete=False) as tf:
        tf.write(data + b'\x00')
        tmp = tf.name
    try:
        # remove first so this is replace-not-append on re-signing
        stripped = tempfile.mktemp()
        subprocess.run(['objcopy', '--remove-section', section,
                        binary_path, stripped], capture_output=True)
        src = stripped if os.path.exists(stripped) else binary_path
        r = subprocess.run(
            ['objcopy', f'--add-section', f'{section}={tmp}',
             f'--set-section-flags', f'{section}=noload,readonly',
             src, out], capture_output=True)
        if os.path.exists(stripped):
            os.unlink(stripped)
        if r.returncode != 0:
            raise RuntimeError(f'objcopy failed: {r.stderr.decode()[:200]}')
        return out
    finally:
        os.unlink(tmp)


# ── hashing ───────────────────────────────────────────────────────────

def meta_hash(binary_path: str):
    """sha256 of the .u.meta section — the claim."""
    raw = read_section(binary_path, META_SECTION)
    if raw is None:
        raise ValueError(f'{binary_path} has no {META_SECTION} section')
    return hashlib.sha256(raw).hexdigest()


#: Sections bound by image_hash. Deliberately NOT the whole file: adding or
#: removing a non-alloc section makes objcopy rewrite the section header table
#: and shift file offsets, so two binaries with identical code and identical
#: metadata hash differently after a round trip. That would mean endorsement
#: N+1 silently invalidates endorsements 1..N — which is exactly the property
#: M-of-N cannot afford to lose. Section CONTENTS do not move when headers do,
#: so the hash binds those instead.
BOUND_SECTIONS = ('.text', '.rodata', '.data', '.init_array', META_SECTION)


def image_hash(binary_path: str):
    """sha256 over the contents of the bound sections, in fixed order.

    Covers the code, the constants, the initialised data, and the claim.
    Excludes .u.sig by construction, so endorsements accumulate without
    invalidating each other.
    """
    h = hashlib.sha256()
    for name in BOUND_SECTIONS:
        raw = read_section(binary_path, name, strip_nulls=False)
        h.update(name.encode())
        h.update(b'\x00')
        h.update(len(raw or b'').to_bytes(8, 'little'))
        if raw:
            h.update(raw)
    return h.hexdigest()


def _canonical(obj: object):
    """Deterministic JSON — signatures must be over stable bytes."""
    return json.dumps(obj, sort_keys=True, separators=(',', ':')).encode()


def signing_payload(mh: str, ih: str, grant: str):
    """Exactly the bytes an endorser signs."""
    return DOMAIN + mh.encode() + b'\x00' + ih.encode() + b'\x00' + _canonical(grant)


# ── keys ──────────────────────────────────────────────────────────────

def generate_key():
    """Returns (private_key_pem, public_key_id). The id IS the public key,
    base64'd — no registry lookup needed to check a signature."""
    sk = Ed25519PrivateKey.generate()
    pem = sk.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    pk_raw = sk.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    return pem, base64.b64encode(pk_raw).decode()


def load_private(pem_bytes: bytes):
    return serialization.load_pem_private_key(pem_bytes, password=None)


def load_public(key_id: str):
    return Ed25519PublicKey.from_public_bytes(base64.b64decode(key_id))


# ── endorsing ─────────────────────────────────────────────────────────

def endorse(binary_path: str, private_pem: bytes, key_id: str, grant: str, note: str=None):
    """Produce one endorsement of a binary's declared capabilities.

    `grant` is what the endorser is vouching for — normally the capability
    set read from .u.meta, but an endorser MAY sign a narrower set. Signing
    a subset is a meaningful act: it says "I vouch for Templates, I do not
    vouch for Network.HTTP."
    """
    mh = meta_hash(binary_path)
    ih = image_hash(binary_path)
    # Canonicalise BEFORE signing. The endorsement stores the sorted grant, so
    # signing the caller's argument order would produce a signature over
    # different bytes than the verifier reconstructs — and would happen to
    # verify only for grants that were already sorted, which is the worst kind
    # of bug: intermittent and correlated with input shape.
    grant = sorted(set(grant))
    sk = load_private(private_pem)
    sig = sk.sign(signing_payload(mh, ih, grant))

    return {
        "key_id": key_id,
        "grant": grant,
        "signed_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "signature": base64.b64encode(sig).decode(),
        **({"note": note} if note else {}),
    }


def verify_endorsement(mh: str, ih: str, endorsement: dict):
    """Check one signature. Returns True/False — no exceptions on bad sigs."""
    try:
        pk = load_public(endorsement["key_id"])
        pk.verify(
            base64.b64decode(endorsement["signature"]),
            signing_payload(mh, ih, endorsement["grant"]),
        )
        return True
    except (InvalidSignature, KeyError, ValueError):
        return False


# ── signature block in the binary ─────────────────────────────────────

def read_endorsements(binary_path: str):
    raw = read_section(binary_path, SIG_SECTION)
    if not raw:
        return []
    try:
        return json.loads(raw).get("endorsements", [])
    except json.JSONDecodeError:
        return []


def attach_endorsement(binary_path: str, endorsement: dict, out_path: str=None):
    """Append an endorsement to .u.sig, preserving existing ones."""
    existing = read_endorsements(binary_path)
    # replace same-key endorsement rather than accumulating duplicates
    existing = [e for e in existing if e.get("key_id") != endorsement["key_id"]]
    existing.append(endorsement)
    block = _canonical({"u_sig_version": 1, "endorsements": existing})
    return write_section(binary_path, SIG_SECTION, block, out_path)


# ── detached manifest ─────────────────────────────────────────────────

def make_manifest(binary_path: str, include_meta: bool=True):
    """A standalone, signable claim ABOUT a binary, distributable without it.

    This is the form an auditor who never built the binary uses, and the form
    a registry serves to clients deciding whether to fetch the artifact at all.
    """
    mh = meta_hash(binary_path)
    ih = image_hash(binary_path)
    m = {
        "u_manifest_version": 1,
        "meta_hash": f"sha256:{mh}",
        "image_hash": f"sha256:{ih}",
        "endorsements": read_endorsements(binary_path),
    }
    if include_meta:
        raw = read_section(binary_path, META_SECTION)
        m["meta"] = json.loads(raw) if raw else None
    return m


def verify_manifest_against_binary(manifest: dict, binary_path: str):
    """Does this detached claim actually describe this binary?"""
    return (manifest["meta_hash"] == f"sha256:{meta_hash(binary_path)}"
            and manifest["image_hash"] == f"sha256:{image_hash(binary_path)}")


# ── policy: per-capability M-of-N ─────────────────────────────────────

DEFAULT_POLICY = {
    "authorized_keys": [],
    "thresholds": {
        "*": 1,                      # anything not named below
        "Templates": 1,
        "Network.HTTP": 2,
        "Email.SMTP": 2,
        "FileSystem": 3,
        "FileSystem.write": 3,
        "Process": 4,
    },
}


def required_threshold(capability: str, policy: dict):
    """Longest declared prefix wins: a rule for FileSystem.write beats the
    rule for FileSystem, which beats the wildcard."""
    th = policy.get("thresholds", {})
    best, best_len = th.get("*", 1), -1
    for pattern, n in th.items():
        if pattern == "*":
            continue
        if capability == pattern or capability.startswith(pattern + "."):
            if len(pattern) > best_len:
                best, best_len = n, len(pattern)
    return best


def evaluate(binary_path: str, policy: dict, endorsements: list=None):
    """The load decision.

    For each capability the binary REQUESTS, count valid endorsements from
    authorized keys whose grant covers it, and compare against that
    capability's threshold. A binary is loadable only if every capability it
    requests is covered — a partially-endorsed binary is refused rather than
    loaded with holes, because a program denied a capability it was compiled
    to use fails somewhere less predictable than the loader.
    """
    mh = meta_hash(binary_path)
    ih = image_hash(binary_path)
    raw = read_section(binary_path, META_SECTION)
    meta = json.loads(raw) if raw else {}
    requested = meta.get("capabilities", [])

    if endorsements is None:
        endorsements = read_endorsements(binary_path)

    authorized = set(policy.get("authorized_keys", []))
    valid = []
    rejected = []
    for e in endorsements:
        if authorized and e.get("key_id") not in authorized:
            rejected.append({"key_id": e.get("key_id"), "reason": "not authorized"})
            continue
        if not verify_endorsement(mh, ih, e):
            rejected.append({"key_id": e.get("key_id"), "reason": "bad signature"})
            continue
        valid.append(e)

    per_cap = []
    all_met = True
    for cap in requested:
        need = required_threshold(cap, policy)
        signers = [e["key_id"] for e in valid
                   if cap in e.get("grant", [])]
        met = len(signers) >= need
        all_met = all_met and met
        per_cap.append({
            "capability": cap,
            "required": need,
            "have": len(signers),
            "met": met,
            "signers": signers,
        })

    return {
        "binary": binary_path,
        "meta_hash": f"sha256:{mh}",
        "image_hash": f"sha256:{ih}",
        "requested_capabilities": requested,
        "valid_endorsements": len(valid),
        "rejected_endorsements": rejected,
        "per_capability": per_cap,
        "decision": "LOAD" if all_met else "REFUSE",
    }


def format_evaluation(result: dict):
    lines = []
    lines.append(f"binary:     {result['binary']}")
    lines.append(f"meta_hash:  {result['meta_hash'][:23]}…")
    lines.append(f"image_hash: {result['image_hash'][:23]}…")
    lines.append(f"valid endorsements: {result['valid_endorsements']}")
    for r in result["rejected_endorsements"]:
        lines.append(f"  rejected {str(r['key_id'])[:16]}… — {r['reason']}")
    lines.append("")
    if not result["per_capability"]:
        lines.append("  no capabilities requested (pure computation)")
    for c in result["per_capability"]:
        mark = "✓" if c["met"] else "✗"
        lines.append(f"  {mark} {c['capability']:20s} {c['have']}/{c['required']}")
    lines.append("")
    lines.append(f"decision: {result['decision']}")
    return "\n".join(lines)
