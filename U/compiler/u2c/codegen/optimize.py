"""
u2c.codegen.optimize — modular optimization passes as pluggable hooks.
...
"""
from __future__ import annotations

from typing import Callable, List

from ..linter import Linter
from ..ast_nodes import Program, Node, ModType, Call, Identifier, Return, FuncDecl, AsyncCall

Pass = Callable[[Linter, Program], None]

_REGISTRY: List[Pass] = []


def register(fn: Pass) -> Pass:
    """Decorator: add a pass to the default pipeline, in declaration order."""
    _REGISTRY.append(fn)
    return fn


def run_all(linter: Linter, ast: Program, enabled: List[str] = None):
    """
    Run every registered pass against an already-checked AST (i.e. after
    linter.run() has completed — passes read expr_types, class tables,
    etc., the same way codegen does).

    enabled: optional list of pass __name__s to run; None runs everything
    registered. Lets a caller (or a future CLI flag) disable a specific
    pass without touching this module.
    """
    for fn in _REGISTRY:
        if enabled is None or fn.__name__ in enabled:
            fn(linter, ast)


def registered_pass_names() -> List[str]:
    return [fn.__name__ for fn in _REGISTRY]


# ─────────────────────────────────────────────────────────────────────────────
# PASS: mixed MVCC policy detection
# ─────────────────────────────────────────────────────────────────────────────
@register
def notes_mixed_mvcc_policy(linter: Linter, ast: Program):
    """
    A class in linter.mvcc_classes is, by definition, used as
    +M(MVCC) somewhere in the program — but the runtime's version-chain
    struct layout is generated ONCE per class (see codegen/structs.py's
    emit_mvcc_struct), so a SECOND usage of the same class with a
    genuinely different policy (immutable -M, or plain stack -R with no
    heap cell at all) can't be honored by the same generated struct.
    This is an already-documented prototype limitation (see
    runtime/u_runtime.h); this pass makes it visible at lint time
    instead of only in a comment.

    Escalates to a warning (via implicit=True) because the mismatch is
    invisible at the SECOND usage site — nothing about `cfg: Config` on
    its own looks wrong; only cross-referencing every usage of Config
    in the whole program reveals the conflict.
    """
    conflicting: dict = {}  # class name -> list of (node, ModType) that don't match MVCC

    def walk(node: Node):
        if node is None:
            return
        if isinstance(node, ModType):
            if node.base in linter.mvcc_classes:
                is_mvcc_compatible = node.has('+R') and not node.has('-M')
                # +M with no explicit policy defaults to MVCC — compatible.
                # +M(MVCC) explicitly — compatible. Anything else (-M,
                # -R, or a different explicit policy) is a conflict.
                policy = node.policy_of('+M')
                if policy is not None and policy != 'MVCC':
                    is_mvcc_compatible = False
                if not is_mvcc_compatible:
                    conflicting.setdefault(node.base, []).append(node)
            return
        if isinstance(node, Node):
            for v in vars(node).values():
                walk(v)
        elif isinstance(node, (list, tuple)):
            for item in node:
                walk(item)

    walk(ast)

    for cname, occurrences in conflicting.items():
        linter.note(
            ast,
            f"'{cname}' is used as +M(MVCC) somewhere in this program, but also "
            f"with an incompatible modifier ({len(occurrences)} occurrence(s)) — "
            f"this prototype generates one version-chain layout per class and "
            f"cannot honor both; pick one policy for '{cname}' consistently",
            implicit=True,
        )


# ─────────────────────────────────────────────────────────────────────────────
# PASS: small single-expression function inlining
# ─────────────────────────────────────────────────────────────────────────────


def _calls_itself(func: FuncDecl) -> bool:
    """
    True if func's body contains a call to its own name anywhere —
    direct self-recursion. Real compilers universally exclude recursive
    functions from inlining for the obvious reason: inlining a call to
    a function into its own body just produces another call to inline,
    forever. This was found the hard way — a factorial function with a
    single-expression ternary body matched every other inline criterion
    and caused RecursionError at COMPILE time, not runtime, since the
    inliner kept substituting the recursive call into itself with no
    termination condition. No test caught this until an actual
    self-recursive function was compiled, which is exactly why it's
    worth stating plainly rather than assuming a single-expression body
    implies "simple enough to inline safely" — recursion is orthogonal
    to statement count.
    """
    found = [False]

    def walk(node: Node):
        if node is None or found[0]:
            return
        if isinstance(node, Call) and isinstance(node.func, Identifier) and node.func.name == func.name:
            found[0] = True
            return
        if isinstance(node, Node):
            for v in vars(node).values():
                walk(v)
        elif isinstance(node, (list, tuple)):
            for item in node:
                walk(item)

    walk(func.body)
    return found[0]


