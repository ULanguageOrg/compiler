"""u registry — git-based package registry, no server needed.

The registry is a GitHub repo (ULanguageOrg/packages) with a JSON index.
No server to run, no account to create. Publishing = git push.

Package format (u.json):
    {
        "name": "my-package",
        "version": "1.0.0",
        "description": "What it does",
        "author": "Name <email>",
        "license": "MIT",
        "main": "src/lib.u",
        "repository": "https://github.com/user/repo",
        "deps": { "crypto": "^1.0.0" },
        "scripts": { "test": "u test", "build": "u build src/main.u" },
        "keywords": ["http", "server"]
    }

Install sources (checked in order):
    1. Registry index (packages.json from GitHub)
    2. Git URL (git+https://github.com/user/repo)
    3. Local path (file:../my-lib)
"""

import json
import os
import hashlib
import subprocess
import sys
import tarfile
from pathlib import Path
from urllib.request import urlopen, Request
from urllib.error import URLError

REGISTRY_REPO = 'ULanguageOrg/packages'
REGISTRY_URL = f'https://raw.githubusercontent.com/{REGISTRY_REPO}/main'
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
    with open(path, encoding='utf-8') as f:
        manifest = json.load(f)
    for field in ('name', 'version'):
        if field not in manifest:
            raise ValueError(f'u.json missing required field: {field}')
    return manifest


# ── Registry index ─────────────────────────────────────────────────

def _fetch_index():
    """Fetch the package index from GitHub."""
    try:
        req = Request(f'{REGISTRY_URL}/packages.json',
                      headers={'User-Agent': 'u'})
        with urlopen(req, timeout=5) as resp:
            return json.loads(resp.read())
    except (URLError, OSError, json.JSONDecodeError):
        return {}


# ── Commands ───────────────────────────────────────────────────────

def cmd_search(argv):
    """Search the package registry."""
    import argparse
    parser = argparse.ArgumentParser(prog='u search')
    parser.add_argument('query', help='Search term')
    args = parser.parse_args(argv)

    index = _fetch_index()
    if not index:
        print(f'Registry not reachable. Browse at https://github.com/{REGISTRY_REPO}')
        return 1

    matches = []
    q = args.query.lower()
    for name, info in index.items():
        if (q in name.lower()
            or q in info.get('description', '').lower()
            or any(q in k for k in info.get('keywords', []))):
            matches.append((name, info))

    if not matches:
        print(f'No packages matching "{args.query}".')
        return 0

    for name, info in sorted(matches):
        ver = info.get('version', '?')
        desc = info.get('description', '')
        print(f'  {name}@{ver}  —  {desc}')
    print(f'\n{len(matches)} package(s) found.')
    return 0


def cmd_add(argv):
    """Add a dependency to the project."""
    import argparse
    parser = argparse.ArgumentParser(prog='u add')
    parser.add_argument('packages', nargs='+', help='Package names or git URLs')
    args = parser.parse_args(argv)

    project = find_project()
    if not project:
        print('No u.json found. Run `u init` first.', file=sys.stderr)
        return 1

    manifest = load_manifest(project)
    deps = manifest.setdefault('deps', {})

    for pkg in args.packages:
        if pkg.startswith('git+') or pkg.startswith('https://'):
            # Git URL
            name = pkg.rstrip('/').rsplit('/', 1)[-1].replace('.git', '')
            deps[name] = pkg
            print(f'  + {name} → {pkg}')
        elif '@' in pkg:
            name, version = pkg.rsplit('@', 1)
            deps[name] = version
            print(f'  + {name}@{version}')
        else:
            deps[pkg] = '*'
            print(f'  + {pkg}@latest')

    with open(project, 'w', encoding='utf-8') as f:
        json.dump(manifest, f, indent=2, ensure_ascii=False)
        f.write('\n')

    print(f'Updated {project}')
    return 0


