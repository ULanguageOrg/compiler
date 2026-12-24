"""udoc.py — Derive structured documentation from U function ASTs.

No LLM. No transformer. Pure AST walk → structured facts → template.

Each "hook" is an AST visitor that extracts one category of facts.
More hooks = more facts = richer docs. Each hook is independent —
adding a new one never breaks existing ones. The hooks are ordered
from cheapest to most expensive, but all are O(AST size).

Fact categories (each has a dedicated hook):
  SIGNATURE  — param types, return type, error types, modifiers
  PURITY     — is the function -C -D? does the body confirm it?
  READS      — which fields of which params are accessed
  WRITES     — which bindings are mutated, via << or assignment
  GUARDS     — conditions that trigger early return or throw
  THROWS     — which error types and under what conditions
  CALLS      — which functions are called and with what
  RETURNS    — what the return value is derived from
  TRANSACTION — << ( ) blocks, which objects participate
  ITERATES   — what collections are iterated and how
  BOUNDS     — are all loops bounded? what are the bounds?
  CAPTURES   — what does a closure/lambda capture from outer scope?
  PATTERNS   — recognized idioms: guard-and-throw, accumulate,
               fan-out, snapshot-compare, etc.
  NULLCHECK  — does it handle +N properly? where?
  COMPLEXITY — branch count, nesting depth, statement count
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import List, Optional, Dict, Set

# Standard attribute list for recursive AST walks.
# Every extract function uses this to traverse all child nodes.
_RECURSE_ALL = ('body','then','else_','stmts','cases','items',
                'expr','left','right','lhs','rhs','args','elements',
                'callee','func','receiver','obj','object','target','value')


@dataclass
class Fact:
    """One provable statement about a function."""
    category: str
    subject: str
    detail: str
    line: int = 0
    confidence: str = 'proven'  # 'proven' or 'inferred'


@dataclass
class UDoc:
    """Structured documentation derived from a function AST."""
    name: str
    params: List[dict]
    returns: Optional[str]
    error_types: List[str]
    facts: List[Fact] = field(default_factory=list)
    _seen: Set[tuple] = field(default_factory=set, repr=False)

    def add(self, category: str, subject: str, detail: str, line: int=0, confidence: float='proven'):
        key = (category, subject, detail)
        if key not in self._seen:
            self._seen.add(key)
            self.facts.append(Fact(category, subject, detail, line, confidence))

    def by_category(self, cat: str):
        return [f for f in self.facts if f.category == cat]


# ── Hook registry — hierarchical ─────────────────────────────────────
#
# Hooks run in tiers. A higher tier can read facts from lower tiers.
#
#   Tier 0: SIGNATURE  — extracted from the function declaration alone
#   Tier 1: BODY       — single-function AST walk (reads, writes, guards, etc.)
#   Tier 2: INFERRED   — modifier inference from body + callees' known facts
#   Tier 3: PATTERNS   — cross-cutting patterns composed from lower tiers
#
# Within a tier, hooks run in registration order.

_hooks_by_tier = {0: [], 1: [], 2: [], 3: [], 4: []}

def hook(tier: int=1):
    """Register an analysis hook at a tier. Default tier 1 (body analysis)."""
    def decorator(fn: Node):
        _hooks_by_tier[tier].append(fn)
        return fn
    return decorator


def derive(func_node: Node, callee_docs: list=None) -> UDoc:
    """Run all registered hooks against a function AST.
    
    callee_docs: optional dict {name: UDoc} of already-derived docs
    for functions this one calls. Used by tier-2 hooks to infer
    modifiers from callees without re-walking them.
    """
    doc = UDoc(
        name=getattr(func_node, 'name', '?'),
        params=[],
        returns=getattr(func_node, 'ret', None),
        error_types=getattr(func_node, 'error_types', []) or [],
    )
    doc._callee_docs = callee_docs or {}
    for tier in sorted(_hooks_by_tier.keys()):
        for h in _hooks_by_tier[tier]:
            try:
                h(doc, func_node)
            except Exception:
                pass  # hooks must not crash the compiler
    return doc


def derive_module(func_nodes: list) -> Dict[str, 'UDoc']:
    """Derive UDoc for all functions in a module, in topological order.
    
    Callees are analyzed before callers, so callers' tier-2 hooks can
    see callees' inferred modifiers. This is the right order for:
    - Modifier propagation (+C, +D tainting upward through call graph)
    - u keyword context assembly (callee summaries before caller generation)
    - KV cache efficiency (stable callee facts cached, caller facts appended)
    """
    # Build call graph
    name_to_node = {}
    calls = {}  # name -> set of callee names
    for fn in func_nodes:
        name = getattr(fn, 'name', None)
        if name:
            name_to_node[name] = fn
            callees = set()
            _collect_call_names(fn, callees)
            calls[name] = callees

    # Topological sort (Kahn's algorithm)
    order = _topo_sort(set(name_to_node.keys()), calls)

    # Derive in order: callees first
    docs = {}
    for name in order:
        fn = name_to_node.get(name)
        if fn:
            callee_docs = {c: docs[c] for c in calls.get(name, set()) if c in docs}
            docs[name] = derive(fn, callee_docs)

    return docs


def _collect_call_names(node: Node, out: list):
    """Walk AST and collect names of called functions."""
    if node is None:
        return
    kind = getattr(node, 'kind', '')
    if kind == 'Call':
        callee = getattr(node, 'callee', getattr(node, 'func', None))
        name = _expr_str(callee)
        if name and name != '?' and '.' not in name:
            out.add(name)
    for a in ('body', 'then', 'else_', 'stmts', 'cases', 'items',
                 'args', 'elements', 'left', 'right', 'expr', 'value',
                 'target', 'callee', 'receiver'):
        child = getattr(node, a, None)
        if isinstance(child, list):
            for c in child:
                _collect_call_names(c, out)
        elif child is not None and hasattr(child, 'kind'):
            _collect_call_names(child, out)


def _topo_sort(names: list, edges: list):
    """Kahn's topological sort. Returns leaves-first order."""
    # Build in-degree (only for names we know about)
    in_deg = {n: 0 for n in names}
    for n, callees in edges.items():
        for c in callees:
            if c in in_deg:
                in_deg[c] = in_deg.get(c, 0)  # callee exists
    # Recalc: edge from caller -> callee means callee should come first
    # So reverse: callee has in-edge from caller
    in_deg = {n: 0 for n in names}
    for caller, callees in edges.items():
        if caller in names:
            for c in callees:
                if c in names:
                    in_deg[caller] = in_deg.get(caller, 0) + 1
    # Start with leaves (no callees, or all callees external)
    queue = [n for n in names if in_deg.get(n, 0) == 0]
    result = []
    while queue:
        n = queue.pop(0)
        result.append(n)
        # Remove edges: n is done, decrement callers of n
        for caller, callees in edges.items():
            if n in callees and caller in in_deg:
                in_deg[caller] -= 1
                if in_deg[caller] == 0:
                    queue.append(caller)
    # Add any remaining (cycles)
    for n in names:
        if n not in result:
            result.append(n)
    return result


# ══ TIER 0: SIGNATURE ════════════════════════════════════════════════

@hook(tier=0)
def hook_signature(doc: dict, fn: Node):
    """001-008: param types, mutability, residence, nullability, defaults, generics, trailing."""
    for p in (fn.params or []):
        name = p.name if hasattr(p, 'name') else (p[0] if isinstance(p, tuple) else str(p))
        ptype = getattr(p, 'type_annotation', None)
        if ptype is None and isinstance(p, tuple) and len(p) > 1:
            ptype = p[1]
        mods = getattr(p, 'mods', [])
        ms = [str(m) for m in mods] if mods else []
        doc.params.append({'name': str(name), 'type': str(ptype) if ptype else None, 'mods': ms})
        # Check modifiers in both the mods list and the type string
        type_str = str(ptype) if ptype else ''
        all_mod_str = ' '.join(ms) + ' ' + type_str
        # 002
        if '+M' in all_mod_str:
            doc.add('SIGNATURE', str(name), 'mutable (+M)')
        else:
            doc.add('SIGNATURE', str(name), 'read-only (-M default)')
        # 008
        if '+R' in all_mod_str:
            doc.add('SIGNATURE', str(name), 'heap-allocated (+R)')
        # 007
        if '+N' in all_mod_str:
            doc.add('SIGNATURE', str(name), 'nullable (+N)')
        dv = getattr(p, 'default', None)
        if dv is not None:
            doc.add('SIGNATURE', str(name), f'default: {_expr_str(dv)}')
    # 003
    ret = getattr(fn, 'ret', None)
    if ret:
        doc.add('SIGNATURE', 'returns', str(ret))
    # 004
    for et in (fn.error_types or []):
        doc.add('SIGNATURE', str(et), 'declared throwable error')
    # 005
    tp = getattr(fn, 'type_params', None)
    if tp:
        doc.add('SIGNATURE', 'generic', f'type params: {", ".join(str(t) for t in tp)}')
    # 006
    trailing = getattr(fn, 'trailing', None)
    if trailing:
        tnames = [str(getattr(t, 'name', t)) for t in (trailing if isinstance(trailing, list) else [trailing])]
        doc.add('SIGNATURE', 'trailing', f'options: {", ".join(tnames)}')

@hook(tier=0)
def hook_func_modifiers(doc: dict, fn: Node):
    """009-017: async, compiletime, ai, +C, +D, +V, +G, abstract, override."""
    if getattr(fn, 'is_async', False):
        doc.add('SIGNATURE', 'async', 'runs as a fiber (+A)')
    if getattr(fn, 'is_compiletime', False):
        doc.add('SIGNATURE', 'compiletime', 'evaluated at compile time (z f)')
    if getattr(fn, 'is_ai', False):
        doc.add('SIGNATURE', 'ai-managed', 'body generated by LLM (u f)')
    if getattr(fn, 'is_abstract', False):
        doc.add('SIGNATURE', 'abstract', 'interface method — no body (! f)')
    if getattr(fn, 'overrides', None):
        doc.add('SIGNATURE', 'overrides', f'overrides {fn.overrides}')
    for m in (getattr(fn, 'mods', []) or []):
        ms = str(m)
        if '+C' in ms: doc.add('SIGNATURE', 'effectful', 'has capabilities (+C)')
        if '+D' in ms: doc.add('SIGNATURE', 'nondeterministic', 'nondeterministic (+D)')
        if '+V' in ms: doc.add('SIGNATURE', 'vectorizable', 'SIMD-ready (+V)')
        if '+G' in ms: doc.add('SIGNATURE', 'static', 'class method — no t (+G)')

@hook(tier=0)
def hook_context(doc: dict, fn: Node):
    """018-021: enclosing class, self, visibility, doc comment, param count."""
    cls = getattr(fn, 'parent_class', None) or getattr(fn, 'class_name', None)
    if cls:
        doc.add('SIGNATURE', 'class', f'method of {cls}')
    if _body_has(fn, ('Identifier',), lambda n: getattr(n, 'name', '') == 't'):
        doc.add('SIGNATURE', 'uses self', 'references t (instance method)')
    name = getattr(fn, 'name', '')
    if name.startswith('_'):
        doc.add('SIGNATURE', 'visibility', 'internal (underscore prefix)')
    comment = getattr(fn, 'doc_comment', None) or getattr(fn, 'doc', None)
    if comment:
        doc.add('SIGNATURE', 'documented', str(comment)[:200])
    nparams = len(fn.params or [])
    if nparams > 5:
        doc.add('SIGNATURE', 'many params', f'{nparams} parameters — consider grouping')


# ══ TIER 1: BODY ANALYSIS ═══════════════════════════════════════════

@hook(tier=1)
def hook_purity(doc: dict, fn: Node):
    mods = getattr(fn, 'mods', []) or []
    has_C = any('+C' in str(m) for m in mods)
    has_D = any('+D' in str(m) for m in mods)
    is_async = getattr(fn, 'is_async', False)

    # Check body for effectful patterns
    body_has_effects = _body_has(fn, ('Call',), _is_effectful_call)
    body_has_nondeterminism = _body_has(fn, ('Call',), _is_nondeterministic_call)

    if not has_C and not is_async and not body_has_effects:
        doc.add('PURITY', 'pure', 'no capabilities — safe for memoization and transactions')
    if not has_D and not body_has_nondeterminism:
        doc.add('PURITY', 'deterministic', 'same inputs always produce same output')
    if not has_C and not has_D and not is_async:
        doc.add('PURITY', 'referentially transparent',
                'can be replaced by its return value anywhere')


def _is_effectful_call(node: Node):
    """Heuristic: calls to known effectful functions."""
    name = _expr_str(getattr(node, 'callee', getattr(node, 'func', None)))
    effectful = {'print', 'log', 'write', 'send', 'emit', 'save', 'delete',
                 'System.stderr', 'File.write', 'File.append', 'File.remove',
                 'HTTP.get', 'HTTP.post', 'HTTP.put', 'HTTP.delete',
                 'Log.info', 'Log.warn', 'Log.error', 'Log.debug'}
    return any(e in name for e in effectful)


def _is_nondeterministic_call(node: Node):
    name = _expr_str(getattr(node, 'callee', getattr(node, 'func', None)))
    nondet = {'Random', 'Time.now', 'Time.monotonic', 'Math.random'}
    return any(n in name for n in nondet)


def _body_has(fn: Node, kinds: set, predicate: object):
    """Walk body checking if any node of given kind satisfies predicate."""
    for stmt in (fn.body or []):
        if _walk_check(stmt, kinds, predicate):
            return True
    return False


def _walk_check(node: Node, kinds: set, predicate: object):
    if node is None:
        return False
    if getattr(node, 'kind', '') in kinds and predicate(node):
        return True
    for a in ('body', 'then', 'else_', 'left', 'right', 'args',
                 'elements', 'items', 'stmts', 'cases', 'expr', 'value',
                 'target', 'callee', 'func', 'receiver', 'obj', 'object'):
        child = getattr(node, a, None)
        if isinstance(child, list):
            for c in child:
                if _walk_check(c, kinds, predicate):
                    return True
        elif child is not None and hasattr(child, 'kind'):
            if _walk_check(child, kinds, predicate):
                return True
    return False


# ── Hook 3: READS — field accesses on params ─────────────────────────

@hook(tier=1)
def hook_reads(doc: dict, fn: Node):
    param_names = {str(p.name if hasattr(p, 'name') else p[0] if isinstance(p, tuple) else p)
                   for p in (fn.params or [])}
    for stmt in (fn.body or []):
        _extract_reads(doc, stmt, param_names)


def _extract_reads(doc: dict, node: Node, param_names: list):
    if node is None:
        return
    kind = getattr(node, 'kind', '')
    line = getattr(node, 'line', 0)
    if kind == 'Member':
        obj = _expr_str(getattr(node, 'obj', None))
        fld = getattr(node, 'attr', getattr(node, 'field', ''))
        if obj in param_names or '.' in obj:
            root = obj.split('.')[0]
            if root in param_names:
                doc.add('READS', f'{obj}.{fld}', 'field access', line)
    for a in ('body', 'then', 'else_', 'left', 'right', 'args', 'elements',
                 'items', 'stmts', 'cases', 'expr', 'value', 'target',
                 'callee', 'func', 'receiver', 'obj', 'object'):
        child = getattr(node, a, None)
        if isinstance(child, list):
            for c in child:
                _extract_reads(doc, c, param_names)
        elif child is not None and hasattr(child, 'kind'):
            _extract_reads(doc, child, param_names)


# ── Hook 4: WRITES — assignments and << patches ─────────────────────

@hook(tier=1)
def hook_writes(doc: dict, fn: Node):
    for stmt in (fn.body or []):
        _extract_writes(doc, stmt)


def _extract_writes(doc: dict, node: Node):
    if node is None: return
    kind = getattr(node, 'kind', '')
    line = getattr(node, 'line', 0)
    if kind == 'ExprStmt':
        _extract_writes(doc, getattr(node, 'expr', None)); return
    if kind == 'Assignment':
        target = _expr_str(getattr(node, 'lhs', getattr(node, 'target', None)))
        value = _expr_str(getattr(node, 'rhs', getattr(node, 'value', None)))
        doc.add('WRITES', target, f'assigned from {value}', line)
    elif kind == 'Patch':
        target = _expr_str(getattr(node, 'lhs', getattr(node, 'target', None)))
        doc.add('WRITES', target, f'atomic MVCC patch (<<)', line)
    for a in _RECURSE_ALL:
        c = getattr(node, a, None)
        if isinstance(c, list):
            for x in c: _extract_writes(doc, x)
        elif c is not None and hasattr(c, 'kind'): _extract_writes(doc, c)


# ── Hook 5: GUARDS — condition ? x Error() patterns ─────────────────

@hook(tier=1)
def hook_guards(doc: dict, fn: Node):
    for stmt in (fn.body or []):
        _extract_guards(doc, stmt)


def _extract_guards(doc: dict, node: Node):
    if node is None: return
    kind = getattr(node, 'kind', '')
    line = getattr(node, 'line', 0)
    if kind == 'ExprStmt':
        _extract_guards(doc, getattr(node, 'expr', None)); return
    if kind == 'Guard':
        cond = _expr_str(getattr(node, 'left', None))
        then = getattr(node, 'right', None)
        if then and getattr(then, 'kind', '') == 'ErrorThrow':
            etype = getattr(then, 'typ', '?')
            doc.add('GUARDS', str(etype), f'when {cond}', line)
        elif then and getattr(then, 'kind', '') == 'Return':
            ret_expr = _expr_str(getattr(then, 'expr', None))
            doc.add('GUARDS', 'early return', f'returns {ret_expr} when {cond}', line)
    for a in _RECURSE_ALL:
        c = getattr(node, a, None)
        if isinstance(c, list):
            for x in c: _extract_guards(doc, x)
        elif c is not None and hasattr(c, 'kind'): _extract_guards(doc, c)


# ── Hook 6: THROWS — all x ErrorType(...) ────────────────────────────

@hook(tier=1)
def hook_throws(doc: dict, fn: Node):
    for stmt in (fn.body or []):
        _extract_throws(doc, stmt)


def _extract_throws(doc: dict, node: Node):
    if node is None: return
    kind = getattr(node, 'kind', '')
    line = getattr(node, 'line', 0)
    if kind == 'ExprStmt':
        _extract_throws(doc, getattr(node, 'expr', None)); return
    if kind == 'ErrorThrow':
        etype = getattr(node, 'typ', '?')
        doc.add('THROWS', str(etype), 'thrown explicitly', line)
    for a in _RECURSE_ALL:
        c = getattr(node, a, None)
        if isinstance(c, list):
            for x in c: _extract_throws(doc, x)
        elif c is not None and hasattr(c, 'kind'): _extract_throws(doc, c)


# ── Hook 7: CALLS — function/method invocations ─────────────────────

@hook(tier=1)
def hook_calls(doc: dict, fn: Node):
    for stmt in (fn.body or []):
        _extract_calls(doc, stmt)


def _extract_calls(doc: dict, node: Node):
    if node is None: return
    kind = getattr(node, 'kind', '')
    line = getattr(node, 'line', 0)
    if kind == 'ExprStmt':
        _extract_calls(doc, getattr(node, 'expr', None)); return
    if kind == 'Call':
        func = getattr(node, 'func', getattr(node, 'callee', None))
        if func and getattr(func, 'kind', '') == 'Member':
            recv = _expr_str(getattr(func, 'obj', None))
            method = getattr(func, 'attr', '?')
            doc.add('CALLS', f'{recv}.{method}', 'method call', line)
        else:
            callee = _expr_str(func)
            nargs = len(getattr(node, 'args', []) or [])
            doc.add('CALLS', callee, f'{nargs} args', line)
    for a in _RECURSE_ALL:
        c = getattr(node, a, None)
        if isinstance(c, list):
            for x in c: _extract_calls(doc, x)
        elif c is not None and hasattr(c, 'kind'): _extract_calls(doc, c)


# ── Hook 8: RETURNS — what the return value derives from ─────────────

@hook(tier=1)
def hook_returns(doc: dict, fn: Node):
    for stmt in (fn.body or []):
        _extract_returns(doc, stmt)


