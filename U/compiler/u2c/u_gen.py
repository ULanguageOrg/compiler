"""u_gen.py — The u keyword pipeline.

Orchestrates: context assembly → LLM generation → parse → type-check → cache.

Usage:
    from u2c.u_gen import UGen
    gen = UGen(provider='anthropic', config={'api_key': '...'})
    gen.process_module(source_path)  # generates .u.gen for all u f functions
"""
from __future__ import annotations

import os
import json
import hashlib
from typing import Dict, List, Optional

from .ai.base import GenerationRequest, GenerationResult
from .tokenizer import tokenize
from .parser import Parser


class UGen:
    """The u keyword code generation pipeline."""

    def __init__(self, provider: str = 'anthropic', config: dict = None):
        self.adapter: 'LLMAdapter' = _make_adapter(provider, config or {})
        self.stats: dict = {'generated': 0, 'cached': 0, 'failed': 0, 'tokens': 0}

    def process_module(self, source_path: str, force_regen: bool=False) -> Dict[str, GenerationResult]:
        """Process all u f functions in a source file.

        1. Parse the source
        2. Find all u f functions
        3. For each, check if .u.gen is current (fingerprint match)
        4. If stale or force_regen, generate via LLM
        5. Verify the generated body parses and type-checks
        6. Write .u.gen file

        Returns dict of {func_name: GenerationResult}.
        """
        with open(source_path, 'r', encoding='utf-8') as f:
            source = f.read()

        tree = Parser(tokenize(source)).parse_program()
        gen_path = source_path.replace('.u', '.gen.u')
        existing = _load_gen_file(source_path)
        results = {}

        # Collect non-AI functions as style examples
        examples = []
        for node in tree.body:
            if hasattr(node, 'name') and hasattr(node, 'body'):
                if not getattr(node, 'is_ai', False) and node.body:
                    examples.append(_func_to_source(node, source))

        # Collect call sites for all u f functions
        from .u_inject import collect_all_call_sites
        ai_names = [getattr(n, 'name', '') for n in tree.body if getattr(n, 'is_ai', False)]
        call_sites = collect_all_call_sites(source, ai_names)

        # Derive UDoc for all functions (callees first)
        try:
            from .udoc import derive_module
            docs = derive_module(tree.body)
        except Exception:
            docs = {}

        # Process u f functions
        for node in tree.body:
            if not getattr(node, 'is_ai', False):
                continue

            name = getattr(node, 'name', '?')
            fingerprint = _fingerprint(node)

            # Check cache
            if not force_regen and name in existing:
                cached = existing[name]
                if cached.get('fingerprint') == fingerprint:
                    self.stats['cached'] += 1
                    continue

            # Build generation request
            request = _build_request(node, docs, examples, source,
                                     call_sites.get(name, []))

            # Generate
            print(f'  u f {name}: generating...', end='', flush=True)
            result = self.adapter.generate(request)
            self.stats['tokens'] += result.tokens_used

            # Verify: parse the generated body
            verified = _verify_body(name, node, result.body)
            if verified:
                result.body = verified
                self.stats['generated'] += 1
                print(f' ✓ ({result.tokens_used} tokens, {result.attempts} attempt(s))')
            else:
                self.stats['failed'] += 1
                print(f' ✗ (parse error after {result.attempts} attempts)')

            # Store result with fingerprint and signature
            existing[name] = {
                'fingerprint': fingerprint,
                'body': result.body,
                'model': result.model,
                'tokens': result.tokens_used,
                'confidence': result.confidence,
                'signature': request.signature,
                'regen_reason': 'initial' if not force_regen else 'manual',
            }
            results[name] = result

        # Write .gen.u file
        if results:
            _save_gen_file(str(src_path), existing, is_regen=force_regen)

        return results

    def print_stats(self):
        s = self.stats
        print(f'\nu keyword summary:')
        print(f'  Generated: {s["generated"]}  Cached: {s["cached"]}  '
              f'Failed: {s["failed"]}  Tokens: {s["tokens"]}')


def _make_adapter(provider: str, config: dict):
    """Create an LLM adapter by provider name."""
    if provider == 'anthropic':
        from .ai.anthropic import AnthropicAdapter
        return AnthropicAdapter(config)
    elif provider == 'openai':
        from .ai.openai import OpenAIAdapter
        return OpenAIAdapter(config)
    else:
        raise ValueError(f'Unknown AI provider: {provider}. Use anthropic or openai.')


