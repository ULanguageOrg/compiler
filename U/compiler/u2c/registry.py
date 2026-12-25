"""u2c registry — package publishing and search.

Package format (u.json):
    {
        "name": "my-package",
        "version": "1.0.0",
        "description": "What it does",
        "author": "Name <email>",
        "license": "MIT",
        "main": "src/lib.u",
        "deps": {
            "crypto": "^1.0.0",
            "encoding": "^1.0.0"
        },
        "scripts": {
            "test": "u2c test",
            "build": "u2c build src/main.u -o dist/app"
        },
        "keywords": ["http", "server"],
        "repository": "https://github.com/user/repo"
    }

Registry: https://registry.ulanguage.org (planned)
Local cache: ~/.u/packages/
"""

import json
import os
import hashlib
import tarfile
import tempfile
from pathlib import Path


REGISTRY_URL = 'https://registry.ulanguage.org'
CACHE_DIR = Path.home() / '.u' / 'packages'


def find_project(start=None):
    """Find u.json walking up from start directory."""
    d = Path(start or os.getcwd()).resolve()
    while True:
        candidate = d / 'u.json'
        if candidate.exists():
            return candidate
        parent = d.parent
        if parent == d:
            return None
        d = parent


def load_manifest(path):
    """Load and validate a u.json manifest."""
    with open(path, encoding='utf-8') as f:
        manifest = json.load(f)
    required = ['name', 'version']
    for field in required:
        if field not in manifest:
            raise ValueError(f'u.json missing required field: {field}')
    return manifest


def cmd_publish(argv):
    """Publish a package to the registry."""
    import argparse
    parser = argparse.ArgumentParser(prog='u2c publish')
    parser.add_argument('--dry-run', action='store_true', help='Show what would be published')
    parser.add_argument('--registry', default=REGISTRY_URL)
    args = parser.parse_args(argv)

    project = find_project()
    if not project:
        print('No u.json found. Run `u2c init` first.', file=__import__('sys').stderr)
        return 1

    manifest = load_manifest(project)
    root = project.parent
    name = manifest['name']
    version = manifest['version']

    # Collect files
    files = _collect_files(root)
    if not files:
        print('No .u files found to publish.', file=__import__('sys').stderr)
        return 1

    # Compute integrity
    integrity = _compute_integrity(root, files)

    print(f'Package: {name}@{version}')
    print(f'Files:   {len(files)}')
    print(f'SHA256:  {integrity}')

    if args.dry_run:
        print('\nWould publish:')
        for f in files:
            print(f'  {f}')
        return 0

    # Create tarball
    tarball = _create_tarball(root, files, name, version)
    print(f'Tarball: {tarball} ({os.path.getsize(tarball)} bytes)')

    # TODO: upload to registry
    print(f'\nRegistry upload not yet implemented.')
    print(f'Share the tarball directly, or push to a git repository.')
    print(f'Install from git: u2c install {manifest.get("repository", "https://github.com/...")}`')

    return 0


def cmd_search(argv):
    """Search the package registry."""
    import argparse
    parser = argparse.ArgumentParser(prog='u2c search')
    parser.add_argument('query', help='Search term')
    args = parser.parse_args(argv)

    # TODO: search the registry
    print(f'Searching for "{args.query}"...')
    print('Registry not yet available. Browse packages at https://ulanguage.org/packages')
    return 0


def cmd_add(argv):
    """Add a dependency to the project."""
    import argparse
    parser = argparse.ArgumentParser(prog='u2c add')
    parser.add_argument('packages', nargs='+', help='Package names to add')
    args = parser.parse_args(argv)

    project = find_project()
    if not project:
        print('No u.json found.', file=__import__('sys').stderr)
        return 1

    manifest = load_manifest(project)
    deps = manifest.setdefault('deps', {})

    for pkg in args.packages:
        if '@' in pkg:
            name, version = pkg.rsplit('@', 1)
        else:
            name, version = pkg, '*'
        deps[name] = version
        print(f'  + {name}@{version}')

    with open(project, 'w', encoding='utf-8') as f:
        json.dump(manifest, f, indent=2, ensure_ascii=False)
        f.write('\n')

    print(f'Updated {project}')
    return 0


def _collect_files(root):
    """Collect publishable files (u.json + *.u + README*)."""
    files = []
    for pattern in ['u.json', 'README*', 'LICENSE*', 'CHANGELOG*']:
        for p in root.glob(pattern):
            if p.is_file():
                files.append(str(p.relative_to(root)))
    for p in sorted(root.rglob('*.u')):
        rel = str(p.relative_to(root))
        if not any(skip in rel for skip in ['node_modules', '.git', '__pycache__', 'dist']):
            files.append(rel)
    return files


def _compute_integrity(root, files):
    """SHA256 of sorted file contents."""
    h = hashlib.sha256()
    for f in sorted(files):
        path = root / f
        h.update(path.read_bytes())
    return h.hexdigest()[:16]


def _create_tarball(root, files, name, version):
    """Create a .tar.gz package."""
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    tarball = CACHE_DIR / f'{name}-{version}.tar.gz'
    with tarfile.open(tarball, 'w:gz') as tar:
        for f in files:
            tar.add(root / f, arcname=f'{name}-{version}/{f}')
    return str(tarball)