def _extract_returns(doc: dict, node: Node):
    if node is None:
        return
    kind = getattr(node, 'kind', '')
    line = getattr(node, 'line', 0)
    if kind == 'Return':
        expr = getattr(node, 'expr', None)
        doc.add('RETURNS', _expr_str(expr), 'return value', line)
    for a in _RECURSE_ALL:
        child = getattr(node, a, None)
        if isinstance(child, list):
            for c in child:
                _extract_returns(doc, c)
        elif child is not None and hasattr(child, 'kind'):
            _extract_returns(doc, child)


# ── Hook 9: TRANSACTION — << ( ) blocks ──────────────────────────────

@hook(tier=1)
def hook_transaction(doc: dict, fn: Node):
    for stmt in (fn.body or []):
        _extract_txn(doc, stmt)


def _extract_txn(doc: dict, node: Node):
    if node is None:
        return
    kind = getattr(node, 'kind', '')
    line = getattr(node, 'line', 0)
    if kind == 'TransactionBlock':
        # Count the patches inside
        patches = []
        for s in (node.body or []):
            _collect_patches(s, patches)
        targets = ', '.join(set(patches)) if patches else 'unknown'
        doc.add('TRANSACTION', 'atomic block',
                f'{len(patches)} patches on {targets}', line)
    for a in ('body', 'then', 'else_', 'stmts', 'cases'):
        child = getattr(node, a, None)
        if isinstance(child, list):
            for c in child:
                _extract_txn(doc, c)
        elif child is not None and hasattr(child, 'kind'):
            _extract_txn(doc, child)


def _collect_patches(node: Node, out: list):
    if node is None:
        return
    if getattr(node, 'kind', '') == 'Patch':
        out.append(_expr_str(getattr(node, 'target', None)))
    for a in ('body', 'then', 'else_', 'stmts'):
        child = getattr(node, a, None)
        if isinstance(child, list):
            for c in child:
                _collect_patches(c, out)


# ── Hook 10: ITERATES — .on(), .map(), .filter(), .reduce() ─────────

@hook(tier=1)
def hook_iterates(doc: dict, fn: Node):
    for stmt in (fn.body or []):
        _extract_iterates(doc, stmt)


def _extract_iterates(doc: dict, node: Node):
    if node is None:
        return
    kind = getattr(node, 'kind', '')
    line = getattr(node, 'line', 0)
    if kind == 'Call':
        func = getattr(node, 'func', None)
        if func and getattr(func, 'kind', '') == 'Member':
            method = getattr(func, 'attr', '')
            if method in ('on', 'map', 'filter', 'reduce', 'take', 'first',
                           'last', 'sort', 'sum', 'any', 'all', 'find'):
                recv = _expr_str(getattr(func, 'obj', None))
                doc.add('ITERATES', recv, f'.{method}()', line)
    for a in ('body', 'then', 'else_', 'stmts', 'cases', 'items',
                 'args', 'elements', 'receiver', 'expr', 'func',
                 'left', 'right', 'lhs', 'rhs', 'obj', 'object'):
        child = getattr(node, a, None)
        if isinstance(child, list):
            for c in child:
                _extract_iterates(doc, c)
        elif child is not None and hasattr(child, 'kind'):
            _extract_iterates(doc, child)


# ── Hook 11: BOUNDS — are loops bounded? ─────────────────────────────

@hook(tier=1)
def hook_bounds(doc: dict, fn: Node):
    """Check if all iteration is bounded (finite collections or .take())."""
    has_infinite = False
    has_iteration = False
    for stmt in (fn.body or []):
        inf, itr = _check_bounds(stmt)
        has_infinite = has_infinite or inf
        has_iteration = has_iteration or itr
    if has_iteration and not has_infinite:
        doc.add('BOUNDS', 'bounded', 'all iteration is over finite collections')
    elif has_infinite:
        doc.add('BOUNDS', 'unbounded', 'uses infinite iteration ([1..w] or generator)')


def _check_bounds(node: Node):
    if node is None:
        return False, False
    kind = getattr(node, 'kind', '')
    inf = False
    itr = False
    if kind == 'Range':
        end = getattr(node, 'end', None)
        if end and getattr(end, 'kind', '') == 'Identifier' and getattr(end, 'name', '') == 'w':
            inf = True
        itr = True
    if kind == 'Call' and getattr(getattr(node, 'func', None), 'attr', '') in ('on', 'map', 'filter'):
        itr = True
    for a in ('body', 'then', 'else_', 'stmts', 'cases', 'items',
                 'left', 'right', 'args', 'elements', 'receiver', 'expr'):
        child = getattr(node, a, None)
        if isinstance(child, list):
            for c in child:
                ci, ci2 = _check_bounds(c)
                inf = inf or ci
                itr = itr or ci2
        elif child is not None and hasattr(child, 'kind'):
            ci, ci2 = _check_bounds(child)
            inf = inf or ci
            itr = itr or ci2
    return inf, itr


# ── Hook 12: COMPLEXITY — branch count, depth, size ──────────────────

@hook(tier=1)
def hook_complexity(doc: dict, fn: Node):
    branches = 0
    stmts = 0
    max_depth = [0]

    def walk(node: Node, depth: int):
        nonlocal branches, stmts
        if node is None:
            return
        kind = getattr(node, 'kind', '')
        stmts += 1
        if depth > max_depth[0]:
            max_depth[0] = depth
        if kind == 'Guard':
            branches += 1
        for a in ('body', 'then', 'else_', 'stmts', 'cases', 'items'):
            child = getattr(node, a, None)
            if isinstance(child, list):
                for c in child:
                    walk(c, depth + 1)
            elif child is not None and hasattr(child, 'kind'):
                walk(child, depth + 1)

    for stmt in (fn.body or []):
        walk(stmt, 0)

    doc.add('COMPLEXITY', 'statements', str(stmts))
    doc.add('COMPLEXITY', 'branches', str(branches))
    doc.add('COMPLEXITY', 'max depth', str(max_depth[0]))

    if stmts <= 5 and branches <= 1:
        doc.add('COMPLEXITY', 'simple', 'trivial function — few statements, minimal branching')
    elif stmts > 20 or branches > 5:
        doc.add('COMPLEXITY', 'complex', 'consider decomposing')
    # 119: cyclomatic complexity
    doc.add('COMPLEXITY', 'cyclomatic', str(branches + 1))
    # 120: cognitive complexity (weighted nesting)
    doc.add('COMPLEXITY', 'cognitive', str(branches + max_depth[0]))


# ── Hooks 023-027: Data Flow — Global/Self/Index/Chain Reads ─────────

@hook(tier=1)
def hook_global_reads(doc: dict, fn: Node):
    """023: reads of +G fields (ClassName.field)."""
    def check(node: Node):
        if node is None: return
        kind = getattr(node, 'kind', '')
        if kind == 'Member':
            obj = _expr_str(getattr(node, 'obj', None))
            fld = getattr(node, 'attr', getattr(node, 'field', ''))
            if obj and obj[0].isupper() and '(' not in obj:
                doc.add('READS', f'{obj}.{fld}', 'global field access (+G)', getattr(node, 'line', 0))
        for a in ('body','then','else_','left','right','args','elements',
                   'items','stmts','cases','expr','value','target','lhs','rhs',
                   'callee','func','receiver','obj', 'object'):
            c = getattr(node, a, None)
            if isinstance(c, list):
                for x in c: check(x)
            elif c is not None and hasattr(c, 'kind'): check(c)
    for s in (fn.body or []): check(s)

@hook(tier=1)
def hook_self_reads(doc: dict, fn: Node):
    """024: reads of t.field."""
    def check(node: Node):
        if node is None: return
        kind = getattr(node, 'kind', '')
        if kind == 'Member':
            obj = getattr(node, 'obj', None)
            if obj and getattr(obj, 'kind', '') == 'Identifier' and getattr(obj, 'name', '') == 't':
                doc.add('READS', f't.{getattr(node, 'attr', getattr(node, 'field', '?'))}', 'instance field access', getattr(node, 'line', 0))
        for a in ('body','then','else_','left','right','args','elements',
                   'items','stmts','cases','expr','value','target','lhs','rhs',
                   'callee','func','receiver','obj', 'object'):
            c = getattr(node, a, None)
            if isinstance(c, list):
                for x in c: check(x)
            elif c is not None and hasattr(c, 'kind'): check(c)
    for s in (fn.body or []): check(s)

@hook(tier=1)
def hook_index_reads(doc: dict, fn: Node):
    """025: list/map index access (obj[key])."""
    def check(node: Node):
        if node is None: return
        kind = getattr(node, 'kind', '')
        if kind == 'BinOp' and getattr(node, 'op', '') == '[]':
            obj = _expr_str(getattr(node, 'obj', None))
            idx = _expr_str(getattr(node, 'index', None))
            doc.add('READS', f'{obj}[{idx}]', 'index access', getattr(node, 'line', 0))
        for a in ('body','then','else_','left','right','args','elements',
                   'items','stmts','cases','expr','value','target','lhs','rhs',
                   'callee','func','receiver','obj', 'object'):
            c = getattr(node, a, None)
            if isinstance(c, list):
                for x in c: check(x)
            elif c is not None and hasattr(c, 'kind'): check(c)
    for s in (fn.body or []): check(s)


# ── Hooks 030-035: Data Flow — Self/Param/Global/Conditional Writes ──

@hook(tier=1)
def hook_self_writes(doc: dict, fn: Node):
    """030: t.field = value writes."""
    def check(node: Node):
        if node is None: return
        kind = getattr(node, 'kind', '')
        if kind == 'Assignment':
            tgt = getattr(node, 'lhs', getattr(node, 'target', None))
            if tgt and getattr(tgt, 'kind', '') == 'Member':
                obj = getattr(tgt, 'object', None)
                if obj and getattr(obj, 'kind', '') == 'Identifier' and getattr(obj, 'name', '') == 't':
                    fld = getattr(tgt, 'field', '?')
                    doc.add('WRITES', f't.{fld}', f'instance field write', getattr(node, 'line', 0))
        for a in ('body','then','else_','stmts','cases','items','expr','left','right','lhs','rhs'):
            c = getattr(node, a, None)
            if isinstance(c, list):
                for x in c: check(x)
            elif c is not None and hasattr(c, 'kind'): check(c)
    for s in (fn.body or []): check(s)

@hook(tier=1)
def hook_global_writes(doc: dict, fn: Node):
    """032: ClassName << { field: value } global writes."""
    def check(node: Node):
        if node is None: return
        kind = getattr(node, 'kind', '')
        if kind == 'Patch':
            tgt = _expr_str(getattr(node, 'target', None))
            if tgt and tgt[0].isupper() and '.' not in tgt:
                doc.add('WRITES', tgt, 'global MVCC patch (<<)', getattr(node, 'line', 0))
        for a in ('body','then','else_','stmts','cases','items','expr','left','right','lhs','rhs'):
            c = getattr(node, a, None)
            if isinstance(c, list):
                for x in c: check(x)
            elif c is not None and hasattr(c, 'kind'): check(c)
    for s in (fn.body or []): check(s)


# ── Hooks 036-042: Data Flow — Derivation ────────────────────────────

@hook(tier=1)
def hook_data_derivation(doc: dict, fn: Node):
    """037-042: unused params, unused locals, constant locals, shadows."""
    param_names = {str(p.name if hasattr(p, 'name') else p[0] if isinstance(p, tuple) else p)
                   for p in (fn.params or [])}
    assigned = set()
    read = set()

    def walk_reads(node: Node):
        if node is None: return
        kind = getattr(node, 'kind', '')
        if kind == 'Identifier':
            name = getattr(node, 'name', '')
            if name: read.add(name)
        for a in ('body','then','else_','left','right','args','elements',
                   'items','stmts','cases','expr','value',
                   'callee','func','receiver','obj', 'object'):
            c = getattr(node, a, None)
            if isinstance(c, list):
                for x in c: walk_reads(x)
            elif c is not None and hasattr(c, 'kind'): walk_reads(c)

    def walk_assigns(node: Node):
        if node is None: return
        kind = getattr(node, 'kind', '')
        if kind == 'Assignment':
            tgt = getattr(node, 'lhs', getattr(node, 'target', None))
            if tgt and getattr(tgt, 'kind', '') == 'Identifier':
                name = getattr(tgt, 'name', '')
                if name:
                    assigned.add(name)
                    # 042: shadow detection
                    if name in param_names:
                        doc.add('DATA_FLOW', name, 'local shadows parameter', getattr(node, 'line', 0))
            walk_reads(getattr(node, 'rhs', getattr(node, 'value', None)))
        for a in ('body','then','else_','stmts','cases','items','expr','left','right','lhs','rhs'):
            c = getattr(node, a, None)
            if isinstance(c, list):
                for x in c: walk_assigns(x)
            elif c is not None and hasattr(c, 'kind'): walk_assigns(c)

    for s in (fn.body or []):
        walk_assigns(s)
        walk_reads(s)

    # 038: unused params
    for p in param_names:
        if p not in read and p != 't':
            doc.add('DATA_FLOW', p, 'parameter never read — unused', confidence='inferred')

    # 039: unused locals
    for l in assigned:
        if l not in read and l not in param_names:
            doc.add('DATA_FLOW', l, 'local assigned but never read', confidence='inferred')

    # 040: single-use locals — assigned once, read once (inline candidate)
    read_counts = {}
    def count_reads(node: Node):
        if node is None: return
        kind = getattr(node, 'kind', '')
        if kind == 'Identifier':
            n = getattr(node, 'name', '')
            if n and n in assigned and n not in param_names:
                read_counts[n] = read_counts.get(n, 0) + 1
        for a in ('body','then','else_','left','right','args','elements',
                   'items','stmts','cases','expr','value',
                   'callee','func','receiver','obj', 'object'):
            c = getattr(node, a, None)
            if isinstance(c, list):
                for x in c: count_reads(x)
            elif c is not None and hasattr(c, 'kind'): count_reads(c)
    for s in (fn.body or []): count_reads(s)
    for name, count in read_counts.items():
        if count == 1 and name in assigned:
            doc.add('DATA_FLOW', name, 'assigned once, read once — inline candidate',
                    confidence='inferred')

    # 041: constant locals — assigned a literal, never reassigned
    literal_assigns = {}
    reassigned = set()
    def find_constants(node: Node):
        if node is None: return
        kind = getattr(node, 'kind', '')
        if kind == 'Assignment':
            tgt = getattr(node, 'lhs', getattr(node, 'target', None))
            val = getattr(node, 'value', None)
            if tgt and getattr(tgt, 'kind', '') == 'Identifier':
                n = getattr(tgt, 'name', '')
                if n in literal_assigns:
                    reassigned.add(n)
                elif val and getattr(val, 'kind', '') in ('Literal', 'Literal', 'Literal'):
                    literal_assigns[n] = _expr_str(val)
        for a in ('body','then','else_','stmts','cases','items','expr','left','right','lhs','rhs'):
            c = getattr(node, a, None)
            if isinstance(c, list):
                for x in c: find_constants(x)
            elif c is not None and hasattr(c, 'kind'): find_constants(c)
    for s in (fn.body or []): find_constants(s)
    for name, val in literal_assigns.items():
        if name not in reassigned and name not in param_names:
            doc.add('DATA_FLOW', name, f'constant local (= {val})')


# ── Hooks 043-050: Control Flow — Guards (extended) ──────────────────

@hook(tier=1)
def hook_null_guards(doc: dict, fn: Node):
    """045-046: null guards and range guards."""
    def check(node: Node):
        if node is None: return
        kind = getattr(node, 'kind', '')
        if kind == 'Guard':
            cond = _expr_str(getattr(node, 'left', None))
            if 'none' in cond.lower() or '== none' in cond:
                doc.add('GUARDS', 'null check', f'guards against none: {cond}', getattr(node, 'line', 0))
            if any(op in cond for op in ('< 0', '<= 0', '> max', '>= max', '< min')):
                doc.add('GUARDS', 'range check', f'bounds guard: {cond}', getattr(node, 'line', 0))
        for a in ('body','then','else_','stmts','cases','items','expr','left','right','lhs','rhs'):
            c = getattr(node, a, None)
            if isinstance(c, list):
                for x in c: check(x)
            elif c is not None and hasattr(c, 'kind'): check(c)
    for s in (fn.body or []): check(s)


# ── Hooks 054-057: Control Flow — Dead Code / Exits ──────────────────

@hook(tier=1)
def hook_exits(doc: dict, fn: Node):
    """055-056: single vs multi exit, dead code detection."""
    returns = doc.by_category('RETURNS')
    n_returns = len(returns)
    if n_returns == 1:
        doc.add('CONTROL_FLOW', 'single exit', 'one return path')
    elif n_returns > 1:
        doc.add('CONTROL_FLOW', 'multi exit', f'{n_returns} return paths')
    if n_returns == 0 and not doc.by_category('THROWS'):
        ret_type = str(getattr(fn, 'ret', None) or '')
        if ret_type and ret_type != 'none' and ret_type != 'None':
            doc.add('CONTROL_FLOW', 'missing return', 'declares return type but no r => found',
                    confidence='inferred')


# ── Hooks 058-065: Calls (extended) ──────────────────────────────────

@hook(tier=1)
def hook_calls_extended(doc: dict, fn: Node):
    """060-065: constructor calls, recursive calls, tail calls, higher-order."""
    fn_name = getattr(fn, 'name', '')
    has_recursive = False
    has_constructor = False
    has_higher_order = False
    last_stmt = (fn.body or [])[-1] if (fn.body or []) else None

    def check(node: Node, is_last: bool=False):
        nonlocal has_recursive, has_constructor, has_higher_order
        if node is None: return
        kind = getattr(node, 'kind', '')
        line = getattr(node, 'line', 0)
        if kind == 'Call':
            callee = _expr_str(getattr(node, 'callee', getattr(node, 'func', None)))
            # 060: constructor (PascalCase)
            if callee and callee[0].isupper() and '.' not in callee:
                if not has_constructor:
                    doc.add('CALLS', callee, 'constructor call', line)
                    has_constructor = True
            # 061: recursive
            if callee == fn_name:
                if not has_recursive:
                    doc.add('CALLS', fn_name, 'recursive call', line)
                    has_recursive = True
            # 064: higher-order (passing a function as arg)
            for arg in (getattr(node, 'args', []) or []):
                if getattr(arg, 'kind', '') in ('Lambda', 'Identifier'):
                    arg_name = getattr(arg, 'name', '')
                    if arg_name and arg_name[0].islower() and arg_name not in ('true','false','none'):
                        if not has_higher_order:
                            doc.add('CALLS', callee, 'receives function argument (higher-order)', line)
                            has_higher_order = True
        # 065: chained method calls
        if kind == 'Call' and getattr(getattr(node, 'func', None), 'kind', '') == 'Member':
            recv = getattr(getattr(node, 'func', None), 'obj', None)
            if recv and getattr(recv, 'kind', '') == 'Call':
                doc.add('CALLS', _expr_str(node), 'chained method call', line)

        for a in ('body','then','else_','stmts','cases','items','expr','left','right','lhs','rhs',
                   'args','elements','left','right','expr','value',
                   'target','callee','receiver'):
            c = getattr(node, a, None)
            if isinstance(c, list):
                for x in c: check(x)
            elif c is not None and hasattr(c, 'kind'): check(c)

    for s in (fn.body or []): check(s)

    # 062: tail call detection
    if last_stmt and has_recursive:
        if getattr(last_stmt, 'kind', '') == 'Return':
            ret_expr = getattr(last_stmt, 'expr', None)
            if ret_expr:
                callee = _expr_str(getattr(ret_expr, 'callee', getattr(ret_expr, 'func', None)))
                if callee == fn_name:
                    doc.add('CALLS', fn_name, 'tail-recursive (eligible for optimization)')


# ── Hooks 069-075: Iteration (extended) ──────────────────────────────