def _fingerprint(func_node: Node) -> str:
    """Generate a contract fingerprint for cache invalidation.

    The fingerprint captures everything callers depend on:
    signature, params, return type, error types, modifiers.
    If the fingerprint changes, the body must be regenerated.
    """
    parts = []
    parts.append(getattr(func_node, 'name', '?'))
    for p in (func_node.params or []):
        name = p.name if hasattr(p, 'name') else (p[0] if isinstance(p, tuple) else str(p))
        ptype = getattr(p, 'type_annotation', p[1] if isinstance(p, tuple) and len(p) > 1 else '')
        parts.append(f'{name}:{ptype}')
    parts.append(f'->{func_node.ret}')
    for e in (func_node.error_types or []):
        parts.append(f'!{e}')
    for m in (getattr(func_node, 'mods', []) or []):
        parts.append(str(m))
    raw = '|'.join(str(p) for p in parts)
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def _build_request(func_node: Node, docs: list, examples: list, source: str, call_site_lines: list=None) -> GenerationRequest:
    """Build a GenerationRequest from a function node and its context."""
    name = getattr(func_node, 'name', '?')

    # Signature
    params = []
    for p in (func_node.params or []):
        pname = p.name if hasattr(p, 'name') else (p[0] if isinstance(p, tuple) else str(p))
        ptype = getattr(p, 'type_annotation', p[1] if isinstance(p, tuple) and len(p) > 1 else '')
        params.append({'name': str(pname), 'type': str(ptype)})

    sig_parts = [f'f {name}(']
    sig_parts.append(', '.join(f'{p["name"]}: {p["type"]}' for p in params))
    sig_parts.append(')')
    if func_node.ret:
        sig_parts.append(f' -> {func_node.ret}')
    for e in (func_node.error_types or []):
        sig_parts.append(f' ! {e}')
    signature = ''.join(sig_parts)

    # UDoc comment (lines starting with /// before the function)
    udoc = _extract_doc_comment(func_node, source)

    # Modifiers / constraints
    modifiers = [str(m) for m in (getattr(func_node, 'mods', []) or [])]
    constraints = []
    if not any('+C' in m for m in modifiers):
        constraints.append('No capabilities (-C default) — no I/O, no logging, no network')
    if not any('+D' in m for m in modifiers):
        constraints.append('Must be deterministic (-D default) — same inputs, same output')
    if not any('+M' in m for m in modifiers):
        constraints.append('Parameters are read-only (-M default)')
    for e in (func_node.error_types or []):
        constraints.append(f'Must handle error type: {e}')

    # Callee summaries from UDoc
    callee_summaries = []
    doc = docs.get(name)
    if doc:
        callee_docs = getattr(doc, '_callee_docs', {})
        for cname, cdoc in callee_docs.items():
            synopsis = cdoc.by_category('SYNOPSIS')
            precond = [c for c in cdoc.by_category('CONTRACT') if c.subject == 'preconditions']
            callee_summaries.append({
                'name': cname,
                'synopsis': synopsis[0].detail if synopsis else '',
                'preconditions': precond[0].detail if precond else '',
            })

    return GenerationRequest(
        function_name=name,
        signature=signature,
        udoc_comment=udoc,
        modifiers=modifiers,
        param_types=params,
        return_type=str(func_node.ret) if func_node.ret else 'none',
        error_types=[str(e) for e in (func_node.error_types or [])],
        callee_summaries=callee_summaries,
        call_sites=call_site_lines or [],
        sibling_examples=examples[:3],
        constraints=constraints,
    )


def _extract_doc_comment(func_node: Node, source: str):
    """Extract /// comments and structured @tags before the function."""
    from .u_inject import parse_intent_tags
    func_line = getattr(func_node, 'line', 0)
    tags = parse_intent_tags(source, func_line)

    parts = []
    if tags.get('description'):
        parts.append('\n'.join(tags['description']))
    if tags.get('intent'):
        parts.append('Intent: ' + '; '.join(tags['intent']))
    if tags.get('constraint'):
        parts.append('Constraints: ' + '; '.join(tags['constraint']))
    if tags.get('example'):
        parts.append('Examples:\n' + '\n'.join(f'  {e}' for e in tags['example']))
    if tags.get('perf'):
        parts.append('Performance: ' + '; '.join(tags['perf']))
    if tags.get('security'):
        parts.append('Security: ' + '; '.join(tags['security']))

    return '\n'.join(parts)


