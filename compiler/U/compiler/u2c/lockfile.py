"""
u2c.lockfile — module fingerprints and the Merkle root (turn 28).

Two artifacts:

  u.lock   — every module's SHA-256 fingerprint. A module whose bytes don't
             match its recorded hash never loads. This is Layer 2.

  root hash — a Merkle tree over the whole dependency graph. Identical root
              hashes mean identical bytes across the ENTIRE tree, provably.
              This is Layer 4.

The guarantee: if two builds have the same root hash, they used byte-identical
source for every module in the graph. One flipped bit anywhere changes the root.
"""

import hashlib
import json
import os


def hash_bytes(data: bytes) -> str:
    """SHA-256 hex digest of a byte string."""
    return hashlib.sha256(data).hexdigest()


def hash_file(path: str) -> str:
    """SHA-256 fingerprint of a file's contents."""
    with open(path, 'rb') as f:
        return hash_bytes(f.read())


def build_lockfile(module_paths: dict) -> dict:
    """Build a u.lock structure: {module_name: fingerprint}.

    module_paths: {module_name: filesystem_path}
    """
    lock = {}
    for name in sorted(module_paths):
        lock[name] = hash_file(module_paths[name])
    return lock


def verify_lockfile(module_paths: dict, lock: dict) -> list:
    """Check that each module's current bytes match its recorded fingerprint.

    Returns a list of error strings (empty = all match). A mismatch means
    the module's bytes changed since the lock was written — it must not load.
    """
    errors = []
    for name, recorded in lock.items():
        if name not in module_paths:
            errors.append(f'{name}: in u.lock but not found on disk')
            continue
        actual = hash_file(module_paths[name])
        if actual != recorded:
            errors.append(
                f'{name}: fingerprint mismatch — recorded {recorded[:12]}… '
                f'but bytes now hash to {actual[:12]}… (a module whose bytes '
                f'do not match its recorded hash must not load)')
    return errors


def merkle_root(leaf_hashes: list) -> str:
    """Compute a Merkle root over a list of leaf hashes (hex strings).

    Pairs are hashed together up the tree until one root remains. An odd
    node at any level is promoted (hashed with itself). Identical leaf sets
    in the same order produce the same root; any change anywhere changes it.
    """
    if not leaf_hashes:
        return hash_bytes(b'')  # empty tree → hash of empty
    level = list(leaf_hashes)
    while len(level) > 1:
        nxt = []
        for i in range(0, len(level), 2):
            left = level[i]
            right = level[i + 1] if i + 1 < len(level) else level[i]
            combined = (left + right).encode('utf-8')
            nxt.append(hash_bytes(combined))
        level = nxt
    return level[0]


def dependency_root(lock: dict) -> str:
    """The Merkle root over the whole dependency graph.

    Leaves are the module fingerprints in sorted-name order (deterministic),
    so the root is stable for a given set of module bytes.
    """
    ordered = [lock[name] for name in sorted(lock)]
    return merkle_root(ordered)