@hook(tier=1)
def hook_iteration_extended(doc: dict, fn: Node):
    """069-075: reduce, take, sort, find, pipeline length, nested iteration, indexed."""
    pipeline_max = [0]
    nested_depth = [0]
    current_depth = [0]

    def check(node: Node):
        if node is None: return
        kind = getattr(node, 'kind', '')
        line = getattr(node, 'line', 0)
        if kind == 'Call' and getattr(getattr(node, 'func', None), 'kind', '') == 'Member':
            method = getattr(getattr(node, 'func', None), 'attr', '')
            recv = getattr(getattr(node, 'func', None), 'obj', None)
            # Count pipeline length
            if method in ('map', 'filter', 'reduce', 'take', 'sort', 'find', 'on'):
                chain_len = 1
                r = recv
                while r and getattr(r, 'kind', '') == 'Call' and \
                      getattr(r, 'method', '') in ('map', 'filter', 'reduce', 'take', 'sort'):
                    chain_len += 1
                    r = getattr(r, 'receiver', None)
                if chain_len > pipeline_max[0]:
                    pipeline_max[0] = chain_len
                # 069: reduce
                if method == 'reduce':
                    doc.add('ITERATES', _expr_str(recv), '.reduce() fold', line)
                # 070: take
                if method == 'take':
                    doc.add('ITERATES', _expr_str(recv), '.take() — bounds infinite source', line)
                # 071: sort
                if method in ('sort', 'orderBy'):
                    doc.add('ITERATES', _expr_str(recv), f'.{method}() — ordering', line)
                # 072: find
                if method in ('find', 'first'):
                    doc.add('ITERATES', _expr_str(recv), f'.{method}() — search/lookup', line)

            # 074: nested iteration
            if method == 'on':
                current_depth[0] += 1
                if current_depth[0] > 1:
                    doc.add('ITERATES', _expr_str(recv),
                            f'nested iteration (depth {current_depth[0]}) — O(n^{current_depth[0]}) risk',
                            line, confidence='inferred')
                if current_depth[0] > nested_depth[0]:
                    nested_depth[0] = current_depth[0]

        for a in ('body','then','else_','stmts','cases','items','expr','left','right','lhs','rhs',
                   'args','elements','receiver'):
            c = getattr(node, a, None)
            if isinstance(c, list):
                for x in c: check(x)
            elif c is not None and hasattr(c, 'kind'): check(c)

        if kind == 'Call' and getattr(getattr(node, 'func', None), 'attr', '') == 'on':
            current_depth[0] -= 1

    for s in (fn.body or []): check(s)
    # 073: pipeline length
    if pipeline_max[0] > 1:
        doc.add('ITERATES', 'pipeline', f'{pipeline_max[0]}-stage transform chain')


# ── Hooks 083-088: Error Handling (extended) ─────────────────────────

@hook(tier=1)
def hook_error_handlers(doc: dict, fn: Node):
    """084: x.on() error handler registrations."""
    def check(node: Node):
        if node is None: return
        kind = getattr(node, 'kind', '')
        line = getattr(node, 'line', 0)
        if kind == 'ErrorHandler':
            handlers = getattr(node, 'policies', []) or getattr(node, 'handlers', []) or []
            for h in handlers:
                doc.add('ERROR_HANDLING', 'x.on()', f'error handler registered', line)
        for a in ('body','then','else_','stmts','cases','items','expr','left','right','lhs','rhs'):
            c = getattr(node, a, None)
            if isinstance(c, list):
                for x in c: check(x)
            elif c is not None and hasattr(c, 'kind'): check(c)
    for s in (fn.body or []): check(s)


# ── Hooks 089-094: Transactions (extended) ───────────────────────────

@hook(tier=1)
def hook_transaction_extended(doc: dict, fn: Node):
    """091-094: transaction reads, guards, nesting, size."""
    txn_count = [0]
    def check(node: Node, in_txn: bool=False):
        if node is None: return
        kind = getattr(node, 'kind', '')
        line = getattr(node, 'line', 0)
        if kind == 'TransactionBlock':
            txn_count[0] += 1
            if in_txn:
                doc.add('TRANSACTION', 'nested', 'transaction inside transaction — should be flat', line)
            body = getattr(node, 'body', []) or []
            op_count = len(body)
            doc.add('TRANSACTION', 'size', f'{op_count} operations', line)
            for s in body:
                check(s, in_txn=True)
            return
        # 087: Rollback inside transaction
        if kind == 'ErrorThrow' and in_txn:
            etype = _expr_str(getattr(node, 'typ', getattr(node, 'error_type', '?')))
            if 'Rollback' in etype:
                doc.add('TRANSACTION', 'rollback', f'explicit rollback: {etype}', line)
        for a in ('body','then','else_','stmts','cases','items','expr','left','right','lhs','rhs'):
            c = getattr(node, a, None)
            if isinstance(c, list):
                for x in c: check(x, in_txn)
            elif c is not None and hasattr(c, 'kind'): check(c, in_txn)
    for s in (fn.body or []): check(s)


# ── Hooks 095-099: Events ────────────────────────────────────────────

@hook(tier=1)
def hook_events(doc: dict, fn: Node):
    """095-099: event emit, subscribe, owner, unsubscribe, types."""
    def check(node: Node):
        if node is None: return
        kind = getattr(node, 'kind', '')
        line = getattr(node, 'line', 0)
        # e(obj).emit(value) — emit
        if kind == 'Call' and getattr(getattr(node, 'func', None), 'attr', '') == 'emit':
            recv = getattr(getattr(node, 'func', None), 'obj', None)
            if recv and getattr(recv, 'kind', '') == 'Call':
                callee = _expr_str(getattr(recv, 'callee', None))
                if callee == 'e':
                    args = getattr(node, 'args', []) or []
                    evt_type = _expr_str(args[0]) if args else '?'
                    doc.add('EVENTS', 'emit', f'emits {evt_type}', line)
        # e(obj).on(handler) — subscribe
        if kind == 'Call' and getattr(getattr(node, 'func', None), 'attr', '') == 'on':
            recv = getattr(getattr(node, 'func', None), 'obj', None)
            if recv and getattr(recv, 'kind', '') == 'Call':
                callee = _expr_str(getattr(recv, 'callee', None))
                if callee == 'e':
                    e_args = getattr(recv, 'args', []) or []
                    source = _expr_str(e_args[0]) if e_args else '?'
                    doc.add('EVENTS', 'subscribe', f'subscribes to {source}', line)
        # e(obj).off(handler) — unsubscribe
        if kind == 'Call' and getattr(getattr(node, 'func', None), 'attr', '') == 'off':
            recv = getattr(getattr(node, 'func', None), 'obj', None)
            if recv and getattr(recv, 'kind', '') == 'Call':
                callee = _expr_str(getattr(recv, 'callee', None))
                if callee == 'e':
                    doc.add('EVENTS', 'unsubscribe', 'removes event handler', line)
        # Wield (e value) — event/yield
        if kind == 'Wield':
            val = _expr_str(getattr(node, 'expr', None))
            doc.add('EVENTS', 'yield', f'emits/yields {val}', line)
        for a in ('body','then','else_','stmts','cases','items','expr','left','right','lhs','rhs',
                   'args','elements','receiver'):
            c = getattr(node, a, None)
            if isinstance(c, list):
                for x in c: check(x)
            elif c is not None and hasattr(c, 'kind'): check(c)
    for s in (fn.body or []): check(s)


# ── Hooks 100-105: Memory & Allocation ───────────────────────────────

@hook(tier=1)
def hook_memory(doc: dict, fn: Node):
    """100-105: heap allocations, copies, closures, escapes."""
    alloc_count = [0]
    copy_count = [0]
    lambda_count = [0]

    def check(node: Node):
        if node is None: return
        kind = getattr(node, 'kind', '')
        line = getattr(node, 'line', 0)
        # 100: heap allocation — Constructor with +R in type
        if kind == 'Constructor':
            name = getattr(node, 'name', '?')
            alloc_count[0] += 1
            doc.add('MEMORY', f'{name}()', 'constructor call (potential heap allocation)', line)
        # 101: c expr — explicit copy
        if kind == 'Copy':
            expr = _expr_str(getattr(node, 'expr', None))
            copy_count[0] += 1
            doc.add('MEMORY', f'c {expr}', 'explicit deep copy', line)
        # 103: lambda captures
        if kind == 'Lambda':
            lambda_count[0] += 1
            # The lambda captures whatever identifiers from outer scope it uses
            doc.add('MEMORY', 'lambda', 'closure — captures from enclosing scope', line)
        for a in ('body','then','else_','stmts','cases','items','expr','left','right','lhs','rhs',
                   'args','elements','left','right','expr','value',
                   'target','callee','receiver'):
            c = getattr(node, a, None)
            if isinstance(c, list):
                for x in c: check(x)
            elif c is not None and hasattr(c, 'kind'): check(c)
    for s in (fn.body or []): check(s)

    if alloc_count[0] > 3:
        doc.add('MEMORY', 'allocation heavy', f'{alloc_count[0]} constructor calls',
                confidence='inferred')


# ── Hooks 106-110: Strings & Templates ───────────────────────────────

@hook(tier=1)
def hook_strings(doc: dict, fn: Node):
    """106-110: interpolation, template usage, SQL params, concatenation."""
    def check(node: Node):
        if node is None: return
        kind = getattr(node, 'kind', '')
        line = getattr(node, 'line', 0)
        # 107: template literals — SQL`...`, HTML`...`, etc.
        if kind == 'TemplateLiteral':
            tag = getattr(node, 'tag', '?')
            doc.add('TEMPLATES', str(tag), f'{tag} template literal', line)
            # 108: SQL tables
            if str(tag).upper() == 'SQL':
                content = getattr(node, 'raw', '') or ''
                for table_kw in ('FROM', 'INTO', 'UPDATE', 'JOIN'):
                    # Very rough extraction
                    pass  # would need template content parsing
        # 110: string concatenation
        if kind == 'BinOp' and getattr(node, 'op', '') == '+':
            left = getattr(node, 'left', None)
            right = getattr(node, 'right', None)
            if (left and getattr(left, 'kind', '') == 'Literal') or \
               (right and getattr(right, 'kind', '') == 'Literal'):
                doc.add('STRINGS', 'concatenation', 'string + operator (consider interpolation?)',
                        line, confidence='inferred')
        for a in ('body','then','else_','stmts','cases','items','expr','left','right','lhs','rhs',
                   'args','elements','left','right','expr','value',
                   'target','callee','receiver'):
            c = getattr(node, a, None)
            if isinstance(c, list):
                for x in c: check(x)
            elif c is not None and hasattr(c, 'kind'): check(c)
    for s in (fn.body or []): check(s)


# ── Hooks 111-115: Arithmetic & Safety ───────────────────────────────

@hook(tier=1)
def hook_arithmetic(doc: dict, fn: Node):
    """111-115: division, overflow, float comparison, negative index."""
    has_division = [False]
    division_guarded = [False]

    def check(node: Node):
        if node is None: return
        kind = getattr(node, 'kind', '')
        line = getattr(node, 'line', 0)
        # 111: division present
        if kind == 'BinOp' and getattr(node, 'op', '') in ('/', '%'):
            has_division[0] = True
            doc.add('ARITHMETIC', 'division', f'uses {getattr(node, "op", "/")} operator', line)
        # 114: float comparison
        if kind == 'BinOp' and getattr(node, 'op', '') == '==':
            # Heuristic: if either side looks like a float literal
            left = getattr(node, 'left', None)
            right = getattr(node, 'right', None)
            if (left and getattr(left, 'kind', '') == 'Literal') or \
               (right and getattr(right, 'kind', '') == 'Literal'):
                doc.add('ARITHMETIC', 'float equality',
                        'compares floats with == (consider epsilon comparison)',
                        line, confidence='inferred')
        for a in ('body','then','else_','stmts','cases','items','expr','left','right','lhs','rhs',
                   'args','elements','left','right','expr','value',
                   'target','callee','receiver'):
            c = getattr(node, a, None)
            if isinstance(c, list):
                for x in c: check(x)
            elif c is not None and hasattr(c, 'kind'): check(c)
    for s in (fn.body or []): check(s)

    # 112: check if division is guarded
    if has_division[0]:
        guards = doc.by_category('GUARDS')
        if any('0' in g.detail for g in guards):
            doc.add('ARITHMETIC', 'division guarded', 'divisor checked before division')
        else:
            doc.add('ARITHMETIC', 'division unguarded',
                    'no explicit zero-check before division',
                    confidence='inferred')


# ── Hook 14: MODIFIERS — infer tacit modifiers from body + callees ───

# ── Hook 031: Param Field Writes ─────────────────────────────────────

@hook(tier=1)
def hook_param_field_writes(doc: dict, fn: Node):
    """031: modifying +M param fields."""
    param_names = {str(p.name if hasattr(p, 'name') else p[0] if isinstance(p, tuple) else p)
                   for p in (fn.params or [])}
    def check(node: Node):
        if node is None: return
        kind = getattr(node, 'kind', '')
        if kind == 'ExprStmt': check(getattr(node, 'expr', None)); return
        if kind == 'Assignment':
            lhs = getattr(node, 'lhs', None)
            if lhs and getattr(lhs, 'kind', '') == 'Member':
                obj_name = _expr_str(getattr(lhs, 'obj', None))
                if obj_name in param_names:
                    field = getattr(lhs, 'attr', '?')
                    doc.add('WRITES', f'{obj_name}.{field}',
                            'param field modified (+M required)',
                            getattr(node, 'line', 0))
        for a in _RECURSE_ALL:
            c = getattr(node, a, None)
            if isinstance(c, list):
                for x in c: check(x)
            elif c is not None and hasattr(c, 'kind'): check(c)
    for s in (fn.body or []): check(s)


# ── Hook 033: Accumulator Writes ─────────────────────────────────────

@hook(tier=1)
def hook_accumulator_writes(doc: dict, fn: Node):
    """033: var = var + delta pattern (loop accumulator)."""
    def check(node: Node):
        if node is None: return
        kind = getattr(node, 'kind', '')
        if kind == 'ExprStmt': check(getattr(node, 'expr', None)); return
        if kind == 'Assignment':
            lhs = getattr(node, 'lhs', None)
            rhs = getattr(node, 'rhs', None)
            if lhs and rhs:
                lhs_name = _expr_str(lhs)
                rhs_str = _expr_str(rhs)
                # Check if rhs references lhs (val = val + something)
                if lhs_name in rhs_str and lhs_name != '?':
                    doc.add('DATA_FLOW', lhs_name,
                            'accumulator pattern (self-referencing assignment)',
                            getattr(node, 'line', 0))
        for a in _RECURSE_ALL:
            c = getattr(node, a, None)
            if isinstance(c, list):
                for x in c: check(x)
            elif c is not None and hasattr(c, 'kind'): check(c)
    for s in (fn.body or []): check(s)


# ── Hooks 048-050: Guard Analysis (extended) ─────────────────────────

@hook(tier=1)
def hook_guard_analysis(doc: dict, fn: Node):
    """048-050: combined guards, guard ordering, exhaustive guards."""
    guards = doc.by_category('GUARDS')
    if not guards:
        return

    # 048: combined guards — multiple conditions in one guard
    for g in guards:
        if ' & ' in g.detail or ' | ' in g.detail:
            doc.add('GUARDS', 'combined', f'compound condition: {g.detail}',
                    g.line)

    # 049: guard ordering heuristic — are cheap checks first?
    # Heuristic: null checks are cheaper than field accesses
    null_idx = -1
    field_idx = -1
    for i, g in enumerate(guards):
        if 'none' in g.detail.lower() or 'null' in g.subject.lower():
            null_idx = i
        if '.' in g.detail:
            field_idx = i
    if null_idx > 0 and field_idx >= 0 and null_idx > field_idx:
        doc.add('GUARDS', 'ordering hint',
                'null check appears after field access — consider reordering',
                confidence='inferred')

    # 050: exhaustive guards — do returns/throws cover all paths?
    returns = doc.by_category('RETURNS')
    throws = doc.by_category('THROWS')
    total_exits = len(returns) + len(throws)
    if total_exits >= len(guards) + 1:
        doc.add('GUARDS', 'exhaustive', 'all code paths have explicit exits')


# ── Hook 053: Branch Balance ─────────────────────────────────────────

@hook(tier=1)
def hook_branch_balance(doc: dict, fn: Node):
    """053: are branches roughly equal size?"""
    body = fn.body or []
    guard_sizes = []
    current_size = 0
    for s in body:
        kind = getattr(s, 'kind', '')
        inner = getattr(s, 'expr', s) if kind == 'ExprStmt' else s
        if getattr(inner, 'kind', '') == 'Guard':
            if current_size > 0:
                guard_sizes.append(current_size)
            current_size = 0
        else:
            current_size += 1
    if current_size > 0:
        guard_sizes.append(current_size)

    if len(guard_sizes) >= 2:
        max_s = max(guard_sizes)
        min_s = min(guard_sizes)
        if max_s > 3 * min_s and max_s > 5:
            doc.add('COMPLEXITY', 'unbalanced branches',
                    f'branch sizes vary widely ({min_s}–{max_s} stmts)',
                    confidence='inferred')


# ── Hooks 086-088: Error Handling (extended) ─────────────────────────

@hook(tier=1)
def hook_error_extended(doc: dict, fn: Node):
    """086-088: error forwarding, rollback throws, error construction."""
    declared_errors = set(str(e) for e in (fn.error_types or []))
    throws = doc.by_category('THROWS')

    # 087: rollback throws inside transaction
    txns = doc.by_category('TRANSACTION')
    if txns:
        for t in throws:
            if 'Rollback' in t.subject:
                doc.add('ERROR_HANDLING', 'rollback throw',
                        'x Rollback() inside transaction — triggers atomic abort',
                        t.line)

    # 086: error forwarding — thrown type matches ! declaration
    for t in throws:
        if t.subject in declared_errors:
            doc.add('ERROR_HANDLING', f'forwarded: {t.subject}',
                    'thrown error matches ! signature — caller must handle')

    # 088: error construction — extract fields set on error objects
    def check(node: Node):
        if node is None: return
        kind = getattr(node, 'kind', '')
        if kind == 'ErrorThrow':
            pairs = getattr(node, 'pairs', [])
            if pairs:
                field_names = []
                for p in pairs:
                    if hasattr(p, 'key'):
                        field_names.append(str(p.key))
                    elif isinstance(p, tuple) and len(p) >= 1:
                        field_names.append(str(p[0]))
                if field_names:
                    etype = getattr(node, 'typ', '?')
                    doc.add('ERROR_HANDLING', f'{etype} fields',
                            f'constructed with: {", ".join(field_names)}',
                            getattr(node, 'line', 0))
        for a in _RECURSE_ALL:
            c = getattr(node, a, None)
            if isinstance(c, list):
                for x in c: check(x)
            elif c is not None and hasattr(c, 'kind'): check(c)
    for s in (fn.body or []): check(s)


# ── Hook 128: Infer Residence ────────────────────────────────────────

@hook(tier=2)
def hook_infer_residence(doc: dict, fn: Node):
    """128: does return value need +R?"""
    returns = doc.by_category('RETURNS')
    calls = doc.by_category('CALLS')

    # If the return derives from a constructor call, it's likely +R
    for r in returns:
        if '({...})' in r.subject or (r.subject and r.subject[0].isupper()):
            doc.add('MODIFIERS_INFERRED', 'return may be +R',
                    f'returns constructed object ({r.subject}) — likely heap-allocated',
                    confidence='inferred')
            return

    # If the return derives from a param that's +R, the return is +R
    for p in doc.params:
        ptype = str(p.get('type', ''))
        if '+R' in ptype and any(p['name'] in r.subject for r in returns):
            doc.add('MODIFIERS_INFERRED', 'return is +R',
                    f'returns {p["name"]} which is +R',
                    confidence='inferred')
            return


# ── Hook 171: Contract Breaking ──────────────────────────────────────

