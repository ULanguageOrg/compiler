"""u2c.modsign — signed manifests for imported source modules (HANDOFF2 Tier 1).

A module directory may carry a manifest.json in the format stdlib/trust.u
documents, so the build-time check and the runtime loader read one format:

    {
      "version": "1.0.0",
      "created": "2026-10-05T12:00:00Z",
      "files":      {"geo.u": "sha256:<hex>", "shapes.u": "sha256:<hex>"},
      "signatures": [{"keyId": "<base64 Ed25519 public key>",
                      "algorithm": "ed25519", "value": "<hex signature>"}],
      "policy":     {"require": 2, "keys": ["<keyId>", ...]}
    }

Keys are the ones `u2c keygen` makes (PKCS8 PEM; the key id IS the base64
public key), so one key signs binaries (`u2c endorse`) and modules alike.
A signature covers  DOMAIN + canonical JSON of {"version", "files"}.

WHO DECIDES TRUST. The manifest's own "policy" is what the publisher asks
for; it is informational. The importer decides, in its checked-in build
config (config/app.json, never .local/):

    "trust": {"keys": ["<keyId>", ...], "require": 2, "requireSignedImports": false}

A module is accepted when at least `require` DISTINCT keys from the
importer's list have valid signatures, and every file in the directory is
listed with a matching hash -- an added file is refused like a changed one.
require is the larger of the importer's and the manifest's, so a publisher
can raise the bar but never lower it. An empty key list trusts nobody.

When a manifest is present it is always checked, and a mismatch is an
error whatever the config says. requireSignedImports (default false, per
the falsy-default convention) additionally refuses imported directories
that have no manifest at all.
"""
import base64
import datetime
import hashlib
import json
import os

from . import pubsign

DOMAIN = b'u-module-manifest-v1\n'
MANIFEST = 'manifest.json'


def _canonical(obj: object) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(',', ':')).encode()


def _module_files(mod_dir: str) -> list:
    """The .u files a manifest must cover: every one directly in mod_dir."""
    return sorted(f for f in os.listdir(mod_dir)
                  if f.endswith('.u') and os.path.isfile(os.path.join(mod_dir, f)))


def _sha256_file(path: str) -> str:
    with open(path, 'rb') as fh:
        return 'sha256:' + hashlib.sha256(fh.read()).hexdigest()


def signing_message(manifest: dict) -> bytes:
    return DOMAIN + _canonical({'version': manifest.get('version', ''),
                                'files': manifest.get('files', {})})


def seal(mod_dir: str, version: str = '1.0.0', require: int = 1, keys: list=None) -> dict:
    """Hash every .u file in mod_dir into a fresh, unsigned manifest."""
    return {
        'version': version,
        'created': datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'),
        'files': {f: _sha256_file(os.path.join(mod_dir, f)) for f in _module_files(mod_dir)},
        'signatures': [],
        'policy': {'require': int(require), 'keys': list(keys or [])},
    }


def _raw_from_pem(pem: bytes):
    """(32-byte Ed25519 seed, key id) from a `u2c keygen` PKCS8 PEM."""
    from cryptography.hazmat.primitives import serialization
    sk = serialization.load_pem_private_key(pem, password=None)
    seed = sk.private_bytes(serialization.Encoding.Raw, serialization.PrivateFormat.Raw,
                            serialization.NoEncryption())
    pk = sk.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    return seed, base64.b64encode(pk).decode()


def cosign(manifest: dict, private_pem: bytes) -> dict:
    """Add (or replace) this key's signature. Returns the manifest."""
    seed, key_id = _raw_from_pem(private_pem)
    sig = pubsign.sign(signing_message(manifest), seed)
    manifest['signatures'] = [s for s in manifest.get('signatures', []) if s.get('keyId') != key_id]
    manifest['signatures'].append({'keyId': key_id, 'algorithm': 'ed25519', 'value': sig})
    return manifest


def _key_hex(key_id: str):
    try:
        raw = base64.b64decode(key_id, validate=True)
    except Exception:
        return None
    return raw.hex() if len(raw) == 32 else None


def verify(mod_dir: str, manifest: dict, trust: dict) -> list:
    """Errors (empty list = accepted) for one module directory."""
    errs = []
    files = manifest.get('files')
    if not isinstance(files, dict) or not files:
        return [f'{mod_dir}/{MANIFEST}: no "files" listed']
    present = set(_module_files(mod_dir))
    for name in sorted(present - set(files)):
        errs.append(f'{mod_dir}/{name}: not listed in {MANIFEST} (added after signing?)')
    for name, want in sorted(files.items()):
        if os.path.basename(name) != name:
            errs.append(f'{mod_dir}/{MANIFEST}: "{name}" is not a file in this directory')
            continue
        p = os.path.join(mod_dir, name)
        if not os.path.isfile(p):
            errs.append(f'{p}: listed in {MANIFEST} but missing')
        elif _sha256_file(p) != want:
            errs.append(f'{p}: content does not match {MANIFEST} (changed after signing)')
    trusted = list(dict.fromkeys(trust.get('keys', []) or []))
    try:
        need = max(int(trust.get('require', 1) or 1),
                   int((manifest.get('policy') or {}).get('require', 1) or 1), 1)
    except (TypeError, ValueError):
        return errs + [f'{mod_dir}/{MANIFEST}: "require" is not an integer']
    msg = signing_message(manifest)
    good = set()
    for s in manifest.get('signatures', []) or []:
        kid = s.get('keyId', '')
        if kid not in trusted or kid in good or s.get('algorithm') != 'ed25519':
            continue
        pk = _key_hex(kid)
        if pk and pubsign.verify(s.get('value', ''), msg, pk):
            good.add(kid)
    if len(good) < need:
        errs.append(f'{mod_dir}: {len(good)} valid signature(s) from trusted keys, {need} required'
                    + ('' if trusted else ' (no keys are trusted: set "trust.keys" in config/app.json)'))
    return errs


def check_imports(files: dict, entry: str, trust: dict) -> list:
    """Verify every imported module directory (any directory other than the
    entry's that holds a resolved file). Returns error strings."""
    entry_dir = os.path.dirname(os.path.abspath(entry))
    dirs = sorted({os.path.dirname(os.path.abspath(p)) for p in files} - {entry_dir})
    errs = []
    requireSigned = bool(trust.get('requireSignedImports', False))
    for d in dirs:
        mpath = os.path.join(d, MANIFEST)
        if not os.path.isfile(mpath):
            if requireSigned:
                errs.append(f'{d}: imported module has no {MANIFEST} and trust.requireSignedImports is set')
            continue
        try:
            with open(mpath, encoding='utf-8') as fh:
                manifest = json.load(fh)
        except (OSError, ValueError) as e:
            errs.append(f'{mpath}: unreadable ({e})')
            continue
        errs.extend(verify(d, manifest, trust))
    return errs


def trust_config_for(entry: str) -> dict:
    """The importer's "trust" section from its checked-in build config."""
    from .config import find_project_root, load_build_config
    try:
        return load_build_config(find_project_root(entry)).get('trust', {}) or {}
    except Exception:
        return {}