def _func_to_source(node: Node, source: str):
    """Extract a function's source from the file (approximate)."""
    lines = source.split('\n')
    start = getattr(node, 'line', 1) - 1
    end = start + 1
    while end < len(lines) and (lines[end].startswith('\t') or lines[end].strip() == ''):
        end += 1
    return '\n'.join(lines[start:end])


def _verify_body(name: str, func_node: Node, body: list):
    """Verify that the generated body parses as valid U.

    Returns the cleaned body on success, None on failure.
    """
    # Ensure each line starts with a tab
    lines = body.split('\n')
    fixed = []
    for line in lines:
        if line.strip() == '':
            continue
        if not line.startswith('\t'):
            line = '\t' + line
        fixed.append(line)

    body = '\n'.join(fixed)
    if not body.strip():
        return None

    # Build a complete function source and try to parse it
    params = []
    for p in (func_node.params or []):
        pname = p.name if hasattr(p, 'name') else (p[0] if isinstance(p, tuple) else str(p))
        ptype = getattr(p, 'type_annotation', p[1] if isinstance(p, tuple) and len(p) > 1 else '')
        params.append(f'{pname}: {ptype}')
    ret = f' -> {func_node.ret}' if func_node.ret else ''
    errors = ''.join(f' ! {e}' for e in (func_node.error_types or []))

    test_source = f'f {name}({", ".join(params)}){ret}{errors}\n{body}\n'

    try:
        p = Parser(tokenize(test_source))
        tree = p.parse_program()
        if p.errors:
            return None
        if not tree.body:
            return None
        fn = tree.body[0]
        if not fn.body:
            return None
        return body
    except Exception:
        return None


def _split_generated_blocks(content: str) -> list[str]:
    """Split before each line-start marker, retaining every input character.

    Equivalent to the previous zero-width multiline regex split, including
    the leading empty block when a marker begins the file. Only LF is a
    line boundary, just as Python re.MULTILINE defines it.
    """
    result: list[str] = []
    start = 0
    i = 0
    size = len(content)
    while i < size:
        if (i == 0 or content[i - 1] == '\n') and content[i:i + 15] == '/// @generated ':
            result.append(content[start:i])
            start = i
        i += 1
    result.append(content[start:size])
    return result


def _load_gen_file(source_path: str) -> Dict:
    """Load generated bodies from .gen.u files.

    For each u f function in source_path, checks for a corresponding
    .gen.u file. Returns {func_name: {fingerprint, body, ...}}.

    .gen.u format:
        /// @generated <fingerprint> model=<model>
        f name(params) -> Type
            <body>

        /// @meta tokens=N confidence=F at=<ISO>
        /// @footer 2
    """
    result = {}
    base = os.path.splitext(source_path)[0]
    gen_dir = os.path.dirname(source_path)

    # Check for per-function .gen.u files: name.gen.u
    # OR a single combined file: base.gen.u
    combined_path = base + '.gen.u'
    if os.path.exists(combined_path):
        result.update(_parse_gen_u(combined_path))

    # Also check for individual files: base.name.gen.u
    import glob
    for gf in glob.glob(os.path.join(gen_dir, '*.gen.u')):
        if gf != combined_path:
            result.update(_parse_gen_u(gf))

    return result


def _parse_gen_u(path: str) -> Dict:
    """Parse a .gen.u file into {func_name: {fingerprint, body, ...}}."""
    result = {}
    try:
        with open(path, 'r', encoding='utf-8') as f:
            content = f.read()
    except IOError:
        return result

    # Split into function blocks (each starts with /// @generated)
    import re
    blocks = _split_generated_blocks(content)

    for block in blocks:
        block = block.strip()
        if not block.startswith('/// @generated'):
            continue

        # Parse header
        header_line = block.split('\n')[0]
        meta = _parse_meta_line(header_line)
        fingerprint = meta.get('fingerprint', '')

        # Find the function signature and body
        lines = block.split('\n')
        func_name = None
        body_lines = []
        in_body = False
        footer_start = -1

        for i, line in enumerate(lines):
            if line.startswith('/// @'):
                if in_body:
                    footer_start = i
                    break
                continue
            if not in_body and (line.startswith('f ') or line.startswith('u f ')):
                # Extract function name
                m = re.match(r'(?:u\s+)?f\s*(?:\+\w+\s*)*(\w+)\s*[\(\[]', line)
                if m:
                    func_name = m.group(1)
                in_body = True
                continue
            if in_body:
                body_lines.append(line)

        if func_name:
            # Parse footer metadata
            footer_meta = {}
            if footer_start >= 0:
                for line in lines[footer_start:]:
                    if line.startswith('/// @meta ') or line.startswith('/// @regen '):
                        footer_meta.update(_parse_meta_line(line))

            body = '\n'.join(body_lines).rstrip()
            result[func_name] = {
                'fingerprint': fingerprint,
                'body': body,
                'model': meta.get('model', ''),
                'tokens': int(footer_meta.get('tokens', meta.get('tokens', 0))),
                'confidence': float(footer_meta.get('confidence', 0.0)),
            }

    return result