@hook(tier=4)
def hook_contract_breaking(doc: dict, fn: Node):
    """171: identify what would break if this function's contract changed.
    
    This is informational — it tells the developer what callers depend on.
    Actual breakage detection happens at compile time via the type system.
    """
    purity = doc.by_category('PURITY')
    is_pure = any('pure' in f.subject for f in purity)
    is_det = any('deterministic' in f.subject for f in purity)
    throws = doc.by_category('THROWS')
    txns = doc.by_category('TRANSACTION')

    deps = []
    if is_pure:
        deps.append('callers may cache/memoize this — adding +C would break them')
    if is_det:
        deps.append('callers may depend on determinism — adding +D would break them')
    if not throws:
        deps.append('callers have no error handling — adding ! Error would break them')
    if txns:
        deps.append('used inside transactions — adding +C would make txns unsafe')

    if deps:
        doc.add('CONTRACT', 'breaking risks', '; '.join(deps))


# ── Hooks 034-035: Conditional & Overwrite Writes ────────────────────

@hook(tier=1)
def hook_conditional_writes(doc: dict, fn: Node):
    """034-035: writes inside branches, and double-writes to same target."""
    write_targets = []
    def check(node: Node, in_branch: bool=False):
        if node is None: return
        kind = getattr(node, 'kind', '')
        line = getattr(node, 'line', 0)
        if kind == 'Guard':
            check(getattr(node, 'right', None), True)
            return
        if kind == 'ExprStmt':
            check(getattr(node, 'expr', None), in_branch); return
        if kind == 'Assignment':
            tgt = _expr_str(getattr(node, 'lhs', None))
            if in_branch:
                doc.add('DATA_FLOW', tgt, 'assigned conditionally (inside branch)', line)
            # 035: overwrite detection
            if tgt in write_targets:
                doc.add('DATA_FLOW', tgt, 'overwritten — previous value lost', line,
                        confidence='inferred')
            write_targets.append(tgt)
        for a in _RECURSE_ALL:
            c = getattr(node, a, None)
            if isinstance(c, list):
                for x in c: check(x, in_branch)
            elif c is not None and hasattr(c, 'kind'): check(c, in_branch)
    for s in (fn.body or []): check(s)


# ── Hook 026: Chained Reads ──────────────────────────────────────────

@hook(tier=1)
def hook_chained_reads(doc: dict, fn: Node):
    """026: deep access chains (a.b.c.d) — 3+ levels deep."""
    def check(node: Node):
        if node is None: return
        kind = getattr(node, 'kind', '')
        if kind == 'Member':
            chain = _expr_str(node)
            depth = chain.count('.')
            if depth >= 3:
                doc.add('DATA_FLOW', chain,
                        f'deep access chain ({depth} levels) — consider intermediate variable',
                        getattr(node, 'line', 0), confidence='inferred')
        for a in _RECURSE_ALL:
            c = getattr(node, a, None)
            if isinstance(c, list):
                for x in c: check(x)
            elif c is not None and hasattr(c, 'kind'): check(c)
    for s in (fn.body or []): check(s)


# ── Hook 027: Read Before Write ──────────────────────────────────────

@hook(tier=1)
def hook_read_before_write(doc: dict, fn: Node):
    """027: fields read before being written — initialization pattern."""
    reads_seen = set()
    writes_seen = set()
    def check(node: Node):
        if node is None: return
        kind = getattr(node, 'kind', '')
        if kind == 'Member':
            field_path = _expr_str(node)
            if field_path not in writes_seen:
                reads_seen.add(field_path)
        if kind == 'Assignment':
            tgt = _expr_str(getattr(node, 'lhs', None))
            if tgt in reads_seen:
                doc.add('DATA_FLOW', tgt, 'read before first write — relies on external init',
                        getattr(node, 'line', 0))
            writes_seen.add(tgt)
        for a in _RECURSE_ALL:
            c = getattr(node, a, None)
            if isinstance(c, list):
                for x in c: check(x)
            elif c is not None and hasattr(c, 'kind'): check(c)
    for s in (fn.body or []): check(s)


# ── Hook 047: Type Guards ────────────────────────────────────────────

@hook(tier=1)
def hook_type_guards(doc: dict, fn: Node):
    """047: val :: Type narrowing patterns."""
    def check(node: Node):
        if node is None: return
        kind = getattr(node, 'kind', '')
        if kind == 'BinOp' and getattr(node, 'op', '') == '::':
            target = _expr_str(getattr(node, 'left', None))
            typ = _expr_str(getattr(node, 'right', None))
            doc.add('GUARDS', 'type narrowing',
                    f'{target} narrowed to {typ}', getattr(node, 'line', 0))
        for a in _RECURSE_ALL:
            c = getattr(node, a, None)
            if isinstance(c, list):
                for x in c: check(x)
            elif c is not None and hasattr(c, 'kind'): check(c)
    for s in (fn.body or []): check(s)


# ── Hook 054: Dead Code Detection ────────────────────────────────────

@hook(tier=1)
def hook_dead_code(doc: dict, fn: Node):
    """054: code after r => that can't execute."""
    body = fn.body or []
    found_return = False
    for s in body:
        if found_return:
            doc.add('CONTROL_FLOW', 'dead code',
                    f'unreachable statement after return',
                    getattr(s, 'line', 0), confidence='inferred')
            break
        kind = getattr(s, 'kind', '')
        if kind == 'Return':
            found_return = True
        elif kind == 'ErrorThrow':
            found_return = True  # x Error() also terminates


# ── Hook 057: Conditional Chains ─────────────────────────────────────

@hook(tier=1)
def hook_conditional_chains(doc: dict, fn: Node):
    """057: sequential guard chains acting as switch-case."""
    body = fn.body or []
    consecutive_guards = 0
    for s in body:
        kind = getattr(s, 'kind', '')
        if kind == 'ExprStmt':
            inner = getattr(s, 'expr', None)
            if inner and getattr(inner, 'kind', '') == 'Guard':
                consecutive_guards += 1
                continue
        consecutive_guards = 0
    if consecutive_guards >= 3:
        doc.add('PATTERNS', 'conditional chain',
                f'{consecutive_guards} sequential guards — consider using a dispatch table',
                confidence='inferred')


# ── Hooks 073-074: Pipeline Length & Nested Iteration ────────────────

@hook(tier=1)
def hook_pipeline_depth(doc: dict, fn: Node):
    """073-074: pipeline length and nested iteration detection."""
    max_chain = [0]
    has_nested = [False]
    def check(node: Node, iter_depth: int=0):
        if node is None: return
        kind = getattr(node, 'kind', '')
        if kind == 'Call':
            func = getattr(node, 'func', None)
            if func and getattr(func, 'kind', '') == 'Member':
                method = getattr(func, 'attr', '')
                if method in ('on', 'map', 'filter', 'reduce', 'take'):
                    new_depth = iter_depth + 1
                    if new_depth > max_chain[0]:
                        max_chain[0] = new_depth
                    # Check for nested iteration in the args (callbacks)
                    for arg in (getattr(node, 'args', []) or []):
                        check(arg, new_depth)
                    # Check the receiver for chaining
                    check(getattr(func, 'obj', None), new_depth)
                    return
        if kind == 'Call' and iter_depth > 0:
            func = getattr(node, 'func', None)
            if func and getattr(func, 'kind', '') == 'Member':
                method = getattr(func, 'attr', '')
                if method in ('on', 'map', 'filter'):
                    has_nested[0] = True
        for a in _RECURSE_ALL:
            c = getattr(node, a, None)
            if isinstance(c, list):
                for x in c: check(x, iter_depth)
            elif c is not None and hasattr(c, 'kind'): check(c, iter_depth)
    for s in (fn.body or []): check(s)

    if max_chain[0] >= 3:
        doc.add('PERFORMANCE', 'long pipeline',
                f'{max_chain[0]}-stage transform chain', confidence='inferred')
    if has_nested[0]:
        doc.add('PERFORMANCE', 'nested iteration',
                'iteration inside iteration — potential O(n²)',
                confidence='inferred')


# ── Hooks 081-082: Range Bounds ──────────────────────────────────────

@hook(tier=1)
def hook_range_bounds(doc: dict, fn: Node):
    """081: [a..b] range start/end values."""
    def check(node: Node):
        if node is None: return
        kind = getattr(node, 'kind', '')
        if kind == 'Range':
            start = _expr_str(getattr(node, 'start', getattr(node, 'left', None)))
            end = _expr_str(getattr(node, 'end', getattr(node, 'right', None)))
            if end == 'w':
                doc.add('BOUNDS', 'infinite range', f'[{start}..w]', getattr(node, 'line', 0))
            else:
                doc.add('BOUNDS', 'finite range', f'[{start}..{end}]', getattr(node, 'line', 0))
        for a in _RECURSE_ALL:
            c = getattr(node, a, None)
            if isinstance(c, list):
                for x in c: check(x)
            elif c is not None and hasattr(c, 'kind'): check(c)
    for s in (fn.body or []): check(s)


# ── Hooks 127-129: Modifier Inference (extended) ─────────────────────

@hook(tier=2)
def hook_infer_vectorizable(doc: dict, fn: Node):
    """127: infer +V — all callees are +V, no exceptions, no branches."""
    declared = getattr(fn, 'mods', []) or []
    if any('+V' in str(m) for m in declared):
        return
    callee_docs = getattr(doc, '_callee_docs', {})
    calls = doc.by_category('CALLS')
    if not calls:
        return  # no calls → can't infer from callees

    all_callees_V = True
    for c in calls:
        cname = c.subject.split('(')[0].split('.')[-1]
        cdoc = callee_docs.get(cname)
        if cdoc:
            sig = cdoc.by_category('SIGNATURE')
            if not any('+V' in f.detail for f in sig):
                all_callees_V = False
                break
        else:
            all_callees_V = False
            break

    throws = doc.by_category('THROWS')
    if all_callees_V and not throws:
        doc.add('MODIFIERS_INFERRED', 'possibly +V',
                'all callees are vectorizable and no exceptions thrown',
                confidence='inferred')


@hook(tier=2)
def hook_infer_compiletime(doc: dict, fn: Node):
    """129: infer z f — all callees are z f, no +C, no +D."""
    if getattr(fn, 'is_compiletime', False):
        return
    callee_docs = getattr(doc, '_callee_docs', {})
    calls = doc.by_category('CALLS')
    if not calls:
        return

    all_callees_ct = True
    for c in calls:
        cname = c.subject.split('(')[0].split('.')[-1]
        cdoc = callee_docs.get(cname)
        if cdoc:
            sig = cdoc.by_category('SIGNATURE')
            if not any('compile time' in f.detail for f in sig):
                all_callees_ct = False
                break
        else:
            all_callees_ct = False
            break

    purity = doc.by_category('PURITY')
    is_pure = any('pure' in f.subject for f in purity)
    is_det = any('deterministic' in f.subject for f in purity)
    if all_callees_ct and is_pure and is_det:
        doc.add('MODIFIERS_INFERRED', 'possibly z f',
                'pure, deterministic, all callees are compile-time — could be z f',
                confidence='inferred')


# ── Hooks 116-122: Complexity (extended) ──────────────────────────────

@hook(tier=1)
def hook_complexity_extended(doc: dict, fn: Node):
    """119-122: cyclomatic, cognitive, line count, param count."""
    branches = len(doc.by_category('COMPLEXITY'))
    # Count branches from existing complexity facts
    branch_facts = [f for f in doc.by_category('COMPLEXITY') if f.subject == 'branches']
    nbranches = int(branch_facts[0].detail) if branch_facts else 0

    # 119: cyclomatic = branches + 1
    doc.add('COMPLEXITY', 'cyclomatic', str(nbranches + 1))

    # 120: cognitive complexity — weighted by nesting depth
    cognitive = [0]
    def walk_cognitive(node: Node, depth: int):
        if node is None: return
        kind = getattr(node, 'kind', '')
        if kind == 'Guard':
            cognitive[0] += 1 + depth  # deeper nesting = heavier
        for a in ('body', 'then', 'else_', 'stmts', 'cases', 'items'):
            c = getattr(node, a, None)
            if isinstance(c, list):
                for x in c: walk_cognitive(x, depth + 1)
            elif c is not None and hasattr(c, 'kind'):
                walk_cognitive(c, depth + 1)
    for s in (fn.body or []): walk_cognitive(s, 0)
    doc.add('COMPLEXITY', 'cognitive', str(cognitive[0]))

    # 121: line count (approximate from body nodes)
    body = fn.body or []
    if body:
        first_line = min(getattr(s, 'line', 9999) for s in body)
        last_line = max(_max_line(s) for s in body)
        if last_line > first_line:
            doc.add('COMPLEXITY', 'body lines', str(last_line - first_line + 1))


def _max_line(node: Node):
    """Find the maximum line number in a subtree."""
    if node is None: return 0
    best = getattr(node, 'line', 0)
    for a in ('body', 'then', 'else_', 'stmts', 'cases', 'items',
              'left', 'right', 'expr', 'value', 'args'):
        c = getattr(node, a, None)
        if isinstance(c, list):
            for x in c:
                best = max(best, _max_line(x))
        elif c is not None and hasattr(c, 'kind'):
            best = max(best, _max_line(c))
    return best


# ── Hooks 076-082: Bounds (extended) ─────────────────────────────────

@hook(tier=1)
def hook_bounds_extended(doc: dict, fn: Node):
    """078-082: bounded/unbounded recursion, take on infinite, range bounds, max param."""
    name = getattr(fn, 'name', '')

    # 078-079: recursive calls
    has_recursion = [False]
    has_decreasing = [False]
    def check_recursion(node: Node):
        if node is None: return
        kind = getattr(node, 'kind', '')
        if kind == 'Call':
            callee = _expr_str(getattr(node, 'callee', getattr(node, 'func', None)))
            if callee == name:
                has_recursion[0] = True
                # Check if any arg is name-1 or name-something (decreasing)
                for arg in (getattr(node, 'args', []) or []):
                    astr = _expr_str(arg)
                    if '-' in astr and name[:3] in astr:
                        has_decreasing[0] = True
        for a in ('body','then','else_','stmts','cases','items','expr','left','right','lhs','rhs',
                   'args','elements','left','right','expr','value'):
            c = getattr(node, a, None)
            if isinstance(c, list):
                for x in c: check_recursion(x)
            elif c is not None and hasattr(c, 'kind'): check_recursion(c)
    for s in (fn.body or []): check_recursion(s)

    if has_recursion[0]:
        if has_decreasing[0]:
            doc.add('BOUNDS', 'bounded recursion',
                    'recursive with decreasing argument')
        else:
            doc.add('BOUNDS', 'unbounded recursion',
                    'recursive without obvious termination guard',
                    confidence='inferred')

    # 080: take on infinite
    has_take_after_infinite = [False]
    def check_take(node: Node):
        if node is None: return
        kind = getattr(node, 'kind', '')
        if kind == 'Call' and getattr(getattr(node, 'func', None), 'attr', '') == 'take':
            recv = getattr(getattr(node, 'func', None), 'obj', None)
            if recv and getattr(recv, 'kind', '') == 'Call':
                has_take_after_infinite[0] = True
        for a in ('body','then','else_','stmts','args','receiver','expr'):
            c = getattr(node, a, None)
            if isinstance(c, list):
                for x in c: check_take(x)
            elif c is not None and hasattr(c, 'kind'): check_take(c)
    for s in (fn.body or []): check_take(s)
    if has_take_after_infinite[0]:
        doc.add('BOUNDS', 'take-bounded', 'infinite source bounded by .take()')

    # 082: max param on iteration
    def check_max(node: Node):
        if node is None: return
        kind = getattr(node, 'kind', '')
        if kind == 'Call' and getattr(getattr(node, 'func', None), 'attr', '') in ('on', 'map', 'filter'):
            args = getattr(node, 'args', []) or []
            for arg in args:
                astr = _expr_str(arg)
                if 'max' in astr:
                    doc.add('BOUNDS', 'max concurrency',
                            f'iteration bounded by {{ max: N }}', getattr(node, 'line', 0))
        for a in ('body','then','else_','stmts','args','receiver','expr'):
            c = getattr(node, a, None)
            if isinstance(c, list):
                for x in c: check_max(x)
            elif c is not None and hasattr(c, 'kind'): check_max(c)
    for s in (fn.body or []): check_max(s)


# ══ TIER 3: PATTERNS (reads all lower tiers) ════════════════════════

@hook(tier=3)
def hook_patterns_extended(doc: dict, fn: Node):
    """150-160: composite pattern recognition from lower-tier facts."""
    calls = doc.by_category('CALLS')
    writes = doc.by_category('WRITES')
    reads = doc.by_category('READS')
    iterates = doc.by_category('ITERATES')
    guards = doc.by_category('GUARDS')
    returns = doc.by_category('RETURNS')
    throws = doc.by_category('THROWS')
    txns = doc.by_category('TRANSACTION')
    complexity = doc.by_category('COMPLEXITY')

    # 150: builder pattern — chained method calls
    chained = [c for c in calls if c.detail == 'method call' and '.' in c.subject]
    if len(chained) >= 3:
        subjects = [c.subject.split('.')[-1] for c in chained]
        doc.add('PATTERNS', 'builder chain',
                f'fluent method chain: {" → ".join(subjects[:5])}')

    # 151: fan-out-fan-in — multiple parallel transforms then merge
    maps = [i for i in iterates if '.map()' in i.detail]
    if len(maps) >= 2:
        doc.add('PATTERNS', 'fan-out',
                f'{len(maps)} parallel transform stages', confidence='inferred')

    # 153: cache lookup — check then compute
    has_none_check = any('none' in g.detail.lower() for g in guards)
    has_assignment_after = len(writes) > 0
    if has_none_check and has_assignment_after and returns:
        doc.add('PATTERNS', 'check-then-compute',
                'checks for none/missing, computes if absent', confidence='inferred')

    # 154: event handler — e(obj).on() with lifecycle
    event_calls = [c for c in calls if '.on' in c.subject and 'e(' in c.subject]
    if event_calls:
        doc.add('PATTERNS', 'event subscription',
                f'{len(event_calls)} event handler(s) registered')

    # 155: factory — +G method returning new instance
    sig_facts = doc.by_category('SIGNATURE')
    is_static = any('static' in f.subject for f in sig_facts)
    has_constructor = any('({...})' in c.subject for c in calls)
    if is_static and has_constructor and returns:
        doc.add('PATTERNS', 'factory',
                'static method that constructs and returns a new instance')

    # 158: pipeline — .map().filter().reduce() chain
    if len(iterates) >= 2:
        methods = [i.detail.strip('.()') for i in iterates]
        doc.add('PATTERNS', 'pipeline',
                f'transform chain: {" → ".join(methods)}')

    # 160: resource scope — acquire then use with RAII
    has_raii = any('+R(RAII)' in str(p.get('mods', [])) for p in doc.params)
    if has_raii:
        doc.add('PATTERNS', 'resource scope',
                'receives RAII resource — cleanup automatic on scope exit')

    # Decomposition hint
    stmt_facts = [f for f in complexity if f.subject == 'statements']
    nstmts = int(stmt_facts[0].detail) if stmt_facts else 0
    branch_facts = [f for f in complexity if f.subject == 'branches']
    nbranches = int(branch_facts[0].detail) if branch_facts else 0
    if nstmts > 15 and nbranches > 3:
        doc.add('PATTERNS', 'decomposition candidate',
                f'{nstmts} statements, {nbranches} branches — consider splitting',
                confidence='inferred')

    # Single responsibility check
    categories_with_data = set()
    for f in doc.facts:
        if f.category in ('WRITES', 'ITERATES', 'TRANSACTION', 'THROWS'):
            categories_with_data.add(f.category)
    if len(categories_with_data) >= 4:
        doc.add('PATTERNS', 'many concerns',
                f'touches {len(categories_with_data)} different concern areas',
                confidence='inferred')


@hook(tier=3)
def hook_pattern_dispatch(doc: dict, fn: Node):
    """159: Dispatch table / state machine — ternary chain on same variable."""
    guards = doc.by_category('GUARDS')
    cond_chain = doc.by_category('PATTERNS')
    if any('conditional chain' in p.subject for p in cond_chain):
        doc.add('PATTERNS', 'state machine candidate',
                'sequential guards suggest a state machine or dispatch table',
                confidence='inferred')


