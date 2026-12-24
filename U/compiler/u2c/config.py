"""
u2c.config — load and merge project configuration files.

Load order (plan.md):
    1. u/config/U.json           — U framework defaults (if present)
    2. plugin configs             — from plugins/ manifest, in order
    3. config/app.json            — the app's own config
    4. .local/app.json            — gitignored secrets/overrides
    5. configFiles from app.json  — explicit includes

All files are JSON with /* block */ and // line comments stripped.
Each layer Tree-merges over the previous: scalars replace, objects merge
at every level, lists append (deduped).

Returns a dict (Python) representing the merged config tree, usable by
the compiler for namespace validation and capability checking.
"""

import json
import os
import json
import re

from .json_comments import strip_json_comments


def deep_merge(base: dict, overlay: dict) -> dict:
    """Recursively merge overlay into base. Scalars replace, dicts merge."""
    result = dict(base)
    for k, v in overlay.items():
        if k in result and isinstance(result[k], dict) and isinstance(v, dict):
            result[k] = deep_merge(result[k], v)
        else:
            result[k] = v
    return result


def load_json_file(path: str) -> dict:
    """Load a JSON file with comments. Returns {} if not found."""
    if not os.path.isfile(path):
        return {}
    try:
        text = open(path, 'r', encoding='utf-8').read()
        stripped = strip_json_comments(text)
        return json.loads(stripped) if stripped.strip() else {}
    except (json.JSONDecodeError, OSError):
        return {}


def find_project_root(start_path: str) -> str:
    """Walk up from start_path looking for config/app.json or .local/.
    Returns the project root, or the directory of start_path."""
    d = os.path.abspath(start_path)
    fallback = d if os.path.isdir(d) else os.path.dirname(d)
    if os.path.isfile(d):
        d = os.path.dirname(d)
    for _ in range(10):  # max 10 levels up
        if (os.path.isdir(os.path.join(d, 'config'))
                or os.path.isdir(os.path.join(d, '.local'))
                or os.path.isdir(os.path.join(d, 'src'))):
            return d
        parent = os.path.dirname(d)
        if parent == d:
            break
        d = parent
    return fallback


# Which layers a BUILD may read. Deliberately stops before `.local/`:
#   * .local/ is gitignored, so it does not exist on CI or a fresh checkout --
#     a type inferred from it would differ per machine, which is not a type.
#   * compiling against secrets risks baking them into the binary.
# `.local/` is still READ at runtime, and its COMPLETENESS is checked against
# the manifest the build derives -- that check is what tells a developer which
# values they still have to supply. Determining types and checking completeness
# are different jobs, and only the second may look at secrets.
BUILD_LAYERS = ('framework', 'plugins', 'app')
RUNTIME_LAYERS = BUILD_LAYERS + ('local',)


def _layer_paths(project_root: str):
    """The config stack, in merge order, as (layer-name, path) pairs."""
    out = [('framework', os.path.join(project_root, 'u', 'config', 'U.json'))]
    plugins_dir = os.path.join(project_root, 'plugins')
    if os.path.isdir(plugins_dir):
        for name in sorted(os.listdir(plugins_dir)):
            out.append(('plugins',
                        os.path.join(plugins_dir, name, 'config', 'plugin.json')))
    out.append(('app', os.path.join(project_root, 'config', 'app.json')))
    out.append(('local', os.path.join(project_root, '.local', 'app.json')))
    return out


def load_config_layers(project_root: str, layers: list) -> dict:
    """Merge only the named layers. Used to keep build and runtime apart."""
    config = {}
    for layer, path in _layer_paths(project_root):
        if layer in layers:
            config = deep_merge(config, load_json_file(path))
    return config


def load_build_config(project_root: str) -> dict:
    """Checked-in layers only -- what the COMPILER may see."""
    return load_config_layers(project_root, BUILD_LAYERS)


def load_runtime_config(project_root: str) -> dict:
    """Everything, including secrets -- what the PROGRAM sees."""
    return load_config_layers(project_root, RUNTIME_LAYERS)


def config_path_get(config: dict, dotted: str):
    """Walk a dotted config path (`db.main`), or None if any segment is absent."""
    node = config
    for seg in (dotted or '').split('.'):
        if not isinstance(node, dict) or seg not in node:
            return None
        node = node[seg]
    return node


def required_keys_for(fields: dict, defaults: dict) -> list:
    """Which of a config type's fields a developer MUST supply: every field
    without a default. A field with a default is not the developer's problem,
    so it is deliberately absent from the manifest."""
    return sorted(k for k in fields if defaults.get(k) is None)