def cmd_install(argv):
    """Install dependencies from u.json."""
    import argparse
    parser = argparse.ArgumentParser(prog='u install')
    parser.add_argument('package', nargs='?', help='Specific package (default: all from u.json)')
    args = parser.parse_args(argv)

    project = find_project()
    if not project:
        print('No u.json found.', file=sys.stderr)
        return 1

    manifest = load_manifest(project)
    deps = manifest.get('deps', {})

    if args.package:
        deps = {args.package: deps.get(args.package, '*')}

    if not deps:
        print('No dependencies to install.')
        return 0

    u_modules = project.parent / 'u_modules'
    u_modules.mkdir(exist_ok=True)

    index = _fetch_index()

    for name, spec in deps.items():
        print(f'Installing {name}...')
        if spec.startswith('git+') or spec.startswith('https://'):
            _install_git(name, spec, u_modules)
        elif name in index:
            _install_registry(name, index[name], u_modules)
        else:
            print(f'  Package "{name}" not found in registry.')
            print(f'  Try: u add git+https://github.com/user/{name}')

    print(f'\nInstalled to {u_modules}/')
    return 0


def _install_git(name, url, dest):
    """Install a package from a git URL."""
    url = url.replace('git+', '')
    pkg_dir = dest / name
    if pkg_dir.exists():
        print(f'  Updating {name}...')
        subprocess.run(['git', '-C', str(pkg_dir), 'pull', '--no-rebase'],
                       capture_output=True)
    else:
        subprocess.run(['git', 'clone', '--depth', '1', url, str(pkg_dir)],
                       capture_output=True)
    print(f'  Installed {name} → {pkg_dir}')


def _install_registry(name, info, dest):
    """Install a package from the registry."""
    repo = info.get('repository', '')
    if repo:
        _install_git(name, repo, dest)
    else:
        print(f'  No repository URL for {name}.')


def cmd_publish(argv):
    """Publish a package — creates a tarball and shows how to register it."""
    import argparse
    parser = argparse.ArgumentParser(prog='u publish')
    parser.add_argument('--dry-run', action='store_true')
    args = parser.parse_args(argv)

    project = find_project()
    if not project:
        print('No u.json found.', file=sys.stderr)
        return 1

    manifest = load_manifest(project)
    root = project.parent
    name = manifest['name']
    version = manifest['version']

    files = _collect_files(root)
    integrity = _compute_integrity(root, files)

    print(f'Package: {name}@{version}')
    print(f'Files:   {len(files)}')
    print(f'SHA256:  {integrity}')

    if args.dry_run:
        print('\nWould publish:')
        for f in files:
            print(f'  {f}')
        return 0

    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    tarball = CACHE_DIR / f'{name}-{version}.tar.gz'
    with tarfile.open(tarball, 'w:gz') as tar:
        for f in files:
            tar.add(root / f, arcname=f'{name}-{version}/{f}')

    print(f'\nTarball: {tarball}')
    print(f'\nTo register in the index:')
    print(f'  1. Fork https://github.com/{REGISTRY_REPO}')
    print(f'  2. Add to packages.json:')
    entry = {
        'version': version,
        'description': manifest.get('description', ''),
        'repository': manifest.get('repository', ''),
        'keywords': manifest.get('keywords', []),
    }
    print(f'     "{name}": {json.dumps(entry)}')
    print(f'  3. Open a PR')
    print(f'\nOr share directly:')
    print(f'  u add git+{manifest.get("repository", "https://github.com/you/" + name)}')

    return 0


def _collect_files(root):
    files = []
    for p in sorted(root.rglob('*')):
        if p.is_file():
            rel = str(p.relative_to(root))
            if any(skip in rel for skip in ['.git', 'node_modules', '__pycache__', 'u_modules', '.DS_Store']):
                continue
            files.append(rel)
    return files


def _compute_integrity(root, files):
    h = hashlib.sha256()
    for f in sorted(files):
        h.update((root / f).read_bytes())
    return h.hexdigest()[:16]