@hook(tier=3)
def hook_pattern_validator(doc: dict, fn: Node):
    """New: Validator pattern — multiple guards, no writes, returns bool or throws."""
    guards = doc.by_category('GUARDS')
    writes = doc.by_category('WRITES')
    purity = doc.by_category('PURITY')
    returns = doc.by_category('RETURNS')
    ret_type = str(doc.returns) if doc.returns else ''

    if len(guards) >= 2 and not writes:
        if ret_type in ('L', 'Bool', 'bool') or doc.error_types:
            doc.add('PATTERNS', 'validator',
                    f'{len(guards)} validation checks — input validation function')


@hook(tier=3)
def hook_pattern_mapper(doc: dict, fn: Node):
    """New: Mapper/transformer — takes collection, returns collection, no side effects."""
    purity = doc.by_category('PURITY')
    iterates = doc.by_category('ITERATES')
    ret_type = str(doc.returns) if doc.returns else ''

    is_pure = any('pure' in f.subject for f in purity)
    takes_list = any('[' in str(p.get('type', '')) for p in doc.params)
    returns_list = '[' in ret_type

    if is_pure and takes_list and returns_list and iterates:
        doc.add('PATTERNS', 'mapper',
                'pure collection transformer — takes list, returns list, no side effects')


@hook(tier=3)
def hook_pattern_constructor(doc: dict, fn: Node):
    """New: Constructor/initializer — lots of t.field writes."""
    self_writes = [f for f in doc.by_category('WRITES') if f.subject.startswith('t.')]
    if len(self_writes) >= 3:
        fields = [w.subject.split('.')[-1] for w in self_writes]
        doc.add('PATTERNS', 'initializer',
                f'sets {len(self_writes)} instance fields: {", ".join(fields[:5])}')


@hook(tier=3)
def hook_pattern_delegator(doc: dict, fn: Node):
    """New: Delegator — thin wrapper that calls one function and returns its result."""
    calls = doc.by_category('CALLS')
    returns = doc.by_category('RETURNS')
    complexity = doc.by_category('COMPLEXITY')
    stmt_facts = [f for f in complexity if f.subject == 'statements']
    nstmts = int(stmt_facts[0].detail) if stmt_facts else 99

    unique_calls = set(c.subject for c in calls)
    if nstmts <= 3 and len(unique_calls) == 1 and returns:
        doc.add('PATTERNS', 'delegator',
                f'thin wrapper — delegates to {calls[0].subject}')


@hook(tier=3)
def hook_pattern_predicate(doc: dict, fn: Node):
    """New: Predicate — returns boolean, no side effects."""
    purity = doc.by_category('PURITY')
    ret_type = str(doc.returns) if doc.returns else ''

    is_pure = any('pure' in f.subject for f in purity)
    returns_bool = ret_type in ('L', 'Bool', 'bool')

    if is_pure and returns_bool:
        doc.add('PATTERNS', 'predicate',
                'pure boolean function — can be used in .filter() and guards')


# ── Hook 14: MODIFIERS — infer tacit modifiers from body + callees ───
#
# Tier 2: runs AFTER body analysis (tier 1) so it can read CALLS facts,
# and AFTER callees have been analyzed (derive_module processes in topo
# order) so callee_docs contains their inferred modifiers.
#
# The compiler already enforces adding +R, +A etc. where required.
# These hooks catch the IMPLICIT modifiers — things the function IS
# but didn't declare, because the looser default applies:
#   +C (capabilities) — default is -C, but body may call capability fns
#   +D (nondet)     — default is -D, but body may call nondeterministic fns
#   +N (nullable)   — return may be nullable based on body paths

@hook(tier=2)
def hook_infer_effects(doc: dict, fn: Node):
    """Infer +C from body: does this function have capabilities?
    
    Walk calls. If any callee is known +C (from its UDoc or its signature),
    this function is tacitly +C. This propagates upward through the call
    graph because derive_module processes callees first.
    """
    declared_mods = getattr(fn, 'mods', []) or []
    if any('+C' in str(m) for m in declared_mods):
        return  # already declared, nothing to infer

    # Check body for known effectful calls
    calls = doc.by_category('CALLS')
    callee_docs = getattr(doc, '_callee_docs', {})
    
    for call_fact in calls:
        callee_name = call_fact.subject.split('(')[0].split('.')[-1]
        # Check callee's derived docs
        callee_doc = callee_docs.get(callee_name)
        if callee_doc:
            callee_purity = callee_doc.by_category('PURITY')
            callee_inferred = callee_doc.by_category('MODIFIERS_INFERRED')
            if any('effectful' in f.subject or 'tacitly +C' in f.detail
                   for f in callee_purity + callee_inferred):
                doc.add('MODIFIERS_INFERRED', 'tacitly +C',
                        f'calls {callee_name} which has side effects',
                        confidence='inferred')
                return

    # Check for direct effectful patterns in body
    if _body_has(fn, ('Call',), _is_effectful_call):
        doc.add('MODIFIERS_INFERRED', 'tacitly +C',
                'body contains effectful calls (I/O, logging, network)',
                confidence='inferred')


@hook(tier=2)
def hook_infer_determinism(doc: dict, fn: Node):
    """Infer +D from body: is this function nondeterministic?"""
    declared_mods = getattr(fn, 'mods', []) or []
    if any('+D' in str(m) for m in declared_mods):
        return

    calls = doc.by_category('CALLS')
    callee_docs = getattr(doc, '_callee_docs', {})

    for call_fact in calls:
        callee_name = call_fact.subject.split('(')[0].split('.')[-1]
        callee_doc = callee_docs.get(callee_name)
        if callee_doc:
            callee_inferred = callee_doc.by_category('MODIFIERS_INFERRED')
            if any('tacitly +D' in f.detail or 'nondeterministic' in f.subject
                   for f in callee_inferred):
                doc.add('MODIFIERS_INFERRED', 'tacitly +D',
                        f'calls {callee_name} which is nondeterministic',
                        confidence='inferred')
                return

    if _body_has(fn, ('Call',), _is_nondeterministic_call):
        doc.add('MODIFIERS_INFERRED', 'tacitly +D',
                'body calls nondeterministic functions (Random, Time.now)',
                confidence='inferred')


@hook(tier=2)
def hook_infer_async(doc: dict, fn: Node):
    """Infer +A from body: does this function spawn or await fibers?"""
    if getattr(fn, 'is_async', False):
        return  # already declared

    has_async_call = _body_has(fn, ('AsyncCall',), lambda n: True)
    if has_async_call:
        doc.add('MODIFIERS_INFERRED', 'tacitly +A',
                'body contains async calls (a keyword)',
                confidence='inferred')


@hook(tier=2)
def hook_infer_nullable_return(doc: dict, fn: Node):
    """Infer +N on return: can this function return none?"""
    returns = doc.by_category('RETURNS')
    for r in returns:
        if 'none' in r.subject.lower() or r.subject == '?':
            doc.add('MODIFIERS_INFERRED', 'return may be +N',
                    'at least one code path returns none',
                    confidence='inferred')
            return

    # Check for early-return guards that return none
    guards = doc.by_category('GUARDS')
    for g in guards:
        if 'returns none' in g.detail.lower():
            doc.add('MODIFIERS_INFERRED', 'return may be +N',
                    f'early return of none {g.detail}',
                    confidence='inferred')
            return


@hook(tier=2)
def hook_transaction_safety(doc: dict, fn: Node):
    """Check if transaction blocks contain only -C -D code.
    
    The linter already enforces this, but this hook makes it a
    documentable fact: 'transaction block is provably safe for retry'.
    """
    txns = doc.by_category('TRANSACTION')
    if not txns:
        return

    inferred = doc.by_category('MODIFIERS_INFERRED')
    has_effects_inside = any('+C' in f.subject for f in inferred)
    has_nondet_inside = any('+D' in f.subject for f in inferred)

    if not has_effects_inside and not has_nondet_inside:
        doc.add('MODIFIERS_INFERRED', 'transaction safe',
                'transaction block contains only pure deterministic code — safe for automatic retry')
    else:
        doc.add('MODIFIERS_INFERRED', 'transaction warning',
                'transaction block may contain effectful or nondeterministic code',
                confidence='inferred')


# ── Hooks 130-132: Error Propagation ─────────────────────────────────

@hook(tier=2)
def hook_error_propagation(doc: dict, fn: Node):
    """130-132: callee error types, unhandled errors, error subsumption."""
    declared_errors = set(str(e) for e in (fn.error_types or []))
    callee_docs = getattr(doc, '_callee_docs', {})
    calls = doc.by_category('CALLS')
    handlers = set()

    # Find registered error handlers in body (x.on patterns)
    def find_handlers(node: Node):
        if node is None: return
        kind = getattr(node, 'kind', '')
        if kind == 'ErrorHandler':
            for p in (getattr(node, 'policies', []) or []):
                # Try to extract the error type from the handler param
                hstr = _expr_str(p)
                handlers.add(hstr)
        for a in ('body','then','else_','stmts','cases','items','expr','left','right','lhs','rhs'):
            c = getattr(node, a, None)
            if isinstance(c, list):
                for x in c: find_handlers(x)
            elif c is not None and hasattr(c, 'kind'): find_handlers(c)
    for s in (fn.body or []): find_handlers(s)

    # 130: collect all callee error types
    all_callee_errors = set()
    for call_fact in calls:
        callee_name = call_fact.subject.split('(')[0].split('.')[-1]
        callee_doc = callee_docs.get(callee_name)
        if callee_doc:
            for et in callee_doc.error_types:
                all_callee_errors.add(str(et))

    if all_callee_errors:
        doc.add('ERROR_FLOW', 'callee errors',
                f'callees can throw: {", ".join(sorted(all_callee_errors))}')

    # 131: unhandled callee errors
    for err in all_callee_errors:
        if err not in declared_errors and err not in handlers:
            doc.add('ERROR_FLOW', f'unhandled: {err}',
                    f'callee throws {err} but not in ! signature or x.on()',
                    confidence='inferred')

    # 132: error subsumption — callee error is subtype of declared
    for err in all_callee_errors:
        if err in declared_errors:
            doc.add('ERROR_FLOW', f'forwarded: {err}',
                    'callee error declared in this function\'s ! signature')


# ── Hooks 134-137: Safety Analysis ───────────────────────────────────

@hook(tier=2)
def hook_safety(doc: dict, fn: Node):
    """134-137: race freedom, resource leaks, use-after-cleanup."""
    writes = doc.by_category('WRITES')
    reads = doc.by_category('READS')
    txns = doc.by_category('TRANSACTION')
    throws = doc.by_category('THROWS')

    # 134: race freedom — all writes to shared state use << or are inside << ( )
    mvcc_writes = [w for w in writes if '<<' in w.detail]
    plain_writes = [w for w in writes if '<<' not in w.detail and 'assigned' in w.detail]
    global_writes = [w for w in writes if w.subject[0].isupper() and '.' in w.subject]

    if mvcc_writes and not plain_writes:
        doc.add('SAFETY', 'race-free writes',
                'all shared-state modifications use atomic << patches')
    elif global_writes:
        for gw in global_writes:
            if '<<' not in gw.detail:
                doc.add('SAFETY', f'potential race: {gw.subject}',
                        'writes to global state without << — may race under concurrency',
                        confidence='inferred')

    # 136: resource leak — +R(RAII) constructor without matching scope
    calls = doc.by_category('CALLS')
    raii_constructions = [c for c in calls if 'RAII' in c.subject]
    if raii_constructions and not txns:
        # If RAII resource is constructed but function has error throws,
        # check if cleanup could be missed
        if throws:
            doc.add('SAFETY', 'resource leak risk',
                    'RAII resource constructed in function that can throw — '
                    'verify cleanup runs on error path',
                    confidence='inferred')

    # Overall safety summary
    purity = doc.by_category('PURITY')
    is_pure = any('pure' in f.subject for f in purity)
    if is_pure and not global_writes:
        doc.add('SAFETY', 'provably safe',
                'pure function — no shared state, no side effects, no races')


# ── Hooks 138-141: Performance Hints ─────────────────────────────────

@hook(tier=2)
def hook_performance(doc: dict, fn: Node):
    """138-141: hot path depth, allocation density, vectorization blockers."""
    calls = doc.by_category('CALLS')
    complexity = doc.by_category('COMPLEXITY')
    iterates = doc.by_category('ITERATES')

    # 138: call chain depth
    callee_docs = getattr(doc, '_callee_docs', {})
    max_depth = 0
    for call_fact in calls:
        callee_name = call_fact.subject.split('(')[0].split('.')[-1]
        callee_doc = callee_docs.get(callee_name)
        if callee_doc:
            callee_perf = callee_doc.by_category('PERFORMANCE')
            for pf in callee_perf:
                if pf.subject == 'call depth':
                    try:
                        d = int(pf.detail.split(':')[0])
                        max_depth = max(max_depth, d)
                    except (ValueError, IndexError):
                        pass
    doc.add('PERFORMANCE', 'call depth', f'{max_depth + 1}: this function + {max_depth} callee levels')

    # 139: allocation density
    constructor_calls = [c for c in calls if '({...})' in c.subject or c.subject[0].isupper()]
    stmt_facts = [f for f in complexity if f.subject == 'statements']
    nstmts = int(stmt_facts[0].detail) if stmt_facts else 1
    if constructor_calls:
        density = len(constructor_calls) / max(nstmts, 1)
        if density > 0.3:
            doc.add('PERFORMANCE', 'allocation-heavy',
                    f'{len(constructor_calls)} heap allocations in {nstmts} statements',
                    confidence='inferred')

    # 140: vectorization blockers
    sig_facts = doc.by_category('SIGNATURE')
    has_V = any('+V' in f.detail for f in sig_facts)
    if has_V:
        # Check for things that block vectorization
        if doc.by_category('THROWS'):
            doc.add('PERFORMANCE', 'vectorization blocker',
                    '+V function contains throws — SIMD lanes cannot diverge on exceptions',
                    confidence='inferred')

    # 141: fusion opportunities
    if len(iterates) >= 2:
        methods = [i.detail for i in iterates]
        fusible = all(m in ('.map()', '.filter()') for m in methods)
        if fusible:
            doc.add('PERFORMANCE', 'fusion opportunity',
                    f'{len(iterates)} adjacent transforms — compiler can fuse into one loop')


# ── Hook 15: CONTEXT — assemble facts for u keyword LLM ─────────────
#
# Tier 2: produces a structured context block that the u keyword
# implementation can feed directly into an LLM prompt. The facts are
# organized for KV cache efficiency:
#   1. Stable callee summaries first (cacheable across regenerations)
#   2. This function's signature and constraints
#   3. Call site expectations last (most volatile)

@hook(tier=2)
def hook_u_context(doc: dict, fn: Node):
    """If this is a u f function, assemble the LLM context block."""
    if not getattr(fn, 'is_ai', False):
        return

    callee_docs = getattr(doc, '_callee_docs', {})

    # Layer 1: callee summaries (stable, cacheable)
    for name, cdoc in sorted(callee_docs.items()):
        summary_parts = []
        for f in cdoc.facts:
            if f.category in ('PURITY', 'SIGNATURE', 'MODIFIERS_INFERRED'):
                summary_parts.append(f'{f.subject}: {f.detail}')
        if summary_parts:
            doc.add('U_CONTEXT', f'callee:{name}',
                    '; '.join(summary_parts[:5]))

    # Layer 2: this function's constraints (from signature)
    constraints = []
    for f in doc.by_category('SIGNATURE'):
        constraints.append(f'{f.subject}: {f.detail}')
    if constraints:
        doc.add('U_CONTEXT', 'constraints',
                '; '.join(constraints))

    # Layer 3: inferred modifiers (what the body MUST satisfy)
    inferred = doc.by_category('MODIFIERS_INFERRED')
    if inferred:
        reqs = [f'{f.subject}: {f.detail}' for f in inferred]
        doc.add('U_CONTEXT', 'inferred requirements',
                '; '.join(reqs))


# ── Hook 13: PATTERNS — recognized idioms ────────────────────────────

@hook(tier=3)
def hook_patterns(doc: dict, fn: Node):
    facts = doc.facts  # read what other hooks already found

    # Guard-and-throw: has GUARDS facts
    guards = doc.by_category('GUARDS')
    if guards:
        doc.add('PATTERNS', 'guard-and-throw',
                f'{len(guards)} precondition(s) checked before main logic')

    # Accumulator: local +M variable used in iteration
    writes = doc.by_category('WRITES')
    iterates = doc.by_category('ITERATES')
    if writes and iterates:
        doc.add('PATTERNS', 'accumulator',
                'iterates and accumulates into a mutable local', confidence='inferred')

    # Transaction: has TRANSACTION facts
    txns = doc.by_category('TRANSACTION')
    if txns:
        doc.add('PATTERNS', 'transactional',
                'modifies shared state atomically')

    # Pure transform: no writes, no throws, has return
    if not writes and not doc.by_category('THROWS') and doc.by_category('RETURNS'):
        doc.add('PATTERNS', 'pure transform',
                'computes and returns without modifying anything')


# ── Expression stringifier ───────────────────────────────────────────

def _expr_str(node: Node) -> str:
    if node is None:
        return '?'
    if isinstance(node, str):
        return node
    kind = getattr(node, 'kind', '')
    if kind == 'Member':
        return f'{_expr_str(getattr(node, "obj", None))}.{getattr(node, "attr", "?")}'
    if kind == 'Identifier':
        return getattr(node, 'name', getattr(node, 'value', '?'))
    if kind == 'Literal':
        return str(getattr(node, 'value', '?'))
    if kind == 'BinOp':
        op = getattr(node, 'op', '?')
        return f'{_expr_str(getattr(node, "left", None))} {op} {_expr_str(getattr(node, "right", None))}'
    if kind == 'UnaryOp':
        return f'{getattr(node, "op", "?")}{_expr_str(getattr(node, "operand", None))}'
    if kind == 'Call':
        fn = _expr_str(getattr(node, 'callee', getattr(node, 'func', None)))
        return f'{fn}(...)'
    if kind == 'Index':
        return f'{_expr_str(getattr(node, "object", None))}[{_expr_str(getattr(node, "index", None))}]'
    if kind == 'Constructor':
        return getattr(node, 'name', '?') + '({...})'
    return getattr(node, 'name', getattr(node, 'value', kind or '?'))


# ══ TIER 4: SYNTHESIS (assembles output from all facts) ═════════════

@hook(tier=4)
def hook_synopsis(doc: dict, fn: Node):
    """161: Generate a one-line synopsis from accumulated facts."""
    name = doc.name
    purity = doc.by_category('PURITY')
    writes = doc.by_category('WRITES')
    guards = doc.by_category('GUARDS')
    txns = doc.by_category('TRANSACTION')
    iterates = doc.by_category('ITERATES')
    patterns = doc.by_category('PATTERNS')
    throws = doc.by_category('THROWS')
    returns = doc.by_category('RETURNS')

    parts = []

    # What kind of function is it?
    if any('pure transform' in p.subject for p in patterns):
        parts.append('Pure transform')
    elif any('transactional' in p.subject for p in patterns):
        parts.append('Transactional operation')
    elif any('accumulator' in p.subject for p in patterns):
        parts.append('Aggregation')
    elif any('pipeline' in p.subject for p in patterns):
        parts.append('Pipeline')
    elif any('factory' in p.subject for p in patterns):
        parts.append('Factory method')
    elif any('guard' in p.subject for p in patterns):
        parts.append('Guarded computation')
    elif iterates:
        parts.append('Iteration')
    elif writes:
        parts.append('Mutation')
    elif returns:
        parts.append('Computation')
    else:
        parts.append('Procedure')

    # What does it operate on?
    param_names = [p['name'] for p in doc.params]
    if param_names:
        parts.append(f'over {", ".join(param_names[:3])}')

    # Key constraint
    if txns:
        parts.append('(atomic)')
    if throws:
        error_names = [t.subject for t in throws]
        parts.append(f'(can fail: {", ".join(error_names[:2])})')
    if any('pure' in p.subject for p in purity):
        parts.append('(pure)')

    synopsis = ' '.join(parts)
    doc.add('SYNOPSIS', 'one-line', synopsis)