# ── The engine lockfile ──────────────────────────────────────────────
# A config file can name which engine a connection uses, which is convenient --
# but the engine decides what SQL the compiler EMITS. Without a record, editing
# a JSON file would silently change generated code with no diff in the repo.
#
# So the resolution is COMMITTED, the same way `schema pull` commits generated
# Base classes: the derived fact lives in the repo, and a change to it shows up
# in review. That is what package lockfiles are for, and it is why config-driven
# engine selection is safe here rather than action at a distance.
LOCKFILE_NAME = 'u.lock.json'


def lockfile_path(project_root: str) -> str:
    return os.path.join(project_root, LOCKFILE_NAME)


def resolve_bindings(bindings: dict, build_config: dict) -> dict:
    """bindings: [(config_path, declared_type)] -> the fact worth locking.
    Records the declared type AND the engine string the config claimed, because
    a drift in either changes what gets compiled."""
    out = {}
    for path, declared in sorted(set(bindings)):
        node = config_path_get(build_config, path) or {}
        engine = ''
        if isinstance(node, dict):
            engine = str(node.get('engine', '') or '').lower()
        out[path] = {'type': declared, 'engine': engine}
    return out


def read_lockfile(project_root: str) -> dict:
    data = load_json_file(lockfile_path(project_root))
    return data.get('connections', {}) if isinstance(data, dict) else {}


def write_lockfile(project_root: str, resolved: dict) -> str:
    path = lockfile_path(project_root)
    payload = {
        '_comment': ('Generated by u2c. Records which engine each config '
                     'binding resolved to, so a config change that alters '
                     'generated SQL appears as a diff. Commit this file.'),
        'version': 1,
        'connections': resolved,
    }
    with open(path, 'w', encoding='utf-8') as fh:
        json.dump(payload, fh, indent=2, sort_keys=True)
        fh.write('\n')
    return path


def lockfile_drift(previous: dict, resolved: dict) -> list:
    """Human-readable differences between the committed lock and this build.
    Reported rather than silently rewritten: a changed engine means the emitted
    SQL changed, which someone should see."""
    msgs = []
    for path in sorted(set(previous) | set(resolved)):
        was, now = previous.get(path), resolved.get(path)
        if was is None:
            msgs.append(f"+ {path}: new binding -> {now.get('type')}"
                        f" (engine '{now.get('engine') or 'unspecified'}')")
        elif now is None:
            msgs.append(f"- {path}: binding removed (was {was.get('type')})")
        else:
            if was.get('engine') != now.get('engine'):
                msgs.append(f"! {path}: engine '{was.get('engine') or 'unspecified'}'"
                            f" -> '{now.get('engine') or 'unspecified'}'"
                            f" — this changes the SQL that gets emitted")
            if was.get('type') != now.get('type'):
                msgs.append(f"! {path}: type {was.get('type')} -> {now.get('type')}")
    return msgs


def missing_local_values(required: dict, runtime_config: dict) -> list:
    """required: {config_path: [key, ...]} -> which values are still unsupplied.
    This is the check that tells a developer what to put in `.local/`, and it is
    the ONLY place secrets are consulted -- determining types never is."""
    out = []
    for path in sorted(required):
        node = config_path_get(runtime_config, path)
        for key in required[path]:
            if not isinstance(node, dict) or node.get(key) in (None, ''):
                out.append(f"{path}.{key}")
    return out


def load_project_config(project_root: str) -> dict:
    """Load and merge the full config stack for a project.

    Returns the merged config dict and a list of warnings.
    """
    config = {}
    warnings = []

    # 1. U framework defaults
    u_config = os.path.join(project_root, 'u', 'config', 'U.json')
    config = deep_merge(config, load_json_file(u_config))

    # 2. Plugin configs (from plugins/ directory, alphabetical)
    plugins_dir = os.path.join(project_root, 'plugins')
    if os.path.isdir(plugins_dir):
        for name in sorted(os.listdir(plugins_dir)):
            plugin_cfg = os.path.join(plugins_dir, name, 'config', 'plugin.json')
            config = deep_merge(config, load_json_file(plugin_cfg))

    # 3. App config
    app_cfg = os.path.join(project_root, 'config', 'app.json')
    config = deep_merge(config, load_json_file(app_cfg))

    # 4. Local overrides (secrets)
    local_cfg = os.path.join(project_root, '.local', 'app.json')
    config = deep_merge(config, load_json_file(local_cfg))

    return config, warnings


def extract_module_names(config: dict) -> set:
    """Extract the set of module names from the config.
    Top-level keys that are PascalCase are module names."""
    modules = set()
    for key in config:
        if key and key[0].isupper():
            modules.add(key)
    return modules
