"""
u2c.registry — runtime module registration (turn 20).

A module loaded at runtime (JIT plugin loading) declares the capabilities
it needs via `o` lines and `c` capability imports:

    o Users.login => (...)
    c Network.HTTP.get
    c Database.query

The root application pre-declares which capabilities any dynamic module
may ever receive via `dynamic_grantable`:

    dynamic_grantable {
        c Network.HTTP.get
        c Database.query
    }

At load time, the loader extracts the module's requested capabilities and
checks them against the whitelist. A module requesting a capability NOT in
dynamic_grantable is rejected — it can never be granted, so loading it
would be pointless (or an attack).

This module provides:
    - extract_capabilities(source) → set of requested capabilities
    - extract_grantable(source)    → set from a dynamic_grantable block
    - check_load(requested, grantable) → (allowed, rejected_caps)
"""

import re


# A capability import: `c Network.HTTP.get` or `c Database.query`
_CAPABILITY_RE = re.compile(r'^\s*c\s+([A-Z][A-Za-z0-9_.]*)\s*$', re.MULTILINE)

# A dynamic_grantable block: dynamic_grantable { ... }
_GRANTABLE_BLOCK_RE = re.compile(
    r'dynamic_grantable\s*\{(.*?)\}', re.DOTALL)


def extract_capabilities(source: str) -> set:
    """Extract the set of capabilities a module requests via `c X.Y.Z`."""
    return set(_CAPABILITY_RE.findall(source))


def extract_grantable(source: str) -> set:
    """Extract the whitelist from a dynamic_grantable { ... } block."""
    m = _GRANTABLE_BLOCK_RE.search(source)
    if not m:
        return set()
    block = m.group(1)
    # Each line inside is `c X.Y.Z`
    caps = set()
    for line in block.splitlines():
        cm = re.match(r'\s*c\s+([A-Z][A-Za-z0-9_.]*)\s*', line)
        if cm:
            caps.add(cm.group(1))
    return caps


def check_load(requested: set, grantable: set) -> tuple:
    """Check whether a module's requested capabilities can all be granted.

    Returns (allowed, rejected) where allowed is a bool and rejected is the
    set of capabilities that are NOT in the grantable whitelist.

    A capability is grantable if it (or a prefix namespace) is whitelisted.
    `c Network.HTTP.get` is allowed if the whitelist contains
    `Network.HTTP.get` exactly, or a covering prefix `Network.HTTP` or
    `Network` (a namespace grant covers everything under it).
    """
    rejected = set()
    for cap in requested:
        if not _is_grantable(cap, grantable):
            rejected.add(cap)
    return (len(rejected) == 0, rejected)


def _is_grantable(cap: str, grantable: set) -> bool:
    """A capability is grantable if it's whitelisted exactly or by a covering
    namespace prefix. `Network.HTTP.get` is covered by `Network` or
    `Network.HTTP` or `Network.HTTP.get`."""
    if cap in grantable:
        return True
    parts = cap.split('.')
    for i in range(1, len(parts)):
        prefix = '.'.join(parts[:i])
        if prefix in grantable:
            return True
    return False


# ── Dynamic load enforcement (turn 27) ──────────────────────────────
#
# `a o("auth", { c Network.HTTP.get })` is a JIT plugin load requesting a
# capability set. Two compile-time checks guard it:
#
#   1. dynamic_grantable: every requested cap must be in the root module's
#      dynamic_grantable whitelist, else compile error.
#   2. non-escalation: a loader can only grant caps it already holds — you
#      cannot hand out a capability you do not possess.

import re as _re

# `a o("name", { c Cap.One, c Cap.Two })` — the dynamic load form.
_DYNAMIC_LOAD_RE = _re.compile(
    r'a\s+o\s*\(\s*"([^"]+)"\s*,\s*\{([^}]*)\}\s*\)')


def extract_dynamic_loads(source: str) -> list:
    """Find all `a o("name", { c Cap, ... })` dynamic-load sites.

    Returns a list of (module_name, {requested caps}) tuples.
    """
    result = []
    for m in _DYNAMIC_LOAD_RE.finditer(source):
        name = m.group(1)
        cap_block = m.group(2)
        caps = set()
        for cm in _re.finditer(r'c\s+([A-Z][A-Za-z0-9_.]*)', cap_block):
            caps.add(cm.group(1))
        result.append((name, caps))
    return result


def check_dynamic_grantable(source: str) -> list:
    """Check every dynamic load against the root's dynamic_grantable list.

    Returns a list of error strings (empty = all loads are within the
    whitelist).
    """
    errors = []
    grantable = extract_grantable(source)
    loads = extract_dynamic_loads(source)
    for name, caps in loads:
        allowed, rejected = check_load(caps, grantable)
        if not allowed:
            for cap in sorted(rejected):
                errors.append(
                    f'dynamic load "{name}" requests capability \'{cap}\' which is '
                    f'not in dynamic_grantable — the root module must pre-declare '
                    f'every capability any dynamic module can ever receive '
                    f'(add `c {cap}` to the dynamic_grantable block, or remove it '
                    f'from the load)')
    return errors


def check_non_escalation(loader_caps: set, granted_caps: set) -> list:
    """A loader can only grant capabilities it already holds. Granting a cap
    the loader does not possess is escalation → compile error.

    Returns a list of error strings.
    """
    errors = []
    for cap in granted_caps:
        if not _is_grantable(cap, loader_caps):
            errors.append(
                f'capability escalation: a loader is granting \'{cap}\' but does '
                f'not hold it — a loader can only pass on capabilities it already '
                f'has (non-escalation)')
    return errors