@hook(tier=4)
def hook_preconditions(doc: dict, fn: Node):
    """166: Assemble preconditions from GUARDS facts."""
    guards = doc.by_category('GUARDS')
    if not guards:
        doc.add('CONTRACT', 'preconditions', 'none — accepts all valid-typed inputs')
        return

    conditions = []
    for g in guards:
        if g.subject != 'early return':
            conditions.append(f'{g.subject} {g.detail}')
        else:
            conditions.append(g.detail)
    doc.add('CONTRACT', 'preconditions', '; '.join(conditions))


@hook(tier=4)
def hook_postconditions(doc: dict, fn: Node):
    """167: Assemble postconditions from WRITES + RETURNS facts."""
    writes = doc.by_category('WRITES')
    returns = doc.by_category('RETURNS')
    txns = doc.by_category('TRANSACTION')

    conditions = []
    if returns:
        ret_exprs = [r.subject for r in returns if r.subject != '?']
        if ret_exprs:
            conditions.append(f'returns: {", ".join(set(ret_exprs))}')
    if writes:
        mvcc = [w for w in writes if '<<' in w.detail]
        plain = [w for w in writes if '<<' not in w.detail]
        if mvcc:
            targets = set(w.subject for w in mvcc)
            conditions.append(f'atomically modifies: {", ".join(targets)}')
        if plain:
            targets = set(w.subject for w in plain)
            conditions.append(f'assigns: {", ".join(targets)}')
    if txns:
        conditions.append('all modifications are atomic (transaction)')

    doc.add('CONTRACT', 'postconditions',
            '; '.join(conditions) if conditions else 'none — no observable side effects')


@hook(tier=4)
def hook_invariants(doc: dict, fn: Node):
    """168: Assemble invariants from PURITY + BOUNDS + SAFETY facts."""
    purity = doc.by_category('PURITY')
    bounds = doc.by_category('BOUNDS')
    safety = doc.by_category('SAFETY')

    invs = []
    if any('pure' in f.subject for f in purity):
        invs.append('referentially transparent')
    if any('deterministic' in f.subject for f in purity):
        invs.append('deterministic')
    if any('bounded' in f.subject for f in bounds):
        invs.append('terminates')
    if any('race-free' in f.subject for f in safety):
        invs.append('race-free')
    if any('provably safe' in f.subject for f in safety):
        invs.append('provably safe')

    doc.add('CONTRACT', 'invariants',
            ', '.join(invs) if invs else 'none proven')


@hook(tier=4)
def hook_param_descriptions(doc: dict, fn: Node):
    """162: Generate per-param descriptions from accumulated facts."""
    reads = doc.by_category('READS')
    writes = doc.by_category('WRITES')
    guards = doc.by_category('GUARDS')

    for p in doc.params:
        pname = p['name']
        desc_parts = []

        # What's read from this param?
        param_reads = [r for r in reads if r.subject.startswith(f'{pname}.')]
        if param_reads:
            fields = [r.subject.split('.')[-1] for r in param_reads]
            desc_parts.append(f'fields accessed: {", ".join(set(fields))}')

        # Is it written?
        param_writes = [w for w in writes if pname in w.subject]
        if param_writes:
            desc_parts.append('modified')

        # Is it guarded?
        param_guards = [g for g in guards if pname in g.detail]
        if param_guards:
            desc_parts.append(f'validated: {param_guards[0].detail}')

        # Modifiers
        mods = p.get('mods', [])
        type_str = p.get('type', '') or ''
        if '+R' in str(mods) + type_str:
            desc_parts.append('heap-allocated')
        if '+M' in str(mods) + type_str:
            desc_parts.append('mutable')

        if desc_parts:
            doc.add('PARAM_DOC', pname, '; '.join(desc_parts))


@hook(tier=4)
def hook_return_description(doc: dict, fn: Node):
    """163: Describe the return value."""
    returns = doc.by_category('RETURNS')
    ret_type = str(doc.returns) if doc.returns else 'none'

    if not returns or ret_type == 'none':
        doc.add('RETURN_DOC', 'void', 'no return value')
        return

    sources = set()
    for r in returns:
        if r.subject and r.subject != '?':
            sources.add(r.subject)

    if sources:
        doc.add('RETURN_DOC', ret_type, f'derived from: {", ".join(sources)}')
    else:
        doc.add('RETURN_DOC', ret_type, 'return value')


@hook(tier=4)
def hook_error_descriptions(doc: dict, fn: Node):
    """164: Describe each throwable error with its trigger condition."""
    throws = doc.by_category('THROWS')
    guards = doc.by_category('GUARDS')

    for t in throws:
        etype = t.subject
        # Find the matching guard that triggers this error
        trigger = None
        for g in guards:
            if g.subject == etype:
                trigger = g.detail
                break
        if trigger:
            doc.add('ERROR_DOC', etype, f'thrown {trigger}')
        else:
            doc.add('ERROR_DOC', etype, 'thrown explicitly (no guard condition found)')


@hook(tier=4)
def hook_side_effect_summary(doc: dict, fn: Node):
    """165: Summarize side effects."""
    writes = doc.by_category('WRITES')
    calls = doc.by_category('CALLS')
    inferred = doc.by_category('MODIFIERS_INFERRED')

    effects = []
    mvcc_writes = [w for w in writes if '<<' in w.detail]
    if mvcc_writes:
        targets = set(w.subject for w in mvcc_writes)
        effects.append(f'modifies {", ".join(targets)} via MVCC')

    effectful_calls = [c for c in calls if any(e in c.subject for e in
                       ('File.', 'HTTP.', 'Log.', 'System.', 'Database.'))]
    if effectful_calls:
        effects.append(f'I/O: {", ".join(set(c.subject for c in effectful_calls))}')

    if any('+C' in f.subject or '+C' in f.detail for f in inferred):
        if not effects:
            effects.append('has capabilities (inferred from callees)')

    doc.add('SIDE_EFFECTS', 'summary',
            '; '.join(effects) if effects else 'none — pure function')


@hook(tier=4)
def hook_grokers_node(doc: dict, fn: Node):
    """189: Export as a Grokers-compatible symbol record."""
    synopsis = doc.by_category('SYNOPSIS')
    contract = doc.by_category('CONTRACT')
    side_effects = doc.by_category('SIDE_EFFECTS')

    record = {
        'name': doc.name,
        'type': 'function',
        'signature': f'{doc.name}({", ".join(p["name"] + ": " + str(p.get("type","?")) for p in doc.params)})',
        'returns': str(doc.returns) if doc.returns else 'none',
        'errors': [str(e) for e in doc.error_types],
        'synopsis': synopsis[0].detail if synopsis else '',
        'preconditions': next((c.detail for c in contract if c.subject == 'preconditions'), ''),
        'postconditions': next((c.detail for c in contract if c.subject == 'postconditions'), ''),
        'invariants': next((c.detail for c in contract if c.subject == 'invariants'), ''),
        'side_effects': side_effects[0].detail if side_effects else '',
    }
    doc.add('GROKERS', 'symbol', str(record))


@hook(tier=4)
def hook_grokers_edges(doc: dict, fn: Node):
    """190: Export call/read/write edges for Grokers graph."""
    calls = doc.by_category('CALLS')
    reads = doc.by_category('READS')
    writes = doc.by_category('WRITES')

    for c in calls:
        doc.add('GROKERS_EDGE', f'calls:{c.subject}', c.detail, c.line)
    for r in reads:
        doc.add('GROKERS_EDGE', f'reads:{r.subject}', r.detail, r.line)
    for w in writes:
        doc.add('GROKERS_EDGE', f'writes:{w.subject}', w.detail, w.line)


@hook(tier=4)
def hook_lsp_hover(doc: dict, fn: Node):
    """186: Generate IDE hover tooltip content."""
    synopsis = doc.by_category('SYNOPSIS')
    purity = doc.by_category('PURITY')
    throws = doc.by_category('THROWS')
    contract = doc.by_category('CONTRACT')
    side_effects = doc.by_category('SIDE_EFFECTS')

    parts = []
    # Signature line
    params_str = ', '.join(f'{p["name"]}: {p.get("type","?")}' for p in doc.params)
    ret = str(doc.returns) if doc.returns else 'none'
    sig = f'f {doc.name}({params_str}) → {ret}'
    if doc.error_types:
        sig += f' ! {", ".join(str(e) for e in doc.error_types)}'
    parts.append(sig)

    if synopsis:
        parts.append(synopsis[0].detail)

    badges = []
    if any('pure' in f.subject for f in purity): badges.append('pure')
    if any('deterministic' in f.subject for f in purity): badges.append('deterministic')
    if getattr(fn, 'is_async', False): badges.append('async')
    if getattr(fn, 'is_ai', False): badges.append('u f')
    if badges:
        parts.append(' '.join(f'[{b}]' for b in badges))

    if throws:
        parts.append('Throws: ' + ', '.join(t.subject for t in throws))

    effects = [f for f in side_effects if 'none' not in f.detail]
    if effects:
        parts.append('Effects: ' + effects[0].detail)

    doc.add('LSP', 'hover', '\n'.join(parts))


@hook(tier=4)
def hook_lsp_signature(doc: dict, fn: Node):
    """187: Generate IDE signature help."""
    params_parts = []
    param_docs = doc.by_category('PARAM_DOC')
    param_doc_map = {f.subject: f.detail for f in param_docs}

    for p in doc.params:
        name = p['name']
        typ = p.get('type', '?')
        pdoc = param_doc_map.get(name, '')
        label = f'{name}: {typ}'
        if pdoc:
            label += f'  // {pdoc}'
        params_parts.append(label)

    doc.add('LSP', 'signature', f'{doc.name}({", ".join(params_parts)})')


@hook(tier=4)
def hook_openapi_fragment(doc: dict, fn: Node):
    """188: Generate OpenAPI-compatible endpoint doc for HTTP handlers."""
    # Only generate for functions that look like route handlers
    params = doc.params
    has_request = any(p.get('type','') and 'Request' in str(p.get('type','')) for p in params)
    has_response = doc.returns and 'Response' in str(doc.returns)

    if not has_request and not has_response:
        return  # not a route handler

    synopsis = doc.by_category('SYNOPSIS')
    throws = doc.by_category('THROWS')
    errors = doc.by_category('ERROR_DOC')

    fragment = {
        'summary': synopsis[0].detail if synopsis else doc.name,
        'parameters': [{'name': p['name'], 'type': str(p.get('type','?'))} for p in params],
        'responses': {
            '200': str(doc.returns) if doc.returns else 'none',
        },
    }
    if throws:
        for t in throws:
            fragment['responses'][t.subject] = next(
                (e.detail for e in errors if e.subject == t.subject),
                'error')

    doc.add('OPENAPI', 'fragment', str(fragment))


@hook(tier=4)
def hook_contract_fingerprint(doc: dict, fn: Node):
    """169-170: Generate a contract fingerprint for change detection.
    
    The fingerprint captures everything that callers depend on:
    signature, error types, return type, purity, side effects.
    If two fingerprints are equal, the contract is unchanged.
    """
    sig_parts = []
    # Params with types and modifiers
    for p in doc.params:
        sig_parts.append(f'{p["name"]}:{p.get("type","?")}')
    # Return type
    sig_parts.append(f'->{doc.returns}')
    # Error types
    for e in sorted(str(x) for x in doc.error_types):
        sig_parts.append(f'!{e}')
    # Purity
    purity = doc.by_category('PURITY')
    for f in sorted(purity, key=lambda x: x.subject):
        sig_parts.append(f.subject)
    # Side effects
    effects = doc.by_category('SIDE_EFFECTS')
    for f in effects:
        sig_parts.append(f'fx:{f.detail[:30]}')

    fingerprint = '|'.join(sig_parts)
    doc.add('CONTRACT', 'fingerprint', fingerprint)


@hook(tier=4)
def hook_sarif_export(doc: dict, fn: Node):
    """185: Export warnings as SARIF-compatible diagnostics."""
    inferred = doc.by_category('MODIFIERS_INFERRED')
    data_flow = doc.by_category('DATA_FLOW')
    arithmetic = doc.by_category('ARITHMETIC')
    perf = doc.by_category('PERFORMANCE')

    diagnostics = []
    for f in inferred:
        if 'warning' in f.subject.lower() or 'warning' in f.detail.lower():
            diagnostics.append({
                'ruleId': 'udoc/transaction-warning',
                'level': 'warning',
                'message': f.detail,
                'line': f.line,
            })
    for f in data_flow:
        if 'unused' in f.detail or 'never read' in f.detail:
            diagnostics.append({
                'ruleId': 'udoc/unused',
                'level': 'note',
                'message': f'{f.subject}: {f.detail}',
                'line': f.line,
            })
        if 'shadows' in f.detail:
            diagnostics.append({
                'ruleId': 'udoc/shadow',
                'level': 'warning',
                'message': f'{f.subject}: {f.detail}',
                'line': f.line,
            })
        if 'overwritten' in f.detail:
            diagnostics.append({
                'ruleId': 'udoc/overwrite',
                'level': 'warning',
                'message': f'{f.subject}: {f.detail}',
                'line': f.line,
            })
    for f in arithmetic:
        if 'unguarded' in f.detail:
            diagnostics.append({
                'ruleId': 'udoc/division-unguarded',
                'level': 'warning',
                'message': f.detail,
                'line': f.line,
            })
    for f in perf:
        if 'nested iteration' in f.subject:
            diagnostics.append({
                'ruleId': 'udoc/nested-iteration',
                'level': 'note',
                'message': f.detail,
                'line': f.line,
            })

    if diagnostics:
        doc.add('SARIF', 'diagnostics', str(diagnostics))


# ── Additional T3 Patterns ───────────────────────────────────────────

@hook(tier=3)
def hook_pattern_builder(doc: dict, fn: Node):
    """150: Builder pattern — chained method calls building an object."""
    calls = doc.by_category('CALLS')
    method_calls = [c for c in calls if c.detail == 'method call']

    # Look for chains where multiple methods are called on the same receiver
    receivers = {}
    for c in method_calls:
        parts = c.subject.rsplit('.', 1)
        if len(parts) == 2:
            recv, method = parts
            receivers.setdefault(recv, []).append(method)

    for recv, methods in receivers.items():
        if len(methods) >= 3:
            doc.add('PATTERNS', 'builder',
                    f'{recv}: {" → ".join(methods[:6])} ({len(methods)} chained calls)')
            break


@hook(tier=3)
def hook_pattern_event_handler(doc: dict, fn: Node):
    """154: Event handler — subscribes to events with lifecycle."""
    events = doc.by_category('EVENTS')
    subscribes = [e for e in events if 'subscribe' in e.detail.lower() or 'on' in e.detail.lower()]
    if subscribes:
        has_owner = any('owner' in e.detail.lower() for e in events)
        if has_owner:
            doc.add('PATTERNS', 'event handler (managed)',
                    f'{len(subscribes)} subscription(s) with lifecycle management')
        else:
            doc.add('PATTERNS', 'event handler',
                    f'{len(subscribes)} subscription(s)')


@hook(tier=3)
def hook_pattern_factory(doc: dict, fn: Node):
    """155: Factory — static method returning new instance."""
    sig = doc.by_category('SIGNATURE')
    is_static = any('static' in f.subject or '+G' in f.detail for f in sig)
    calls = doc.by_category('CALLS')
    returns = doc.by_category('RETURNS')

    if not is_static:
        return

    # Check if it creates and returns an object
    constructor_calls = [c for c in calls if '({...})' in c.subject or
                        (c.subject[0].isupper() if c.subject else False)]
    if constructor_calls and returns:
        doc.add('PATTERNS', 'factory method',
                f'static constructor — creates {constructor_calls[0].subject}')


@hook(tier=3)
def hook_pattern_resource_scope(doc: dict, fn: Node):
    """160: Resource scope — RAII acquire/use pattern."""
    calls = doc.by_category('CALLS')
    writes = doc.by_category('WRITES')
    throws = doc.by_category('THROWS')

    # Look for open/connect/acquire paired with close/disconnect/release
    openers = {'open', 'connect', 'acquire', 'lock', 'begin', 'start'}
    closers = {'close', 'disconnect', 'release', 'unlock', 'end', 'stop'}

    has_open = any(any(o in c.subject.lower() for o in openers) for c in calls)
    has_close = any(any(c_name in c.subject.lower() for c_name in closers) for c in calls)

    if has_open and has_close:
        doc.add('PATTERNS', 'resource scope',
                'acquires and releases a resource — verify cleanup on error paths')
    elif has_open and not has_close and throws:
        doc.add('PATTERNS', 'resource leak risk',
                'acquires resource but no release found — may leak on error',
                confidence='inferred')




@hook(tier=1)
def hook_wield_usage(doc: dict, fn: Node):
    """Detect w (infinity) and wield patterns in the body."""
    def check(node: Node):
        if node is None: return
        kind = getattr(node, 'kind', '')
        if kind == 'Wield' or kind == 'WieldAccess':
            doc.add('DATA_FLOW', 'uses w',
                    'references infinity or wield access', getattr(node, 'line', 0))
        if kind == 'Identifier' and getattr(node, 'name', '') == 'w':
            doc.add('DATA_FLOW', 'w literal', 'uses infinity literal',
                    getattr(node, 'line', 0))
        for a in _RECURSE_ALL:
            c = getattr(node, a, None)
            if isinstance(c, list):
                for x in c: check(x)
            elif c is not None and hasattr(c, 'kind'): check(c)
    for s in (fn.body or []): check(s)


@hook(tier=1)
def hook_none_returns(doc: dict, fn: Node):
    """Track explicit none returns — common in void functions."""
    def check(node: Node):
        if node is None: return
        kind = getattr(node, 'kind', '')
        if kind == 'ExprStmt':
            inner = getattr(node, 'expr', None)
            if inner and getattr(inner, 'kind', '') == 'Identifier' and getattr(inner, 'name', '') == 'none':
                doc.add('RETURNS', 'none', 'explicit none statement (void)', getattr(node, 'line', 0))
        for a in _RECURSE_ALL:
            c = getattr(node, a, None)
            if isinstance(c, list):
                for x in c: check(x)
            elif c is not None and hasattr(c, 'kind'): check(c)
    for s in (fn.body or []): check(s)

# ── Remaining Tier 1 Hooks ───────────────────────────────────────────

@hook(tier=1)
def hook_data_dependencies(doc: dict, fn: Node):
    """037: Which params flow into the return value."""
    param_names = {str(p.name if hasattr(p, 'name') else p[0] if isinstance(p, tuple) else p)
                   for p in (fn.params or [])}
    local_sources = {}

    def trace(node: Node):
        if node is None: return set()
        kind = getattr(node, 'kind', '')
        if kind == 'Identifier':
            name = getattr(node, 'name', '')
            if name in param_names: return {name}
            return local_sources.get(name, set())
        if kind == 'Member': return trace(getattr(node, 'obj', None))
        if kind == 'BinOp':
            return trace(getattr(node, 'left', None)) | trace(getattr(node, 'right', None))
        if kind == 'Call':
            deps = set()
            for arg in (getattr(node, 'args', []) or []): deps |= trace(arg)
            return deps
        return set()

    def walk(node: Node):
        if node is None: return
        kind = getattr(node, 'kind', '')
        if kind == 'ExprStmt': walk(getattr(node, 'expr', None)); return
        if kind == 'Assignment':
            lhs = getattr(node, 'lhs', None)
            if lhs and getattr(lhs, 'kind', '') == 'Identifier':
                local_sources[getattr(lhs, 'name', '')] = trace(getattr(node, 'rhs', None))
        if kind == 'Return':
            deps = trace(getattr(node, 'expr', None))
            if deps:
                doc.add('DATA_FLOW', 'return depends on', ', '.join(sorted(deps)))
        for a in _RECURSE_ALL:
            c = getattr(node, a, None)
            if isinstance(c, list):
                for x in c: walk(x)
            elif c is not None and hasattr(c, 'kind'): walk(c)
    for s in (fn.body or []): walk(s)


