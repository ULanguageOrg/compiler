"""u_inject.py — Inject .gen.u bodies into U source for compilation.

When a u f function has a cached body in a .gen.u file, this module
rewrites the source to include that body, so the compiler sees
a complete function that can be type-checked and code-generated.

The injection is source-level: we find the `u f name(...)` line,
locate its body (typically `...` or empty), and replace it with
the cached body from .gen.u.

The injected source is NOT written back to disk — it's passed
directly to the compiler. The original .u file stays untouched.
"""
import os
import re


def inject_gen_bodies(source: str, source_path: str) -> str:
    """Inject .gen.u bodies into source, returning modified source."""
    try:
        from .u_gen import _load_gen_file
        gen_data = _load_gen_file(source_path)
    except Exception:
        return source

    if not gen_data:
        return source

    lines = source.split('\n')
    result = []
    i = 0
    injected = 0

    while i < len(lines):
        line = lines[i]
        stripped = line.lstrip()
        func_name = _parse_u_f_line(stripped)

        if func_name and func_name in gen_data:
            cached = gen_data[func_name]
            body = cached.get('body', '')

            if body and body.strip() not in ('', '...'):
                # Output the signature line
                result.append(line)
                i += 1

                # Skip existing body (tabbed lines or blank)
                while i < len(lines):
                    next_line = lines[i]
                    if next_line.strip() == '' or next_line.startswith('\t'):
                        i += 1
                    else:
                        break

                # Inject the cached body
                for body_line in body.split('\n'):
                    if body_line.strip():
                        result.append(body_line)

                injected += 1
                continue

        result.append(line)
        i += 1

    return '\n'.join(result)


def _parse_u_f_line(line: str):
    """Extract function name from a 'u f name(...)' line."""
    m = re.match(r'^u\s+f\s*(?:\+\w+\s*)*(\w+)\s*[\(\[]', line)
    if m:
        return m.group(1)
    m = re.match(r'^u\s+a\s+f\s*(?:\+\w+\s*)*(\w+)\s*[\(\[]', line)
    if m:
        return m.group(1)
    return None


def collect_call_sites(source: str, func_name: str) -> list:
    """Collect all lines where func_name is called in the source."""
    sites = []
    for line in source.split('\n'):
        stripped = line.strip()
        if stripped.startswith('u f ') or stripped.startswith('f '):
            continue
        if stripped.startswith('///') or stripped.startswith('//'):
            continue
        if func_name + '(' in stripped:
            sites.append(stripped)
    return sites


def collect_all_call_sites(source: str, ai_func_names: list) -> dict:
    """Collect call sites for all u f functions in one pass."""
    result = {name: [] for name in ai_func_names}
    for line in source.split('\n'):
        stripped = line.strip()
        if stripped.startswith('u f ') or stripped.startswith('f '):
            continue
        if stripped.startswith('///') or stripped.startswith('//'):
            continue
        for name in ai_func_names:
            if name + '(' in stripped:
                result[name].append(stripped)
    return result


def parse_intent_tags(source: str, func_line: int) -> dict:
    """Parse structured /// @tag comments above a function.

    Returns {category: [values]} for tags like:
        /// @intent Rank by relevance
        /// @constraint False positive rate under 1%
        /// @example search("red") => [Product{...}]
        /// @perf Under 100ms for 10K items
        /// @security Never expose internal IDs

    Also captures plain /// comments as 'description'.
    """
    lines = source.split('\n')
    tags = {'description': []}
    i = func_line - 2  # 0-indexed, line before function

    while i >= 0:
        line = lines[i].strip()
        if line.startswith('/// @'):
            # Parse @tag value
            m = re.match(r'///\s+@(\w+)\s+(.*)', line)
            if m:
                tag, value = m.group(1), m.group(2).strip()
                tags.setdefault(tag, []).append(value)
        elif line.startswith('///'):
            # Plain doc comment
            tags['description'].insert(0, line[3:].strip())
        else:
            break
        i -= 1

    return tags
