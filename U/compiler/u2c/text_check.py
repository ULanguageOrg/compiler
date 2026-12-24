"""
u2c.text_check — locale bundle completeness (turn 17).

At build time, for every key in the default language (en.json), every
other language file must have the same key. A missing key or a
{{placeholder}} that doesn't match the default's placeholders is a
compile error.

Text bundles: src/text/<Module>/<lang>.json
"""

import json
import os
import re


PLACEHOLDER_RE = re.compile(r'\{\{\s*([a-zA-Z_][a-zA-Z0-9_]*)\s*\}\}')


def _flatten_keys(tree: dict, prefix: str=''):
    """Flatten a nested dict into dotted key paths → value."""
    result = {}
    if isinstance(tree, dict):
        for k, v in tree.items():
            key = f'{prefix}.{k}' if prefix else k
            if isinstance(v, dict):
                result.update(_flatten_keys(v, key))
            else:
                result[key] = v
    return result


def placeholders_in(text: str):
    """Return the set of {{placeholder}} names in a string."""
    if not isinstance(text, str):
        return set()
    return set(PLACEHOLDER_RE.findall(text))


def check_bundle_completeness(text_dir: str, default_lang: str='en'):
    """Check all locale bundles under text_dir for completeness.

    text_dir: src/text — contains <Module>/<lang>.json files.
    Returns a list of error strings (empty = all complete).
    """
    errors = []
    if not os.path.isdir(text_dir):
        return errors

    for module in sorted(os.listdir(text_dir)):
        module_dir = os.path.join(text_dir, module)
        if not os.path.isdir(module_dir):
            continue

        # Load all lang files in this module
        bundles = {}
        for fn in os.listdir(module_dir):
            if fn.endswith('.json'):
                lang = fn[:-5]  # strip .json
                path = os.path.join(module_dir, fn)
                try:
                    bundles[lang] = json.loads(open(path).read())
                except (json.JSONDecodeError, OSError) as e:
                    errors.append(f'{module}/{fn}: invalid JSON ({e})')

        if default_lang not in bundles:
            continue  # no default to check against

        default_keys = _flatten_keys(bundles[default_lang])

        for lang, bundle in bundles.items():
            if lang == default_lang:
                continue
            lang_keys = _flatten_keys(bundle)

            # 1. Missing keys
            for key in default_keys:
                if key not in lang_keys:
                    errors.append(
                        f'{module}/{lang}.json: missing key "{key}" '
                        f'(present in {default_lang}.json)')

            # 2. Placeholder mismatch
            for key in default_keys:
                if key not in lang_keys:
                    continue
                default_ph = placeholders_in(default_keys[key])
                lang_ph = placeholders_in(lang_keys[key])
                if default_ph != lang_ph:
                    missing = default_ph - lang_ph
                    extra = lang_ph - default_ph
                    detail = []
                    if missing:
                        detail.append(f'missing {{{{{"}}, {{".join(sorted(missing))}}}}}')
                    if extra:
                        detail.append(f'unexpected {{{{{"}}, {{".join(sorted(extra))}}}}}')
                    errors.append(
                        f'{module}/{lang}.json: key "{key}" placeholder mismatch — '
                        f'{"; ".join(detail)}')

    return errors