@hook(tier=1)
def hook_iteration_with_index(doc: dict, fn: Node):
    """075: .on() with two-param callback (index access)."""
    def check(node: Node):
        if node is None: return
        kind = getattr(node, 'kind', '')
        if kind == 'Call':
            func = getattr(node, 'func', None)
            if func and getattr(func, 'kind', '') == 'Member' and getattr(func, 'attr', '') == 'on':
                args = getattr(node, 'args', []) or []
                if args and len(getattr(args[0], 'params', []) or []) >= 2:
                    doc.add('ITERATES', _expr_str(getattr(func, 'obj', None)),
                            '.on() with index parameter', getattr(node, 'line', 0))
        for a in _RECURSE_ALL:
            c = getattr(node, a, None)
            if isinstance(c, list):
                for x in c: check(x)
            elif c is not None and hasattr(c, 'kind'): check(c)
    for s in (fn.body or []): check(s)


@hook(tier=1)
def hook_nested_transactions(doc: dict, fn: Node):
    """093: << () inside << () — should be flat."""
    def check(node: Node, depth: int=0):
        if node is None: return
        kind = getattr(node, 'kind', '')
        if kind == 'TransactionBlock':
            if depth > 0:
                doc.add('TRANSACTION', 'nested transaction',
                        'transaction inside transaction — flatten', getattr(node, 'line', 0), confidence='inferred')
            for s in (node.body or []): check(s, depth + 1)
            return
        for a in _RECURSE_ALL:
            c = getattr(node, a, None)
            if isinstance(c, list):
                for x in c: check(x, depth)
            elif c is not None and hasattr(c, 'kind'): check(c, depth)
    for s in (fn.body or []): check(s)


@hook(tier=1)
def hook_negative_index(doc: dict, fn: Node):
    """115: list[expr] where expr could be negative."""
    def check(node: Node):
        if node is None: return
        kind = getattr(node, 'kind', '')
        if kind == 'BinOp' and getattr(node, 'op', '') == '[]':
            idx = getattr(node, 'right', None)
            if idx:
                idx_str = _expr_str(idx)
                if '-' in idx_str or getattr(idx, 'kind', '') == 'Identifier':
                    doc.add('ARITHMETIC', 'possible negative index', f'index {idx_str} may be negative',
                            getattr(node, 'line', 0), confidence='inferred')
        for a in _RECURSE_ALL:
            c = getattr(node, a, None)
            if isinstance(c, list):
                for x in c: check(x)
            elif c is not None and hasattr(c, 'kind'): check(c)
    for s in (fn.body or []): check(s)


# ── Remaining Tier 2 Hooks ───────────────────────────────────────────

@hook(tier=2)
def hook_deadlock_freedom(doc: dict, fn: Node):
    """135: Detect potential deadlocks — transactions calling other transactional fns."""
    txns = doc.by_category('TRANSACTION')
    if not txns: return
    callee_docs = getattr(doc, '_callee_docs', {})
    for c in doc.by_category('CALLS'):
        cname = c.subject.split('(')[0].split('.')[-1]
        cdoc = callee_docs.get(cname)
        if cdoc and cdoc.by_category('TRANSACTION'):
            doc.add('SAFETY', 'potential deadlock',
                    f'both this function and {cname} use transactions', confidence='inferred')
            break


@hook(tier=2)
def hook_use_after_cleanup(doc: dict, fn: Node):
    """137: Code after cleanup/close/dispose calls."""
    calls = doc.by_category('CALLS')
    cleanup = [c for c in calls if any(k in c.subject.lower() for k in ('cleanup','destroy','dispose','close'))]
    if not cleanup: return
    last_line = max(c.line for c in cleanup)
    later = [f for f in doc.facts if f.line > last_line and f.category in ('READS', 'CALLS')]
    if later:
        doc.add('SAFETY', 'use-after-cleanup', f'code after cleanup at line {last_line}', confidence='inferred')


@hook(tier=2)
def hook_u_callee_summaries(doc: dict, fn: Node):
    """143: Stable callee summaries for u keyword KV cache layer."""
    if not getattr(fn, 'is_ai', False): return
    callee_docs = getattr(doc, '_callee_docs', {})
    for name, cdoc in sorted(callee_docs.items()):
        syn = cdoc.by_category('SYNOPSIS')
        if syn: doc.add('U_CONTEXT', f'callee:{name}:synopsis', syn[0].detail)
        con = [c for c in cdoc.by_category('CONTRACT') if c.subject == 'preconditions' and 'none' not in c.detail]
        if con: doc.add('U_CONTEXT', f'callee:{name}:preconditions', con[0].detail)


@hook(tier=2)
def hook_u_call_site_expectations(doc: dict, fn: Node):
    """144: What callers expect from this u f function."""
    if not getattr(fn, 'is_ai', False): return
    expectations = []
    if any('pure' in f.subject for f in doc.by_category('PURITY')):
        expectations.append('callers may cache results')
    if doc.error_types:
        expectations.append(f'callers handle: {", ".join(str(e) for e in doc.error_types)}')
    if expectations:
        doc.add('U_CONTEXT', 'caller_expectations', '; '.join(expectations))


# ── Remaining Tier 3 Hooks ───────────────────────────────────────────

@hook(tier=3)
def hook_pattern_fan_out(doc: dict, fn: Node):
    """151: Multiple parallel operations — fan-out candidate."""
    calls = doc.by_category('CALLS')
    unique = set(c.subject for c in calls)
    if len(calls) >= 4 and len(unique) <= 2:
        doc.add('PATTERNS', 'fan-out', f'{len(calls)} calls to {len(unique)} target(s) — parallelizable')

@hook(tier=3)
def hook_pattern_retry(doc: dict, fn: Node):
    """152: Retry loop — bounded iteration with error handling."""
    if (doc.by_category('ITERATES') and doc.by_category('ERROR_HANDLING') and
            any('bounded' in b.subject for b in doc.by_category('BOUNDS'))):
        doc.add('PATTERNS', 'retry loop', 'bounded iteration + error handling — retry pattern', confidence='inferred')

@hook(tier=3)
def hook_pattern_cache(doc: dict, fn: Node):
    """153: Cache lookup — check none, compute on miss, store."""
    guards = doc.by_category('GUARDS')
    has_none = any('none' in g.detail.lower() for g in guards)
    has_early = any('early return' in g.subject for g in guards)
    if has_none and has_early and doc.by_category('WRITES') and len(doc.by_category('RETURNS')) >= 2:
        doc.add('PATTERNS', 'cache lookup', 'null-check + compute-on-miss — memoization', confidence='inferred')

@hook(tier=3)
def hook_pattern_singleton(doc: dict, fn: Node):
    """156: Singleton — static method with lazy initialization."""
    sig = doc.by_category('SIGNATURE')
    if (any('+G' in f.detail for f in sig) and
            any('none' in g.detail.lower() for g in doc.by_category('GUARDS')) and
            any(f.subject[0].isupper() for f in doc.by_category('WRITES') if f.subject)):
        doc.add('PATTERNS', 'singleton', 'static + null-check + global-write — lazy init', confidence='inferred')

@hook(tier=3)
def hook_pattern_observer(doc: dict, fn: Node):
    """157: Observer — emit + multiple subscribers."""
    events = doc.by_category('EVENTS')
    emits = [e for e in events if 'emit' in e.detail.lower()]
    subs = [e for e in events if 'subscribe' in e.detail.lower() or 'on' in e.detail.lower()]
    if emits and len(subs) >= 2:
        doc.add('PATTERNS', 'observer', f'{len(emits)} emit + {len(subs)} subscribers — pub/sub')


# ══ ADVANCED HOOKS (beyond HOOKS.md plan) ════════════════════════════
# These hooks extract deeper semantic facts that require combining
# multiple signals. Each one catches something the simpler hooks can't.

@hook(tier=1)
def hook_taint_tracking(doc: dict, fn: Node):
    """Track which params are "tainted" (user input) flowing into sensitive ops."""
    param_names = {str(p.name if hasattr(p, 'name') else p[0] if isinstance(p, tuple) else p)
                   for p in (fn.params or [])}
    sensitive_targets = {'SQL', 'sql', 'Database', 'File', 'HTTP', 'System',
                         'eval', 'exec', 'shell', 'Command'}
    calls = doc.by_category('CALLS')

    for c in calls:
        for s in sensitive_targets:
            if s in c.subject:
                # Check if any param flows into this call's args
                # (simplified: if param name appears in surrounding code)
                for pname in param_names:
                    if pname in c.subject or any(pname in f.detail for f in doc.facts if f.line == c.line):
                        doc.add('SAFETY', f'taint: {pname} → {c.subject}',
                                f'param {pname} may flow into sensitive call {c.subject} — validate first',
                                c.line, confidence='inferred')
                        break


@hook(tier=1)
def hook_async_patterns(doc: dict, fn: Node):
    """Detect async/concurrent patterns: fire-and-forget, gather, race."""
    if not getattr(fn, 'is_async', False):
        return
    calls = doc.by_category('CALLS')
    iterates = doc.by_category('ITERATES')

    # Multiple async calls → gather pattern
    async_calls = [c for c in calls if any(k in c.subject for k in ('await', 'async', '.get', '.fetch'))]
    if len(async_calls) >= 2:
        doc.add('PATTERNS', 'async gather',
                f'{len(async_calls)} async calls — potential parallel execution',
                confidence='inferred')

    # Iteration with async → concurrent fan-out
    if iterates and getattr(fn, 'is_async', False):
        doc.add('PATTERNS', 'async iteration',
                'async function with iteration — consider concurrency limits ({ max: N })')


@hook(tier=1)
def hook_copy_analysis(doc: dict, fn: Node):
    """Detect explicit copies and their purpose."""
    def check(node: Node):
        if node is None: return
        kind = getattr(node, 'kind', '')
        if kind == 'Copy':
            expr = _expr_str(getattr(node, 'expr', getattr(node, 'value', None)))
            mods = getattr(node, 'mods', [])
            if any('+R' in str(m) for m in (mods or [])):
                doc.add('MEMORY', f'c+R {expr}', 'stack-to-heap copy',
                        getattr(node, 'line', 0))
            else:
                doc.add('MEMORY', f'c {expr}', 'explicit copy — defensive or ownership transfer',
                        getattr(node, 'line', 0))
        for a in _RECURSE_ALL:
            c = getattr(node, a, None)
            if isinstance(c, list):
                for x in c: check(x)
            elif c is not None and hasattr(c, 'kind'): check(c)
    for s in (fn.body or []): check(s)


@hook(tier=1)
def hook_lambda_complexity(doc: dict, fn: Node):
    """Detect complex lambdas that should be named functions."""
    def check(node: Node, depth: int=0):
        if node is None: return
        kind = getattr(node, 'kind', '')
        if kind == 'Lambda':
            body = getattr(node, 'body', [])
            if isinstance(body, list) and len(body) > 5:
                doc.add('COMPLEXITY', 'complex lambda',
                        f'lambda with {len(body)} statements — consider extracting to named function',
                        getattr(node, 'line', 0), confidence='inferred')
            elif isinstance(body, list):
                # Check for nested lambdas
                for s in body:
                    if _has_kind(s, 'Lambda'):
                        doc.add('COMPLEXITY', 'nested lambda',
                                'lambda inside lambda — consider flattening',
                                getattr(node, 'line', 0), confidence='inferred')
                        break
        for a in _RECURSE_ALL:
            c = getattr(node, a, None)
            if isinstance(c, list):
                for x in c: check(x, depth+1)
            elif c is not None and hasattr(c, 'kind'): check(c, depth+1)
    for s in (fn.body or []): check(s)


def _has_kind(node: Node, target_kind: str):
    """Check if any descendant has the given kind."""
    if node is None: return False
    if getattr(node, 'kind', '') == target_kind: return True
    for a in _RECURSE_ALL:
        c = getattr(node, a, None)
        if isinstance(c, list):
            for x in c:
                if _has_kind(x, target_kind): return True
        elif c is not None and hasattr(c, 'kind'):
            if _has_kind(c, target_kind): return True
    return False


@hook(tier=1)
def hook_return_consistency(doc: dict, fn: Node):
    """Check if all return paths return the same type shape."""
    returns = doc.by_category('RETURNS')
    if len(returns) <= 1:
        return

    # Check for mixed return shapes
    return_values = [r.subject for r in returns]
    has_none = any(r == 'none' or r == '?' for r in return_values)
    has_value = any(r != 'none' and r != '?' for r in return_values)

    if has_none and has_value:
        doc.add('CONTROL_FLOW', 'mixed returns',
                'some paths return a value, others return none — verify +N on return type',
                confidence='inferred')


@hook(tier=2)
def hook_idempotency(doc: dict, fn: Node):
    """Detect if a function is likely idempotent (calling twice = calling once)."""
    purity = doc.by_category('PURITY')
    writes = doc.by_category('WRITES')
    txns = doc.by_category('TRANSACTION')

    is_pure = any('pure' in f.subject for f in purity)
    if is_pure:
        doc.add('CONTRACT', 'idempotent',
                'pure function — calling twice with same inputs = calling once')
        return

    # MVCC patches with absolute values (not deltas) are idempotent
    mvcc = [w for w in writes if '<<' in w.detail]
    delta = [w for w in writes if 'acc' in w.subject.lower() or '+' in w.detail or '-' in w.detail]
    if mvcc and not delta:
        doc.add('CONTRACT', 'likely idempotent',
                'MVCC patches appear to set absolute values, not deltas',
                confidence='inferred')


@hook(tier=2)
def hook_commutativity(doc: dict, fn: Node):
    """Detect if parameter order matters."""
    if len(doc.params) < 2:
        return

    # If the function is a pure binary operation and the operator is commutative
    purity = doc.by_category('PURITY')
    is_pure = any('pure' in f.subject for f in purity)
    returns = doc.by_category('RETURNS')

    if is_pure and len(doc.params) == 2 and returns:
        ret_expr = returns[0].subject
        # Check if the return expression uses both params with a commutative op
        p1, p2 = doc.params[0]['name'], doc.params[1]['name']
        if p1 in ret_expr and p2 in ret_expr:
            for op in ('+', '*', '&', '|', '==', '!='):
                if op in ret_expr:
                    doc.add('CONTRACT', 'commutative',
                            f'params {p1}, {p2} appear in commutative expression — order may not matter',
                            confidence='inferred')
                    break


@hook(tier=3)
def hook_pattern_projection(doc: dict, fn: Node):
    """Detect projection/selector — extracts one field from a collection."""
    iterates = doc.by_category('ITERATES')
    maps = [i for i in iterates if '.map()' in i.detail]
    purity = doc.by_category('PURITY')
    is_pure = any('pure' in f.subject for f in purity)

    if maps and is_pure and len(doc.params) == 1:
        param_type = str(doc.params[0].get('type', ''))
        ret_type = str(doc.returns) if doc.returns else ''
        if '[' in param_type and '[' in ret_type:
            doc.add('PATTERNS', 'projection',
                    'extracts/transforms one field from each element — SQL SELECT equivalent')


@hook(tier=3)
def hook_pattern_aggregate(doc: dict, fn: Node):
    """Detect aggregation — reduces a collection to a single value."""
    iterates = doc.by_category('ITERATES')
    reduces = [i for i in iterates if '.reduce()' in i.detail]
    accumulators = [f for f in doc.by_category('DATA_FLOW') if 'accumulator' in f.detail]

    if reduces or accumulators:
        ret_type = str(doc.returns) if doc.returns else ''
        param_type = str(doc.params[0].get('type', '')) if doc.params else ''
        if '[' in param_type and '[' not in ret_type:
            doc.add('PATTERNS', 'aggregation',
                    'reduces collection to scalar — SQL GROUP BY/SUM equivalent')


@hook(tier=4)
def hook_complexity_rating(doc: dict, fn: Node):
    """Assign an overall complexity rating: trivial / simple / moderate / complex / very complex."""
    complexity = doc.by_category('COMPLEXITY')
    stmts = int(next((f.detail for f in complexity if f.subject == 'statements'), '0'))
    branches = int(next((f.detail for f in complexity if f.subject == 'branches'), '0'))
    cognitive = int(next((f.detail for f in complexity if f.subject == 'cognitive'), '0'))
    depth = int(next((f.detail for f in complexity if f.subject == 'max depth'), '0'))

    score = stmts + branches * 2 + cognitive + depth * 3

    if score <= 3:
        doc.add('COMPLEXITY', 'rating', 'trivial')
    elif score <= 10:
        doc.add('COMPLEXITY', 'rating', 'simple')
    elif score <= 25:
        doc.add('COMPLEXITY', 'rating', 'moderate')
    elif score <= 50:
        doc.add('COMPLEXITY', 'rating', 'complex — consider decomposing')
    else:
        doc.add('COMPLEXITY', 'rating', 'very complex — strongly consider decomposing')


@hook(tier=4)
def hook_testability(doc: dict, fn: Node):
    """Rate how testable this function is."""
    purity = doc.by_category('PURITY')
    is_pure = any('pure' in f.subject for f in purity)
    is_det = any('deterministic' in f.subject for f in purity)
    side_effects = doc.by_category('SIDE_EFFECTS')
    no_effects = any('none' in f.detail for f in side_effects)
    params = doc.params

    factors = []
    if is_pure: factors.append('pure')
    if is_det: factors.append('deterministic')
    if no_effects: factors.append('no side effects')
    if len(params) <= 3: factors.append('few params')
    if not doc.error_types: factors.append('no error handling needed')

    score = len(factors)
    if score >= 4:
        doc.add('CONTRACT', 'testability', f'highly testable — {", ".join(factors)}')
    elif score >= 2:
        doc.add('CONTRACT', 'testability', f'testable — {", ".join(factors)}')
    else:
        doc.add('CONTRACT', 'testability',
                'needs mocking or setup — has side effects or complex dependencies',
                confidence='inferred')


# ══ CODE SMELLS ══════════════════════════════════════════════════════

@hook(tier=3)
def hook_smell_long_param_list(doc: dict, fn: Node):
    """Detect functions with too many parameters."""
    n = len(doc.params)
    if n >= 7:
        doc.add('SMELLS', 'too many params',
                f'{n} parameters — group related params into a struct')
    elif n >= 5:
        doc.add('SMELLS', 'many params',
                f'{n} parameters — consider grouping', confidence='inferred')


@hook(tier=3)
def hook_smell_god_function(doc: dict, fn: Node):
    """Detect functions that do too much."""
    cats = set()
    for f in doc.facts:
        if f.category in ('WRITES', 'ITERATES', 'TRANSACTION', 'THROWS',
                          'CALLS', 'EVENTS'):
            cats.add(f.category)

    complexity = doc.by_category('COMPLEXITY')
    stmts = int(next((f.detail for f in complexity if f.subject == 'statements'), '0'))

    if len(cats) >= 5 and stmts > 10:
        doc.add('SMELLS', 'god function',
                f'touches {len(cats)} concern areas in {stmts} statements — split into focused functions')


@hook(tier=3)
def hook_smell_feature_envy(doc: dict, fn: Node):
    """Detect functions that access another object's fields more than their own."""
    reads = doc.by_category('READS')
    # Group reads by root object
    obj_reads = {}
    for r in reads:
        root = r.subject.split('.')[0]
        obj_reads[root] = obj_reads.get(root, 0) + 1

    if len(obj_reads) >= 2:
        most = max(obj_reads.items(), key=lambda x: x[1])
        params = {p['name'] for p in doc.params}
        if most[0] not in params and most[0] != 't' and most[1] >= 3:
            doc.add('SMELLS', 'feature envy',
                    f'accesses {most[0]} {most[1]} times — should this be a method of {most[0]}?',
                    confidence='inferred')


@hook(tier=3)
def hook_smell_primitive_obsession(doc: dict, fn: Node):
    """Detect functions using many primitives instead of domain types."""
    primitive_params = 0
    for p in doc.params:
        ptype = str(p.get('type', ''))
        if ptype in ('I', 'R', 'Q', 'S', 'L', 'B', 'Int', 'Num', 'Str', 'Bool'):
            primitive_params += 1

    if primitive_params >= 4:
        doc.add('SMELLS', 'primitive obsession',
                f'{primitive_params} primitive-typed params — introduce a domain type',
                confidence='inferred')


