"""U package manager — resolves u.json dependencies."""
import json
import os
import shutil
from pathlib import Path

def find_uproject(start: str) -> Path | None:
    """Walk up from `start` looking for u.json."""
    p = Path(start).resolve()
    while p != p.parent:
        if (p / 'u.json').exists():
            return p / 'u.json'
        p = p.parent
    return None

def load_manifest(path: str) -> dict:
    """Load and validate u.json."""
    with open(path, encoding='utf-8') as f:
        manifest = json.load(f)
    assert 'name' in manifest, "u.json must have 'name'"
    return manifest

def resolve_deps(manifest: dict, project_root: Path, stdlib_dir: Path) -> dict:
    """Resolve all dependencies to file paths.
    Returns {module_name: [file_paths]}."""
    resolved = {}
    deps = manifest.get('deps', {})
    
    for name, spec in deps.items():
        if spec == 'stdlib':
            # Find matching stdlib file
            candidates = [
                stdlib_dir / f'{name}.u',
                stdlib_dir / f'{name.capitalize()}.u',
                stdlib_dir / f'{name.upper()}.u',
            ]
            for c in candidates:
                if c.exists():
                    resolved[name] = [str(c)]
                    break
        elif spec.startswith('./') or spec.startswith('../'):
            # Relative path
            target = project_root / spec
            if target.is_file():
                resolved[name] = [str(target)]
            elif target.is_dir():
                resolved[name] = [str(f) for f in target.glob('*.u')]
        elif spec.startswith('github:'):
            # GitHub dependency — resolve to .u_modules/
            modules_dir = project_root / '.u_modules' / name
            if modules_dir.exists():
                resolved[name] = [str(f) for f in modules_dir.glob('**/*.u')]
            else:
                # Would need git clone here — mark as unresolved
                resolved[name] = []
    
    return resolved

def collect_project_files(manifest_path: str) -> tuple[dict, list]:
    """Collect all .u files for a project: entry + dependencies.
    Returns (files_dict, errors)."""
    manifest = load_manifest(manifest_path)
    project_root = Path(manifest_path).parent
    stdlib_dir = Path(__file__).parent.parent / 'stdlib'
    
    errors = []
    files = {}
    
    # Entry point
    entry = manifest.get('entry', 'src/main.u')
    entry_path = project_root / entry
    if entry_path.exists():
        files[str(entry_path)] = entry_path.read_text()
    else:
        errors.append(f"Entry point not found: {entry}")
    
    # Dependencies
    resolved = resolve_deps(manifest, project_root, stdlib_dir)
    for name, paths in resolved.items():
        if not paths:
            errors.append(f"Unresolved dependency: {name}")
            continue
        for p in paths:
            if p not in files:
                files[p] = Path(p).read_text()
    
    return files, errors