def _is_inline_candidate(func: FuncDecl) -> bool:
    """
    Deliberately conservative for a first pass: a free (non-method),
    non-async, non-compiletime, non-self-recursive function whose
    ENTIRE body is a single `r => expr` — no locals, no side-effecting
    statements, nothing that could make substitution order-sensitive.
    This is exactly the shape of a small helper called from inside a
    .on() lambda (the case that motivated this pass — .on()'s own lambda
    body is already emitted inline, but a NAMED function it calls was,
    until this pass, always a real call).
    """
    if func.is_async or func.is_compiletime:
        return False
    # Trailing (defaulted) params are NOT inlinable. The substitution below is
    # zip(func.params, call.args) -- positional only. A defaulted param lives
    # in func.trailing, not func.params, so subst comes out EMPTY and the
    # callee's body is emitted with its parameter names UNSUBSTITUTED:
    #   f gg(nn: I = 5) -> I / r => nn      ...then gg() emitted `return (nn);`
    # which is not even valid C in the caller. The default was correct at every
    # other layer (parser, linter, gg({nn: 7})) -- only inlining lost it.
    if getattr(func, 'trailing', None):
        return False
    # A function with a +F (function-domain) parameter is not inlinable: the
    # positional substitution below would replace the parameter with a bare
    # function-name identifier, and the inline emit path does not resolve that to
    # the mangled C symbol (nor wrap an indirect call), producing `(dbl)(x)`
    # against an undefined `dbl`. The normal (non-inlined) call path handles +F
    # args correctly via _emit_farg, so just keep these out of the inliner.
    for _p in (func.params or []):
        _pt = _p[1] if isinstance(_p, (tuple, list)) and len(_p) > 1 else None
        if _pt is not None and any(m.startswith('+F') for m in getattr(_pt, 'mods', [])):
            return False
    # Substitution currently lacks the parameter and return conversions of
    # a real call. Preserve fixed-width integer semantics at that boundary;
    # the native C compiler can still inline these correctly typed functions.
    widths = {'I8', 'I16', 'I32', 'I64', 'U8', 'U16', 'U32', 'U64'}
    if any(pt.base in widths for _, pt in func.params if pt is not None):
        return False
    if func.ret is not None and func.ret.base in widths:
        return False
    # Keep complex/reference and nullable signatures on the normal call path.
    simple = {'I','I32','R','R32','R64','L','B'}
    if any(pt is None or pt.base not in simple or pt.mods for _, pt in func.params):
        return False
    if func.ret is None or func.ret.base not in simple or func.ret.mods:
        return False
    if len(func.body) != 1:
        return False
    if not (isinstance(func.body[0], Return) and func.body[0].expr is not None):
        return False
    return not _calls_itself(func)


@register
def inline_small_calls(linter: Linter, ast: Program):
    """
    Marks Call nodes targeting a single-expression free function (see
    _is_inline_candidate) for inlining. Only applies when the function
    name has exactly one overload — inlining across an overload-
    resolution decision is out of scope for this pass; the call still
    compiles correctly as a normal call in that case, it just doesn't
    get inlined.
    """
    def walk(node: Node, parent: str=None):
        if node is None:
            return
        if isinstance(node, Call) and isinstance(node.func, Identifier):
            # A Call that is the direct target of a fork (`a f(...)`)
            # must NOT be inlined — inlining would splice the callee's
            # body in at the call site and destroy the fork entirely,
            # turning an async promise into a synchronous value. The
            # fork needs a real frame + queue push (see exprs.py's
            # emit_AsyncCall), which only happens if the Call survives
            # as a call.
            if not isinstance(parent, AsyncCall):
                candidates = linter.functions.get(node.func.name)
                if candidates and len(candidates) == 1 and candidates[0].decl is not None:
                    decl = candidates[0].decl
                    if _is_inline_candidate(decl) and len(decl.params) == len(node.args):
                        linter.inline_targets[id(node)] = decl
        if isinstance(node, Node):
            for v in vars(node).values():
                walk(v, node)
        elif isinstance(node, (list, tuple)):
            for item in node:
                walk(item, parent)

    walk(ast)