@hook(tier=3)
def hook_smell_magic_numbers(doc: dict, fn: Node):
    """Detect literal numbers in logic (not assignments or array indices)."""
    magic = []
    def check(node: Node):
        if node is None: return
        kind = getattr(node, 'kind', '')
        if kind == 'Literal' and getattr(node, 'typ', '') in ('int', 'float', 'I', 'R'):
            val = getattr(node, 'value', None)
            if val is not None and val not in (0, 1, -1, 2, 0.0, 1.0, 100):
                magic.append((val, getattr(node, 'line', 0)))
        for a in _RECURSE_ALL:
            c = getattr(node, a, None)
            if isinstance(c, list):
                for x in c: check(x)
            elif c is not None and hasattr(c, 'kind'): check(c)
    for s in (fn.body or []): check(s)

    if len(magic) >= 2:
        vals = [str(v) for v, _ in magic[:4]]
        doc.add('SMELLS', 'magic numbers',
                f'unexplained literals: {", ".join(vals)} — use named constants',
                confidence='inferred')


# ══ SECURITY ═════════════════════════════════════════════════════════

@hook(tier=2)
def hook_security_injection(doc: dict, fn: Node):
    """Detect potential injection vulnerabilities."""
    calls = doc.by_category('CALLS')
    strings = doc.by_category('STRINGS')

    # SQL templates with interpolation are safe (parameterized).
    # String concatenation into SQL/DB calls is unsafe.
    for c in calls:
        if any(k in c.subject for k in ('Database', 'SQL', 'query')):
            # Check if any param is used directly (not via template)
            for p in doc.params:
                if p['name'] in c.subject:
                    if not strings:  # no template usage = likely concat
                        doc.add('SECURITY', f'injection risk: {p["name"]}',
                                f'param flows into {c.subject} — use SQL template',
                                confidence='inferred')


@hook(tier=2)
def hook_security_auth_check(doc: dict, fn: Node):
    """Detect handler functions that might be missing auth checks."""
    # If function takes Request and returns Response, it's a handler
    has_request = any('Request' in str(p.get('type', '')) for p in doc.params)
    has_response = doc.returns and 'Response' in str(doc.returns)
    if not has_request or not has_response:
        return

    # Check if it has any auth-related calls
    calls = doc.by_category('CALLS')
    auth_keywords = ('auth', 'authenticate', 'authorize', 'verify', 'token',
                     'session', 'permission', 'role', 'credential')
    has_auth = any(any(k in c.subject.lower() for k in auth_keywords) for c in calls)

    if not has_auth:
        doc.add('SECURITY', 'no auth check',
                'HTTP handler with no authentication/authorization calls',
                confidence='inferred')


# ══ NAMING ANALYSIS ══════════════════════════════════════════════════

@hook(tier=1)
def hook_naming(doc: dict, fn: Node):
    """Analyze naming quality."""
    name = getattr(fn, 'name', '')

    # Single-letter function names (except common ones)
    if len(name) == 1 and name not in ('f', 't'):
        doc.add('SMELLS', 'cryptic name',
                f'single-letter function name "{name}" — use descriptive name')

    # Very long names
    if len(name) > 30:
        doc.add('SMELLS', 'long name',
                f'function name is {len(name)} chars — consider shortening')

    # Check param names
    for p in doc.params:
        pname = p['name']
        if len(pname) == 1 and pname not in ('t', 'x', 'y', 'z', 'n', 'i'):
            doc.add('SMELLS', f'cryptic param: {pname}',
                    'single-letter parameter — use descriptive name')


# ══ BOUNDARY ANALYSIS ════════════════════════════════════════════════

@hook(tier=1)
def hook_boundary_values(doc: dict, fn: Node):
    """Detect boundary conditions in guards — off-by-one risks."""
    guards = doc.by_category('GUARDS')
    for g in guards:
        # < vs <= confusion
        if any(op in g.detail for op in ('< 0', '<= 0', '> 0', '>= 0')):
            doc.add('BOUNDS', 'boundary: zero',
                    f'guard at zero boundary: {g.detail} — verify < vs <=',
                    g.line)
        if any(op in g.detail for op in ('.len < 1', '.len <= 0', '.len == 0')):
            doc.add('BOUNDS', 'boundary: empty',
                    f'empty collection check: {g.detail}', g.line)


# ══ SYMMETRY ANALYSIS ════════════════════════════════════════════════

@hook(tier=2)
def hook_symmetry(doc: dict, fn: Node):
    """Detect symmetric operations — does a complement function exist?"""
    name = doc.name
    complements = {
        'add': 'remove', 'remove': 'add',
        'push': 'pop', 'pop': 'push',
        'open': 'close', 'close': 'open',
        'start': 'stop', 'stop': 'start',
        'lock': 'unlock', 'unlock': 'lock',
        'subscribe': 'unsubscribe', 'unsubscribe': 'subscribe',
        'encode': 'decode', 'decode': 'encode',
        'encrypt': 'decrypt', 'decrypt': 'encrypt',
        'serialize': 'deserialize', 'deserialize': 'serialize',
        'compress': 'decompress', 'decompress': 'compress',
        'create': 'delete', 'delete': 'create',
        'insert': 'remove', 'get': 'set', 'set': 'get',
    }
    for prefix, complement in complements.items():
        if name.startswith(prefix) or name.endswith(prefix):
            doc.add('CONTRACT', 'symmetric operation',
                    f'complement of {complement}* — ensure both exist')
            break


@hook(tier=2)
def hook_monotonicity(doc: dict, fn: Node):
    """Detect monotonic functions — output grows with input."""
    purity = doc.by_category('PURITY')
    is_pure = any('pure' in f.subject for f in purity)
    if not is_pure or len(doc.params) != 1:
        return

    # If the body is a single expression with only + or * (no -)
    returns = doc.by_category('RETURNS')
    if returns:
        ret_expr = returns[0].subject
        if '+' in ret_expr and '-' not in ret_expr:
            doc.add('CONTRACT', 'monotonically increasing',
                    'output grows with input — sortable, binary-searchable',
                    confidence='inferred')


# ══ DOCUMENTATION QUALITY ════════════════════════════════════════════

@hook(tier=4)
def hook_doc_completeness(doc: dict, fn: Node):
    """Rate documentation completeness from accumulated facts."""
    has_synopsis = bool(doc.by_category('SYNOPSIS'))
    has_precond = bool(doc.by_category('CONTRACT'))
    has_param_docs = bool(doc.by_category('PARAM_DOC'))
    has_return_doc = bool(doc.by_category('RETURN_DOC'))
    has_error_doc = bool(doc.by_category('ERROR_DOC'))
    has_effects = bool(doc.by_category('SIDE_EFFECTS'))

    sections = sum([has_synopsis, has_precond, has_param_docs,
                    has_return_doc, has_error_doc, has_effects])

    # What's missing?
    missing = []
    if not has_param_docs and doc.params: missing.append('param descriptions')
    if not has_return_doc and doc.returns and str(doc.returns) != 'none':
        missing.append('return description')
    if not has_error_doc and doc.error_types: missing.append('error descriptions')

    if sections >= 5:
        doc.add('DOC_QUALITY', 'complete', f'{sections}/6 documentation sections generated')
    elif sections >= 3:
        doc.add('DOC_QUALITY', 'adequate', f'{sections}/6 sections')
    else:
        doc.add('DOC_QUALITY', 'sparse', f'{sections}/6 sections')

    if missing:
        doc.add('DOC_QUALITY', 'missing', ', '.join(missing))


@hook(tier=4)
def hook_doc_word_count(doc: dict, fn: Node):
    """Count approximate words in generated prose."""
    prose = to_prose(doc, 'en')
    words = len(prose.split())
    doc.add('DOC_QUALITY', 'word count', str(words))
    if words < 10:
        doc.add('DOC_QUALITY', 'very brief', 'generated docs are minimal')
    elif words > 200:
        doc.add('DOC_QUALITY', 'verbose', f'{words} words — consider summarizing')


# ══ CALLEE DEPTH SUMMARY ═════════════════════════════════════════════

@hook(tier=2)
def hook_callee_chain_depth(doc: dict, fn: Node):
    """Measure the deepest transitive call chain through callee docs."""
    callee_docs = getattr(doc, '_callee_docs', {})
    if not callee_docs:
        return

    max_depth = 0
    for name, cdoc in callee_docs.items():
        perf = cdoc.by_category('PERFORMANCE')
        for p in perf:
            if p.subject == 'call depth':
                try:
                    d = int(p.detail.split(':')[0])
                    max_depth = max(max_depth, d)
                except (ValueError, IndexError):
                    pass

    if max_depth >= 5:
        doc.add('PERFORMANCE', 'deep call chain',
                f'transitive call depth {max_depth + 1} — may impact performance',
                confidence='inferred')


# ── Prose generation — templates per language ────────────────────────

TEMPLATES: Dict[str, Dict[str, str]] = {
    'en': {
        'SIGNATURE':   '{subject}: {detail}',
        'PURITY':      '{detail}',
        'READS':       'reads {subject}',
        'WRITES':      'modifies {subject} ({detail})',
        'GUARDS':      'throws {subject} {detail}',
        'THROWS':      'can throw {subject}',
        'CALLS':       'calls {subject}',
        'RETURNS':     'returns {detail}',
        'TRANSACTION': '{detail}',
        'ITERATES':    'iterates over {subject} via {detail}',
        'BOUNDS':      '{detail}',
        'COMPLEXITY':  '{subject}: {detail}',
        'PATTERNS':    'pattern: {subject} — {detail}',
        'MODIFIERS_INFERRED': '{subject} — {detail}',
        'SYNOPSIS':    '→ {detail}',
        'CONTRACT':    '{subject}: {detail}',
        'PARAM_DOC':   '  {subject}: {detail}',
        'RETURN_DOC':  'returns {subject}: {detail}',
        'ERROR_DOC':   'error {subject}: {detail}',
        'SIDE_EFFECTS': 'effects: {detail}',
        'U_CONTEXT':   '[context] {subject}: {detail}',
        'SAFETY':      '{subject}: {detail}',
        'ERROR_FLOW':  '{subject}: {detail}',
        'PERFORMANCE': '{subject}: {detail}',
        'ARITHMETIC':  '{subject}: {detail}',
        'DATA_FLOW':   '{subject}: {detail}',
        'CONTROL_FLOW': '{subject}: {detail}',
        'EVENTS':      '{subject}: {detail}',
        'MEMORY':      '{subject}: {detail}',
        'STRINGS':     '{subject}: {detail}',
        'GROKERS':     '{detail}',
        'GROKERS_EDGE': '{subject} ({detail})',
        'LSP':         '{detail}',
        'SARIF':       '{detail}',
        'OPENAPI':     '{detail}',
        'SMELLS':      '⚠ {subject}: {detail}',
        'SECURITY':    '🔒 {subject}: {detail}',
        'DOC_QUALITY': 'docs: {subject} — {detail}',
    },
    'es': {
        'SIGNATURE':   '{subject}: {detail}',
        'PURITY':      '{detail}',
        'READS':       'lee {subject}',
        'WRITES':      'modifica {subject} ({detail})',
        'GUARDS':      'lanza {subject} {detail}',
        'THROWS':      'puede lanzar {subject}',
        'CALLS':       'llama a {subject}',
        'RETURNS':     'devuelve {detail}',
        'TRANSACTION': '{detail}',
        'ITERATES':    'itera sobre {subject} mediante {detail}',
        'SYNOPSIS':    '→ {detail}',
        'CONTRACT':    '{subject}: {detail}',
        'SIDE_EFFECTS': 'efectos: {detail}',
    },
    'he': {
        'SIGNATURE':   '{subject}: {detail}',
        'PURITY':      '{detail}',
        'READS':       '{subject} נקרא',
        'WRITES':      '{subject} משתנה ({detail})',
        'GUARDS':      'זורק {subject} כאשר {detail}',
        'THROWS':      'עלול לזרוק {subject}',
        'CALLS':       'קורא ל-{subject}',
        'RETURNS':     'מחזיר {detail}',
        'TRANSACTION': '{detail}',
        'ITERATES':    'עובר על {subject} באמצעות {detail}',
        'SYNOPSIS':    '→ {detail}',
        'CONTRACT':    '{subject}: {detail}',
        'SIDE_EFFECTS': 'תופעות לוואי: {detail}',
    },
    'zh': {
        'SIGNATURE':   '{subject}: {detail}',
        'PURITY':      '{detail}',
        'READS':       '读取 {subject}',
        'WRITES':      '修改 {subject}（{detail}）',
        'GUARDS':      '当 {detail} 时抛出 {subject}',
        'THROWS':      '可能抛出 {subject}',
        'CALLS':       '调用 {subject}',
        'RETURNS':     '返回 {detail}',
        'SYNOPSIS':    '→ {detail}',
        'CONTRACT':    '{subject}: {detail}',
        'SIDE_EFFECTS': '副作用: {detail}',
    },
    'ja': {
        'SIGNATURE':   '{subject}: {detail}',
        'PURITY':      '{detail}',
        'READS':       '{subject} を読み取ります',
        'WRITES':      '{subject} を変更します（{detail}）',
        'GUARDS':      '{detail} の場合 {subject} をスローします',
        'THROWS':      '{subject} をスローする可能性があります',
        'CALLS':       '{subject} を呼び出します',
        'RETURNS':     '{detail} を返します',
        'SYNOPSIS':    '→ {detail}',
        'CONTRACT':    '{subject}: {detail}',
        'SIDE_EFFECTS': '副作用: {detail}',
    },
    'ar': {
        'SIGNATURE':   '{subject}: {detail}',
        'PURITY':      '{detail}',
        'READS':       'يقرأ {subject}',
        'WRITES':      'يعدل {subject} ({detail})',
        'GUARDS':      'يرمي {subject} عندما {detail}',
        'THROWS':      'قد يرمي {subject}',
        'CALLS':       'يستدعي {subject}',
        'RETURNS':     'يرجع {detail}',
        'SYNOPSIS':    '→ {detail}',
        'CONTRACT':    '{subject}: {detail}',
        'SIDE_EFFECTS': 'آثار جانبية: {detail}',
    },
    'hi': {
        'SIGNATURE':   '{subject}: {detail}',
        'PURITY':      '{detail}',
        'READS':       '{subject} पढ़ता है',
        'WRITES':      '{subject} बदलता है ({detail})',
        'GUARDS':      '{detail} पर {subject} फेंकता है',
        'THROWS':      '{subject} फेंक सकता है',
        'CALLS':       '{subject} को कॉल करता है',
        'RETURNS':     '{detail} लौटाता है',
        'SYNOPSIS':    '→ {detail}',
        'CONTRACT':    '{subject}: {detail}',
        'SIDE_EFFECTS': 'प्रभाव: {detail}',
    },
    'fr': {
        'SIGNATURE':   '{subject}: {detail}',
        'PURITY':      '{detail}',
        'READS':       'lit {subject}',
        'WRITES':      'modifie {subject} ({detail})',
        'GUARDS':      'lance {subject} quand {detail}',
        'THROWS':      'peut lancer {subject}',
        'CALLS':       'appelle {subject}',
        'RETURNS':     'retourne {detail}',
        'SYNOPSIS':    '→ {detail}',
        'CONTRACT':    '{subject}: {detail}',
        'SIDE_EFFECTS': 'effets: {detail}',
    },
    'de': {
        'SIGNATURE':   '{subject}: {detail}',
        'PURITY':      '{detail}',
        'READS':       'liest {subject}',
        'WRITES':      'ändert {subject} ({detail})',
        'GUARDS':      'wirft {subject} wenn {detail}',
        'THROWS':      'kann {subject} werfen',
        'CALLS':       'ruft {subject} auf',
        'RETURNS':     'gibt {detail} zurück',
        'SYNOPSIS':    '→ {detail}',
        'CONTRACT':    '{subject}: {detail}',
        'SIDE_EFFECTS': 'Effekte: {detail}',
    },
    'pt': {
        'SIGNATURE':   '{subject}: {detail}',
        'PURITY':      '{detail}',
        'READS':       'lê {subject}',
        'WRITES':      'modifica {subject} ({detail})',
        'GUARDS':      'lança {subject} quando {detail}',
        'THROWS':      'pode lançar {subject}',
        'CALLS':       'chama {subject}',
        'RETURNS':     'retorna {detail}',
        'SYNOPSIS':    '→ {detail}',
        'CONTRACT':    '{subject}: {detail}',
        'SIDE_EFFECTS': 'efeitos: {detail}',
    },
    'ru': {
        'SIGNATURE':   '{subject}: {detail}',
        'PURITY':      '{detail}',
        'READS':       'читает {subject}',
        'WRITES':      'изменяет {subject} ({detail})',
        'GUARDS':      'выбрасывает {subject} когда {detail}',
        'THROWS':      'может выбросить {subject}',
        'CALLS':       'вызывает {subject}',
        'RETURNS':     'возвращает {detail}',
        'SYNOPSIS':    '→ {detail}',
        'CONTRACT':    '{subject}: {detail}',
        'SIDE_EFFECTS': 'эффекты: {detail}',
    },
    'ko': {
        'SIGNATURE':   '{subject}: {detail}',
        'PURITY':      '{detail}',
        'READS':       '{subject}을(를) 읽습니다',
        'WRITES':      '{subject}을(를) 변경합니다 ({detail})',
        'GUARDS':      '{detail}일 때 {subject}을(를) 던집니다',
        'THROWS':      '{subject}을(를) 던질 수 있습니다',
        'CALLS':       '{subject}을(를) 호출합니다',
        'RETURNS':     '{detail}을(를) 반환합니다',
        'SYNOPSIS':    '→ {detail}',
        'CONTRACT':    '{subject}: {detail}',
        'SIDE_EFFECTS': '부작용: {detail}',
    },
}


def to_prose(doc: UDoc, lang: str = 'en') -> str:
    templates = TEMPLATES.get(lang, TEMPLATES['en'])
    lines = []

    params_str = ', '.join(p['name'] for p in doc.params)
    sig = f'{doc.name}({params_str})'
    if doc.returns:
        sig += f' → {doc.returns}'
    lines.append(sig)

    order = ['SYNOPSIS', 'SIGNATURE', 'PURITY', 'GUARDS', 'THROWS',
             'TRANSACTION', 'READS', 'WRITES', 'ITERATES', 'BOUNDS',
             'CALLS', 'RETURNS', 'MODIFIERS_INFERRED', 'PATTERNS',
             'DATA_FLOW', 'CONTROL_FLOW', 'ARITHMETIC', 'EVENTS',
             'MEMORY', 'STRINGS', 'SAFETY', 'SECURITY', 'ERROR_FLOW',
             'ERROR_HANDLING', 'PERFORMANCE', 'SMELLS',
             'COMPLEXITY', 'CONTRACT', 'PARAM_DOC', 'RETURN_DOC',
             'ERROR_DOC', 'SIDE_EFFECTS', 'DOC_QUALITY', 'U_CONTEXT']

    for cat in order:
        facts = doc.by_category(cat)
        if not facts:
            continue
        for f in facts:
            tmpl = templates.get(f.category, '{subject}: {detail}')
            line = '  ' + tmpl.format(subject=f.subject, detail=f.detail)
            if f.confidence == 'inferred':
                line += ' [inferred]'
            lines.append(line)

    return '\n'.join(lines)


def to_json(doc: UDoc) -> dict:
    return {
        'name': doc.name,
        'params': [{k: str(v) if v is not None else None for k, v in p.items()}
                   for p in doc.params],
        'returns': str(doc.returns) if doc.returns else None,
        'error_types': [str(e) for e in doc.error_types],
        'facts': [{'category': f.category, 'subject': f.subject,
                   'detail': f.detail, 'line': f.line,
                   'confidence': f.confidence}
                  for f in doc.facts],
    }