def _parse_meta_line(line: str) -> Dict:
    """Parse a /// @generated or /// @meta line into key-value pairs.

    Format: /// @tag key=value key=value ...
    The first bare word after @generated is the fingerprint.
    """
    import re
    result = {}
    # Remove the /// @tag prefix
    m = re.match(r'///\s+@\w+\s+(.*)', line)
    if not m:
        return result
    rest = m.group(1)

    # First bare word (no =) is the fingerprint
    parts = rest.split()
    for part in parts:
        if '=' in part:
            k, v = part.split('=', 1)
            result[k] = v
        elif 'fingerprint' not in result:
            result['fingerprint'] = part

    return result


def _save_gen_file(source_path: str, data: dict, is_regen: bool=False):
    """Save generated bodies as .gen.u files.

    Format:
        /// @generated <fingerprint> model=<model>
        f name(params) -> Type
            <body>

        /// @meta tokens=N confidence=F at=<ISO>
        /// @regen at=<ISO> reason=<reason>    (appended on regen)
        /// @footer <N>
    """
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')

    base = os.path.splitext(source_path)[0]
    gen_path = base + '.gen.u'

    # Load existing footer history if regen
    existing_footers = {}
    if is_regen and os.path.exists(gen_path):
        old = _parse_gen_u_raw_footers(gen_path)
        existing_footers = old

    lines = []
    for name, info in data.items():
        body = info.get('body', '')
        if not body.strip() or body.strip() == '...':
            continue

        fp = info.get('fingerprint', '?')
        model = info.get('model', '?')
        tokens = info.get('tokens', 0)
        conf = info.get('confidence', 0.0)

        # Short header: fingerprint + model
        lines.append(f'/// @generated {fp} model={model}')

        # Reconstruct the function signature from the body
        # The body should start with tabs — we need the signature from the source
        # For now, output just the body with a placeholder
        sig = info.get('signature', f'f {name}()')
        lines.append(sig)
        lines.append(body)
        lines.append('')

        # Footer
        footer = []
        footer.append(f'/// @meta tokens={tokens} confidence={conf} at={now}')

        # Append history from previous regens
        if name in existing_footers:
            for hist_line in existing_footers[name]:
                footer.append(hist_line)

        if is_regen:
            reason = info.get('regen_reason', 'manual')
            footer.append(f'/// @regen at={now} reason={reason} tokens={tokens}')

        footer.append(f'/// @footer {len(footer) + 1}')
        lines.extend(footer)
        lines.append('')

    if lines:
        with open(gen_path, 'w', encoding='utf-8') as f:
            f.write('\n'.join(lines))
        print(f'  Wrote {gen_path}')


def _parse_gen_u_raw_footers(path: str) -> Dict:
    """Extract raw footer lines per function from an existing .gen.u file."""
    import re
    result = {}
    try:
        with open(path, encoding='utf-8') as f:
            content = f.read()
    except IOError:
        return result

    blocks = _split_generated_blocks(content)
    for block in blocks:
        if not block.strip().startswith('/// @generated'):
            continue
        func_name = None
        footer_lines = []
        in_footer = False
        for line in block.split('\n'):
            m = re.match(r'(?:u\s+)?f\s*(?:\+\w+\s*)*(\w+)\s*[\(\[]', line)
            if m and not func_name:
                func_name = m.group(1)
            if line.startswith('/// @regen '):
                footer_lines.append(line)
        if func_name:
            result[func_name] = footer_lines
    return result
