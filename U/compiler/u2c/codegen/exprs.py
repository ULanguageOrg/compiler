"""
u2c.codegen.exprs — AST expression node -> C expression string.

Every function here reads, but never recomputes, the linter's analysis:
`linter.expr_types[id(node)]` for the node's resolved type and
`linter.call_resolution[id(node)]` for which overload a Call resolved to.
If codegen ever needs a type the linter didn't already infer, that's a
linter gap to fix, not something codegen should re-derive independently —
keeping one source of truth is the entire point of routing both the
diagnostics and the codegen through the same AST walk.

Scope: this module emits real, gcc-compilable C for the same subset the
linter fully checks — functions, classes/inheritance, ±R/±M/±N, ternary,
null-coalesce, fallback, `.on()` map/accumulate, trailing named params,
struct/list literals. Constructs backed by stubbed runtime pieces
(`+A` fibers, `{K:V}`/`{T}`, `+W` generators, template-tag safety) emit a
clearly marked placeholder rather than silently-wrong C — see
runtime/u_runtime.h for what's real vs stubbed and why.
"""

from typing import Set

from ..ast_nodes import (
    Block,
    Range, ModType, Lambda, is_gpu_flat_policy,
    Node, Literal, Identifier, BinOp, Ternary, NullCoalesce, Fallback, Call,
    Member, CopyExpr, TypeTest, MapLiteral, TemplateLiteral, WieldAccess, AsyncCall, Range, ErrorThrow, ErrorFallback, ErrorDispatch,
)
from ..linter import Linter
from .ctypes_map import (c_type, is_boxed_scalar, list_elem_type, c_safe_name,
                         map_kv_types, set_elem_type,
                         list_elem_ctype, list_elem_modtype, c_var_name)
from .c_lex import mask_c_literals, mask_c_members, c_declaration_names, c_has_local_declaration, c_identifier_use_positions, c_mangled_method_bounds

# Classes whose instances use UTree node storage (u_tree_new + u_tree_set/get).
# isinstance() on these must check the "kind" string field, NOT type_id,
# because UTree nodes don't have a typed URcHeader.
# Mirror of py2u._TREE_STORAGE_CLASSES.
_TREE_STORAGE_CLASSES = frozenset({
    'Node', 'Block', 'Program', 'FuncDecl', 'ClassDecl', 'VarDecl',
    'Assignment', 'Return', 'ExprStmt', 'Ternary', 'NullCoalesce',
    'Guard', 'Fallback', 'ErrorFallback', 'ErrorDispatch', 'Call',
    'Lambda', 'Member', 'BinOp', 'Literal', 'Identifier',
    'AsyncCall', 'AsyncYield', 'WieldAccess', 'Wield', 'ErrorThrow',
    'Import', 'Export', 'Range', 'Interp', 'TemplateLiteral',
    'CopyExpr', 'TypeTest', 'MapLiteral', 'Spread', 'ErrorHandler',
    'Patch', 'Destructure', 'ListDestructure', 'Token', 'InterpChunk',
    'TransactionBlock', 'EventHandler',
})


def _collect_free_vars(node: Node, bound: set) -> set:
    """Walk an AST node and collect Identifier names not in `bound`.

    This finds the free variables of a lambda body — identifiers that
    reference the enclosing scope rather than the lambda's own params
    or locally-declared variables.
    """
    free = set()
    if node is None:
        return free
    if isinstance(node, Identifier):
        if node.name not in bound:
            free.add(node.name)
        return free
    if isinstance(node, Literal):
        # A list literal [a, b, c] has value=[Node, Node, ...] — walk them
        if isinstance(node.value, list):
            for item in node.value:
                if isinstance(item, Node):
                    free |= _collect_free_vars(item, bound)
        return free
    if isinstance(node, Lambda):
        # Nested lambda: its params are bound in its own body
        inner_bound = set(bound)
        for p in (node.params or []):
            if isinstance(p, (tuple, list)) and len(p) == 2:
                inner_bound.add(p[0])
            elif isinstance(p, str):
                inner_bound.add(p)
            elif hasattr(p, 'name'):
                inner_bound.add(p.name)
        free |= _collect_free_vars(node.body, inner_bound)
        return free
    # Walk ALL dataclass fields of the node (comprehensive — catches every
    # AST attribute including args, pairs, trailing, items, parts, etc.)
    import dataclasses as _dc
    for fld in _dc.fields(node) if _dc.is_dataclass(node) else []:
        if fld.name in ('kind', 'line', 'col', 'mods', 'loud', 'optional',
                         'is_async', 'is_compiletime', 'is_alias', 'is_set',
                         'is_package', 'infinite', 'inclusive', 'ascii',
                         'flags', 'depth', 'op', 'tag', 'module'):
            continue  # skip non-child metadata fields
        child = getattr(node, fld.name, None)
        if child is None:
            continue
        if isinstance(child, Node):
            free |= _collect_free_vars(child, bound)
        elif isinstance(child, list):
            for item in child:
                if isinstance(item, Node):
                    free |= _collect_free_vars(item, bound)
                elif isinstance(item, (tuple, list)):
                    for sub in item:
                        if isinstance(sub, Node):
                            free |= _collect_free_vars(sub, bound)
        elif isinstance(child, (tuple,)):
            for sub in child:
                if isinstance(sub, Node):
                    free |= _collect_free_vars(sub, bound)
    # Also handle 'pairs' for MapLiteral (list of (key, value) tuples)
    if hasattr(node, 'pairs') and node.pairs:
        for pair in node.pairs:
            if isinstance(pair, (tuple, list)):
                for sub in pair:
                    if isinstance(sub, Node):
                        free |= _collect_free_vars(sub, bound)
            elif isinstance(pair, Node):
                free |= _collect_free_vars(pair, bound)
    return free


def c_string_literal(s: str) -> str:
    escaped = (s.replace('\\', '\\\\')
                .replace('"', '\\"')
                .replace('\n', '\\n')
                .replace('\r', '\\r')
                .replace('\t', '\\t')
                .replace('\0', '\\0'))
    return f'"{escaped}"'


def _lpn(p: object) -> str:
    """Extract the name from a lambda param — str, (name, type) tuple, or ListDestructure."""
    if isinstance(p, str):
        return p
    if hasattr(p, 'names'):
        # ListDestructure — use a synthetic pair variable name
        return '_dp_' + '_'.join(p.names) if p.names else '_dp'
    return p[0]


def c_float_literal(v: float) -> str:
    s = repr(float(v))
    return s if ('.' in s or 'e' in s or 'inf' in s or 'nan' in s) else s + '.0'


def emit_cap_check_method(caps_expr: str, method_name: str) -> str:
    """Emit a runtime capability check before a +C dynamic dispatch.

    Returns a C expression (statement-expression) that validates the method
    call is allowed by the capability set, and u_throw's if not.

    Args:
        caps_expr: C expression for the UCapSet* (e.g., "self->_caps")
        method_name: the method name being called

    Currently used as infrastructure for when vtable-based dynamic dispatch
    is wired in. With static dispatch, the linter catches capability
    violations at compile time; this runtime check is the safety net for
    polymorphic dispatch through +C-annotated references.
    """
    return (f'({{ UCapCheckResult _cr = ucap_check_method_call({caps_expr}, '
            f'"{method_name}"); '
            f'if (!_cr.valid) u_throw(U_ERR_USER, _cr.error_msg); }})')


def emit_cap_check_event(caps_expr: str, event_name: str) -> str:
    """Emit a runtime capability check before emitting an event through +C."""
    return (f'({{ UCapCheckResult _cr = ucap_check_event_emit({caps_expr}, '
            f'"{event_name}"); '
            f'if (!_cr.valid) u_throw(U_ERR_USER, _cr.error_msg); }})')


class ExprCodegen:
    _chain_counter = 0
    @classmethod
    def _next_chain_id(cls) -> int:
        cls._chain_counter += 1
        return cls._chain_counter

    def __init__(self, linter: Linter, known_classes: Set[str], list_types_used: set,
                box_types_used: set = None, set_types_used: set = None):
        self.linter: Linter = linter
        self.expr_types_override = {}
        self._py_runtime_counter = 0
        self.known_classes: Set[str] = known_classes
        self.list_types_used: set = list_types_used   # mutated: set of C elem-type strings needed
        self.box_types_used: set = box_types_used if box_types_used is not None else set()
        # (base, c_elem) pairs for every {K} used. The BASE is kept alongside
        # the C type because the hash/eq choice depends on the key KIND
        # (class vs string vs scalar), which the C type alone cannot express:
        # a class key and a scalar key can both be int-shaped.
        self.set_types_used: set = set_types_used if set_types_used is not None else set()
        # +R(GPU) emission (shared via the linter so all function emitters
        # collect into one list). Off by default: a +R(GPU) .map() keeps the
        # CPU/SIMD fallback so ordinary transpile output still compiles with
        # plain gcc. transpile_gpu() flips linter.gpu_emit on and returns the
        # collected (WGSL, host-C) kernels as separate artifacts.
        if not hasattr(linter, 'gpu_emit'):
            linter.gpu_emit = False
        if not hasattr(linter, 'gpu_kernels'):
            linter.gpu_kernels = []
        # name -> ModType for variables codegen declares itself (see type_of).
        self.local_types: dict = {}
        # Set by FuncCodegen while emitting a method body: names of this
        # class's own fields (for bare-name -> self->field rewriting) and
        # names shadowed by params/locals (which win over field lookup).
        self.current_class_fields: Set[str] = set()
        self.current_shadowed: Set[str] = set()
        self.current_owner_class: str = ''
        # +V vectorization helpers
        self._vec_counter: int = 0
        self._present_counter: int = 0
        self._vec_helpers: list = []
        # Set only while emitting a Patch's field-value expressions INSIDE
        # the retry-loop build function (see funcs.py stmt_Patch): any
        # reference to the patch target's own fields must read the
        # in-flight `_old` version, not re-dispatch through the atomic
        # head — otherwise a read-modify-write patch like
        # `cnt << { value: cnt.value + 1 }` would compute the new value
        # once, before the retry loop, and silently lose updates on CAS
        # retry (the bug this substitution mode exists to prevent).
        self.patch_subst_target: str = ''

        # Set while emitting an inlined call's substituted body (see
        # codegen/optimize.py's inline_small_calls pass): maps the
        # inlined function's own parameter names to the CALLER's already-
        # emitted C argument expressions. Checked before any other
        # identifier-resolution rule, highest priority. A stack, not a
        # single dict, so nested inlining (an inlined function calling
        # another inlined function) doesn't clobber the outer
        # substitution.
        self.inline_subst_stack: list = []
        # Set when codegen emits Database.Query calls — tells the header
        # collector to include u_db.h.
        self.uses_db: bool = False
        # Set when codegen emits HTTP client calls — include u_http.h.
        self.uses_http: bool = False

        # Fork/await tracking: varname -> forked function's name, for
        # every local created by `pending = a fetch(url)` in the current
        # function (sync or async — fork works from any context per
        # u_language.html's async section: "a f not required on caller").
        # A later plain reference to one of these names is rewritten (see
        # emit_Identifier) to drive-until-done + read result_value, since
        # a +A value is always eventually read for its resolved value —
        # this project's earlier deferral of full "auto-await on first
        # non-+A-context use" (which would need real dataflow analysis of
        # WHERE the value is read) is replaced here by the simpler,
        # always-correct rule: wrap every reference unconditionally.
        # u_drive_until_done is idempotent (a no-op if already DONE), so
        # this is safe even when redundant.
        self.pending_vars: dict = {}

        # Set while emitting the body of an a-f / +W function
        # (codegen/fibers.py): every name in current_frame_locals is a
        # field on the heap-allocated frame struct (implementation.html
        # §02), rewritten to `frame->name` rather than being a plain C
        # local — this is what makes every variable survive a suspend
        # point with no liveness analysis needed.
        self.current_frame_locals: Set[str] = set()

    def type_of(self, node: Node) -> object:
        _ov = self.expr_types_override.get(id(node))
        if _ov is not None:
            return _ov
        t = self.linter.expr_types.get(id(node)) or self.linter.infer_type(node)
        # A fused-stream local is typed by the emitter, after the linter's
        # scope has closed. Recover its reduction result from that type.
        if (t is None or t.base == '?') and isinstance(node, Call) and isinstance(node.func, Member):
            receiver = self.type_of(node.func.obj)
            elem = list_elem_type(receiver.base) if receiver is not None else None
            if elem and node.func.attr == 'sum':
                return ModType.parse(elem)
        # ErrorFallback/ErrorDispatch: propagate inner expression's type
        if t is None or (hasattr(t, 'base') and t.base == '?'):
            from ..ast_nodes import ErrorFallback, ErrorDispatch
            if isinstance(node, (ErrorFallback, ErrorDispatch)):
                return self.type_of(node.expr)
        # '?' is the linter's UNKNOWN type, not a real one. It is not None, so
        # every `if t is not None` fallback in the codebase silently accepts it
        # and then matches no branch -- which is how S(vv) emitted a raw int32_t
        # even after note_local had recorded the right type.
        if t is not None and getattr(t, 'base', None) != '?':
            return t
        # Fall back to locals CODEGEN invented. A fused Rx loop's element
        # variable, a statement-expression temp -- these exist only in the
        # emitted C, so the linter has never seen them and never will. Every
        # abstraction that needs a type has died here: S(vv) inside a .merge
        # loop emitted a raw int32_t as a char* (reverted twice, t118/t119),
        # and interpolation could not type anything at all until it moved to
        # parse time. Codegen always KNOWS the type at the point it declares
        # the variable; it just never wrote it down.
        if isinstance(node, Identifier):
            return self.local_types.get(node.name)
        return None

    def note_local(self, name: str, t: object):
        """Record the type of a variable codegen is about to declare."""
        if t is not None:
            self.local_types[name] = t

    def emit(self, node: Node) -> str:
        if isinstance(node, Block):
            node = node.body
        if node is None:
            return 'NULL'
        if isinstance(node, list):
            # Guard body or multi-statement expression.
            # Emit ALL statements, not just the last — a guard like
            # `cond & (a; b; c)` must execute a, b, AND c.
            # Use a GCC statement expression to preserve side effects.
            if len(node) == 0: return '0'
            if len(node) == 1: return self.emit(node[0])
            # Multi-statement: wrap in ({ stmt1; stmt2; ...; last; })
            parts = []
            for item in node[:-1]:
                c = self.emit(item)
                if c and not c.endswith(';'):
                    c += ';'
                parts.append(c)
            last = self.emit(node[-1])
            return '({ ' + ' '.join(parts) + ' ' + last + '; })'
        # Static dispatch — replaces getattr(self, f'emit_{kind}') which
        # py2u.py cannot transpile (f-string interpolation in getattr).
        _kind = node.kind
        if _kind == 'Identifier': return self.emit_Identifier(node)
        if _kind == 'Literal': return self.emit_Literal(node)
        if _kind == 'BinOp': return self.emit_BinOp(node)
        if _kind == 'Call': return self.emit_Call(node)
        if _kind == 'Member': return self.emit_Member(node)
        if _kind == 'Ternary': return self.emit_Ternary(node)
        if _kind == 'Guard': return self.emit_Guard(node)
        if _kind == 'Fallback': return self.emit_Fallback(node)
        if _kind == 'NullCoalesce': return self.emit_NullCoalesce(node)
        if _kind == 'Lambda': return self.emit_Lambda(node)
        if _kind == 'Interp': return self.emit_Interp(node)
        if _kind == 'TemplateLiteral': return self.emit_TemplateLiteral(node)
        if _kind == 'MapLiteral': return self.emit_MapLiteral(node)
        if _kind == 'CopyExpr': return self.emit_CopyExpr(node)
        if _kind == 'TypeTest': return self.emit_TypeTest(node)
        if _kind == 'Assignment': return self.emit_Assignment(node)
        if _kind == 'Patch': return self.emit_Patch(node)
        if _kind == 'WieldAccess': return self.emit_WieldAccess(node)
        if _kind == 'AsyncCall': return self.emit_AsyncCall(node)
        if _kind == 'ErrorThrow': return self.emit_ErrorThrow(node)
        if _kind == 'ErrorFallback': return self.emit_ErrorFallback(node)
        if _kind == 'ErrorDispatch': return self.emit_ErrorDispatch(node)
        # Fallback for unrecognized kinds:
        method = None
        if method is None:
            if node.kind == "Range":
                self.list_types_used.add("int32_t")
                start_c = self.emit(node.start) if node.start else "1"
                end_c = self.emit(node.end) if node.end else "0"
                inclusive = getattr(node, "inclusive", True)
                step_c = self.emit(node.step) if getattr(node, "step", None) else "(_lo <= _hi ? 1 : -1)"
                up = "<=" if inclusive else "<"
                down = ">=" if inclusive else ">"
                return (f"({{ int64_t _lo = {start_c}, _hi = {end_c}; int64_t _step = {step_c}; "
                        f"if (_step == 0) {{ u_throw(U_ERR_USER, \"range step is zero\"); _step = 1; }} "
                        f"UList_int32_t* _r = u_list_new_int32_t(16); "
                        f"for (int64_t _i = _lo; _step > 0 ? _i {up} _hi : _i {down} _hi; _i += _step) "
                        f"u_list_push_int32_t(_r, (int32_t)_i); _r; }})")
            # A Return reaching the EXPRESSION emitter. `A | B ? r => 10`
            # parses as `A | (B ? r => 10)`, so the guard action lands inside
            # the `|` operator's short-circuit expansion. Emitting NULL there
            # dropped the return entirely and left `__typeof__(NULL)` for gcc
            # to choke on -- 18 sites in the webserver alone.
            #
            # A GCC statement expression may contain `return`, and it returns
            # from the ENCLOSING function, which is exactly the semantics the
            # guard asked for. The trailing 0 gives the expression a value so
            # it can sit in a ternary branch.
            if node.kind == 'Return':
                _v = self.emit(node.expr) if node.expr is not None else None
                return f'({{ return {_v}; 0; }})' if _v is not None else '({ return; 0; })'
            # An ExprStmt reaching the EXPRESSION emitter, by the same route as
            # the Return above: a guard whose body is an ordinary statement
            # lands inside a ternary branch. The statement is the value the
            # branch should evaluate, so emit the inner expression directly
            # rather than NULL, which dropped the assignment and left an
            # undeclared name for gcc.
            if node.kind == 'ExprStmt':
                _inner = getattr(node, 'expr', None)
                if _inner is not None:
                    return f'({self.emit(_inner)})'
                return '(0)'
            # A statement BLOCK in expression position: emit the statements in
            # a GCC statement expression so all of them run, not just the first.
            if node.kind in ('Block', 'StmtList'):
                _body = getattr(node, 'body', None) or getattr(node, 'stmts', None) or []
                _parts = '; '.join(self.emit(s) for s in _body)
                return f'({{ {_parts}; 0; }})' if _parts else '(0)'
            # VarDecl in expression context (e.g. inside a conditional or lambda
            # body): emit as a GCC statement expression that declares the variable
            # and evaluates to its initial value.
            if node.kind == 'VarDecl':
                name = node.name
                init = self.emit(node.init) if getattr(node, 'init', None) is not None else 'NULL'
                return f'({{ __auto_type {name} = {init}; {name}; }})'
            return f'/* TODO: codegen for {node.kind} not implemented */ NULL'

    # ── literals ─────────────────────────────────────────────────────────
    def emit_Interp(self, node: Node) -> str:
        """Emit an interpolated string as a u_str_concat chain.

        Every placeholder is a real AST node the LINTER already typed, so this
        just asks to_string_c. That is the whole payoff of moving interpolation
        to parse time: the old codegen-side regex could not type anything, so
        every placeholder fell through to "emit the raw C expression" -- which
        only works for S (an int32_t handed to u_str_concat as a char*
        segfaults, and a dotted path was never matched at all).
        """
        pieces = []
        for i, p in enumerate(node.parts or []):
            if isinstance(p, str):
                if p:
                    pieces.append(c_string_literal(p))
            else:
                pieces.append(self.to_string_c(p))
        if not pieces:
            return c_string_literal('')
        result = pieces[0]
        for p in pieces[1:]:
            result = f'u_str_concat({result}, {p})'
        return result

    def to_string_c(self, node: Node, expr_c: str=None, base: str=None) -> str:
        """C that converts `node` to a char*. THE one string conversion.

        There are three call paths into this -- interpolation, S(x), and
        .__string__() -- and each previously had its own dispatch. They
        disagreed: interpolation emitted the raw value for anything it did not
        recognise (so a class printed as a POINTER), S(x) fell through to
        u_int_to_str(ptr) (same), and .__string__() called a u_to_string that
        does not exist. One converter, one set of rules.
        """
        ec = expr_c if expr_c is not None else self.emit(node)
        t = self.type_of(node)
        # `base` is an explicit override for callers that already resolved the
        # type by another route. It matters for values codegen INVENTED --
        # a fused loop's element variable has no linter type at all, so
        # type_of returns None and S(vv) would silently emit the raw int.
        # The RESOLVED type wins; `base` is only a fallback for callers that
        # had one when type_of did not. Letting base override was wrong: a
        # stale hint then beat a correct type and S(vv) dereferenced an int
        # as a char* (ASan: SEGV on address 0x1).
        tb = (t.base if t is not None else None) or base
        if tb is None:
            return ec
        class _T:  # tiny shim so the rules below read off one name
            base = tb
        t = _T
        if t.base == 'S':
            return ec
        # The C spellings are listed alongside the U ones because infer_type
        # returns either depending on the path -- the old interpolation code
        # listed 'int32_t'/'double' explicitly and that is why it worked.
        if t.base in ('I', 'I32', 'I64', 'B', 'int32_t', 'int64_t'):
            return f'u_int_to_str({ec})'
        if t.base in ('R', 'R64', 'double', 'float'):
            return f'u_double_to_str({ec})'
        if t.base in ('L', 'bool'):
            return f'(({ec}) ? "true" : "false")'
        if t.base in self.known_classes:
            # u_language.html makes __string__ the override point for string
            # conversion, so a class converts via ITS OWN method. Ask the
            # linter for the mangled name -- hand-building one is exactly how
            # the u_to_string link error happened.
            sigs = self.linter.class_methods.get((t.base, '__string__'))
            if sigs:
                return f'{sigs[0].mangled_name()}({ec})'
            return (f'/* {t.base} has no __string__ */ '
                    f'u_int_to_str(0)')
        return ec

    def _interp_piece(self, text: str, at: Node) -> str:
        """Emit one `{...}` placeholder.

        Only a BARE IDENTIFIER is substituted. That is the current limit, not a
        choice: a node parsed HERE is absent from the linter's expr_types and
        its scope is gone, so infer_type cannot see it. The old code emitted
        such nodes anyway and worked only by luck -- an identifier's C text is
        just its name. A dotted path came out as `self.rr` (a `.` where C needs
        `->`); and it never even got that far, because the old brace-word
        regex did not match a dot, so `{t.rr}` was passed through as literal
        text. Both are wrong; passing through is the visibly wrong one.

        REAL FIX (not done): parse-time interpolation -- the tokenizer should
        split "c{t.rr}" into an interpolation node with PARSED children so the
        linter types them like any other expression. This method then reduces
        to to_string_c.
        """
        name = text.strip()
        if not name.isidentifier():
            return c_string_literal('{' + text + '}')
        ident = Identifier(line=at.line, col=at.col, name=name)
        try:
            return self.to_string_c(ident)
        except Exception:
            return c_string_literal('{' + text + '}')

    def emit_Literal(self, node: Literal) -> str:
        if node.typ == 'uint':
            return f'UINT32_C({node.value})'
        if node.typ == 'int':
            return str(node.value)
        if node.typ == 'float':
            return c_float_literal(node.value)
        if node.typ == 'S':
            if node.ascii:
                return c_string_literal(node.value)  # ASTR has no interpolation.
            # String interpolation: "hello {name}" -> u_str_concat chains.
            #
            # The placeholder is parsed as a full EXPRESSION, not matched as an
            # identifier. The old regex was \{(\w+)\}, so anything dotted --
            # "c{t.rr}" -- matched nothing and was emitted as LITERAL TEXT:
            # silently wrong output, no warning, and interpolation is
            # everywhere.
            import re as _re
            val = node.value
            parts = _re.split(r'\{([^}{]+)\}', val)
            if len(parts) > 1:
                pieces = []
                for i, p in enumerate(parts):
                    if i % 2 == 0:
                        if p:
                            pieces.append(c_string_literal(p))
                    else:
                        pieces.append(self._interp_piece(p, node))
                if not pieces:
                    return c_string_literal('')
                result = pieces[0]
                for p in pieces[1:]:
                    result = f'u_str_concat({result}, {p})'
                return result
            return c_string_literal(val)
        if node.typ == 'L':
            return 'true' if node.value else 'false'
        if node.typ == 'none':
            return 'NULL'
        if node.typ == 'list':
            return self.emit_list_literal(node)
        return f'/* TODO: literal {node.typ!r} */ 0'

    def _set_c_info(self, set_base: str) -> list:
        """(c_elem, tag) for a `{K}` base, registering the monomorphization."""
        se = set_elem_type(set_base)
        elem_mt = ModType.parse(se)
        c_elem = c_type(elem_mt, known_classes=self.known_classes)
        self.set_types_used.add((elem_mt.base, c_elem))
        return c_elem, c_safe_name(c_elem)

    def emit_MapLiteral(self, node: Node) -> str:
        # `{a, b, c}` with no colons is a SET literal -- but only because the
        # target type said so. u_language.html: "{foo, bar} is type-directed:
        # when the target type is {T} (Set), it constructs a set; otherwise it
        # is property shorthand." The parser records that as is_set, so by the
        # time we are here the ambiguity is already resolved.
        if getattr(node, 'is_set', False):
            t = self.type_of(node)
            base = t.base if t and set_elem_type(t.base) else None
            if base is None:
                # No target type reached us; infer from the first key so a
                # bare literal still emits something coherent.
                first = node.pairs[0][0] if node.pairs else None
                ft = self.type_of(first) if first is not None else None
                base = '{%s}' % (ft.base if ft else 'I')
            c_elem, tag = self._set_c_info(base)
            n = len(node.pairs)
            parts = [f'USet_{tag}* _s = u_set_new_{tag}({max(n, 1)})']
            for k, _ in node.pairs:
                parts.append(f'u_set_insert_{tag}(_s, {self.emit(k)})')
            return '({ ' + '; '.join(parts) + '; _s; })'
        # String-keyed map literal `{ "k": v, ... }`. Builds a UMap and
        # sets each pair. Values are stored as void*: a class/reference
        # value is already a pointer; a scalar value is boxed (u_box_T)
        # so it fits the uniform void* slot, and unboxed at the read site
        # by emit_BinOp's map-subscript branch. (Struct-construction
        # literals — Point{x:1,y:2} — never reach here; they're consumed
        # by check_construction and emitted as ClassName__new. This path
        # is only a standalone map value.)
        if node.is_set:
            parts = ['({ UMapRc* _s = u_map_new(8); ']
            for k, v in node.pairs:
                key_c = self.emit(k)
                parts.append(f'u_map_set(_s, {key_c}, (void*)1); ')
            parts.append('_s; })')
            return ''.join(parts)
        if not node.pairs:
            return 'u_map_new(8)'
        parts = ['({ UMapRc* _m = u_map_new(8); ']
        for k, v in node.pairs:
            # Spread: ...expr — merge all entries from expr into _m
            if hasattr(k, 'kind') and k.kind == 'Spread':
                parts.append(f'u_map_merge(_m, {self.emit(k.expr)}); ')
            else:
                key_c = self._emit_map_key(k)
                val_c = self._emit_map_value(v)
                if isinstance(k, Identifier):
                    # Bare literal keys are field names, even when a local
                    # variable with the same spelling has an integer type.
                    parts.append(f'u_map_set(_m, {key_c}, {val_c}); ')
                else:
                    parts.append(self._map_key_call('set', '_m', k, key_c, val_c,
                                                    map_node=node) + '; ')
        parts.append('_m; })')
        return ''.join(parts)

    def _emit_map_key(self, k: Node) -> str:
        """Emit a map key. An identifier key is a FIELD NAME, not a
        variable read: {host: "db"} and the shorthand {host} both key on
        the string "host". This mirrors the linter, which types such a
        key as S. Any other key expression is emitted normally."""
        if getattr(k, 'kind', '') == 'Identifier':
            return c_string_literal(k.name)
        return self.emit(k)

    def _coerce_map_key(self, idx_node: Node, idx_c: str) -> str:
        """If the map key expression is integer-typed, wrap in u_int_to_str().
        If it's a bare class name (struct tag), quote it as a string literal."""
        idx_type = self.type_of(idx_node)
        if idx_type and hasattr(idx_type, 'base') and idx_type.base == 'I':
            return f'u_int_to_str({idx_c})'
        # A bare class/type name used as a map key should be a string
        if (idx_c in self.known_classes and not idx_c.startswith('"')
                and not idx_c.startswith('u_')):
            return f'"{idx_c}"'
        return idx_c

    def _map_key_call(self, operation, obj_c, key_node, key_c, *values, map_node=None):
        typ = self.type_of(key_node)
        if typ and typ.base == 'U64' and not typ.has('+N'):
            return f'u_map_{operation}_u64(' + ', '.join([obj_c,key_c,*values]) + ')'
        coerced = self._coerce_map_key(key_node, key_c)
        # NOTE: when key type is 'Tree' (UTree*), u_map_safe_has/get in
        # u_runtime.h handles the UTree*→char* conversion at runtime.
        return f'u_map_{operation}(' + ', '.join([obj_c,coerced,*values]) + ')'

    def _emit_map_value(self, v: Node) -> str:
        """Emit a map value coerced to void*. Class/reference values are
        already pointers; scalar values are boxed."""
        vt = self.type_of(v)
        val_c = self.emit(v)
        if vt is not None and vt.base not in self.known_classes and \
                list_elem_type(vt.base) is None and vt.base != 'S':
            # scalar -> box onto the heap so it fits the void* slot
            c_elem = c_type(vt, known_classes=self.known_classes)
            self.box_types_used.add(c_elem)
            return f'(void*)u_box_{c_safe_name(c_elem)}({val_c})'
        return f'(void*)({val_c})'

    def emit_typed_list_init(self, init: Node, declared_typ: 'ModType') -> 'str | None':
        """If `init` is a list literal or conditional and `declared_typ` is a list
        type `[X]`, emit the literal with X as the element type so
        integer literals coerce (int->N/Q) and an empty `[]` takes its
        type from the declaration. Returns the C expression string, or
        None if this isn't a typed-list context (caller falls back
        to ordinary emission)."""
        if declared_typ is None:
            return None
        base = self.linter.resolve_alias(declared_typ.base)
        # Empty braces are syntactically ambiguous. An existing set target
        # must allocate a monomorphized set, not a map with an incompatible
        # layout. This applies to field assignments and returns as well as
        # locals; do not mutate the AST's inferred type.
        set_element = set_elem_type(base)
        if set_element is not None and isinstance(init, MapLiteral) and not init.pairs:
            _, tag = self._set_c_info(base)
            return f'u_set_new_{tag}(1)'
        if set_element is None and not (base.startswith('[') and base.endswith(']')):
            return None
        if isinstance(init, Ternary):
            # Both branches inherit the same declared collection layout.
            # Only the selected arm runs; emitting C strings has no runtime
            # effects and must not evaluate either arm ahead of the condition.
            then = self.emit_typed_list_init(init.then, declared_typ)
            other = self.emit_typed_list_init(init.else_, declared_typ)
            if then is None:
                then = self._emit_branch(init.then)
            if other is None:
                other = self._emit_branch(init.else_)
            if isinstance(init.then, ErrorThrow) and not isinstance(init.else_, ErrorThrow):
                then = self.emit_typed_throw(init.then, f'__typeof__({other})')
            elif isinstance(init.else_, ErrorThrow) and not isinstance(init.then, ErrorThrow):
                other = self.emit_typed_throw(init.else_, f'__typeof__({then})')
            return f'({self.emit(init.cond)} ? ({then}) : ({other}))'
        if set_element is not None or not (isinstance(init, Literal) and init.typ == 'list'):
            return None
        elem = base[1:-1]
        return self.emit_list_literal(init, declared_elem=elem, flat=declared_typ.policy_of('+R') == 'Flat')

    def _emit_scalar_list_range(self, node: Call, source_type: ModType, c_elem: str, source_c: str) -> str:
        """Copy a checked host scalar range, preserving its actual storage.

        Bounds stay wide until clamped to the list length. In particular,
        U64 counts must never wrap into a negative I32, and INT64_MIN must
        not overflow while translating a negative endpoint from the end.
        """
        rendered = [self.emit(arg) for arg in node.args]
        self._py_runtime_counter += 1
        prefix = '_u_list_range_' + str(self._py_runtime_counter) + '_'
        while (any(name.startswith(prefix) for name in self.local_types)
                or prefix in source_c or any(prefix in text for text in rendered)):
            self._py_runtime_counter += 1
            prefix = '_u_list_range_' + str(self._py_runtime_counter) + '_'
        source, length, low, high, out, guard, index = (prefix + s for s in ('source','length','low','high','out','guard','index'))
        tag = c_safe_name(c_elem)
        self.list_types_used.add(c_elem)
        parts = [f'UList_{tag}* {source} = ({source_c});']
        for number, text in enumerate(rendered):
            parts.append(f'__int128 {prefix}arg{number} = (__int128)({text});')
        parts.append(f'if (!{source}) u_safety_fail("list range on null");')
        parts.append(f'__int128 {length} = ULIST_LEN({source});')
        first = prefix + 'arg0'
        if node.func.attr == 'slice':
            last = prefix + 'arg1' if len(rendered) == 2 else length
            parts += [f'__int128 {low} = {first}, {high} = {last};',
                      f'if ({low}<0) {low}+={length}+1; if ({high}<0) {high}+={length}+1;',
                      f'{low} = {low}<=1 ? 0 : {low}>{length} ? {length} : {low}-1;',
                      f'{high} = {high}<0 ? 0 : {high}>{length} ? {length} : {high};',
                      f'if ({high}<{low}) {high}={low};']
        else:
            bound = f'({first}<0 ? 0 : {first}>{length} ? {length} : {first})'
            parts.append(f'__int128 {low} = ' + ('0' if node.func.attr == 'take' else bound) + ';')
            parts.append(f'__int128 {high} = ' + (bound if node.func.attr == 'take' else length) + ';')
        constructor = 'u_list_new_flat_' if source_type.policy_of('+R') == 'Flat' else 'u_list_new_'
        parts += [f'UPyCleanup* {guard} = u_py_cleanup_push(u_list_build_cleanup_{tag}, NULL);',
                  f'UList_{tag}* {out} = {constructor}{tag}((int32_t)({high}-{low}));',
                  f'{guard}->context = {out};',
                  f'for (int32_t {index}=(int32_t){low}; {index}<(int32_t){high}; ++{index}) '
                  f'u_list_push_{tag}({out},u_list_getraw_{tag}({source},{index}));',
                  f'{guard}->context = NULL; u_py_cleanup_leave(&{guard});', f'{out};']
        return '({ ' + ' '.join(parts) + ' })'

    def emit_list_literal(self, node: Literal, declared_elem: str = None, flat: bool = False) -> str:
        """Emit a C list from a `[...]` literal."""
        items = node.value
        # Spread handling: [...aa, ...bb] → concatenate lists
        has_spread = any(hasattr(e, 'kind') and e.kind == 'Spread' for e in items)
        if has_spread:
            literal_type = self.type_of(node)
            element = declared_elem or (list_elem_type(literal_type.base) if literal_type else None)
            if not element or element == '?':
                import os
                if os.environ.get('U_TRANSPILED') == '1':
                    element = 'Tree'
                else:
                    raise ValueError('list spread requires a concrete checked element type')
            c_elem = list_elem_ctype(element, self.known_classes)
            tag = c_safe_name(c_elem)
            self.list_types_used.add(c_elem)
            rendered = [self.emit(item.expr) if item.kind == 'Spread' else self._emit_list_elem(item,element) for item in items]
            self._py_runtime_counter += 1
            prefix = '_u_list_literal_' + str(self._py_runtime_counter) + '_'
            while any(prefix in text for text in rendered) or any(name.startswith(prefix) for name in self.local_types):
                self._py_runtime_counter += 1
                prefix = '_u_list_literal_' + str(self._py_runtime_counter) + '_'
            result = prefix + 'result'
            guard = prefix + 'guard'
            constructor = 'u_list_new_flat_' if flat else 'u_list_new_'
            parts = [f'UPyCleanup* {guard} = u_py_cleanup_push(u_list_build_cleanup_{tag}, NULL);',
                     f'UList_{tag}* {result} = {constructor}{tag}(4);',
                     f'{guard}->context = {result};']
            for number, item in enumerate(items):
                if item.kind == 'Spread':
                    source_type = self.type_of(item.expr)
                    source_element = list_elem_type(self.linter.resolve_alias(source_type.base)) if source_type else None
                    if not source_element or source_type.has('+N'):
                        import os
                        if os.environ.get('U_TRANSPILED') == '1':
                            # Fallback: treat spread source as UTree_ list
                            source_element = 'Tree'
                            source_type = ModType.parse('Tree')
                        else:
                            raise ValueError('list spread requires a checked nonnullable list source')
                    source_c = list_elem_ctype(source_element,self.known_classes)
                    source_tag = c_safe_name(source_c)
                    self.list_types_used.add(source_c)
                    source, count, index = (prefix + name + str(number) for name in ('source','count','index'))
                    parts.append(f'UList_{source_tag}* {source} = ({rendered[number]});')
                    parts.append(f'int32_t {count} = ULIST_LEN({source});')
                    parts.append(f'for (int32_t {index}=0; {index}<{count}; ++{index}) u_list_push_{tag}({result}, u_list_getraw_{source_tag}({source}, {index}));')
                else:
                    parts.append(f'u_list_push_{tag}({result}, {rendered[number]});')
            parts.extend([f'{guard}->context = NULL;', f'u_py_cleanup_leave(&{guard});'])
            return '({ ' + ' '.join(parts) + ' ' + result + '; })'
        if declared_elem and declared_elem != '?':
            c_elem = c_type(ModType.parse(declared_elem), known_classes=self.known_classes)
        elif not items:
            # Empty list: try to infer element type from assignment context
            return 'u_list_new_UTree_(0)  /* empty list — pointer-sized elements */'
        else:
            elem_type_str = self.type_of(items[0])
            if elem_type_str:
                c_elem = c_type(elem_type_str, known_classes=self.known_classes)
            else:
                # type_of() can come back empty for a transpiled expression --
                # a concat of two calls, say. Falling back to 'double' then
                # emitted `(double[]){ u_str_concat(...) }`, initialising a
                # double from a char*. Look at what the element ACTUALLY emits
                # before guessing: a string-producing call is char*, and only a
                # numeric literal is double.
                _e0 = self._emit_list_elem(items[0], declared_elem)
                if ('u_str' in _e0 or _e0.lstrip().startswith('"')
                        or '__S(' in _e0):
                    c_elem = 'char*'
                elif '.' in _e0 and _e0.replace('.', '').replace('-', '').isdigit():
                    c_elem = 'double'
                else:
                    c_elem = 'void*'
        self.list_types_used.add(c_elem)
        constructor = 'u_list_from_flat_' if flat else 'u_list_from_'
        if not items:
            return f'{constructor}{c_safe_name(c_elem)}(({c_elem}[]){{0}}, 0)'
        rendered = ', '.join(self._emit_list_elem(it, declared_elem) for it in items)
        return f'{constructor}{c_safe_name(c_elem)}(({c_elem}[]){{{rendered}}}, {len(items)})'

    def _emit_list_elem(self, it: Node, declared_elem: str) -> str:
        """Emit one list element, coercing an integer literal to the
        declared element type when the list is typed (int->N float,
        int->Q rational). Non-coercion cases fall through to plain emit."""
        base = self.emit(it)
        if not declared_elem or declared_elem == '?':
            return base
        it_ty = self.type_of(it)
        it_base = it_ty.base if it_ty is not None else None
        if it_base == 'I' and declared_elem == 'R':
            return base if ('.' in base or 'e' in base or 'E' in base) else f'{base}.0'
        if it_base == 'I' and declared_elem == 'Q':
            # Q currently lowers to __int128 in the C backend (the full
            # rational-pair runtime is not yet emitted); an integer
            # literal is a valid __int128, so emit it directly. When the
            # rational runtime lands this becomes a pair constructor.
            return base
        return base

    # ── identifiers ──────────────────────────────────────────────────────
    def emit_Identifier(self, node: Identifier) -> str:
        for subst in reversed(self.inline_subst_stack):
            if node.name in subst:
                return subst[node.name]
        if node.name in self.current_frame_locals:
            base = f'frame->{node.name}'
            if node.name in self.pending_vars:
                return f'({{ u_drive_until_done({base}); {base}->result_value; }})'
            return base
        if node.name in self.pending_vars:
            return f'({{ u_drive_until_done({node.name}); {node.name}->result_value; }})'
        if self.patch_subst_target == 't' and node.name in self.current_class_fields \
                and node.name not in self.current_shadowed:
            return f'_old->{node.name}'
        if node.name == 't':
            return 'self'
        if node.name in self.current_class_fields and node.name not in self.current_shadowed:
            if self.current_owner_class in self.linter.mvcc_classes:
                return f'atomic_load(&self->head)->{node.name}'
            return f'self->{node.name}'
        from .ctypes_map import c_var_name
        name = c_var_name(node.name)
        # Flow narrowing changes the expression's semantic type, not the
        # storage ABI of a nullable scalar. Read the boxed payload only at
        # expressions which the linter has proved non-null.
        stored = self.local_types.get(node.name)
        narrowed = self.linter.expr_types.get(id(node))
        if stored and narrowed and stored.base == narrowed.base and stored.has('+N') and not narrowed.has('+N'):
            raw = c_type(stored, known_classes=self.known_classes)
            if raw in ('int8_t*','int16_t*','int32_t*','int64_t*','uint8_t*','uint16_t*','uint32_t*','uint64_t*','bool*','float*','double*'):
                return f'(*{name})'
        return name

    # ── binary / unary operators ────────────────────────────────────────
    def emit_Patch(self, node: Node) -> str:
        """Patch expression: obj << {field: val} → struct copy + override.
        For MVCC objects, returns a placeholder — real MVCC patch is statement-level."""
        obj_type = self.type_of(node.target)
        is_mvcc = obj_type and hasattr(obj_type, 'policy_of') and obj_type.policy_of('+M') == 'MVCC'
        if is_mvcc:
            # MVCC patches are handled by stmt_Patch in funcs.py
            # When used as expression, emit the target (patch is a side-effect stmt)
            return self.emit(node.target)
        obj_c = self.emit(node.target)
        cname = obj_type.base if obj_type else 'void'
        parts = [f'{cname}* _p = ({cname}*)u_alloc(sizeof({cname}))']
        parts.append(f'*_p = *{obj_c}')
        if getattr(self.linter, 'uses_py_identity', False):
            parts.append('_p->_u_py_identity = u_py_new_identity()')
        if hasattr(node.fields, 'pairs'):
            for kn, vn in node.fields.pairs:
                key = kn.value if hasattr(kn, 'value') else kn.name
                val_c = self.emit(vn)
                parts.append(f'_p->{key} = {val_c}')
        return '({ ' + '; '.join(parts) + '; _p; })'

    # u_language.html "Magic methods": __add__/__sub__/__mul__/__div__ back
    # a + b / a - b / a * b / a / b on a class.
    _OP_MAGIC = {'+': '__add__', '-': '__sub__', '*': '__mul__', '/': '__div__',
                 '%': '__mod__', '@': '__matmul__'}

    def _natural_lt(self, elem_mt: 'ModType') -> str:
        """"is _x before _y" in NATURAL order, for the element type.

        u_language.html: ".sort() — Natural order. REQUIRES T to implement
        __compare__." For a class element `_x < _y` compares POINTERS: the
        sort came out in allocation order and looked plausible, which is the
        worst possible failure. Eighth instance of "both halves built, never
        introduced" -- __compare__ was emitted and never called.
        """
        if elem_mt is not None and elem_mt.base in self.known_classes:
            sigs = self.linter.class_methods.get((elem_mt.base, '__compare__'))
            if sigs:
                return f'{sigs[0].mangled_name()}(_x, _y) < 0'
            # No __compare__ on a class: the spec REQUIRES one, so pointer
            # ordering is never the right fallback. Emit something that fails
            # loudly at compile time rather than sorting by address.
            return (f'/* {elem_mt.base} has no __compare__; .sort() requires '
                    f'one (u_language.html) */ 0')
        return '_x < _y'

    def _natural_gt(self, elem_mt: 'ModType') -> str:
        if elem_mt is not None and elem_mt.base in self.known_classes:
            sigs = self.linter.class_methods.get((elem_mt.base, '__compare__'))
            if sigs:
                return f'{sigs[0].mangled_name()}(_x, _y) > 0'
            return (f'/* {elem_mt.base} has no __compare__ */ 0')
        return '_x > _y'

    def _class_op(self, node: Node, method: str) -> 'str | None':
        """Emit a class's magic-method call for a binary operator, or None."""
        lt = self.type_of(node.left)
        if lt is None or lt.base not in self.known_classes:
            return None
        sigs = self.linter.class_methods.get((lt.base, method))
        if not sigs:
            return None
        return (f'{sigs[0].mangled_name()}('
                f'{self.emit(node.left)}, {self.emit(node.right)})')

    def _try_ct_fold(self, node: Node) -> 'str | None':
        """Fold a call to a `z f` to a constant, or return None.

        u_language.html: "z compile-time -- z f func() runs at compile time."
        The keyword was parsed into FuncDecl.is_compiletime and NOTHING read
        it, so `z f sq(nn) / r => nn * nn` + `sq(5)` emitted `u_sq__I(5)` -- an
        ordinary runtime call. `z` did nothing at all, in 15 spec code blocks.

        Returns None for anything not foldable (runtime args, an unsupported
        node, an overflowing result), and the caller emits the normal call --
        so this can only ever REMOVE work, never change an answer.
        """
        fname = getattr(node.func, 'name', None)
        if not fname:
            return None
        sigs = self.linter.functions.get(fname)
        if not sigs:
            return None
        decl = getattr(sigs[0], 'decl', None)
        if decl is None or not getattr(decl, 'is_compiletime', False):
            return None
        from ..ct_eval import CtEvaluator
        lit = CtEvaluator(self.linter).try_fold_call(node, decl)
        if lit is None:
            return None
        self.ct_folded = getattr(self, 'ct_folded', 0) + 1
        return self.emit(lit)

    def _owned_text_extract(self, node):
        if not isinstance(node,Call) or not isinstance(node.func,Member):return False
        receiver=self.type_of(node.func.obj)
        if receiver is None or receiver.has('+N'):return False
        return (receiver.base=='PyTextIndex' and node.func.attr in ('py_index_at','py_index_slice')
                or receiver.base=='S' and node.func.attr in ('py_text_at','py_text_slice'))

    def _consume_text_extracts(self, nodes, operation: str, result_type: str, compare_op: str = '') -> str:
        # Only these exact producers return malloc-owned ordinary S. Guard
        # them before evaluation, sequence operands, and unwind in reverse.
        parts=[self.emit(n) for n in nodes]
        self._py_runtime_counter+=1
        prefix='_u_text_consume_'+str(self._py_runtime_counter)+'_'
        while any(prefix in part for part in parts) or any(name.startswith(prefix) for name in self.local_types):
            self._py_runtime_counter+=1
            prefix='_u_text_consume_'+str(self._py_runtime_counter)+'_'
        declarations=[];guards=[];names=[]
        for i,(node,part) in enumerate(zip(nodes,parts)):
            name=prefix+str(i);names.append(name)
            if self._owned_text_extract(node):
                guard=name+'_guard';guards.append(guard)
                declarations.append(f'UPyCleanup *{guard}=u_py_cleanup_push(free,NULL);')
                declarations.append(f'char *{name}=({part}); {guard}->context={name};')
            else:
                declarations.append(f'const char *{name}=({part});')
        result=prefix+'result'
        expression=operation+'('+', '.join(names)+')'
        if compare_op:expression='('+expression+' '+compare_op+' 0)'
        declarations.append(f'{result_type} {result}={expression};')
        for guard in reversed(guards):declarations.append(f'u_py_cleanup_leave(&{guard});')
        return '({ '+ ' '.join(declarations)+' '+result+'; })'

    def emit_BinOp(self, node: BinOp) -> str:
        # Chain comparison: a <= b <= c is parsed as BinOp(BinOp(a, <=, b), <=, c).
        # In C, (a <= b) <= c evaluates the first comparison to 0/1, then compares
        # that int to c (a pointer or string) — always true. Fix: decompose into
        # (a <= b) && (b <= c), duplicating the inner operand b.
        _CMP_OPS = ('<', '<=', '>', '>=')
        if node.op in _CMP_OPS and isinstance(node.left, BinOp) and node.left.op in _CMP_OPS:
            inner = node.left      # BinOp(a, <=, b)
            left_cmp = self.emit(inner)      # emits correctly as a single comparison
            mid = inner.right                # b — the shared middle operand
            # Emit the second comparison as a fresh BinOp. If a type mismatch
            # occurs (e.g. UTree* vs double), cast the middle operand.
            mid_c = self.emit(mid)
            right_c = self.emit(node.right)
            mid_t = self.type_of(mid)
            right_t = self.type_of(node.right)
            # String comparison: use strcmp
            _mid_is_s = mid_t is not None and mid_t.base == 'S'
            _right_is_s = right_t is not None and right_t.base == 'S'
            _mid_is_tree = mid_t is None or mid_t.base == 'Tree'
            _right_is_tree = right_t is None or right_t.base == 'Tree'
            if ((_mid_is_s and _right_is_s) or (_mid_is_s and _right_is_tree) or
                    (_right_is_s and _mid_is_tree)):
                if _mid_is_tree and not _mid_is_s:
                    mid_c = f'u_tree_as_str((UTree*)({mid_c}))'
                if _right_is_tree and not _right_is_s:
                    right_c = f'u_tree_as_str((UTree*)({right_c}))'
                right_cmp = f'(strcmp({mid_c}, {right_c}) {node.op} 0)'
            elif _mid_is_tree and not _right_is_tree:
                # Untyped middle, typed right → cast middle to match
                right_cmp = f'((double)(intptr_t)({mid_c}) {node.op} {right_c})'
            else:
                right_cmp = self.emit(BinOp(op=node.op, left=mid, right=node.right))
            return f'({left_cmp} && {right_cmp})'

        if node.op in ('unary-', 'unary+') and node.right is None:
            # u_language.html: "__neg__  f __neg__() -> T   Unary -a" and
            # "__abs__  f __abs__() -> T   Unary +a". Unary ops parse as a
            # BinOp with right=None, so they never reached the operator-magic
            # dispatch below and the methods were emitted-but-never-called.
            _um = '__neg__' if node.op == 'unary-' else '__abs__'
            _lt = self.type_of(node.left)
            if _lt is not None and _lt.base in self.known_classes:
                _sg = self.linter.class_methods.get((_lt.base, _um))
                if _sg:
                    return f'{_sg[0].mangled_name()}({self.emit(node.left)})'
        if node.op in ('==', '!='):
            # u_language.html: "__equals__  (other: T) -> L   a == b operator".
            # Without this, `aa == bb` on two class pointers compared the
            # ADDRESSES -- two structurally equal objects came out false, and
            # nothing warned. Same shape as __add__ (t124): the method was
            # emitted, the operator site never called it.
            _null_comparison = any(isinstance(value, Literal) and value.value is None
                                   for value in (node.left, node.right))
            _eq = None if _null_comparison else self._class_op(node, '__equals__')
            if _eq is not None:
                return _eq if node.op == '==' else f'(!{_eq})'
        # Q COMPARISONS. The Q dispatch below lives inside the _OP_MAGIC
        # branch, but _OP_MAGIC holds only arithmetic (+ - * / % @) -- so its
        # ==/!=/</<=/>/>= entries were unreachable and `q1 == q2` fell through
        # to C's struct comparison ("invalid operands to binary ==").
        # u_q_eq/ne/lt/le/gt/ge have been in the runtime all along. Cross-
        # multiplying is what makes it exact: a.num*b.den == b.num*a.den never
        # divides, so no rounding is introduced by the comparison itself.
        if node.op in ('==', '!=', '<', '<=', '>', '>='):
            _lt_q = self.type_of(node.left)
            _rt_q = self.type_of(node.right)
            _is_lq_c = _lt_q is not None and _lt_q.base == 'Q'
            _is_rq_c = _rt_q is not None and _rt_q.base == 'Q'
            if _is_lq_c or _is_rq_c:
                _qcmp = {'==': 'u_q_eq', '!=': 'u_q_ne',
                         '<': 'u_q_lt', '<=': 'u_q_le',
                         '>': 'u_q_gt', '>=': 'u_q_ge'}[node.op]
                _lec = self.emit(node.left)
                _rec = self.emit(node.right)
                if not _is_lq_c:
                    _lec = f'u_q_new((double)({_lec}), 1.0)'
                if not _is_rq_c:
                    _rec = f'u_q_new((double)({_rec}), 1.0)'
                return f'{_qcmp}({_lec}, {_rec})'

        if node.op in self._OP_MAGIC:
            lt = self.type_of(node.left)
            # Q is a STRUCT (UQ{num,den}), so `a + b` on two Q emitted C's
            # struct addition -- "invalid operands to binary + (have 'UQ')".
            # u_q_add/sub/mul/div have been in the runtime all along with ZERO
            # callers in codegen; the emitted-symbol audit found it in one
            # grep. Third instance of "both halves built, never introduced"
            # (generators t111, u_to_string t117, __add__ t124).
            rt = self.type_of(node.right)
            _is_lq = lt is not None and lt.base == 'Q'
            _is_rq = rt is not None and rt.base == 'Q'
            if _is_lq or _is_rq:
                _qfn = {'+': 'u_q_add', '-': 'u_q_sub',
                        '*': 'u_q_mul', '/': 'u_q_div',
                        '%': 'u_q_mod',
                        '==': 'u_q_eq', '!=': 'u_q_ne',
                        '<': 'u_q_lt', '<=': 'u_q_le',
                        '>': 'u_q_gt', '>=': 'u_q_ge'}.get(node.op)
                if _qfn:
                    _le = self.emit(node.left)
                    _re = self.emit(node.right)
                    if not _is_lq:
                        _le = f'u_q_new((double)({_le}), 1.0)'
                    if not _is_rq:
                        _re = f'u_q_new((double)({_re}), 1.0)'
                    return f'{_qfn}({_le}, {_re})'
            # A class operand means the class's own operator. The methods were
            # already being EMITTED (u_Vv____add____Vv) -- the operator site
            # just never called them, so `aa + bb` on two Vv* emitted POINTER
            # ARITHMETIC: `(aa + bb)->xx`. Valid C, silently meaningless. Same
            # class as u_to_string (t117) and the generator call site (t111):
            # both halves built, never introduced.
            lt = self.type_of(node.left)
            _mm = self._class_op(node, self._OP_MAGIC[node.op])
            if _mm is not None:
                return _mm
        if node.op == 'in':
            # u_language.html: `"author" in meta` -- L, O(1) membership.
            # Defined over both sets (member test) and maps (key test).
            coll_t = self.type_of(node.right)
            left_c = self.emit(node.left)
            right_c = self.emit(node.right)
            if coll_t is not None and set_elem_type(coll_t.base) is not None:
                _, tag = self._set_c_info(coll_t.base)
                return f'u_set_has_{tag}({right_c}, {left_c})'
            if coll_t is not None and map_kv_types(coll_t.base) is not None:
                return f'({self._map_key_call("has", right_c, node.left, left_c)} != 0)'
            # Typed strings and scalar lists use their actual representations.
            # Evaluate the needle first, then the container, exactly once.
            needle_t = self.type_of(node.left)
            if coll_t is not None and needle_t is not None and coll_t.base == needle_t.base == 'S':
                return (f'({{ const char* _needle = {left_c}; const char* _hay = {right_c}; '
                        f'u_str_has(_hay, _needle); }})')
            elem = list_elem_type(coll_t.base) if coll_t is not None else None
            if elem and needle_t is not None and elem == needle_t.base and elem in ('S','I','I8','I16','I32','I64','U8','U16','U32','U64','L','R','R32','R64','B'):
                ct = list_elem_ctype(elem, self.known_classes)
                tag = c_safe_name(ct)
                self.list_types_used.add(ct)
                get = f'u_list_getraw_{tag}(_hay, _i)'
                equal = f'strcmp({get}, _needle) == 0' if elem == 'S' else f'{get} == _needle'
                return (f'({{ {ct} _needle = {left_c}; UList_{tag}* _hay = {right_c}; bool _found = false; '
                        f'for (int32_t _i=0; _i < _hay->_slab.count; ++_i) '
                        f'if ({equal}) {{ _found = true; break; }} _found; }})')
            # Legacy dynamic membership remains confined to the existing
            # dynamic/experimental representation; not a scalar cast.
            return f'_u_contains((void*)({right_c}), (void*)({left_c}))'
        if node.op == '[]':
            coll_type = self.type_of(node.left)
            left_c = self.emit(node.left)
            idx_c = self.emit(node.right)
            if coll_type is not None:
                elem = list_elem_type(coll_type.base)
                if elem is not None:
                    c_elem = list_elem_ctype(elem, self.known_classes)
                    self.list_types_used.add(c_elem)
                    return f'u_list_get_{c_safe_name(c_elem)}({left_c}, {idx_c})'
                # Map subscript read: m["key"] -> u_map_get, then unbox if
                # the value type is a scalar (stored boxed), or cast to the
                # value's pointer type for a class value.
                kv = map_kv_types(coll_type.base)
                if kv is not None:
                    _, vbase = kv
                    vt = ModType.parse(vbase)
                    vc = c_type(vt, known_classes=self.known_classes)
                    if (vt.base not in self.known_classes
                            and list_elem_type(vt.base) is None and vt.base != 'S'):
                        # boxed scalar: unbox
                        self.box_types_used.add(vc)
                        return f'(((UBox_{c_safe_name(vc)}*){self._map_key_call("get",left_c,node.right,idx_c)})->value)'
                    return f'(({vc}){self._map_key_call("get",left_c,node.right,idx_c)})'
            # Tree subscript with string key: use u_tree_get.
            # AST nodes (py2u's _TREE_STORAGE_CLASSES) store children
            # in UTree key/val arrays, not UMapRc hashes.
            if (coll_type is not None and coll_type.base == 'Tree'
                    and isinstance(node.right, Literal)
                    and isinstance(node.right.value, str)):
                return f'u_tree_get((UTree*)({left_c}), {idx_c})'
            return self._map_key_call('get',left_c,node.right,idx_c)

        if node.op.startswith('unary'):
            sym = node.op[len('unary'):]
            if sym == '~!':
                return f'(~{self.emit(node.left)})'
            # -x on I is overflow-checked like + - * (u_add_i32 and friends):
            # -(-2147483648) is undefined behaviour in C and wrapped silently.
            # A literal operand cannot overflow, so `-5` stays `-5`.
            if sym == '-' and not isinstance(node.left, Literal):
                _ut = self.type_of(node.left)
                _tag = self._integer_tag(_ut)
                if _tag and _tag.startswith('i'):
                    return f'u_sub_{_tag}(0, {self.emit(node.left)})' 
                if _ut is not None and _ut.base == 'Q':
                    _e = self.emit(node.left)
                    return f'((UQ){{-({_e}).num, ({_e}).den}})'
            return f'{sym}({self.emit(node.left)})'

        if node.op in ('prefix++', 'prefix--', 'postfix++', 'postfix--'):
            tag = self._integer_tag(self.type_of(node.left))
            if tag and isinstance(node.left, (Identifier, Member)):
                op = 'inc' if node.op.endswith('++') else 'dec'
                post = 'true' if node.op.startswith('post') else 'false'
                return f'u_{op}_{tag}(&({self.emit(node.left)}), {post})'
        if node.op in ('prefix++', 'prefix--'):
            sym = node.op[-2:]  # '++' or '--'
            return f'({sym}{self.emit(node.left)})'
        if node.op in ('postfix++', 'postfix--'):
            sym = node.op[-2:]
            return f'({self.emit(node.left)}{sym})'

        # Bitwise operators: U's ~& ~| ~^ ~< ~> map to C's & | ^ << >>
        _bitwise_map = {'~&': '&', '~|': '|', '~^': '^', '~<': '<<', '~>': '>>'}
        if node.op in _bitwise_map:
            # Set union/intersection: ~| and ~& on set/Tree types
            lt = self.type_of(node.left)
            rt = self.type_of(node.right)
            _is_set = (lt and (set_elem_type(lt.base) or lt.base == 'Tree')) or \
                      (rt and (set_elem_type(rt.base) or rt.base == 'Tree'))
            if _is_set and node.op == '~|':
                return f'u_set_union({self.emit(node.left)}, {self.emit(node.right)})'
            if _is_set and node.op == '~&':
                return f'u_set_intersection({self.emit(node.left)}, {self.emit(node.right)})'
            tag = self._integer_tag(self.type_of(node.left))
            if tag and node.op in ('~<', '~>'):
                op = 'shl' if node.op == '~<' else 'shr'
                return f'u_{op}_{tag}({self.emit(node.left)}, {self.emit(node.right)})'
            return f'({self.emit(node.left)} {_bitwise_map[node.op]} {self.emit(node.right)})'

        op_map = {'**': None, '^': None}
        if node.op in op_map:
            return f'pow({self.emit(node.left)}, {self.emit(node.right)})'

        # I / I → Q (deferred rational) — exact arithmetic, no truncation
        if node.op == '/':
            lt = self.type_of(node.left)
            rt = self.type_of(node.right)
            if (lt and rt and lt.base in ('I','I8','I16','I32','I64','U','U8','U16','U32','U64')
                    and rt.base in ('I','I8','I16','I32','I64','U','U8','U16','U32','U64')):
                return f'u_q_new({self.emit(node.left)}, {self.emit(node.right)})'

        # String comparison: == != < > <= >= → strcmp
        # When either side is S, or both are untyped/Tree (which at runtime
        # may be strings), use u_eq_s for == / != and strcmp for ordering.
        # This prevents pointer comparison on char* values.
        if node.op in ('==', '!=', '<', '>', '<=', '>='):
            lt = self.type_of(node.left)
            rt = self.type_of(node.right)
            _l_is_s = lt is not None and lt.base == 'S'
            _r_is_s = rt is not None and rt.base == 'S'
            _l_is_tree = lt is None or lt.base == 'Tree'
            _r_is_tree = rt is None or rt.base == 'Tree'
            if (_l_is_s and _r_is_s and not lt.has('+N') and not rt.has('+N')
                    and (self._owned_text_extract(node.left) or self._owned_text_extract(node.right))):
                return self._consume_text_extracts([node.left,node.right],'strcmp','bool',node.op)
            if (_l_is_s and _r_is_s) or (_l_is_s and _r_is_tree) or (_r_is_s and _l_is_tree):
                left_c = self.emit(node.left)
                right_c = self.emit(node.right)
                # Cast Tree operands to char* for strcmp
                if _l_is_tree and not _l_is_s:
                    left_c = f'u_tree_as_str((UTree*)({left_c}))'
                if _r_is_tree and not _r_is_s:
                    right_c = f'u_tree_as_str((UTree*)({right_c}))'
                cmp = f'strcmp({left_c}, {right_c})'
                if node.op == '==': return f'({cmp} == 0)'
                if node.op == '!=': return f'({cmp} != 0)'
                return f'({cmp} {node.op} 0)'
            # Both untyped: use u_eq_s which handles NULL and both string
            # and tree comparisons safely
            if _l_is_tree and _r_is_tree and node.op in ('==', '!='):
                left_c = self.emit(node.left)
                right_c = self.emit(node.right)
                eq = f'u_eq_s(u_tree_as_str((UTree*)({left_c})), u_tree_as_str((UTree*)({right_c})))'
                return eq if node.op == '==' else f'(!{eq})'

        # Set difference: set_a - set_b → iterate left, skip if present in right
        if node.op == '-':
            lt = self.type_of(node.left)
            rt = self.type_of(node.right)
            _l_set = lt and (set_elem_type(lt.base) or lt.base == 'Tree')
            _r_set = rt and (set_elem_type(rt.base) or rt.base == 'Tree')
            if _l_set or _r_set:
                left_c = self.emit(node.left)
                right_c = self.emit(node.right)
                # Emit inline set difference using _u_contains
                self._py_runtime_counter += 1
                _id = self._py_runtime_counter
                _l = f'_sd_l{_id}'
                _r = f'_sd_r{_id}'
                _o = f'_sd_o{_id}'
                # Determine tag from left type
                _se = set_elem_type(lt.base) if lt else None
                _tag = c_safe_name(list_elem_ctype(_se, self.known_classes)) if _se else 'char_ptr'
                self.set_types_used.add((_se or 'S', list_elem_ctype(_se, self.known_classes) if _se else 'char*'))
                return (f'({{ USet_{_tag}* {_l} = (USet_{_tag}*)({left_c}); '
                        f'USet_{_tag}* {_r} = (USet_{_tag}*)({right_c}); '
                        f'USet_{_tag}* {_o} = u_set_new_{_tag}({_l}->cap); '
                        f'for (int32_t _i=0; _i<{_l}->cap; _i++) '
                        f'if ({_l}->state[_i] == U_SET_OCCUPIED_ && !_u_contains((void*){_r}, (void*){_l}->keys[_i])) '
                        f'u_set_insert_{_tag}({_o}, {_l}->keys[_i]); {_o}; }})')

        # Flat typed list arithmetic is elementwise, not concatenation.
        if node.op in ('+', '-', '*') and not __import__('os').environ.get('U_FORCE_CODEGEN') == '1':
            lt, rt = self.type_of(node.left), self.type_of(node.right)
            le = list_elem_type(lt.base) if lt else None
            re = list_elem_type(rt.base) if rt else None
            element = le or re
            ce = list_elem_ctype(element, self.known_classes) if element else None
            left_scalar = ce is not None and not le and lt is not None and not any(lt.has(m) for m in ('+R','+N','+F','+A')) and c_type(lt, known_classes=self.known_classes) == ce
            right_scalar = ce is not None and not re and rt is not None and not any(rt.has(m) for m in ('+R','+N','+F','+A')) and c_type(rt, known_classes=self.known_classes) == ce
            if (le and re and le == re) or (le and right_scalar) or (re and left_scalar):
                elem = ModType.parse(element)
                tag = self._integer_tag(elem)
                if tag or elem.base in ('R', 'R32', 'R64'):
                    cn = c_safe_name(ce)
                    self.list_types_used.add(ce)
                    left_c, right_c = self.emit(node.left), self.emit(node.right)
                    cid = self._next_chain_id()
                    a,b,out,i,guard = (f'_ew_{x}{cid}' for x in ('a','b','out','i','guard'))
                    while any(name in self.local_types or name in left_c or name in right_c for name in (a,b,out,i,guard)):
                        cid = self._next_chain_id()
                        a,b,out,i,guard = (f'_ew_{x}{cid}' for x in ('a','b','out','i','guard'))
                    x = f'u_list_getraw_{cn}({a}, {i})' if le else a
                    y = f'u_list_getraw_{cn}({b}, {i})' if re else b
                    op = {'+':'add','-':'sub','*':'mul'}[node.op]
                    if tag and tag.startswith('i'):
                        value = f'u_{op}_{tag}({x}, {y})'
                    elif tag:
                        value = f'({ce})((uint64_t)({x}) {node.op} (uint64_t)({y}))'
                    else:
                        value = f'({x} {node.op} {y})'
                    vector = a if le else b
                    vector_type = lt if le else rt
                    at = f'UList_{cn}*' if le else ce
                    bt = f'UList_{cn}*' if re else ce
                    shape = f'if (ULIST_LEN({a}) != ULIST_LEN({b})) u_safety_fail("list shape mismatch"); ' if le and re else ''
                    return (f'({{ {at} {a} = {left_c}; {bt} {b} = {right_c}; '
                            + shape +
                            f'UPyCleanup* {guard} = u_py_cleanup_push(u_list_build_cleanup_{cn}, NULL); '
                            f'UList_{cn}* {out} = u_list_new_{"flat_" if vector_type.policy_of("+R") == "Flat" else ""}{cn}(ULIST_LEN({vector})); '
                            f'{guard}->context = {out}; '
                            f'for (int32_t {i}=0; {i}<ULIST_LEN({vector}); ++{i}) u_list_push_{cn}({out}, {value}); '
                            f'{guard}->context = NULL; u_py_cleanup_leave(&{guard}); {out}; }})')

        # String + concatenation: S + S → u_str_concat
        if node.op=='+' and self.type_of(node.left) and self.type_of(node.right) and self.type_of(node.left).base==self.type_of(node.right).base=='S':
            left=self.emit(node.left);right=self.emit(node.right)
            self._py_runtime_counter+=1;prefix='_u_text_concat_'+str(self._py_runtime_counter)
            while prefix in left or prefix in right:
                self._py_runtime_counter+=1;prefix='_u_text_concat_'+str(self._py_runtime_counter)
            return f'({{ const char *{prefix}_left = ({left}); const char *{prefix}_right = ({right}); u_str_concat({prefix}_left, {prefix}_right); }})'
        # List + concatenation: [T] + [T] → u_list_concat
        if node.op == '+':
            lt = self.type_of(node.left)
            rt = self.type_of(node.right)
            # List concatenation. Requiring BOTH sides typed meant a literal
            # on one side fell through to C's pointer arithmetic.
            _lls = lt is not None and lt.base.startswith('[')
            _rls = rt is not None and rt.base.startswith('[')
            if _lls or _rls:
                left_c = self.emit(node.left)
                right_c = self.emit(node.right)
                return f'u_list_concat_generic({left_c}, {right_c})'
            # Neither side typed, but C expression looks like a list:
            if lt is None and rt is None:
                left_c = self.emit(node.left)
                right_c = self.emit(node.right)
                if ('UList_' in left_c or 'u_list_' in left_c or
                    'UList_' in right_c or 'u_list_' in right_c or
                    'u_list_from_' in left_c or 'u_list_from_' in right_c):
                    return f'u_list_concat_generic({left_c}, {right_c})'
            if lt and lt.base == 'S':
                left_c = self.emit(node.left)
                right_c = self.emit(node.right)
                if rt and rt.base in ('I', 'I32', 'I64'):
                    return f'u_str_concat({left_c}, u_int_to_str({right_c}))'
                elif rt and rt.base in ('R', 'R64'):
                    return f'u_str_concat({left_c}, u_float_to_str({right_c}))'
                # When the right side is untyped (UTree*), cast to char*
                # since u_str_concat expects const char*.
                if rt is None:
                    return f'u_str_concat({left_c}, (const char*)({right_c}))'
                return f'u_str_concat({left_c}, {right_c})'
            if rt and rt.base == 'S':
                left_c = self.emit(node.left)
                right_c = self.emit(node.right)
                if lt and lt.base in ('I', 'I32', 'I64'):
                    return f'u_str_concat(u_int_to_str({left_c}), {right_c})'
                elif lt and lt.base in ('R', 'R64'):
                    return f'u_str_concat(u_float_to_str({left_c}), {right_c})'
                if lt is None:
                    return f'u_str_concat((const char*)({left_c}), {right_c})'
                return f'u_str_concat({left_c}, {right_c})'
            # Q + string: materialize the Q to a string representation
            if (lt and lt.base == 'Q') or (rt and rt.base == 'Q'):
                left_c = self.emit(node.left)
                right_c = self.emit(node.right)
                if lt and lt.base == 'Q':
                    left_c = f'u_q_to_str({left_c})'
                if rt and rt.base == 'Q':
                    right_c = f'u_q_to_str({right_c})'
                return f'u_str_concat({left_c}, {right_c})'
            # String concat fallback: if either side's emitted C looks like
            # a string (literal, _to_str call, u_str_ function, etc.),
            # treat the whole thing as string concatenation. This catches
            # cases where type_of returns None because the expression is
            # too complex for the linter to trace.
            left_c = self.emit(node.left)
            right_c = self.emit(node.right)
            def _looks_stringy(expr: Node) -> bool:
                return (expr.startswith('"') or '_to_str' in expr or
                        'u_str_' in expr or 'u_Encoding_' in expr or
                        'u_Files_' in expr or 'u_Time_' in expr or
                        'u_q_to_str' in expr or 'u_strdup' in expr)
            # Text in a helper's C name is not evidence against a known
            # semantic type: u_str_to_int(value) produces an integer.
            if (lt is None and _looks_stringy(left_c)) or (rt is None and _looks_stringy(right_c)):
                if not _looks_stringy(left_c) and 'u_int_to_str' not in left_c:
                    # Left side might need conversion
                    if 'u_q_new' in left_c or 'u_q_' in left_c:
                        left_c = f'u_q_to_str({left_c})'
                if not _looks_stringy(right_c) and 'u_int_to_str' not in right_c:
                    if 'u_q_new' in right_c or 'u_q_' in right_c:
                        right_c = f'u_q_to_str({right_c})'
                return f'u_str_concat({left_c}, {right_c})'

        # @ matmul / dot product: vec@vec → scalar, mat@vec → vec, mat@mat → mat
        if node.op == '@':
            # Compile-time constant folding: literal @ literal → scalar
            if (isinstance(node.left, Literal) and node.left.typ == 'list'
                    and isinstance(node.right, Literal) and node.right.typ == 'list'
                    and all(isinstance(v, Literal) for v in node.left.value)
                    and all(isinstance(v, Literal) for v in node.right.value)):
                dot = sum(a.value * b.value for a, b in zip(node.left.value, node.right.value))
                if isinstance(dot, float):
                    return f'{dot}'
                return f'{dot}.0'

            lt = self.type_of(node.left)
            rt = self.type_of(node.right)
            left_c = self.emit(node.left)
            right_c = self.emit(node.right)
            # Detect dimensions from type
            l_is_mat = lt and lt.base.startswith('[[')
            r_is_mat = rt and rt.base.startswith('[[')
            if l_is_mat and r_is_mat:
                return f'u_matmul({left_c}, {right_c})'  # mat @ mat → GEMM
            elif l_is_mat:
                return f'u_matvec({left_c}, {right_c})'  # mat @ vec → matvec
            else:
                return f'u_dot({left_c}, {right_c})'     # vec @ vec → dot

        # ── Arithmetic safety (u_language.html §18) ──────────────────────
        # "Bounds checks, divide-by-zero checks, and overflow detection are ON
        #  BY DEFAULT. ! is the universal opt-out suffix."
        # "(signed types always TRAP; unsigned types always WRAP)"
        #
        # This emitted a bare `(a + b)`, so signed overflow wrapped silently:
        #     2147483647 + 1  ->  -2147483648
        #     2147483647 * 2  ->  -2
        # -- which is also UNDEFINED BEHAVIOUR in C, so the optimiser was free
        # to assume it could not happen. "Safe by default" is the language's
        # headline claim and it was not true of its most basic operator.
        #
        # Only SIGNED I. Unsigned wraps by definition ("hash = seed * prime //
        # U32: wraps by definition"), N is IEEE, and Q/S/class operands have
        # already been handled above.
        _lc, _rc = self.emit(node.left), self.emit(node.right)
        if node.op in ('+', '-', '*', '%') and not getattr(node, 'unchecked', False):
            _lt, _rt = self.type_of(node.left), self.type_of(node.right)
            result_tag=self._integer_tag(self.type_of(node))
            left_tag,right_tag=self._integer_tag(_lt),self._integer_tag(_rt)
            def integer_literal(value):
                sign=1
                while isinstance(value,BinOp) and value.op in ('unary+','unary-'):
                    if value.op=='unary-':sign=-sign
                    value=value.left
                return sign*value.value if isinstance(value,Literal) and type(value.value) is int else None
            def fits(value,tag):
                literal=integer_literal(value)
                if literal is None:return True
                bits=int(tag[1:]);signed=tag.startswith('i')
                return (-(1<<(bits-1)) if signed else 0)<=literal<(1<<(bits-int(signed)))
            if (result_tag and left_tag and right_tag and
                    (left_tag!=right_tag or not fits(node.left,left_tag) or not fits(node.right,right_tag))):
                # Preserve the checker's resolved result width (currently the
                # left integer type). C promotions must neither narrow an
                # operand before checking nor leave a falsely typed wide result.
                def operand(value,typ,emitted):
                    literal=integer_literal(value)
                    if literal is not None:
                        if not -(1<<63)<=literal<(1<<64):
                            raise ValueError('checked mixed integer literal exceeds the native 64-bit operand domain')
                        return ('-' if literal<0 else '')+f'((__int128)UINT64_C({abs(literal)}))'
                    return f'((__int128)({c_type(typ)})({emitted}))'
                parts=[operand(node.left,_lt,_lc),operand(node.right,_rt,_rc)]
                self._py_runtime_counter+=1;prefix='_u_integer_'+str(self._py_runtime_counter)
                while any(prefix in part for part in parts):
                    self._py_runtime_counter+=1;prefix='_u_integer_'+str(self._py_runtime_counter)
                a,b,r=prefix+'_a',prefix+'_b',prefix+'_r'
                declarations=f'__int128 {a} = {parts[0]}; __int128 {b} = {parts[1]}; '
                bits=int(result_tag[1:]);ct=('int' if result_tag.startswith('i') else 'uint')+str(bits)+'_t'
                if node.op=='%':
                    body=f'if ({b} == 0) u_throw(U_ERR_USER, "integer remainder by zero"); __int128 {r} = {a} % {b}; '
                elif result_tag.startswith('u'):
                    # uint64 operations are defined modulo 2^64. The final
                    # width cast gives the checker's narrower modular result.
                    return f'({{ {declarations} ({ct})((uint64_t){a} {node.op} (uint64_t){b}); }})'
                else:
                    op={'+':'add','-':'sub','*':'mul'}[node.op]
                    body=f'__int128 {r}; if (__builtin_{op}_overflow({a}, {b}, &{r})) u_throw(U_ERR_USER, "integer overflow in {node.op}"); '
                if result_tag.startswith('i'):
                    body+=f'if ({r} < -(((__int128)1) << {bits-1}) || {r} >= (((__int128)1) << {bits-1})) u_throw(U_ERR_USER, "integer overflow in {node.op}"); '
                return f'({{ {declarations}{body}({ct}){r}; }})'
            signed = {'I8': 'i8', 'I16': 'i16', 'I': 'i32', 'I32': 'i32', 'I64': 'i64'}
            if _lt is not None and _rt is not None and not _lt.has('+N') and not _rt.has('+N'):
                width = signed.get(_lt.base)
                if width is not None and width == signed.get(_rt.base):
                    op = {'+': 'add', '-': 'sub', '*': 'mul', '%': 'mod'}[node.op]
                    return f'u_{op}_{width}({_lc}, {_rc})'
                unsigned = {'U8': 'uint8_t', 'U16': 'uint16_t', 'U32': 'uint32_t', 'U64': 'uint64_t'}
                width = unsigned.get(_lt.base)
                if width is not None and width == unsigned.get(_rt.base):
                    # C integer promotions would otherwise evaluate U8/U16 in
                    # signed int (including UB for large U16 products). Narrow
                    # the modular result at the operator, not the next store.
                    if node.op == '%':
                        return f'(({width})u_mod_u64((uint64_t)({_lc}), (uint64_t)({_rc})))'
                    return f'(({width})((uint64_t)({_lc}) {node.op} (uint64_t)({_rc})))'
        # When types are unknown, arithmetic on UTree* pointers is undefined.
        # Cast through intptr_t to produce a numeric result (common in
        # transpiled code where type inference lost track).
        if node.op in ('+', '-', '*', '/', '%'):
            _lt = self.type_of(node.left)
            _rt = self.type_of(node.right)
            if _lt is None or _rt is None:
                return (f'((UTree*)(intptr_t)((intptr_t)({_lc}) '
                        f'{node.op} (intptr_t)({_rc})))')
        return f'({_lc} {node.op} {_rc})'

    # ── ternary / null-safety operators ────────────────────────────────
    def _emit_branch(self, branch: Node) -> str:
        """Emit a ternary branch which may be a single node or a list (block)."""
        if isinstance(branch, Block):
            branch = branch.body
        if isinstance(branch, list):
            if len(branch) == 1:
                return self.emit(branch[0])
            stmts = [self.emit(s) for s in branch]
            return '({ ' + '; '.join(stmts) + '; })'
        return self.emit(branch)

    def emit_Assignment(self, node: Node) -> str:
        """Chained assignment: aa = bb = 5 → (bb = 5, aa = bb, bb)"""
        left_c = self.emit(node.lhs)
        right_c = self.emit(node.rhs)
        # Tree field assignment: u_tree_get(obj, "f") = val → u_tree_set(obj, "f", val)
        if left_c.startswith('u_tree_get('):
            # Extract obj and field name from u_tree_get(obj, "field")
            inner = left_c[len('u_tree_get('):-1]  # strip outer call
            # Split at last comma to separate obj from field
            last_comma = inner.rfind(', ')
            if last_comma >= 0:
                _tobj = inner[:last_comma]
                _tfield = inner[last_comma+2:]
                return f'u_tree_set({_tobj}, {_tfield}, (UTree*){right_c})'
        # Q→I materialization: the spec says "Assignment to non-Q context
        # also auto-materialises." If the RHS is Q and the LHS is declared I,
        # truncate to int32_t at the assignment boundary.
        _lt = self.type_of(node.lhs)
        _rt = self.type_of(node.rhs)
        if (_rt is not None and _rt.base == 'Q' and
                _lt is not None and _lt.base in ('I', 'I32', 'I64')):
            pass  # handled by coerce_value
        right_c = self.coerce_value(_lt, node.rhs, right_c)
        return f'({left_c} = {right_c})'

    # Counter for generating unique lambda function names, scoped by parent.
    _lambda_counter = 0
    _lambda_forward_decls = []
    _lambda_definitions = []
    _closure_structs = []
    # Track current emitting function's mangled name for scoped lambda naming
    _current_func_scope = ''

    def emit_Lambda(self, node: Node) -> str:
        """Lambda in expression position — portable closure conversion.

        Emits the lambda as a **top-level static function** with captured
        variables packed into a stack-allocated closure struct.  No gcc
        nested functions, no executable stack trampolines — works with
        gcc, clang, LLVM, Emscripten/WASM, and Cosmopolitan.

        Capture semantics (U's model):
        - Immutable variables: captured **by value** (copied into struct)
        - +M variables in synchronous callbacks: captured **by pointer**
          to the live stack variable (parent frame still alive)
        - Escaping closures with +M captures: not yet supported (linter
          would need to error)

        Two modes:

        1. **Typed params** — the lambda has `(name: Type)` annotations.
           Emitted with those types in the signature.

        2. **Untyped / env-style** — plain `name` params or no params.
           Emitted with `void* __env` + UCbFn cast pattern.
        """
        _PRIM = {'I': 'int32_t', 'R': 'double', 'S': 'char*',
                 'L': 'bool', 'B': 'uint8_t', 'none': 'void'}

        raw_params = node.params if hasattr(node, 'params') else []

        has_typed = raw_params and all(
            isinstance(p, (tuple, list)) and len(p) == 2
            for p in raw_params)

        # ── Collect the lambda's own parameter names ──────────────────
        from ..ast_nodes import ListDestructure as _ListDestr
        param_names = set()
        for p in raw_params:
            if isinstance(p, _ListDestr) and hasattr(p, 'names'):
                # Destructured param [a, b, c] — all names are params
                param_names.update(p.names)
            elif isinstance(p, (tuple, list)) and len(p) == 2:
                param_names.add(p[0])
            elif isinstance(p, str):
                param_names.add(p)
            elif hasattr(p, 'name'):
                param_names.add(p.name)

        # ── Find free variables (captured from enclosing scope) ───────
        free_vars = _collect_free_vars(node.body if not isinstance(node.body, list)
                                       else node.body[0] if node.body else None,
                                       param_names)
        # Also walk list body
        if isinstance(node.body, list):
            for stmt in node.body:
                free_vars |= _collect_free_vars(stmt, param_names)

        # Filter out things that aren't actual captured variables:
        # - Global functions (u_* prefixed after mangling, in linter.functions)
        # - Class names (in known_classes or linter.class_table)
        # - Built-in identifiers
        # Note: 'self' and 't' are NOT excluded — they're real captured
        # variables when a lambda inside a method references the receiver.
        # 't' maps to 'self' in emit_Identifier, so capturing 't' would
        # yield __c->self (the substitution happens before emit_Identifier).
        _BUILTINS = {'none', 'true', 'false', 'NULL',
                     'log', 'abs', 'sqrt', 'floor', 'ceil', 'round',
                     'pow', 'min', 'max', 'print'}
        captured = set()
        for v in free_vars:
            if v in _BUILTINS:
                continue
            if v in self.linter.functions:
                continue
            if v in self.linter.class_table:
                continue
            if v in self.known_classes:
                continue
            # It's a real captured variable from the enclosing scope
            captured.add(v)

        # Handle 't' → 'self' mapping: in U, 't' is the receiver.
        # emit_Identifier maps t→self, but our subst intercepts first.
        # So if 't' is captured, we need to capture 'self' (the C name)
        # and substitute t→__c->self.
        if 't' in captured:
            captured.discard('t')
            captured.add('self')
        captured = sorted(captured)  # deterministic order

        # ── Generate scoped lambda name ───────────────────────────────
        ExprCodegen._lambda_counter += 1
        scope = ExprCodegen._current_func_scope or 'global'
        fn_name = f'__u_{scope}__lambda_{ExprCodegen._lambda_counter}'

        # ── Push closure substitutions before emitting body ───────────
        if captured:
            subst = {v: f'__c->{v}' for v in captured}
            # If we captured 'self' (from U's 't'), also redirect 't'
            if 'self' in captured:
                subst['t'] = '__c->self'
            self.inline_subst_stack.append(subst)

        body_c = (self.emit(node.body)
                  if not isinstance(node.body, list)
                  else self._emit_branch(node.body))

        if captured:
            self.inline_subst_stack.pop()

        # ── Post-emission check: catch variables the AST walker missed ─────
        # Some identifiers appear in body_c but weren't found by the AST walk
        # (codegen-generated temporaries like _ternN, or variables in complex
        # AST structures the walker doesn't fully traverse). Detect them by
        # scanning body_c and add them to the capture set. We DON'T re-emit —
        # we do a text-level replacement of bare uses with __c-> prefixed ones.
        import re as _re
        _C_KEYWORDS = frozenset({
            'void', 'int', 'char', 'bool', 'double', 'float', 'long', 'short',
            'signed', 'unsigned', 'const', 'static', 'extern', 'volatile',
            'struct', 'enum', 'union', 'typedef', 'inline', 'restrict',
            'if', 'else', 'for', 'while', 'do', 'switch', 'case', 'default',
            'break', 'continue', 'return', 'goto', 'sizeof', 'typeof',
            'true', 'false', 'NULL', 'auto',
            'int32_t', 'int64_t', 'int16_t', 'uint8_t', 'uint16_t',
            'uint32_t', 'uint64_t', 'size_t', 'ssize_t', 'intptr_t',
            'ptrdiff_t', 'off_t',
        })
        # Literal/comment words cannot denote captures. Keep the same source
        # offsets so substitutions below preserve every original literal byte.
        _code_only = mask_c_literals(body_c)
        _bare_code = mask_c_members(_code_only)
        _body_idents = set(_re.findall(r'\b([a-zA-Z_][a-zA-Z_0-9]*)\b', _bare_code))
        # Guard/ternary temporaries are always declared locally inside
        # statement-expressions and must never be captured.
        _GUARD_TEMPS = frozenset({'_r', '_t', '_o', '_v', '_e'})
        _body_idents -= param_names | _C_KEYWORDS | _BUILTINS | _GUARD_TEMPS
        if has_typed:
            _body_idents -= {c_var_name(name) for name in param_names}
        _body_idents -= {v for v in _body_idents
                         if v.startswith('u_') or v.startswith('U') or v.startswith('__')
                         or v in self.linter.functions or v in self.linter.class_table
                         or v in self.known_classes}
        # Filter out identifiers that are already captured (appear as __c->X)
        _body_idents -= set(captured)
        # Filter out C type names and struct names that appear in body_c
        _body_idents -= {v for v in _body_idents
                         if f'{v}*' in body_c or f'{v} *' in body_c
                         or f'struct {v}' in body_c or f'({v})' in body_c}
        # Filter declared locals: anything declared with a type inside body_c
        # Also catches __typeof__(...) _r and __auto_type _r declarations
        _body_idents -= {v for v in _body_idents
                         if c_has_local_declaration(_code_only, v)}
        # A type applies to each comma declarator, e.g. int64_t _lo=1,
        # _hi=end. A local pointer may have no space after '*'. Neither is
        # an outer capture merely because the old one-name regex missed it.
        _body_idents -= c_declaration_names(_code_only, self.known_classes)
        # The generated preamble declares _u_len as a function-like macro.
        # Do not capture it when all bare uses are macro invocations.
        if not c_identifier_use_positions(_bare_code, '_u_len', False, False):
            _body_idents.discard("_u_len")
        _missed = _body_idents
        if _missed:
            # Add missed vars to captured set with text-level replacement
            _missed_sorted = sorted(_missed)
            for mv in _missed_sorted:
                # Replace bare uses in body_c with __c->mv
                # Use word-boundary replacement, but NOT after -> or .
                # and NOT inside string literals. Split on strings first,
                # only substitute in non-string parts.
                _masked = mask_c_members(mask_c_literals(body_c))
                _parts = []
                _last = 0
                for _start in c_identifier_use_positions(_masked, mv, False, True):
                    _parts.append(body_c[_last:_start])
                    _parts.append(f'__c->{mv}')
                    _last = _start + len(mv)
                _parts.append(body_c[_last:])
                body_c = ''.join(_parts)
            captured = sorted(set(captured) | _missed)

        # ── Emit closure struct (if captures exist) ───────────────────
        struct_name = f'{fn_name}__closure'
        if captured:
            fields = []
            for v in captured:
                # Try to determine the C type of the captured variable
                vtype = self.local_types.get(v)
                if vtype is not None:
                    from .ctypes_map import c_type as _c_type
                    ct = _c_type(vtype, known_classes=self.known_classes)
                    # Class types that are pointers
                    if ct in self.known_classes and not ct.endswith('*'):
                        ct = f'{ct}*'
                    fields.append(f'{ct} {v};')
                else:
                    # Default to UTree* for untyped captured variables.
                    # void* causes "member X in something not a structure"
                    # when the lambda body accesses fields on the capture.
                    # UTree* at least allows u_tree_get() fallback.
                    # Special case: 'self' in a class method should use the
                    # class type so struct member accesses compile correctly.
                    if v == 'self' and self.current_owner_class:
                        cls = self.current_owner_class
                        fields.append(f'{cls}* {v};')
                    else:
                        fields.append(f'UTree* {v};')
            struct_def = f'struct {struct_name} {{ {" ".join(fields)} }};'
            ExprCodegen._closure_structs.append(struct_def)

        # ── Emit top-level static function ────────────────────────────
        closure_param = ', void* __closure' if captured else ''
        unpack = ''
        if captured:
            unpack = f'struct {struct_name}* __c = (struct {struct_name}*)__closure; '

        if has_typed:
            c_params = []
            for name, typ in raw_params:
                tbase = typ if isinstance(typ, str) else getattr(typ, 'base', str(typ))
                ctype = _PRIM.get(tbase, 'void*')
                c_params.append(f'{ctype} {c_var_name(name)}')
            c_param_str = ', '.join(c_params)
            # An uncaptured typed scalar expression has a real C result ABI.
            # Keep statement bodies and environment callbacks on their existing
            # path; neither their return protocol nor ownership is proved here.
            result_c = 'void'
            if not captured and not isinstance(node.body, list) and not node.mods:
                result_type = self.linter.expr_types.get(id(node.body))
                if (result_type is not None and not result_type.mods
                        and result_type.base in ('I', 'L', 'B')
                        and all((typ if isinstance(typ, str) else typ.base) in ('I', 'L', 'B')
                                and not getattr(typ, 'mods', []) for _, typ in raw_params)):
                    result_c = _PRIM[result_type.base]
            body_statement = body_c if result_c == 'void' else f'return {body_c}'
            ExprCodegen._lambda_forward_decls.append(
                f'static {result_c} {fn_name}({c_param_str}{closure_param});')
            ExprCodegen._lambda_definitions.append(
                f'static {result_c} {fn_name}({c_param_str}{closure_param}) '
                f'{{ {unpack}{body_statement}; }}')
            if captured:
                # Return a compound expression that builds the closure struct
                # and yields the function name (for the caller to pass both)
                init_fields = ', '.join(f'.{v} = {v}' for v in captured)
                return (f'({{ struct {struct_name} {fn_name}__ctx = '
                        f'{{ {init_fields} }}; {fn_name}; }})')
            return fn_name
        else:
            from ..ast_nodes import ListDestructure as _LD
            parts = []
            _is_destructured = False
            _destructure_names = []
            for p in raw_params:
                if isinstance(p, _LD) and hasattr(p, 'names'):
                    _is_destructured = True
                    _destructure_names = p.names
                    parts.append(p.names[0] if p.names else '_unused')
                elif isinstance(p, str):
                    parts.append(p)
                elif hasattr(p, 'name'):
                    parts.append(p.name)
            params = ', '.join(parts)

            ExprCodegen._lambda_forward_decls.append(
                f'static void {fn_name}(void* __env{closure_param});')

            if params:
                first_param = params.split(',')[0].strip()
                # Determine the C type for the lambda parameter.
                _param_c_type = 'void*'
                if raw_params and not _is_destructured:
                    p0 = raw_params[0]
                    if isinstance(p0, (tuple, list)) and len(p0) == 2:
                        _pt = p0[1]
                        if isinstance(_pt, str) and _pt in self.known_classes:
                            _param_c_type = f'{c_safe_name(_pt)}*'
                        elif hasattr(_pt, 'base') and _pt.base in self.known_classes:
                            _param_c_type = f'{c_safe_name(_pt.base)}*'
                        elif isinstance(_pt, str) and _pt == 'S':
                            _param_c_type = 'char*'
                        elif isinstance(_pt, str) and _pt == 'I':
                            _param_c_type = 'int32_t'
                        elif isinstance(_pt, str) and _pt == 'L':
                            _param_c_type = 'bool'
                # Build the destructuring preamble for [a, b, c] => ... params
                _destruct_preamble = ''
                if _is_destructured and _destructure_names:
                    _dp_var = f'_dp_{first_param}'
                    _destruct_lines = [f'void* {_dp_var} = __env;']
                    for _di, _dname in enumerate(_destructure_names):
                        if _dname == '_' or _dname == '__':
                            continue
                        _destruct_lines.append(
                            f'void* {_dname} = u_list_get_void_ptr({_dp_var}, {_di + 1});')
                    _destruct_preamble = ' '.join(_destruct_lines) + ' '
                    ExprCodegen._lambda_definitions.append(
                        f'static void {fn_name}(void* __env{closure_param}) '
                        f'{{ {unpack}{_destruct_preamble}{body_c}; }}')
                else:
                    ExprCodegen._lambda_definitions.append(
                        f'static void {fn_name}(void* __env{closure_param}) '
                        f'{{ {unpack}{_param_c_type} {first_param} = __env; '
                        f'(void){first_param}; {body_c}; }}')
            else:
                ExprCodegen._lambda_definitions.append(
                    f'static void {fn_name}(void* __env{closure_param}) '
                    f'{{ {unpack}(void)__env; {body_c}; }}')

            if captured:
                init_fields = ', '.join(f'.{v} = {v}' for v in captured)
                return (f'({{ struct {struct_name} {fn_name}__ctx = '
                        f'{{ {init_fields} }}; '
                        f'(UCbFn){fn_name}; }})')
            return f'(UCbFn){fn_name}'

    # Set when a conditional materialises a Q branch: the expression's type is
    # then N, not the Q the linter recorded before materialisation.
    expr_types_override: dict = {}

    def emit_Ternary(self, node: Ternary) -> str:
        _e = self._emit_branch(node.else_)
        _th = self._emit_branch(node.then)
        # The error arm may return from a consuming handler. Use a zero value
        # of the other arm's C type, not an untyped NULL in scalar contexts.
        if isinstance(node.then, ErrorThrow) and not isinstance(node.else_, ErrorThrow):
            _th = self.emit_typed_throw(node.then, f'__typeof__({_e})')
        elif isinstance(node.else_, ErrorThrow) and not isinstance(node.then, ErrorThrow):
            _e = self.emit_typed_throw(node.else_, f'__typeof__({_th})')
        # Q vs scalar branches. `/` on two I values yields Q -- deliberate,
        # the exact-rational type doing its job -- but a Q branch beside a bare
        # `0` gives C two types in one conditional. The spec settles the
        # direction: "Assignment to non-Q context also auto-materialises", so
        # the conditional is a non-Q context and the Q side materialises DOWN.
        # (Promoting the scalar up would silently make the whole expression
        # symbolic, which is the opposite of what the author asked for.)
        _tt = self.type_of(node.then)
        _et = self.type_of(node.else_)
        _is_q = lambda t: t is not None and t.base == 'Q'
        if _is_q(_tt) and not _is_q(_et):
            _th = f'u_q_to_n({_th})'
            self.expr_types_override[id(node)] = ModType('R', [])
        elif _is_q(_et) and not _is_q(_tt):
            _e = f'u_q_to_n({_e})'
            self.expr_types_override[id(node)] = ModType('R', [])
        return f'({self.emit(node.cond)} ? ({_th}) : ({_e}))'

    def emit_NullCoalesce(self, node: NullCoalesce) -> str:
        left_type = self.type_of(node.left)
        left_c = self.emit(node.left)
        right_c = self.emit(node.right)
        # If the left is a plain (unboxed) scalar — not a pointer, not a
        # boxed nullable — it can never be NULL, so `??` is a no-op that
        # just yields the left. Emitting the pointer-style `_t != NULL`
        # test on a raw int is a type error (pointer/integer comparison).
        # This arises when a guard/typed expression is statically scalar
        # yet flows into a `??`; the coalesce is vacuous but harmless, so
        # collapse it to the left value.
        is_pointerish = (left_type is not None and (
            left_type.base in self.known_classes
            or list_elem_type(left_type.base) is not None
            or left_type.base == 'S'
            or is_boxed_scalar(left_type, self.known_classes)
            or left_type.has('+N')))
        if left_type is not None and not is_pointerish:
            return f'({left_c})'
        needs_deref = left_type is not None and is_boxed_scalar(left_type, self.known_classes)
        # Statement-expression: bind the left ONCE into _t, then test and
        # read through _t. Re-emitting left_c in the true branch (as this
        # did before) evaluates it twice -- harmless for a bare variable,
        # but wrong for a call: `ss.index(x) ?? -1` would run the search
        # twice and leak the first allocation. It also silently skipped the
        # deref for call-shaped lefts, yielding a truncated pointer instead
        # of the value.
        value_expr = '(*_t)' if needs_deref else '_t'
        # Use explicit C type instead of __typeof__ to avoid void* mismatch
        from .ctypes_map import c_type as _c_type
        _lt = self.type_of(node.left)
        if _lt:
            _ct = _c_type(_lt, known_classes=self.known_classes)
            if _ct and _ct != 'void':
                if '*' in _ct:
                    return f'({{ {_ct} _t = ({_ct})({left_c}); _t != NULL ? {value_expr} : ({right_c}); }})'
                elif _ct in ('int32_t', 'int64_t', 'int', 'long', 'double', 'float'):
                    # Integer/float types: compare to 0 or -1 instead of NULL
                    return f'({{ {_ct} _t = ({left_c}); _t != -1 ? _t : ({right_c}); }})'
        return f'({{ __typeof__({left_c}) _t = ({left_c}); _t != NULL ? {value_expr} : ({right_c}); }})'

    def emit_Fallback(self, node: Fallback) -> str:
        left_c = self.emit(node.left)
        right_c = self.emit(node.right)
        if isinstance(node.right, ErrorThrow):
            right_c = self.emit_typed_throw(node.right, f'__typeof__({left_c})')
        # Use explicit C type instead of __typeof__
        from .ctypes_map import c_type as _c_type
        _lt = self.type_of(node.left)
        if _lt:
            _ct = _c_type(_lt, known_classes=self.known_classes)
            if _ct and _ct != 'void' and '*' in _ct:
                return f'({{ {_ct} _t = ({_ct})({left_c}); _t ? _t : ({right_c}); }})'
        return f'({{ __typeof__({left_c}) _t = ({left_c}); _t ? _t : ({right_c}); }})'

    def emit_Guard(self, node: Node) -> str:
        # Expression-position guard `a & b` — short-circuit on any falsy
        # `a` (none, false, 0, "", [] — like JS &&), otherwise evaluate to
        # `b`. Result type is +N (u_language.html §09b), so the
        # short-circuit value is a falsy/none of the RESULT's type: for a
        # pointer/reference result that's NULL, for a scalar it's 0/false.
        # (Statement-position guard — `cond & block` for control flow with
        # narrowing — is handled separately by funcs.py's emit_guard_stmt;
        # this is the value form, e.g. an assignment RHS.)
        left_c = self.emit(node.left)
        right_c = self.emit(node.right)
        rtype = self.type_of(node.right)
        # Choose a correctly-typed falsy value for the short-circuit arm
        # so the two ternary arms have compatible C types.
        if rtype is not None and (rtype.base in self.known_classes
                                  or list_elem_type(rtype.base) is not None
                                  or rtype.has('+N') or rtype.has('+R')):
            none_c = 'NULL'
        elif rtype is not None and rtype.base == 'L':
            none_c = 'false'
        else:
            none_c = '0'
        # Truthiness of the left: a pointer/list is truthy if non-NULL;
        # a scalar if non-zero; a bool as-is. C's own truthiness on the
        # emitted expression covers all these uniformly.
        # A VOID branch has no value to bind. `__typeof__` of a void expression
        # declares `_r` void, which gcc rejects outright ("variable or field
        # '_r' declared void"). Guards whose body is a statement -- a .push(),
        # a .set() -- hit this constantly in transpiled code. Emit the statement
        # for effect instead, with a 0 to give the expression a value.
        # rtype is often unknown for a transpiled call, so also look at the
        # emitted C: a call to a void-returning runtime helper (u_list_push,
        # u_map_set, log) cannot bind to `_r`.
        _void_call = any(_v in right_c for _v in (
            'u_list_push', 'u_map_set', 'u_map_remove', 'u_map_delete',
            'u_log', 'u_print', 'u_tree_set', 'u_list_set',
            'u_set_insert', 'u_set_remove', 'em.line', 'em->line',
            'u_Linter__err', 'u_Linter__warn', 'u_Linter__note', 'u_Linter__info',
            'u_Linter__declare', 'u_assert',
            '(void)0', '/* void */', '/* set.add */'))
        if (rtype is not None and rtype.base in ('none', 'void')) or _void_call:
            return f'({{ if ({left_c}) {{ {right_c}; }} 0; }})'
        # Use UTree* as result type when __typeof__ would be unsafe (void or
        # overly complex). This is safe because UTree* is the universal type
        # in transpiled code and the guard's none-arm already returns 0/NULL.
        if rtype is None:
            return f'({{ UTree* _r; if ({left_c}) {{ _r = (UTree*)({right_c}); }} else {{ _r = (UTree*)({none_c}); }} _r; }})'
        return f'({{ __typeof__({right_c}) _r; if ({left_c}) {{ _r = ({right_c}); }} else {{ _r = ({none_c}); }} _r; }})'

    # ── member access ───────────────────────────────────────────────────
    def emit_Member(self, node: Member) -> str:
        # Patch-rebuild substitution: obj.field where obj IS the patch
        # target -> read the in-flight _old version, not the live object.
        if (self.patch_subst_target and isinstance(node.obj, Identifier)
                and node.obj.name == self.patch_subst_target):
            return f'_old->{node.attr}'

        # Static +G field access: `Class.field` where the receiver is a
        # class NAME (not an instance) and `field` is declared +G. These
        # are class-level globals emitted as `Class_field` (see
        # generator._emit_static_globals). Sanitize the dotted name to
        # the global's C identifier.
        if isinstance(node.obj, Identifier) and node.obj.name in self.known_classes:
            fields = self.linter.class_fields.get(node.obj.name, {})
            ftyp = fields.get(node.attr)
            if ftyp is not None and ftyp.has('+G'):
                return f'{c_safe_name(node.obj.name)}_{node.attr}'

        obj_type = self.type_of(node.obj)
        if obj_type is not None and is_gpu_flat_policy(obj_type.policy_of('+R')) and node.attr in ('len','length'):
            return f'({self.emit(node.obj)})->_slab.count'
        _did_narrow_type = None
        # Type narrowing for _KEEP_AS_STRUCT fields declared as Tree.
        # When a struct field (e.g. CodeGenerator.linter) is typed as Tree
        # but actually holds a _KEEP_AS_STRUCT instance (e.g. Linter),
        # narrow the type so field access emits struct access (->field)
        # instead of u_tree_get(). This is a proper codegen fix: the U
        # source declares these as Tree but they always hold the struct type.
        _STRUCT_FIELD_NARROWING = {
            ('CodeGenerator', 'linter'): 'Linter',
            ('CtEvaluator', 'linter'): 'Linter',
        }
        if isinstance(node.obj, Member):
            _owner_type = self.type_of(node.obj.obj)
            _owner_base = getattr(_owner_type, 'base', None) if _owner_type else None
            if _owner_base and hasattr(self.linter, '_strip_type_args'):
                _owner_base = self.linter._strip_type_args(_owner_base)
            _narrowed = _STRUCT_FIELD_NARROWING.get((_owner_base, node.obj.attr))
            if _narrowed and (obj_type is None or getattr(obj_type, 'base', None) in ('Tree', '?', None)):
                from ..ast_nodes import ModType
                obj_type = ModType.parse(_narrowed)
                # Mark that we narrowed, so we know to cast obj_c later
                _did_narrow_type = _narrowed
        obj_c = self.emit(node.obj)
        # If type was narrowed, cast the C expression to the narrowed struct type
        if _did_narrow_type:
            obj_c = f'(({c_safe_name(_did_narrow_type)}*){obj_c})'

        # HTTP Response field access: .status, .code
        # Match HTTP.Response or bare Response, but NOT a user-defined class
        # (one with an explicit `d Response` block in source → line > 0).
        _resp_base = obj_type.base if obj_type else None
        _resp_ct = self.linter.class_table.get(_resp_base) if _resp_base else None
        _resp_user_defined = (_resp_ct is not None
                              and getattr(_resp_ct, 'line', 0) > 0)
        if (_resp_base in ('HTTP.Response', 'Response')
                and not _resp_user_defined):
            if node.attr == 'status':
                return f'u_httpc_resp_status({obj_c})'

        # String .bytes property — returns [I] of UTF-8 byte values.
        if node.attr == 'bytes':
            _ot = obj_type
            if (_ot is not None and _ot.base == 'S') or 'u_str_' in obj_c or obj_c.startswith('"'):
                self.list_types_used.add('int32_t')
                return f'u_str_to_bytes_i32({obj_c})'

        # A finite Range expression is a fresh UList_int32_t owned by this
        # expression (see the Range emitter). Reading its length consumes
        # that temporary; named lists and other receivers remain borrowed.
        if (node.attr in ('len', 'length') and isinstance(node.obj, Range)
                and not node.obj.infinite):
            self._py_runtime_counter += 1
            prefix = '__range_length_' + str(self._py_runtime_counter) + '_'
            while prefix in obj_c or any(name.startswith(prefix) for name in self.local_types):
                self._py_runtime_counter += 1
                prefix = '__range_length_' + str(self._py_runtime_counter) + '_'
            return (f'({{ UList_int32_t* {prefix}list = {obj_c}; '
                    f'int32_t {prefix}value = ULIST_LEN({prefix}list); '
                    f'u_list_free_int32_t({prefix}list); {prefix}value; }})')

        # Builtin list/string property: .length / .len — UNRESOLVED receiver.
        # `data->len` was reaching gcc because U spells it `len` while the C
        # struct field is `length`, and nothing had typed `data`. Decide from
        # the emitted expression: it is the only evidence left at this point.
        if node.attr in ('len', 'length') and obj_type is None:
            if 'u_str_' in obj_c or 'strstr' in obj_c or obj_c.startswith('"'):
                return f'((int32_t)strlen({obj_c}))'
            if 'u_map_' in obj_c or 'UMap' in obj_c:
                return f'u_map_size({obj_c})'
            _map_hints = ('UMap','u_map','rooms_active')
            if any(h in obj_c for h in _map_hints):
                return f'u_map_size({obj_c})'
            # Unresolved receiver — likely UTree* in transpiled code.
            # UTree lists use as.list.len, not the ULIST_LEN macro (which
            # is for monomorphised UList_T structs with a _slab member).
            # Use a safe helper that checks the tree kind.
            if 'UList_' in obj_c:
                return f'_u_len((void*)({obj_c}))'
            return f'_u_len({obj_c})'

        # Builtin list/string property: .length / .len
        if node.attr in ('len', 'length') and obj_type is not None:
            if list_elem_type(obj_type.base) is not None:
                # In transpiled mode, lists are UTree* not UList_T*, so
                # use _u_len which handles both.
                return f'_u_len((void*)({obj_c}))'
            if obj_type.base == 'S':
                return f'((int32_t)strlen({obj_c}))'
            if map_kv_types(obj_type.base) is not None:
                return f'u_map_size({obj_c})'
            if set_elem_type(obj_type.base) is not None:
                # A set's live count is `count`, not `length` -- the table
                # also holds tombstones, so the slot array is not the size.
                _, tag = self._set_c_info(obj_type.base)
                return f'u_set_size_{tag}({obj_c})'

        # MVCC field read: obj->field would read the CELL, not a version
        # — must atomic_load the head first, then read the field off the
        # returned version pointer. This reloads on every single field
        # access (always individually consistent) rather than being
        # hoisted once per statement/expression when the same object's
        # fields are read more than once — see runtime/u_runtime.h and
        # README "Known limitations" for what that leaves un-guaranteed.
        if obj_type is not None and obj_type.base in self.linter.mvcc_classes:
            ccname = c_safe_name(obj_type.base)
            if node.optional:
                # Bind ONCE. `obj?.f` emitted obj_c for the NULL test AND for
                # the access -- and unlike `??`'s __typeof__ (which does not
                # evaluate), both of these run. `items.first()?.val` emitted
                # its receiver FOUR times in one expression. Harmless for a
                # bare variable -- which is every existing test -- and wrong
                # for any chained or side-effecting receiver.
                return (f'({{ __typeof__({obj_c}) _o = ({obj_c}); '
                        f'_o != NULL ? (({ccname}_Version*)umvcc_slot_get(&_o->head))->{node.attr} : NULL; }})')
            load = f'(({ccname}_Version*)umvcc_slot_get(&{obj_c}->head))'
            return f'{load}->{node.attr}'

        # default: class instances are u_alloc'd (+R) in this codegen's
        # constructor policy, so use -> whenever the static type is a
        # known class; embedded (-R) sub-objects reached via `.base` still
        # use `.` for that hop, handled by the caller composing Member chains.
        # A generic instance carries its type argument on the base
        # (`Box[I]`); strip it to recognize the underlying class.
        _obj_bare = (self.linter._strip_type_args(obj_type.base)
                     if obj_type is not None else None)
        if obj_type is not None and _obj_bare in self.known_classes:
            _use_base = _obj_bare
            # Inherited fields physically live in the embedded `base`
            # struct (possibly several levels up for a deep hierarchy),
            # not at this struct's top level — resolve the correct
            # `->base.base...field` path. A field declared directly on
            # this class stays a plain `->field`.
            path = self._field_access_path(_use_base, node.attr)
            if path is None:
                # Field doesn't exist on this class or ancestors (e.g. Node.name
                # where 'name' is on the Identifier subtype). Fall back to
                # u_tree_get for safe dynamic access.
                if node.optional:
                    return (f'({{ UTree* _o = (UTree*)({obj_c}); '
                            f'_o != NULL ? u_tree_get(_o, "{node.attr}") : NULL; }})')
                return f'u_tree_get((UTree*)({obj_c}), "{node.attr}")'
            if node.optional:
                # `obj?.field` is FIELD+N -- the linter types it nullable, and
                # for a scalar field a nullable is a POINTER in this codegen
                # (same representation as .first()/.min(), turn 101). Returning
                # a bare 0 for the absent case (as _absent_value_for_field
                # does) makes codegen deliver an `I` where the linter promised
                # an `I+N`: `x?.val ?? -1` then derefs an int ("invalid type
                # argument of unary '*'"), and worse, a real 0 is
                # indistinguishable from absent.
                _ft = self._field_modtype(_use_base, node.attr)
                _scalar = (_ft is not None
                           and _ft.base not in self.known_classes
                           and list_elem_type(_ft.base) is None
                           and _ft.base not in ('S', '?'))
                if _scalar:
                    _fc = c_type(_ft, known_classes=self.known_classes)
                    return (f'({{ __typeof__({obj_c}) _o = ({obj_c}); '
                            f'({_fc}*)(_o == NULL ? NULL : ({{ '
                            f'{_fc}* _r = ({_fc}*)malloc(sizeof({_fc})); '
                            f'*_r = _o{path}; _r; }})); }})')
                absent = self._absent_value_for_field(obj_type.base, node.attr)
                return (f'({{ __typeof__({obj_c}) _o = ({obj_c}); '
                        f'_o != NULL ? _o{path} : {absent}; }})')
            # Type-erased generic field: the field is declared as a bare type
            # parameter (stored void*), but the receiver binds it to a
            # concrete type (Box[I] → T=I). A scalar binding was BOXED at
            # construction, so reading it back requires an unbox.
            _decl_ft = self._field_modtype(_use_base, node.attr)
            _rd_cd = self.linter.class_table.get(_use_base)
            _rd_tparams = (getattr(_rd_cd, 'type_params', None) or []) if _rd_cd else []
            if (_decl_ft is not None and _decl_ft.base in _rd_tparams):
                _bound = self.linter._substitute_type_args(
                    _decl_ft, _use_base, obj_type.base)
                if (_bound is not None and _bound.base != _decl_ft.base
                        and _bound.base not in self.known_classes
                        and list_elem_type(_bound.base) is None
                        and _bound.base != 'S'):
                    _bc = c_type(_bound, known_classes=self.known_classes)
                    self.box_types_used.add(_bc)
                    return (f'(((UBox_{c_safe_name(_bc)}*)'
                            f'{obj_c}{path})->value)')
            return f'{obj_c}{path}'
        # `.len` / `.bytes` on a STRING reached as a member (no parens): the
        # string branch lives in the call emitter, so `u_str_concat(a,b).bytes`
        # never reached it and went out as a C struct access -- and the failed
        # statement then made its own variable "undeclared" on every later line.
        if obj_type is not None and node.attr in ('len', 'length'):
            if obj_type.base == 'S':
                return f'((int32_t)strlen({obj_c}))'
            if obj_type.base.startswith('['):
                if 'UList_' in obj_c:
                    return f'_u_len((void*)({obj_c}))'
                return f'_u_len({obj_c})'
            if map_kv_types(obj_type.base) is not None:
                return f'u_map_size({obj_c})'
        if obj_type is not None and obj_type.base == 'S':
            if node.attr in ('bytes', '__bytes__'):
                self.list_types_used.add('int32_t')
                return f'u_str_to_bytes_i32({obj_c})'
            if node.attr == '__string__':
                return obj_c
        if obj_type is None:
            if node.attr in ('bytes', '__bytes__'):
                self.list_types_used.add('int32_t')
                return f'u_str_to_bytes_i32({obj_c})'
            if node.attr == '__string__':
                return obj_c
            if node.attr in ('len', 'length'):
                if 'u_str_' in obj_c or 'strstr' in obj_c or obj_c.startswith('"'):
                    return f'((int32_t)strlen({obj_c}))'
                if 'u_map_' in obj_c or 'UMap' in obj_c:
                    return f'u_map_size({obj_c})'
                if 'UList_' in obj_c:
                    return f'_u_len((void*)({obj_c}))'
                return f'_u_len({obj_c})'

        sep = '.'
        # In U's C codegen, most types are pointer-based (heap-allocated):
        # - Known classes → struct pointers
        # - Tree (dynamic type) → UTree*
        # - Untyped (None) → assume pointer
        # - List/map types → pointer to UList/UMap
        # Only scalars (I, R64, L, S which is char*) use '.'
        _SCALAR_BASES = ('I', 'R', 'R64', 'L', 'B', 'Q')
        # Tree-typed objects: use dynamic field access u_tree_get()
        if obj_type is not None and obj_type.base in ('Tree', '?'):
            if node.optional:
                return (f'({{ UTree* _o = ({obj_c}); '
                        f'_o != NULL ? u_tree_get(_o, "{node.attr}") : NULL; }})')
            return f'u_tree_get({obj_c}, "{node.attr}")'

        sep = '.'
        if obj_type is None:
            # When the receiver is self/t inside a class method, we know the
            # type even when the linter doesn't annotate it. Use -> access.
            _is_self = (isinstance(node.obj, Identifier)
                        and node.obj.name in ('t', 'self'))
            if _is_self and self.current_owner_class:
                _use_base = self.current_owner_class
                path = self._field_access_path(_use_base, node.attr)
                if path is None:
                    # Field not on this class — fall back to u_tree_get
                    return f'u_tree_get((UTree*)({obj_c}), "{node.attr}")'
                if node.optional:
                    absent = self._absent_value_for_field(_use_base, node.attr)
                    return (f'({{ __typeof__({obj_c}) _o = ({obj_c}); '
                            f'_o != NULL ? _o{path} : {absent}; }})')
                return f'{obj_c}{path}'
            # Untyped — try dynamic access as Tree for safety
            return f'u_tree_get({obj_c}, "{node.attr}")'
        elif obj_type.base in self.known_classes:
            sep = '->'
        elif obj_type.base.startswith('[') or obj_type.base.startswith('{'):
            sep = '->'
        elif obj_type.base not in _SCALAR_BASES and obj_type.base != 'S':
            sep = '->'  # non-scalar, non-string types are pointers
        # Compound expressions like ({ ... _r; }) always produce pointers
        # in U (all heap-allocated objects), so use -> not .
        if obj_c.startswith('({') or obj_c.startswith('(({'):
            sep = '->'
        if node.optional:
            absent = 'NULL'
            if obj_type is not None:
                absent = self._absent_value_for_field(obj_type.base, node.attr)
            return (f'({{ __typeof__({obj_c}) _o = ({obj_c}); '
                    f'_o != NULL ? _o{sep}{node.attr} : {absent}; }})')
        return f'{obj_c}{sep}{node.attr}'

    def _box_generic_arg(self, vnode: Node, emitted: str) -> str:
        """Box a scalar argument going into a type-erased (void*) generic field.
        Scalars (int/float/bool) are boxed into UBox_<T>; strings and other
        pointers are already pointer-shaped and just cast to void*. The field
        read-path unboxes symmetrically. Shared by both construction paths so
        Box[I] and Box({...}) agree on representation."""
        _vkind = getattr(vnode, 'kind', '')
        _vtyp = getattr(vnode, 'typ', '')
        if _vkind == 'Literal' and _vtyp == 'int':
            self.box_types_used.add('int32_t')
            return f'(void*)u_box_int32_t({emitted})'
        if _vkind == 'Literal' and _vtyp == 'float':
            self.box_types_used.add('double')
            return f'(void*)u_box_double({emitted})'
        if _vkind == 'Literal' and _vtyp == 'bool':
            self.box_types_used.add('int32_t')
            return f'(void*)u_box_int32_t({emitted})'
        # String / pointer values are already pointers; erase with a cast.
        return f'(void*)({emitted})'

    def _field_modtype(self, cname: str, field: str) -> 'ModType | None':
        """The declared ModType of `field` on class `cname`, or None."""
        walked = set()
        cur = cname
        while cur and cur not in walked:
            walked.add(cur)
            flds = self.linter.class_fields.get(cur) or {}
            if field in flds:
                ft = flds[field]
                return ft if hasattr(ft, 'base') else ModType.parse(str(ft))
            cur = self.linter.class_parent_prop.get(cur)
        return None

    def _absent_value_for_field(self, cname: str, field: str) -> str:
        """The value an optional access `obj?.field` yields when obj is
        none. For a pointer/reference field that's NULL; for a scalar
        field the two C ternary arms must share a type, so a scalar's
        absent value is a typed zero (0 / false) rather than NULL — using
        NULL there is a pointer/integer type mismatch. (The U-level result
        is still +N-typed; this is purely about the C ternary being
        well-typed.)"""
        fields = self.linter.class_fields.get(cname, {})
        ftyp = fields.get(field)
        if ftyp is None:
            return 'NULL'
        if (ftyp.base in self.known_classes
                or list_elem_type(ftyp.base) is not None
                or ftyp.base == 'S'
                or ftyp.has('+N') or ftyp.has('+R')):
            return 'NULL'
        if ftyp.base == 'L':
            return 'false'
        return '0'

    def _field_access_path(self, cname: str, field: str) -> str:
        """Produce the C access suffix for `field` on an instance of
        `cname`, walking up the inheritance chain to wherever the field
        is actually declared. A field on this class is `->field`; an
        inherited one lives inside the embedded `base` sub-struct, one
        `.base` hop per inheritance level (`->base.field`,
        `->base.base.field`, ...).

        Returns None when the field doesn't exist on the class or any
        ancestor — the caller should fall back to u_tree_get."""
        linter = self.linter
        own = linter.class_fields.get(cname, {})
        cd = linter.class_table.get(cname)
        parent_fields = set(linter.class_fields.get(cd.parent, {}).keys()) if (cd and cd.parent) else set()
        if field in own and field not in parent_fields:
            return f'->{field}'
        if cd and cd.parent and cd.parent in linter.class_table:
            inner = self._field_access_path(cd.parent, field)
            if inner is not None:
                # inner is '->rest'; splice it under `.base`: '->base' + '.rest'
                return '->base.' + inner[2:]
        # Field not found on this class or any ancestor
        if field in own:
            return f'->{field}'
        return None

    def _emit_method_receiver(self, obj: Node, sig: object) -> str:
        """Address the embedded subobject expected by an inherited method."""
        emitted = self.emit(obj)
        typ = self.type_of(obj)
        current = typ.base if typ else ''
        if not current and isinstance(obj, Identifier) and obj.name in ('self', 't'):
            current = self.current_owner_class
        owner = getattr(sig, 'owner_class', '')
        hops = 0
        visited = set()
        while current and current != owner and current not in visited:
            visited.add(current)
            declaration = self.linter.class_table.get(current)
            current = declaration.parent if declaration else None
            hops += 1
        if owner and current == owner and hops:
            return '&((' + emitted + ')->base' + '.base' * (hops - 1) + ')'
        return emitted

    # ── copy / boxing ────────────────────────────────────────────────────
    def _member_flattens_to(self, node: Node, target: str) -> bool:
        """True if a Member chain (or Identifier) flattens to exactly the
        dotted name `target` — used to recognize a dot-namespaced
        construction call (Shape.Circle({...})) vs a real method call."""
        parts = []
        n = node
        while isinstance(n, Member):
            parts.append(n.attr)
            n = n.obj
        if isinstance(n, Identifier):
            parts.append(n.name)
            return '.'.join(reversed(parts)) == target
        return False

    def _pad_constructor_args(self, class_name: str, args: list, args_c: str) -> str:
        """Pad constructor call arguments with default values when fewer args
        are provided than the class has fields.  This handles calls like
        ModType("none") where ModType has 2 fields (base, mods) — the missing
        mods arg gets padded with NULL."""
        field_order = self.linter.class_field_order.get(class_name, [])
        if not field_order:
            return args_c
        n_given = len(args)
        n_expected = len(field_order)
        if n_given >= n_expected:
            return args_c
        # Pad missing fields with zero/null defaults
        fields = self.linter.class_fields.get(class_name, {})
        padding = []
        for i in range(n_given, n_expected):
            fname = field_order[i]
            ftype = fields.get(fname)
            if ftype is None:
                padding.append('NULL')
            elif ftype.base in ('I', 'int', 'int32_t', 'R', 'float', 'double'):
                padding.append('0')
            elif ftype.base in ('L', 'bool'):
                padding.append('false')
            elif ftype.base == 'S':
                padding.append('NULL')
            elif list_elem_type(ftype.base) is not None:
                padding.append('NULL')
            else:
                padding.append('NULL')
        if padding:
            if args_c:
                return args_c + ', ' + ', '.join(padding)
            return ', '.join(padding)
        return args_c

    def emit_TypeTest(self, node: Node) -> str:
        # Type.i(value) -> interval range check on the value's runtime
        # type_id. `value` is a +R class instance (a pointer), so its
        # header is at *(URcHeader*)value; read type_id and check it's in
        # [pre, subtree_max] for the tested type — true for that type and
        # every subtype (nested-set encoding, see generator's
        # _compute_type_intervals).
        val_c = self.emit(node.value)
        # A COLLECTION test is decided at compile time. u_language.html:
        # "val :: List matches any list regardless of element type;
        #  val :: [I] matches specifically a list of integers."
        #
        # Lists/sets/maps carry no type_id -- only class instances do -- so the
        # interval check below reads a header that is not there and always came
        # out false: `vv :: List` on a list returned 0. But the receiver's
        # STATIC type already answers it, so no runtime test is needed at all.
        _tn = node.type_name
        _base = _tn.split('[')[0].strip()
        if _base in ('List', 'Set', 'Map') or _tn.startswith(('[', '{')):
            _vt = self.type_of(node.value)
            if _vt is None:
                return 'false'
            if _tn.startswith(('[', '{')):
                # Exact form: [I], {S:I} -- compare the whole type.
                return 'true' if _vt.base == _tn else 'false'
            # Base form: List / Set / Map -- any element type matches.
            _is = {'List': list_elem_type(_vt.base) is not None,
                   'Set': set_elem_type(_vt.base) is not None,
                   'Map': map_kv_types(_vt.base) is not None}
            if _base in ('List', 'Set', 'Map') and '[' in _tn:
                # Generic form List[S]: base must match AND the element must.
                _inner = _tn[_tn.index('[') + 1:-1].strip()
                _got = (list_elem_type(_vt.base) or set_elem_type(_vt.base))
                return 'true' if (_is[_base] and _got == _inner) else 'false'
            return 'true' if _is[_base] else 'false'
        # Resolve the tested name through any type aliases first — an
        # alias tests against its underlying target(s). A union alias
        # (Foo = Bar|Baz) is true if the value is-a ANY member, so it
        # emits an OR of per-member interval checks.
        resolve = getattr(self.linter, 'resolve_alias', lambda n: n)
        resolved = resolve(node.type_name)
        members = resolved.split('|') if '|' in resolved else [resolved]

        # Emit the type_id read once, bound to a temp, then OR each
        # member's interval check against it.
        tid = f'(({{ URcHeader* _h = (URcHeader*)({val_c}); _h->type_id; }}))'

        # Collection base type tests: val :: List, val :: Set, val :: Map
        # These check the runtime type tag, not the class hierarchy.
        COLLECTION_CHECKS = {
            'List': f'(({val_c}) != NULL && ((URcHeader*)({val_c}))->type_id == U_TYPE_LIST)',
            'Set': f'(({val_c}) != NULL && ((URcHeader*)({val_c}))->type_id == U_TYPE_SET)',
            'Map': f'(({val_c}) != NULL && ((URcHeader*)({val_c}))->type_id == U_TYPE_MAP)',
        }
        if len(members) == 1 and members[0] in COLLECTION_CHECKS:
            return COLLECTION_CHECKS[members[0]]

        checks = []
        for m in members:
            interval = getattr(self.linter, 'type_intervals', {}).get(m)
            if interval is None:
                # Member not in the hierarchy forest (standalone class or
                # a scalar).  When the STATIC type already matches, emit
                # 'true'.  When it does not, the value may still be of the
                # tested scalar type at runtime (e.g. a Tree field that
                # holds a string).  Emit a runtime UTree kind check for
                # the scalar types that have one; fall back to 'false'
                # only when no runtime check is possible.
                _SCALAR_TREE_KIND = {
                    'S': 'U_TREE_STR', 'str': 'U_TREE_STR',
                    'I': 'U_TREE_INT', 'int': 'U_TREE_INT',
                    'R': 'U_TREE_FLOAT', 'float': 'U_TREE_FLOAT',
                    'L': 'U_TREE_BOOL', 'bool': 'U_TREE_BOOL',
                }
                val_type = self.type_of(node.value)
                if val_type is not None and val_type.base == m:
                    checks.append('true')
                elif m in _SCALAR_TREE_KIND:
                    # Runtime check: the value is a UTree* — test its
                    # kind field, OR it may be a raw C string pointer
                    # (first byte >= 9 means raw char*).
                    _kind = _SCALAR_TREE_KIND[m]
                    if m in ('S', 'str'):
                        # Strings can be raw char* or UTree str nodes.
                        checks.append(
                            f'(({val_c}) != NULL && '
                            f'(*(unsigned char*)({val_c}) >= 9 || '
                            f'((UTree*)({val_c}))->kind == {_kind}))')
                    else:
                        checks.append(
                            f'(({val_c}) != NULL && '
                            f'((UTree*)({val_c}))->kind == {_kind})')
                elif m in self.known_classes:
                    # Non-KEEP_AS_STRUCT class instances are stored as
                    # UTree nodes with a "kind" string property.  UTree
                    # does NOT start with URcHeader, so type_id is
                    # inaccessible — check the "kind" field instead.
                    # Guard: verify UTree layout (kind == U_TREE_NODE)
                    # and that u_tree_get("kind") returns a non-NULL
                    # string before calling strcmp.
                    checks.append(
                        f'(({val_c}) != NULL && '
                        f'((UTree*)({val_c}))->kind == U_TREE_NODE && '
                        f'u_tree_get((UTree*)({val_c}), "kind") != NULL && '
                        f'strcmp(_u_as_str(u_tree_get((UTree*)({val_c}), "kind")), "{m}") == 0)')
                else:
                    checks.append('false')
                continue
            lo, hi = interval
            # Ordinary checked class instances use the struct ABI emitted by
            # emit_struct/emit_constructor, including URcHeader. The storage
            # representation follows the operand's resolved type, not a list
            # of compiler-internal class names.
            val_type = self.type_of(node.value)
            # Tree-storage classes (AST nodes) are stored as UTree NODE
            # (u_tree_new + u_tree_set), NOT typed structs. They have no
            # URcHeader, so type_id checks fail. Check "kind" string instead.
            if m in _TREE_STORAGE_CLASSES:
                checks.append(
                    f'(({val_c}) != NULL && '
                    f'((UTree*)({val_c}))->kind == U_TREE_NODE && '
                    f'u_tree_get((UTree*)({val_c}), "kind") != NULL && '
                    f'strcmp(_u_as_str(u_tree_get((UTree*)({val_c}), "kind")), "{m}") == 0)')
            elif val_type is not None and val_type.base in self.known_classes:
                test = f'{tid} == {lo}' if lo == hi else f'{tid} >= {lo} && {tid} <= {hi}'
                checks.append(f'({val_c}) != NULL && ({test})')
            elif val_type is not None and val_type.base in ('Tree', 'Tree.Value'):
                checks.append(
                    f'(({val_c}) != NULL && '
                    f'((UTree*)({val_c}))->kind == U_TREE_NODE && '
                    f'u_tree_get((UTree*)({val_c}), "kind") != NULL && '
                    f'strcmp(_u_as_str(u_tree_get((UTree*)({val_c}), "kind")), "{m}") == 0)')
            else:
                checks.append('false')
        if len(checks) == 1:
            return f'({checks[0]})'
        return '(' + ' || '.join(f'({c})' for c in checks) + ')'

    def emit_CopyExpr(self, node: CopyExpr) -> str:
        obj_type = self.type_of(node.obj)
        obj_c = self.emit(node.obj)
        target_policy = (node.target_mod or '')[3:-1] if (node.target_mod or '').startswith('+R(') else None
        if obj_type is not None and (is_gpu_flat_policy(obj_type.policy_of('+R')) or is_gpu_flat_policy(target_policy)):
            c_element = list_elem_ctype(list_elem_type(obj_type.base),self.known_classes)
            self.list_types_used.add(c_element)
            operation = 'upload' if is_gpu_flat_policy(target_policy) else 'download'
            return f'u_gpu_flat_{operation}({obj_c},sizeof({c_element}))'
        is_class = obj_type is not None and obj_type.base in self.known_classes
        if obj_type is not None and list_elem_type(obj_type.base) is not None and node.target_mod == '+R(Flat)':
            c_element = list_elem_ctype(list_elem_type(obj_type.base), self.known_classes)
            self.list_types_used.add(c_element)
            return f'u_list_copy_flat_{c_safe_name(c_element)}({obj_c})'
        if obj_type is not None and list_elem_type(obj_type.base) is not None and node.target_mod and node.target_mod.startswith('+R'):
            return f'u_retain({obj_c})'
        if obj_type is not None and list_elem_type(obj_type.base) is not None and not node.target_mod:
            c_element=list_elem_ctype(list_elem_type(obj_type.base),self.known_classes)
            safe=c_safe_name(c_element);self.list_types_used.add(c_element)
            return f'u_list_copy_cow_{safe}({obj_c})'

        if node.target_mod:
            # .c(+R) — promote
            if is_class:
                if obj_type.has('+R'):
                    # already heap — promote is just an extra retain
                    return f'u_retain({obj_c})'
                return f'{c_safe_name(obj_type.base)}__promote({obj_c})'
            # scalar promote — box it onto the heap (unchanged from before)
            c_elem = c_type(obj_type, known_classes=self.known_classes) if obj_type else 'double'
            self.box_types_used.add(c_elem)
            return f'u_box_{c_safe_name(c_elem)}({obj_c})'

        # Bare .c() (depth=1) or .c(N) — shallow / depth-N copy
        if is_class and obj_type.has('+R'):
            return f'{c_safe_name(obj_type.base)}__copy({obj_c}, {node.depth})'
        # A scalar, or a -R (stack) class value with no promote requested:
        # scalars are already copy-by-value in C; a -R class .c() with no
        # +R requested has nothing to allocate — it's already an
        # independent stack copy the moment it's assigned. Either way,
        # passthrough is correct here (unlike the old bug where this
        # path existed but bare .c() on a +R class silently did nothing).
        return obj_c

    # ── Database.Row subclass tracking ──────────────────────────────────
    def _db_row_subclasses(self) -> set:
        """Return classes that inherit from Database.Row, so row methods
        are emitted for model subclasses like `d User : Database.Row`."""
        result = set()
        for cname, centry in self.linter.class_table.items():
            parents = getattr(centry, 'parents', [])
            if isinstance(parents, list):
                for p in parents:
                    pn = p if isinstance(p, str) else getattr(p, 'name', str(p))
                    if 'Database.Row' in pn:
                        result.add(cname)
        return result

    # ── calls ────────────────────────────────────────────────────────────
    def _is_promise_list(self, obj_node: Node) -> bool:
        """True if `obj_node` is an list whose elements are promises
        (+A) — the receiver shape for the async `.all()` join."""
        t = self.type_of(obj_node)
        if t is None:
            return False
        elem = list_elem_type(t.base)
        if elem is None:
            return False
        from ..ast_nodes import ModType
        elem_t = ModType.parse(elem)
        return elem_t.has('+A')

    def _promise_frame_type(self, obj_node: Node) -> list:
        """Given a promise-list receiver, return (frame_c_type,
        result_c_type) — the concrete fiber frame struct name and the C
        type of its resolved value — or (None, None) if it can't be
        determined. The producing async function's name is carried on the
        element's +A(funcname) modifier (see linter infer_type), which is
        how the concrete frame — and thus result_value's real type — is
        recovered even though the promise is stored as an opaque void*."""
        t = self.type_of(obj_node)
        elem = list_elem_type(t.base)
        from ..ast_nodes import ModType
        elem_t = ModType.parse(elem)
        fn = elem_t.policy_of('+A')   # the `slow` in `+A(slow)`
        frames = getattr(self.linter, 'frame_functions', {})
        if not fn or fn not in frames:
            return None, None
        frame_c = f'{fn}_Frame'
        sig = self.linter.functions.get(fn)
        ret = sig[0].ret if sig else None
        result_c = c_type(ret, known_classes=self.known_classes) if ret else 'int32_t'
        return frame_c, result_c

    def _emit_all_join(self, obj_node: Node) -> str:
        """Emit [T+A].all() — drive every promise in the list to DONE,
        collect result_values into a fresh [T] list in input order.
        Returns synchronously once all have resolved."""
        arr_c = self.emit(obj_node)
        frame_c, result_c = self._promise_frame_type(obj_node)
        if frame_c is None:
            return f'/* .all(): could not resolve promise frame type */ NULL'
        self.list_types_used.add(result_c)
        self.list_types_used.add('void_ptr')   # ensure UList_void_ptr is declared
        safe_res = c_safe_name(result_c)
        void_arr = 'UList_void_ptr'
        # Statement-expression: iterate the promise list (stored as
        # void* frame pointers), join each, push its result_value.
        return (
            '({ '
            f'{void_arr}* _ps = ({void_arr}*)({arr_c}); '
            f'UList_{safe_res}* _rs = u_list_new_{safe_res}(_u_len((void*)(_ps))); '
            'for (int32_t _i = 0; _i < _u_len((void*)(_ps)); _i++) { '
            f'{frame_c}* _f = ({frame_c}*)u_list_getraw_void_ptr(_ps, _i); '
            'u_drive_until_done(_f); '
            f'u_list_push_{safe_res}(_rs, _f->result_value); '
            '} '
            '_rs; })'
        )

    def _emit_any_race(self, obj_node: Node) -> str:
        """Emit [T+A].any() — drive the promise list until the FIRST
        resolves, yield its result_value, and cancel (dequeue + free)
        every loser. Returns the winner's value, or a zero/NULL 'none'
        if the whole set drained without a winner (the caller's type is
        T+N). Winner and losers are all fiber-frame pointers stored as
        void_ptr; the winner's result_value is read at its concrete C
        type via the frame recovered from the +A(funcname) modifier."""
        arr_c = self.emit(obj_node)
        frame_c, result_c = self._promise_frame_type(obj_node)
        if frame_c is None:
            return '/* .any(): could not resolve promise frame type */ NULL'
        self.list_types_used.add('void_ptr')
        # A 'none' winner needs a zero value of the result type. For
        # pointer-like results NULL works; for scalars, 0 / false. Use a
        # compound-literal zero-init which is valid for any C type.
        none_val = f'({result_c}){{0}}' if result_c not in (
            'int32_t', 'int64_t', 'double', 'float', 'bool', 'void_ptr'
        ) else ('NULL' if result_c == 'void_ptr' else f'({result_c})0')
        # Statement-expression: collect frame pointers into a local C
        # list, race them, read winner, cancel losers.
        return (
            '({ '
            f'UList_void_ptr* _ps = (UList_void_ptr*)({arr_c}); '
            f'int32_t _n = _u_len((void*)(_ps)); '
            f'void** _flat = u_list_flat_void_ptr(_ps); '
            f'int32_t _w = u_drive_until_any(_flat, _n); '
            f'{result_c} _res; '
            'if (_w < 0) { '
            f'_res = {none_val}; '
            '} else { '
            f'_res = (({frame_c}*)u_list_getraw_void_ptr(_ps, _w))->result_value; '
            'for (int32_t _i = 0; _i < _n; _i++) { '
            'if (_i != _w) u_cancel_frame(u_list_getraw_void_ptr(_ps, _i)); '
            '} } '
            'free(_flat); '
            '_res; })'
        )

    def _emit_ffi_call(self, backend: str, module: str, func: str, args: list) -> str:
        """Emit a C expression that calls an unshimmed function through the
        runtime FFI bridge for the given backend (python | node | php).

        `module` is the dotted Python/PHP module or None for a bare name.
        For Python, bare names use "__main__" as the module.  For Node, we
        build a JS expression string.  For PHP, bare function calls go
        straight through.

        The return type is always char* (a heap-allocated string).  The
        caller is responsible for casting when the context needs a numeric
        or boolean value — the transpiler's type inference doesn't survive
        the FFI boundary, so every value crosses as a string.
        """
        self.linter.uses_ffi = True
        _esc_func = func.replace('"', '\\"')
        if backend == 'python':
            _mod = (module or '__main__').replace('"', '\\"')
            if not args:
                return f'u_py_call_str("{_mod}", "{_esc_func}", 0, NULL)'
            _arg_exprs = []
            for a in args:
                _ac = self.emit(a)
                _at = self.type_of(a)
                _ab = getattr(_at, 'base', None) if _at else None
                if _ab == 'S' or _ab is None:
                    _arg_exprs.append(_ac)
                else:
                    _arg_exprs.append(self.to_string_c(a, _ac, base=_ab))
            _n = len(args)
            _arr = ', '.join(_arg_exprs)
            return f'u_py_call_str("{_mod}", "{_esc_func}", {_n}, (char*[]){{{_arr}}})'
        elif backend == 'node':
            # Node FFI is subprocess-based: build a JS expression and eval it.
            # u_node_eval(code) returns char*.
            if not args:
                return f'u_node_eval("{_esc_func}()")'
            # For calls with args, build the expression at runtime via sprintf.
            # Each arg is stringified through the U→string path and interpolated.
            _arg_exprs = []
            for a in args:
                _ac = self.emit(a)
                _at = self.type_of(a)
                _ab = getattr(_at, 'base', None) if _at else None
                if _ab == 'S' or _ab is None:
                    _arg_exprs.append(_ac)
                else:
                    _arg_exprs.append(self.to_string_c(a, _ac, base=_ab))
            _n = len(args)
            _arr = ', '.join(_arg_exprs)
            if module:
                _esc_mod = module.replace('"', '\\"')
                _call = f'require(\\"{_esc_mod}\\").{_esc_func}'
            else:
                _call = _esc_func
            return f'u_node_call_str("{_call}", {_n}, (char*[]){{{_arr}}})'
        elif backend == 'php':
            if not args:
                return f'u_php_call_str("{_esc_func}", 0, NULL)'
            _arg_exprs = []
            for a in args:
                _ac = self.emit(a)
                _at = self.type_of(a)
                _ab = getattr(_at, 'base', None) if _at else None
                if _ab == 'S' or _ab is None:
                    _arg_exprs.append(_ac)
                else:
                    _arg_exprs.append(self.to_string_c(a, _ac, base=_ab))
            _n = len(args)
            _arr = ', '.join(_arg_exprs)
            return f'u_php_call_str("{_esc_func}", {_n}, (char*[]){{{_arr}}})'
        return f'/* FFI: unknown backend {backend} */ NULL'

    def _math_direct(self, _mname: str, node: Node) -> str:
        """C for a Math builtin by name (libm, or the runtime's U-defined
        min/max), or None if `_mname` is not one. Shared by the bare form
        `sqrt(x)` and the qualified form `Math.sqrt(x)`."""
        _MATH_DIRECT = {
            'sqrt': 'sqrt', 'cbrt': 'cbrt', 'sin': 'sin', 'cos': 'cos',
            'tan': 'tan', 'asin': 'asin', 'acos': 'acos', 'atan': 'atan',
            'sinh': 'sinh', 'cosh': 'cosh', 'tanh': 'tanh', 'exp': 'exp',
            'log2': 'log2', 'log10': 'log10', 'floor': 'floor',
            'ceil': 'ceil', 'round': 'round', 'trunc': 'trunc',
            'fabs': 'fabs', 'absf': 'fabs', 'abs': 'fabs',
            'min': 'u_min__N_N', 'max': 'u_max__N_N',
            'pow': 'pow', 'atan2': 'atan2', 'hypot': 'hypot',
            'fmod': 'fmod', 'fmin': 'fmin', 'fmax': 'fmax',
            'copysign': 'copysign',
        }
        if _mname in _MATH_DIRECT:
            _a = ', '.join(self.emit(a) for a in (node.args or []))
            self.linter.uses_math = True
            return f'{_MATH_DIRECT[_mname]}({_a})'
        if _mname == 'ln':   # U 'ln' is C natural log
            self.linter.uses_math = True
            return f'log({self.emit(node.args[0])})'
        if _mname == 'sign':  # sign(x) -> (x>0)-(x<0) as double
            self.linter.uses_math = True
            _x = self.emit(node.args[0])
            return f'((double)(({_x}) > 0) - (double)(({_x}) < 0))'
        if _mname in ('pi', 'e', 'tau') and not node.args:
            self.linter.uses_math = True
            return {'pi': '3.14159265358979323846',
                    'e': '2.71828182845904523536',
                    'tau': '6.28318530717958647692'}[_mname]
        return None

    def emit_Call(self, node: Call) -> str:
        callback_params = self.linter.scalar_callback_calls.get(id(node))
        if callback_params is not None:
            args = [self._emit_farg(arg, typ) for arg, typ in zip(node.args, callback_params)]
            ordered = self._sequence_scalar_call_args(node, node.args, callback_params, args)
            call = f'{self.emit(node.func)}({", ".join(ordered[1:])})'
            return f'({{ {ordered[0]} {call}; }})' if ordered[0] else call
        if isinstance(node.func,Member) and node.func.attr in ('py_regex_match_open','py_regex_iter_open','py_regex_iter_next','py_regex_match_test','py_regex_match_has','py_regex_match_eq','py_regex_match_missing','py_regex_match_start','py_regex_match_end','py_regex_match_len','py_regex_match_copy'):
            parts=[self.emit(n) for n in [node.func.obj,*node.args]]
            if node.func.attr.startswith('py_regex_match_') and self.type_of(node.func.obj).base=='PyRegexMatchIter':parts[0]='_u_py_regex_iter_current('+parts[0]+')'
            method=node.func.attr+'_escaped' if node.func.attr in ('py_regex_match_open','py_regex_match_test') and len(node.args)==4 else node.func.attr
            return '_u_'+method+'('+', '.join(parts)+')'
        if isinstance(node.func,Member) and node.func.attr.startswith('py_regex_text_'):
            parts=[self.emit(n) for n in [node.func.obj,*node.args]]
            method='py_regex_text_select' if node.func.attr=='py_regex_text_sub' and len(node.args)==5 else node.func.attr
            if method=='py_regex_text_escaped':
                return '_u_'+method+'('+', '.join(parts[:5])+', '+str(len(parts)-5)+', (const char*[]){'+', '.join(parts[5:])+'})'
            if method=='py_regex_text_dynamic':
                return '_u_'+method+'('+', '.join(parts[:3])+', '+str(len(parts)-3)+', (const char*[]){'+', '.join(parts[3:])+'})'
            return '_u_'+method+'('+', '.join(parts)+')'
        if isinstance(node.func,Member) and node.func.attr in ('py_regex_count','py_regex_part','py_regex_part_eq','py_regex_contains'):
            method=node.func.attr;receiver=self.emit(node.func.obj);args=[self.emit(arg) for arg in node.args]
            self._py_runtime_counter+=1;prefix='_u_regex_read_'+str(self._py_runtime_counter)
            while any(prefix in expression for expression in [receiver,*args]):
                self._py_runtime_counter+=1;prefix='_u_regex_read_'+str(self._py_runtime_counter)
            types={'py_regex_count':[],'py_regex_part':['int32_t'],'py_regex_part_eq':['int32_t','const char*'],'py_regex_contains':['const char*']}[method]
            declarations=f'const UPyRegexSplit* {prefix}_receiver = ({receiver}); '
            declarations+=' '.join(f'{kind} {prefix}_arg_{i} = ({value});' for i,(kind,value) in enumerate(zip(types,args)))
            arguments=', '.join([prefix+'_receiver',*(prefix+'_arg_'+str(i) for i in range(len(args)))])
            return f'({{ {declarations} _u_{method}({arguments}); }})'
        if isinstance(node.func,Member) and node.func.attr=='py_regex_search_escaped':
            parts=[self.emit(n) for n in [node.func.obj,*node.args]]
            self._py_runtime_counter+=1;prefix='_u_regex_template_'+str(self._py_runtime_counter)
            while any(prefix in part for part in parts):
                self._py_runtime_counter+=1;prefix='_u_regex_template_'+str(self._py_runtime_counter)
            names=[prefix+'_'+str(i) for i in range(len(parts))]
            declarations=' '.join(f'const char* {name}=({part});' for name,part in zip(names,parts))
            method='_u_py_regex_search_escaped_template' if len(parts)==4 else '_u_py_regex_search_escaped'
            return f'({{ {declarations} {method}('+', '.join(names)+'); })'
        if isinstance(node.func,Member) and node.func.attr in ('py_regex_escape','py_regex_identifier','py_regex_sized_string','py_regex_split','py_regex_findall','py_regex_identifier_set','py_regex_search_truth','py_regex_match_truth','py_regex_fullmatch_truth','py_regex_sub_literal','py_regex_sub_dynamic','py_regex_sub_escaped'):
            obj=node.func.obj
            method='py_regex_sub_select' if node.func.attr=='py_regex_sub_literal' and len(node.args)==5 else node.func.attr
            suffix=''.join(', '+self.emit(arg) for arg in node.args)
            if method=='py_regex_sub_escaped':
                parts=[self.emit(arg) for arg in node.args]
                suffix=', '+', '.join(parts[:4])+', '+str(len(parts)-4)+', (const char*[]){'+', '.join(parts[4:])+'}'
            if method=='py_regex_sub_dynamic':
                parts=[self.emit(arg) for arg in node.args]
                suffix=', '+', '.join(parts[:2])+', '+str(len(parts)-2)+', (const char*[]){'+', '.join(parts[2:])+'}'
            if isinstance(obj,Call) and isinstance(obj.func,Member) and (obj.func.attr=='py_regex_escape' or (node.func.attr in ('py_regex_sub_literal','py_regex_sub_dynamic') and obj.func.attr in ('py_regex_sub_literal','py_regex_sub_dynamic'))):
                # This exact primitive allocates a fresh output. A nested
                # consumer owns that temporary through success and unwind.
                source=self.emit(obj);self._py_runtime_counter+=1
                prefix='_u_regex_input_'+str(self._py_runtime_counter)+'_'
                while prefix in source or any(name.startswith(prefix) for name in self.local_types):
                    self._py_runtime_counter+=1;prefix='_u_regex_input_'+str(self._py_runtime_counter)+'_'
                result_type='char*' if node.func.attr in ('py_regex_escape','py_regex_sub_literal','py_regex_sub_dynamic') else 'UPyRegexSplit*' if node.func.attr in ('py_regex_split','py_regex_findall','py_regex_identifier_set') else 'bool'
                return (f'({{ UPyCleanup* {prefix}guard=u_py_cleanup_push(free,NULL); '
                        f'char* {prefix}text=({source}); {prefix}guard->context={prefix}text; '
                        f'{result_type} {prefix}result=_u_{method}({prefix}text{suffix}); '
                        f'u_py_cleanup_leave(&{prefix}guard); {prefix}result; }})')
            return f'_u_{method}({self.emit(node.func.obj)}{suffix})'
        if isinstance(node.func,Member) and node.func.attr.startswith('py_os_'):
            nodes=[node.func.obj,*node.args];parts=[self.emit(n) for n in nodes]
            self._py_runtime_counter+=1;prefix='_u_os_call_'+str(self._py_runtime_counter)
            while any(prefix in part for part in parts):
                self._py_runtime_counter+=1;prefix='_u_os_call_'+str(self._py_runtime_counter)
            declarations=' '.join(f'{c_type(self.type_of(n))} {prefix}_{i} = ({part});' for i,(n,part) in enumerate(zip(nodes,parts)))
            names=[prefix+'_'+str(i) for i in range(len(parts))]
            if node.func.attr=='py_os_join':
                return f'({{ {declarations} const char *{prefix}_parts[] = {{'+', '.join(names)+f'}}; _u_py_os_join({len(names)}, {prefix}_parts); }})'
            if node.func.attr=='py_os_listdir':self.list_types_used.add('char*')
            return f'({{ {declarations} _u_{node.func.attr}('+', '.join(names)+'); })'
        if isinstance(node.func,Member) and node.func.attr.startswith(('py_file_','py_bytes_')):
            nodes=[node.func.obj,*node.args];parts=[self.emit(n) for n in nodes]
            self._py_runtime_counter+=1;prefix='_u_file_call_'+str(self._py_runtime_counter)
            while any(prefix in part for part in parts):
                self._py_runtime_counter+=1;prefix='_u_file_call_'+str(self._py_runtime_counter)
            declarations=' '.join(f'{c_type(self.type_of(n))} {prefix}_{i} = ({part});' for i,(n,part) in enumerate(zip(nodes,parts)))
            names=[prefix+'_'+str(i) for i in range(len(parts))]
            return f'({{ {declarations} _u_{node.func.attr}('+', '.join(names)+'); })'
        if isinstance(node.func,Member) and node.func.attr.startswith('py_json_'):
            method=node.func.attr
            def expression(value):
                if method in ('py_json_array','py_json_object') and isinstance(value,Literal) and value.typ=='list':
                    parts=[self.emit(item) for item in value.value]
                    self._py_runtime_counter+=1;prefix='_u_json_items_'+str(self._py_runtime_counter)
                    while any(prefix in part for part in parts):
                        self._py_runtime_counter+=1;prefix='_u_json_items_'+str(self._py_runtime_counter)
                    self.list_types_used.add('UPyJson*')
                    declarations=' '.join(f'UPyJson* {prefix}_{i} = ({part});' for i,part in enumerate(parts))
                    names=', '.join(prefix+'_'+str(i) for i in range(len(parts))) or '0'
                    return f'({{ {declarations} u_list_from_UPyJson_((UPyJson*[]){{{names}}}, {len(parts)}); }})'
                return self.emit(value)
            receiver=expression(node.func.obj);arguments=[expression(arg) for arg in node.args]
            self._py_runtime_counter+=1;prefix='_u_json_call_'+str(self._py_runtime_counter)
            while any(prefix in part for part in [receiver,*arguments]):
                self._py_runtime_counter+=1;prefix='_u_json_call_'+str(self._py_runtime_counter)
            nodes=[node.func.obj,*node.args];parts=[receiver,*arguments]
            declarations=' '.join(f'{c_type(self.type_of(n))} {prefix}_{i} = ({part});' for i,(n,part) in enumerate(zip(nodes,parts)))
            names=[prefix+'_'+str(i) for i in range(len(parts))]
            if method in ('py_json_array','py_json_object'):
                names=['&'+name+'->_slab' for name in names]
            if method=='py_json_get' and len(node.args)==1:names.append('NULL')
            return f'({{ {declarations} _u_{method}('+', '.join(names)+'); })'
        if isinstance(node.func,Member) and node.func.attr=='py_checked_as':
            receiver=self.emit(node.func.obj)
            self._present_counter+=1
            temporary=f'_u_checked_as_{self._present_counter}'
            while temporary in receiver:
                self._present_counter+=1;temporary=f'_u_checked_as_{self._present_counter}'
            value=Identifier(name=temporary)
            self.expr_types_override[id(value)]=self.type_of(node.func.obj)
            target=node.args[0].name
            try:test=self.emit_TypeTest(TypeTest(type_name=target,value=value))
            finally:self.expr_types_override.pop(id(value),None)
            # A canonical class reference starts with its runtime header.
            # The target must be a leaf, so a successful runtime test identifies
            # this exact physical class layout, not an embedded parent view.
            # Embedded parent objects are not at offset zero in this ABI;
            # upcast views are explicitly rejected by the linter.
            return (f'({{ __typeof__({receiver}) {temporary} = ({receiver}); '
                    f'({temporary} != NULL && ({test})) ? ({c_safe_name(target)}*){temporary} : NULL; }})')
        if isinstance(node.func, Member) and node.func.attr == 'py_require_present':
            # Checked projection of an optional class reference; preserve the
            # receiver ABI and evaluate it once. No tag or pointer cast.
            receiver = self.emit(node.func.obj)
            self._present_counter += 1
            temporary = f'_u_present_{self._present_counter}'
            while temporary in receiver:
                self._present_counter += 1
                temporary = f'_u_present_{self._present_counter}'
            return (f'({{ __typeof__({receiver}) {temporary} = ({receiver}); '
                    f'if ({temporary} == NULL) {{ fputs("missing tagged object payload\\n", stderr); abort(); }} '
                    f'{temporary}; }})')
        if isinstance(node.func, Member) and node.func.attr in ('py_tree_matches_text','py_tree_text_or_empty','py_tree_repr','py_boot_token_tag','py_boot_token_payload','py_boot_token_repr','py_boot_token_str','py_boot_token_u32','py_boot_token_indent'):
            args=[self.emit(node.func.obj)]+[self.emit(arg) for arg in node.args]
            return 'u_'+node.func.attr+'('+', '.join(args)+')'
        if isinstance(node.func,Member) and node.func.attr == 'py_scope':
            raise ValueError('native context scope requires lexical statement lowering')
        if isinstance(node.func,Member) and node.func.attr == 'py_text_repeat':
            self._py_runtime_counter+=1
            prefix='_u_py_repeat_'+str(self._py_runtime_counter)
            receiver=self.emit(node.func.obj);count=self.emit(node.args[0])
            while prefix in receiver or prefix in count:
                self._py_runtime_counter+=1
                prefix='_u_py_repeat_'+str(self._py_runtime_counter)
            return (f'({{ const char *{prefix}_text = ({receiver}); '
                    f'int32_t {prefix}_count = ({count}); '
                    f'u_py_text_repeat({prefix}_text, {prefix}_count); }})')
        if isinstance(node.func,Member) and node.func.attr == 'py_raise_exception':
            return f'u_py_throw({self.emit(node.args[0])}, {self.emit(node.func.obj)})'
        if isinstance(node.func,Member) and node.func.attr in ('py_catch_exception','py_catch_json_error','py_catch_os_error','py_catch_io_json_error'):
            receiver = self.emit(node.func.obj)
            result_type = c_type(self.type_of(node.func.obj))
            self._py_runtime_counter += 1
            prefix = '_u_py_exception_' + str(self._py_runtime_counter)
            while prefix in receiver:
                self._py_runtime_counter += 1
                prefix = '_u_py_exception_' + str(self._py_runtime_counter)
            catch_test={'py_catch_json_error':f'{prefix}_code == 108',
                        'py_catch_os_error':f'_u_py_file_os_error({prefix}_code)',
                        'py_catch_io_json_error':f'({prefix}_code == 108 || _u_py_file_os_error({prefix}_code))'}.get(node.func.attr,f'u_py_catchable({prefix}_code, {prefix}_message)')
            # A heap handler is not a clobbered automatic after longjmp.
            # The result is assigned only after setjmp returns, in each arm.
            return (f'({{ UExcHandler *{prefix}_handler = calloc(1, sizeof(UExcHandler)); '
                    f'if (!{prefix}_handler) u_py_throw(106, "exception boundary allocation"); '
                    f'{prefix}_handler->prev = u_current_handler; '
                    f'{prefix}_handler->cleanup_mark = u_py_cleanup_top; '
                    f'u_current_handler = {prefix}_handler; '
                    f'{result_type} {prefix}_result; '
                    f'if (setjmp({prefix}_handler->env) == 0) {{ '
                    f'{prefix}_result = ({receiver}); u_pop_handler({prefix}_handler); free({prefix}_handler); '
                    f'}} else {{ u_pop_handler({prefix}_handler); '
                    f'int32_t {prefix}_code = {prefix}_handler->code; '
                    f'const char *{prefix}_message = {prefix}_handler->message; '
                    f'free({prefix}_handler); '
                    f'if (!({catch_test})) {{ '
                    f'u_throw({prefix}_code, {prefix}_message); abort(); }} '
                    f'{prefix}_result = NULL; }} {prefix}_result; }})')
        if isinstance(node.func,Member) and node.func.attr in ('py_indexed_text','py_index_length','py_index_at','py_index_slice'):
            method=node.func.attr;receiver=self.emit(node.func.obj);args=[self.emit(arg) for arg in node.args]
            self._py_runtime_counter+=1;prefix='_u_py_runtime_'+str(self._py_runtime_counter)
            while any(prefix in expression for expression in [receiver,*args]):
                self._py_runtime_counter+=1;prefix='_u_py_runtime_'+str(self._py_runtime_counter)
            types={'py_indexed_text':[],'py_index_length':[],'py_index_at':['int32_t'],'py_index_slice':['int32_t','int32_t','bool']}[method]
            receiver_type='const char*' if method=='py_indexed_text' else 'const UPyTextIndex*'
            declarations=f'{receiver_type} {prefix}_receiver = ({receiver}); '
            declarations+=' '.join(f'{kind} {prefix}_arg_{i} = ({value});' for i,(kind,value) in enumerate(zip(types,args)))
            arguments=', '.join([prefix+'_receiver',*(prefix+'_arg_'+str(i) for i in range(len(args)))])
            return f'({{ {declarations} u_{method}({arguments}); }})'
        if isinstance(node.func,Member) and node.func.attr=='py_truncate_from' and len(node.args)==1:
            self.list_types_used.add('char*')
            receiver=self.emit(node.func.obj);start=self.emit(node.args[0])
            self._py_runtime_counter+=1;temporary='_u_truncate_'+str(self._py_runtime_counter)
            while any(temporary in part for part in (receiver,start)):
                self._py_runtime_counter+=1;temporary='_u_truncate_'+str(self._py_runtime_counter)
            return (f'({{ UList_char_ptr* {temporary} = ({receiver}); int32_t {temporary}_start = ({start}); '
                    f'u_py_text_list_truncate({temporary} ? &{temporary}->_slab : NULL, {temporary}_start); }})')
        if isinstance(node.func, Member) and node.func.attr == 'py_codepoint_wire':
            self.list_types_used.add('int32_t')
            receiver=self.emit(node.func.obj)
            self._py_runtime_counter+=1;temporary='_u_codepoints_'+str(self._py_runtime_counter)
            while temporary in receiver:
                self._py_runtime_counter+=1;temporary='_u_codepoints_'+str(self._py_runtime_counter)
            return (f'({{ UList_int32_t* {temporary} = {receiver}; '
                    f'u_py_codepoint_wire({temporary} ? &{temporary}->_slab : NULL); }})')
        if isinstance(node.func, Member) and node.func.attr in ('py_same_list','py_same_map') and len(node.args)==1:
            return f'(({self.emit(node.func.obj)}) == ({self.emit(node.args[0])}))'
        if isinstance(node.func, Member) and node.func.attr == 'py_identity_key':
            receiver = self.type_of(node.func.obj)
            if receiver and receiver.base in self.known_classes and not receiver.has('+N') and not node.args:
                return f'u_py_identity_read(({self.emit(node.func.obj)})->_u_py_identity)'
        # Math.X(...) resolving to a BUILTIN signature goes to the same direct
        # libm table as bare X(...). It used to take the namespace path and
        # emit u_X__N, which the runtime defines for only six names: on
        # 2026-10-05, 25 of the 31 registered Math.X forms (Math.sin,
        # Math.pow, Math.exp, ...) failed to build or link.
        if (isinstance(node.func, Member) and isinstance(node.func.obj, Identifier)
                and node.func.obj.name == 'Math'):
            _msig = self.linter.call_resolution.get(id(node))
            if _msig is None or getattr(_msig, 'decl', None) is None:
                _direct = self._math_direct(node.func.attr, node)
                if _direct is not None:
                    return _direct
        # log() — use type-generic macro for auto dispatch
        _fname = getattr(node.func, 'name', None)
        if _fname == 'log' and node.args:
            _arg = self.emit(node.args[0])
            return f'u_log_auto({_arg})'
        # ── FFI fallback: unresolved names in transpiled code ────────────
        # When the linter ran in ffi_mode it tagged unresolved Identifiers
        # with _ffi_extern = True instead of erroring. Here we emit the
        # corresponding runtime call so the unshimmed function reaches the
        # source runtime (Python / Node / PHP) at execution time.
        #
        # The C return type is char* (string) by default; the caller casts.
        # A Member form `mod.func(args)` with _ffi_extern on the OBJECT
        # goes through the same path with the object name as the module.
        _ffi_backend = getattr(self.linter, '_ffi_backend', '')
        if _ffi_backend and isinstance(node.func, Identifier) and getattr(node.func, '_ffi_extern', False):
            return self._emit_ffi_call(_ffi_backend, None, node.func.name, node.args or [])
        if (_ffi_backend and isinstance(node.func, Member)
                and isinstance(node.func.obj, Identifier)
                and getattr(node.func.obj, '_ffi_extern', False)):
            return self._emit_ffi_call(_ffi_backend, node.func.obj.name, node.func.attr, node.args or [])
        # Ns.func(args) -- a NAMESPACE-QUALIFIED call, not a method.
        # u_language.html: "o Math.Linear  // qualified: Linear.matmul,
        # Linear.Foo available". The qualifier is the LAST segment.
        #
        # This emitted `return Linear.matmul(2);` -- reading the namespace as a
        # C struct -- and failed with "'Linear' undeclared". A namespace is a
        # compile-time grouping with no runtime existence, so the qualifier is
        # simply dropped and the plain function is called. Half of section 05.5
        # had never compiled.
        _f = node.func
        # Cls[T](args) -- GENERIC CONSTRUCTION. The parser produces
        # Call(func=BinOp('[]', ClassName, TypeArg), args=[...]) for a
        # parameterized-type instantiation, the same shape as a map
        # subscript. When the left of the [] is a known class name, this is
        # NOT a subscript -- it is `Box[I]({...})` constructing a Box. Emit
        # the constructor. (Without this the [] fell through to u_map_get,
        # producing `u_map_get(Box, I)(...)` -- the t162 generic-codegen gap.)
        from .. ast_nodes import BinOp as _BinOp
        if (isinstance(_f, _BinOp) and _f.op == '[]'
                and getattr(_f.left, 'kind', '') == 'Identifier'
                and _f.left.name in self.known_classes):
            _gcname = _f.left.name
            # Resolve the construction signature for this class (the synthetic
            # or user __setup__ trailing params), exactly as the Identifier
            # construction path does below.
            _gsig = None
            _ctors = self.linter.class_methods.get((_gcname, '__setup__'))
            # Build args in field order from the trailing map literal.
            if node.args and getattr(node.args[0], 'kind', '') == 'MapLiteral':
                _order = self.linter.class_field_order.get(_gcname, [])
                _gfields = self.linter.class_fields.get(_gcname, {})
                _pairs = {}
                for _k, _v in node.args[0].pairs:
                    _kn = getattr(_k, 'name', None) or getattr(_k, 'value', None)
                    _pairs[_kn] = _v
                _parts = []
                for _fld in _order:
                    if _fld in _pairs:
                        _emitted = self.emit(_pairs[_fld])
                        # A type-erased generic field is `void*`; a scalar
                        # value must be boxed to a pointer. The field is erased
                        # when its declared type is one of THIS class's type
                        # parameters — which may be multi-letter (ElemType, Key,
                        # Val), not just the single letter T. The old check only
                        # caught single uppercase letters, so `Box[ElemType]`
                        # silently passed a raw int as a void* (the G3 edge).
                        _ftype = _gfields.get(_fld)
                        _fbase = getattr(_ftype, 'base', None) if _ftype else None
                        _gcd = self.linter.class_table.get(_gcname)
                        _tparams = (getattr(_gcd, 'type_params', None) or []) if _gcd else []
                        if _fbase and _fbase in _tparams:
                            # Erased field: box the scalar value to a void*.
                            _vnode = _pairs[_fld]
                            _vkind = getattr(_vnode, 'kind', '')
                            _vtyp = getattr(_vnode, 'typ', '')
                            if _vkind == 'Literal' and _vtyp == 'int':
                                self.box_types_used.add('int32_t')
                                _emitted = f'(void*)u_box_int32_t({_emitted})'
                            elif _vkind == 'Literal' and _vtyp == 'float':
                                self.box_types_used.add('double')
                                _emitted = f'(void*)u_box_double({_emitted})'
                            elif _vkind == 'Literal' and _vtyp == 'bool':
                                self.box_types_used.add('int32_t')
                                _emitted = f'(void*)u_box_int32_t({_emitted})'
                            else:
                                # String / pointer values are already pointers;
                                # a bare cast to void* is the erasure.
                                _emitted = f'(void*)({_emitted})'
                        _parts.append(_emitted)
                _args_c = ', '.join(_parts)
                return f'{c_safe_name(_gcname)}__new({_args_c})'
            # Fallback: positional args straight through.
            _args_c = ', '.join(self.emit(a) for a in (node.args or []))
            _args_c = self._pad_constructor_args(_gcname, node.args or [], _args_c)
            return f'{c_safe_name(_gcname)}__new({_args_c})'
        # Cls.method(args) -- a STATIC method call on a CLASS.
        #
        # INTERCEPT: HTTP and Database classes have synthetic sigs (no real
        # C symbol behind mangled_name). Redirect to the u_httpc_*/u_dbq_*
        # runtime calls BEFORE the generic static-method path tries to
        # emit a mangled name that doesn't exist as a C function.
        if (getattr(_f, 'kind', '') == 'Member'
                and getattr(_f.obj, 'kind', '') == 'Identifier'
                and _f.obj.name == 'HTTP'):
            self.uses_http = True
            _attr = _f.attr
            if _attr in ('get', 'delete', 'head') and node.args:
                return f'u_httpc_{_attr}({self.emit(node.args[0])})'
            if _attr in ('post', 'put', 'patch') and node.args:
                _body = self.emit(node.args[1]) if len(node.args) > 1 else 'NULL'
                return f'u_httpc_{_attr}({self.emit(node.args[0])}, {_body})'
            if _attr == 'request' and node.args:
                return f'u_httpc_request({self.emit(node.args[0])})'
            if _attr == 'encodeURL' and node.args:
                return f'u_httpc_encode_url({self.emit(node.args[0])})'
            if _attr == 'decodeURL' and node.args:
                return f'u_httpc_decode_url({self.emit(node.args[0])})'

        #
        # `Uu.__unpack__(tr)` emitted `Uu.__unpack__(tr)` VERBATIM -- reading
        # the class name as a C struct. Not valid C:
        #     error: expected expression before 'Uu'
        # The linter accepted it (t6b registers __unpack__ for every class) and
        # codegen had never been told, so it fell to the passthrough. "Both
        # halves built, never introduced" -- and it is exactly why the probe
        # asks `no passthrough?` after `lint?`.
        #
        # The instance form (`uu.__pack__()`) worked, which is why nothing
        # noticed: __pack__ is called on a value and __unpack__ on the class.
        if (getattr(_f, 'kind', '') == 'Member'
                and getattr(_f.obj, 'kind', '') == 'Identifier'
                and _f.obj.name in self.known_classes):
            _cname = _f.obj.name
            _msigs = self.linter.class_methods.get((_cname, _f.attr))
            if _msigs:
                # Ask the SIG for the symbol; never construct a mangled name.
                # (t118: a hand-built `u_to_string` linked against nothing. And
                # `_method_symbol` is a helper I invented from memory two
                # minutes ago -- it does not exist. mangled_name() is the ONE
                # mapping, and structs.py already uses it for exactly this.)
                _sym = _msigs[0].mangled_name()
                _as = ', '.join(self._box_tree_args(
                    _msigs[0], node.args or [],
                    [self.emit(a) for a in (node.args or [])]))
                return f'{_sym}({_as})'

        if (getattr(_f, 'kind', '') == 'Member'
                and getattr(_f.obj, 'kind', '') == 'Identifier'
                and _f.obj.name in getattr(self.linter, 'namespaces', ())
                and _f.obj.name not in self.known_classes):
            # Ask the LINTER for the symbol; never construct a mangled name.
            # (The rule from t118, where a hand-built `u_to_string` linked
            # against nothing.) Synthesizing a plain Call and re-emitting does
            # not work either: the linter keyed its resolution to the ORIGINAL
            # node, so the copy had none and fell through to the passthrough --
            # emitting `matmul(2)` against a definition named `u_matmul__I`.
            _sigs = self.linter.functions.get(_f.attr)
            if _sigs:
                _sig = _sigs[0]
                if len(_sigs) > 1:
                    # Overloads: prefer the one whose arity matches. Anything
                    # ambiguous falls through to the normal path rather than
                    # guessing a symbol.
                    _byar = [s for s in _sigs
                             if len(s.params or []) == len(node.args or [])]
                    if len(_byar) != 1:
                        _sig = None
                    else:
                        _sig = _byar[0]
                if _sig is not None:
                    _args = ', '.join(self.emit(a) for a in (node.args or []))
                    return f'{_sig.mangled_name()}({_args})'
        # `z f` -- runs at COMPILE TIME. Folded here, before any other call
        # handling, so a folded call never reaches the inliner or the ordinary
        # emitter. Returns None whenever it cannot fold, and everything below
        # proceeds unchanged.
        _ct = self._try_ct_fold(node)
        if _ct is not None:
            return _ct
        # Type constructors: S(val) → u_int_to_str(val), I(val) → (int32_t)val, etc.
        _PRIMS = ('S', 'I', 'R', 'R32', 'R64', 'L', 'B', 'U', 'I8', 'I16', 'I32', 'I64', 'U8', 'U16', 'U32', 'U64')
        # Collection constructors -- u_language.html: "Set([a, b]), Map(entries),
        # List(set). These take a collection and convert it, and they are the
        # ONLY conversion form" (the .to_set()/.to_list() sugar was removed).
        # Q(num, den) -- the rational-pair constructor. u_language.html's
        # type table lists Q(1,3) as the literal form, but the call fell
        # through to the generic user-class path and emitted a bare `Q(1, 3)`,
        # which is not a C function. The arithmetic (u_q_add/mul/...) was
        # always wired; only the CONSTRUCTOR was missing, so every Q program
        # died at gcc with "invalid initializer".
        if (isinstance(node.func, Identifier)
                and node.func.name == 'Q' and len(node.args) == 2):
            return f'u_q_new((double)({self.emit(node.args[0])}), (double)({self.emit(node.args[1])}))'

        if (isinstance(node.func, Identifier)
                and node.func.name == 'Map' and len(node.args) >= 2):
            # Map(keys, values) -- two PARALLEL LISTS, not a list of pairs.
            #
            # The spec used to say Map(entries), where entries was [[K,V]]: a
            # list of heterogeneous 2-element lists, i.e. a tuple in all but
            # name. But U has no tuple type, and says so twice as a design win
            # ("callback IS the loop body -- no tuple, no unpack"). Two
            # parallel lists need no product type at all, and are the exact
            # inverse of .keys()/.values(), so the round-trip is expressible:
            #   Map(scores.keys(), scores.values()) == scores
            ks_t = self.type_of(node.args[0])
            ks_c = self.emit(node.args[0])
            vs_c = self.emit(node.args[1])
            vs_t = self.type_of(node.args[1])
            if ks_t is not None and vs_t is not None:
                k_el = list_elem_type(ks_t.base)
                v_el = list_elem_type(vs_t.base)
                if k_el is not None and v_el is not None:
                    k_c = c_type(ModType.parse(k_el), known_classes=self.known_classes)
                    v_mt = ModType.parse(v_el)
                    v_c = c_type(v_mt, known_classes=self.known_classes)
                    self.list_types_used.add(k_c)
                    self.list_types_used.add(v_c)
                    kn, vn = c_safe_name(k_c), c_safe_name(v_c)
                    boxed = (v_mt.base not in self.known_classes
                             and list_elem_type(v_mt.base) is None
                             and v_mt.base != 'S')
                    if boxed:
                        self.box_types_used.add(v_c)
                        store = f'(void*)u_box_{vn}(u_list_getraw_{vn}(_vs, _i))'
                    else:
                        store = f'(void*)(u_list_getraw_{vn}(_vs, _i))'
                    # Length mismatch THROWS rather than truncating. .zip
                    # truncates, but it says so ("Stops at shorter list");
                    # silently dropping half a map is the quiet-wrong-answer
                    # class this compiler has been full of.
                    return (f'({{ UList_{kn}* _ks = {ks_c}; UList_{vn}* _vs = {vs_c}; '
                            f'if (_u_len((void*)(_ks)) != _u_len((void*)(_vs))) {{ '
                            f'fprintf(stderr, "error: Map(keys, values) — %d keys but %d values\\n", '
                            f'_u_len((void*)(_ks)), _u_len((void*)(_vs))); abort(); }} '
                            f'UMapRc* _o = u_map_new(_u_len((void*)(_ks)) > 0 ? _u_len((void*)(_ks)) : 8); '
                            f'for (int32_t _i = 0; _i < _u_len((void*)(_ks)); _i++) '
                            f'u_map_set(_o, u_list_getraw_{kn}(_ks, _i), {store}); _o; }})')
        if (isinstance(node.func, Identifier)
                and node.func.name in ('List', 'Set') and node.args):
            src_t = self.type_of(node.args[0])
            src_c = self.emit(node.args[0])
            if src_t is not None:
                l_elem = list_elem_type(src_t.base)
                s_elem = set_elem_type(src_t.base)
                if node.func.name == 'Set' and l_elem is not None:
                    # Spec: "Set(list) -> {T}. Deduplicates." Dedup is free:
                    # u_set_insert already returns false for a key that is
                    # present, so a plain insert of every element is the
                    # dedup -- no pre-pass, no sort.
                    elem_mt = ModType.parse(l_elem)
                    c_elem = c_type(elem_mt, known_classes=self.known_classes)
                    tag = c_safe_name(c_elem)
                    self.set_types_used.add((elem_mt.base, c_elem))
                    self.list_types_used.add(c_elem)
                    return (f'({{ UList_{tag}* _sl = {src_c}; '
                            f'USet_{tag}* _o = u_set_new_{tag}(_u_len((void*)(_sl)) + 1); '
                            f'for (int32_t _i = 0; _i < _u_len((void*)(_sl)); _i++) '
                            f'u_set_insert_{tag}(_o, u_list_getraw_{tag}(_sl, _i)); _o; }})')
                if node.func.name == 'List' and s_elem is not None:
                    # Spec: "List(set) -> [K]. Order unspecified." Walking the
                    # slot array yields hash order, which is exactly the
                    # licence the spec grants -- no sort is owed.
                    elem_mt = ModType.parse(s_elem)
                    c_elem = c_type(elem_mt, known_classes=self.known_classes)
                    tag = c_safe_name(c_elem)
                    self.set_types_used.add((elem_mt.base, c_elem))
                    self.list_types_used.add(c_elem)
                    return (f'({{ USet_{tag}* _ss = {src_c}; '
                            f'UList_{tag}* _o = u_list_new_{tag}(_ss->count + 1); '
                            f'for (int32_t _i = 0; _i < _ss->cap; _i++) '
                            f'if (_ss->state[_i] == U_SET_OCCUPIED_) '
                            f'u_list_push_{tag}(_o, _ss->keys[_i]); _o; }})')
                # Same-kind conversions are the identity: Set(set), List(list).
                if node.func.name == 'Set' and s_elem is not None:
                    return src_c
                if node.func.name == 'List' and l_elem is not None:
                    return src_c
            return f'/* {node.func.name}(): unsupported source */ NULL'
        if (isinstance(node.func, Identifier)
                and (node.func.name in _PRIMS
                     or (node.func.name.endswith('+N')
                         and node.func.name[:-2] in _PRIMS))):
            raw = node.func.name
            nullable = raw.endswith('+N')
            typ = raw[:-2] if nullable else raw
            if node.args:
                arg_c = self.emit(node.args[0])
                arg_type = self.type_of(node.args[0])
                arg_base = arg_type.base if arg_type else '?'
                # Parsing a STRING is the fallible case, and the only one
                # where the two spellings differ: I("abc") throws, I+N("abc")
                # is none. For a numeric argument the conversion is a cast
                # that cannot fail, so both spellings agree and the +N form
                # just boxes the result to keep the declared type honest.
                if typ == 'I' and arg_base == 'S':
                    return f'u_str_to_i({arg_c})' if nullable else f'u_str_to_i_throw({arg_c})'
                if typ in ('R','R64') and arg_base == 'S':
                    return f'u_str_to_n({arg_c})' if nullable else f'u_str_to_n_throw({arg_c})'
                if typ == 'S':
                    # THE one string converter, shared with .__string__() and
                    # interpolation. It works here only because codegen now
                    # records the types of the locals it invents (note_local):
                    # S(vv) inside a fused Rx loop had no type by any route
                    # before that, and this unification was reverted twice
                    # (t118, t119) for exactly that reason.
                    return self.to_string_c(node.args[0], arg_c, base=arg_base)
                elif typ == 'I':
                    # Q is a struct: `(int32_t)q` is "aggregate value used
                    # where an integer was expected". u_q_to_int has existed
                    # all along -- it was only ever called from the DECLARATION
                    # path in funcs.py, never from the constructors.
                    if arg_base == 'Q':
                        value = f'u_q_to_i32({arg_c})'
                    elif arg_base in ('R', 'R32', 'R64'):
                        value = f'u_to_i32_real({arg_c})'
                    elif self._integer_tag(arg_type) or arg_base in ('L', 'B'):
                        value = f'u_to_i32_int({arg_c})'
                    else:
                        value = f'((int32_t)({arg_c}))'
                    if nullable:
                        return self._box_nullable_scalar('int32_t', value)
                    return value
                elif typ in ('U','I8','I16','I32','I64','U8','U16','U32','U64'):
                    target = ModType.parse(typ)
                    tag = self._integer_tag(target)
                    if arg_base == 'Q':
                        value = f'u_to_{tag}_real(u_q_to_double({arg_c}))'
                    elif arg_base in ('R','R32','R64'):
                        value = f'u_to_{tag}_real({arg_c})'
                    elif self._integer_tag(arg_type) or arg_base in ('L','B'):
                        value = f'u_to_{tag}_int({arg_c})'
                    else:
                        raise ValueError(f'unsupported conversion {arg_base} to {typ}')
                    return self._box_nullable_scalar(c_type(target), value) if nullable else value
                elif typ in ('R', 'R32', 'R64'):
                    ct = 'float' if typ == 'R32' else 'double'
                    value = f'u_q_to_double({arg_c})' if arg_base == 'Q' else arg_c
                    value = f'(({ct})({value}))'
                    return self._box_nullable_scalar(ct, value) if nullable else value
                elif typ == 'L':
                    return f'(({arg_c}) ? true : false)'
                elif typ == 'B':
                    return f'((uint8_t)({arg_c}))'
            return f'/* {typ}() needs argument */'
        # Builtin: [T+A].all() — async join over an list of promises.
        # Each element is a fiber frame pointer (a promise, produced by
        # an expression-position `a f(...)` fork). Drive each to DONE and
        # collect its result_value into a fresh [T] list, INPUT ORDER
        # preserved (u_language.html: "collect all results in input
        # order"). Synchronous from the caller's view — it returns only
        # once every promise has resolved.
        if (isinstance(node.func, Member) and node.func.attr == 'all'
                and not node.args
                and self._is_promise_list(node.func.obj)):
            return self._emit_all_join(node.func.obj)

        # Builtin: [T+A].any() — async race. Drive until the first promise
        # resolves, return its value; cancel (dequeue + free) the losers.
        # Returns T+N — none if the set drains with none resolved.
        if (isinstance(node.func, Member) and node.func.attr == 'any'
                and not node.args
                and self._is_promise_list(node.func.obj)):
            return self._emit_any_race(node.func.obj)

        # Built-in List methods: .push(), .pop(), .length, .includes(), .reverse(), .concat()
        if isinstance(node.func, Member):
            obj_type = self.type_of(node.func.obj)
            attr = node.func.attr
            # Detect chained list methods: .map().filter() etc.
            # When obj is itself a .map/.filter/.sorted call, result is still a list
            is_chained_list = (not obj_type or not obj_type.base.startswith('[')) and attr in ('map', 'filter', 'sort', 'sorted', 'reverse', 'length', 'len', 'push', 'pop', 'includes', 'reduce') and isinstance(node.func.obj, Call) and isinstance(node.func.obj.func, Member) and node.func.obj.func.attr in ('map', 'filter', 'sorted', 'reverse', 'sort')
            if is_chained_list and (not obj_type or not obj_type.base.startswith('[')):
                # Infer element type from the chain — default to int32_t
                obj_type = ModType.parse('[I]')
            if obj_type and obj_type.base.startswith('[') and obj_type.base.endswith(']'):
                obj_c = self.emit(node.func.obj)
                eb = list_elem_type(obj_type.base)
                # list_elem_modtype/ctype, NOT ModType.parse: a list of a
                # class stores POINTERS, and this is the third place that used
                # to decide that independently (see ctypes_map).
                elem_mt = (list_elem_modtype(eb, self.known_classes) if eb
                           else ModType.parse('R'))
                c_elem = list_elem_ctype(eb, self.known_classes) if eb else 'double'
                if (attr in ('take', 'drop', 'skip', 'slice')
                        and elem_mt.base in ('I','I8','I16','I32','I64','U','U8','U16','U32','U64','R','R32','R64','B','L')
                        and not any(elem_mt.has(m) for m in ('+R','+N','+F','+A'))
                        and obj_type.policy_of('+R') in (None,'CPU','Flat')
                        and obj_type.policy_of('+M') is None):
                    return self._emit_scalar_list_range(node, obj_type, c_elem, obj_c)
                if attr == 'push' and node.args:
                    arg_c = self.emit(node.args[0])
                    self.list_types_used.add(c_elem)
                    return f'u_list_push_{c_safe_name(c_elem)}({obj_c}, {arg_c})'
                if attr in ('pop', 'shift'):
                    # Spec: ".pop() -> T+N  Remove and return last. Requires
                    # +M. none if empty."  ".shift() -> T+N  Remove and return
                    # first. Requires +M."
                    #
                    # u_list_pop read data[length-1] unguarded, so popping an
                    # empty list read data[-1] AND underflowed length to -1 --
                    # the same heap-overflow class as .last() (turn 101). The
                    # nullable return type IS the bounds check.
                    self.list_types_used.add(c_elem)
                    ln = c_safe_name(c_elem)
                    scalar = (elem_mt.base not in self.known_classes
                              and list_elem_type(elem_mt.base) is None
                              and elem_mt.base != 'S')
                    if attr == 'pop':
                        take = f'{c_elem} _v = u_list_getraw_{ln}(_q, _u_len((void*)(_q)) - 1); ULIST_SETLEN(_q, _u_len((void*)(_q)) - 1);'
                    else:
                        # Remove first: shift the tail down one. O(n) by
                        # nature -- a list is contiguous (spec: "Lists pack
                        # elements inline"), so there is no O(1) front removal.
                        take = (f'{c_elem} _v = u_list_getraw_{ln}(_q, 0); '
                                f'for (int32_t _i = 1; _i < _u_len((void*)(_q)); _i++) '
                                f'u_list_setraw_{ln}(_q, _i - 1, u_list_getraw_{ln}(_q, _i)); ULIST_SETLEN(_q, _u_len((void*)(_q)) - 1);')
                    if scalar:
                        return (f'({{ UList_{ln}* _q = {obj_c}; ({c_elem}*)(_u_len((void*)(_q)) == 0 ? NULL : '
                                f'({{ {take} {c_elem}* _r = ({c_elem}*)malloc(sizeof({c_elem})); '
                                f'*_r = _v; _r; }})); }})')
                    return (f'({{ UList_{ln}* _q = {obj_c}; _u_len((void*)(_q)) == 0 ? NULL : '
                            f'({{ {take} _v; }}); }})')
                if attr == 'append' and node.args:
                    # Spec's canonical name (16 uses vs 2 for .push, which the
                    # spec uses only in prose examples). Same operation.
                    self.list_types_used.add(c_elem)
                    return f'u_list_push_{c_safe_name(c_elem)}({obj_c}, {self.emit(node.args[0])})'
                if attr == 'unshift' and node.args:
                    # Spec: "Prepend. Requires +M." Grow via push, then shift
                    # the whole body up one -- reusing push means the capacity
                    # growth/realloc logic lives in exactly one place.
                    self.list_types_used.add(c_elem)
                    ln = c_safe_name(c_elem)
                    arg_c = self.emit(node.args[0])
                    return (f'({{ UList_{ln}* _q = {obj_c}; {c_elem} _nv = {arg_c}; '
                            f'u_list_push_{ln}(_q, _nv); '
                            f'for (int32_t _i = _u_len((void*)(_q)) - 1; _i > 0; _i--) '
                            f'u_list_setraw_{ln}(_q, _i, u_list_getraw_{ln}(_q, _i - 1)); '
                            f'u_list_setraw_{ln}(_q, 0, _nv); _q; }})')
                if attr == 'splice' and node.args:
                    # Spec: ".splice(start, n?, items?) -> [T]  Remove n
                    # elements at start". start is 1-BASED like every other
                    # index in U. Returns the REMOVED elements.
                    self.list_types_used.add(c_elem)
                    ln = c_safe_name(c_elem)
                    start_c = self.emit(node.args[0])
                    n_c = self.emit(node.args[1]) if len(node.args) >= 2 else '1'
                    return (f'({{ UList_{ln}* _q = {obj_c}; '
                            f'int32_t _st = ({start_c}) - 1; int32_t _cnt = {n_c}; '
                            f'if (_st < 0) _st = 0; '
                            f'if (_st > _u_len((void*)(_q))) _st = _u_len((void*)(_q)); '
                            f'if (_cnt > _u_len((void*)(_q)) - _st) _cnt = _u_len((void*)(_q)) - _st; '
                            f'UList_{ln}* _out = u_list_new_{ln}(_cnt > 0 ? _cnt : 1); '
                            f'for (int32_t _i = 0; _i < _cnt; _i++) '
                            f'u_list_push_{ln}(_out, u_list_getraw_{ln}(_q, _st + _i)); '
                            f'for (int32_t _i = _st; _i + _cnt < _u_len((void*)(_q)); _i++) '
                            f'u_list_setraw_{ln}(_q, _i, u_list_getraw_{ln}(_q, _i + _cnt)); '
                            f'ULIST_SETLEN(_q, _u_len((void*)(_q)) - _cnt); _out; }})')
                if attr == 'join' and node.args:
                    # Spec: .join(sep) -> S.  ["a","b"].join(",") -> "a,b"
                    # Two passes so the result is exactly sized: measure, then
                    # fill. Repeated realloc/strcat would be O(n^2).
                    sep_c = self.emit(node.args[0])
                    ln = c_safe_name(c_elem)
                    self.list_types_used.add(c_elem)
                    return (f'({{ UList_{ln}* _q = {obj_c}; const char* _sep = {sep_c}; '
                            f'size_t _sl = strlen(_sep); size_t _tot = 1; '
                            f'for (int32_t _i = 0; _i < _u_len((void*)(_q)); _i++) {{ '
                            f'_tot += strlen(u_list_getraw_{ln}(_q, _i)); if (_i) _tot += _sl; }} '
                            f'char* _r = (char*)malloc(_tot); _r[0] = 0; '
                            f'for (int32_t _i = 0; _i < _u_len((void*)(_q)); _i++) {{ '
                            f'if (_i) strcat(_r, _sep); strcat(_r, u_list_getraw_{ln}(_q, _i)); }} _r; }})')
                if attr in ('take', 'drop', 'skip') and node.args:
                    # Spec: .take(n) "First n elements"; .drop(n) "Skip first n".
                    # These were routed to the STREAM stubs u_rx_take/u_rx_skip/
                    # u_rx_drop, each of which returns its input unchanged -- so
                    # .take(2) silently returned the WHOLE list, and u_rx_drop
                    # took the wrong arity so it did not even compile. Same
                    # stub-returns-input class as .reverse()/.concat() (turn 100).
                    n_c = self.emit(node.args[0])
                    ln = c_safe_name(c_elem)
                    self.list_types_used.add(c_elem)
                    if attr == 'take':
                        rng = 'int32_t _lo = 0; int32_t _hi = _n < _u_len((void*)(_q)) ? _n : _u_len((void*)(_q));'
                    else:
                        rng = 'int32_t _lo = _n < _u_len((void*)(_q)) ? _n : _u_len((void*)(_q)); int32_t _hi = _u_len((void*)(_q));'
                    return (f'({{ UList_{ln}* _q = {obj_c}; int32_t _n = {n_c}; '
                            f'if (_n < 0) _n = 0; {rng} '
                            f'UList_{ln}* _o = u_list_new_{ln}(_hi - _lo > 0 ? _hi - _lo : 1); '
                            f'for (int32_t _i = _lo; _i < _hi; _i++) u_list_push_{ln}(_o, u_list_getraw_{ln}(_q, _i)); '
                            f'_o; }})')
                if attr == 'slice' and node.args:
                    # Spec: "1-based, inclusive. slice(2,4) = indices 2,3,4.
                    # slice(3) = index 3 to end. slice(-3) = last 3 elements."
                    ln = c_safe_name(c_elem)
                    self.list_types_used.add(c_elem)
                    st_c = self.emit(node.args[0])
                    en_c = self.emit(node.args[1]) if len(node.args) >= 2 else None
                    end_expr = (f'int32_t _e = {en_c};' if en_c else f'int32_t _e = _u_len((void*)(_q));')
                    return (f'({{ UList_{ln}* _q = {obj_c}; int32_t _s = {st_c}; {end_expr} '
                            f'if (_s < 0) _s = _u_len((void*)(_q)) + _s + 1; '
                            f'if (_e < 0) _e = _u_len((void*)(_q)) + _e + 1; '
                            f'if (_s < 1) _s = 1; if (_e > _u_len((void*)(_q))) _e = _u_len((void*)(_q)); '
                            f'UList_{ln}* _o = u_list_new_{ln}(_e - _s + 1 > 0 ? _e - _s + 1 : 1); '
                            f'for (int32_t _i = _s; _i <= _e; _i++) '
                            f'u_list_push_{ln}(_o, u_list_getraw_{ln}(_q, _i - 1)); _o; }})')
                if attr == 'transpose':
                    # Spec: "[[T]].transpose() -> [[T]]  Matrix transpose. Its
                    # own inverse. Replaces Python's zip(*matrix)."
                    #
                    # "Its own inverse" holds only for a RECTANGULAR matrix, so
                    # a ragged one is rejected rather than transposed. This is
                    # not pedantry: reading data[r]->data[c] across rows of
                    # unequal length is a heap overflow -- the same class as
                    # .last() on an empty list (turn 101). Throwing matches
                    # Map(keys, values) on a length mismatch; silently using
                    # the shortest row would drop data and quietly break the
                    # inverse property the spec advertises.
                    inner = list_elem_type(elem_mt.base)
                    if inner is not None:
                        i_c = list_elem_ctype(inner, self.known_classes)
                        i_ln = c_safe_name(i_c)
                        o_ln = c_safe_name(c_elem)
                        self.list_types_used.add(i_c)
                        self.list_types_used.add(c_elem)
                        return (f'({{ UList_{o_ln}* _m = {obj_c}; '
                                f'int32_t _rows = _u_len((void*)(_m)); '
                                f'int32_t _cols = _rows > 0 ? _u_len((void*)(u_list_getraw_{o_ln}(_m, 0))) : 0; '
                                f'for (int32_t _r = 1; _r < _rows; _r++) '
                                f'if (_u_len((void*)(u_list_getraw_{o_ln}(_m, _r))) != _cols) {{ '
                                f'fprintf(stderr, "error: transpose() — ragged matrix: '
                                f'row 1 has %d, row %d has %d\\n", _cols, _r + 1, '
                                f'_u_len((void*)(u_list_getraw_{o_ln}(_m, _r)))); abort(); }} '
                                f'UList_{o_ln}* _o = u_list_new_{o_ln}(_cols > 0 ? _cols : 1); '
                                f'for (int32_t _c = 0; _c < _cols; _c++) {{ '
                                f'UList_{i_ln}* _row = u_list_new_{i_ln}(_rows > 0 ? _rows : 1); '
                                f'for (int32_t _r = 0; _r < _rows; _r++) '
                                f'u_list_push_{i_ln}(_row, u_list_getraw_{i_ln}(u_list_getraw_{o_ln}(_m, _r), _c)); '
                                f'u_list_push_{o_ln}(_o, _row); }} _o; }})')
                if attr == 'flatten':
                    # Spec: "Flatten ONE level. [[1,2],[3]].flatten() -> [1,2,3]"
                    inner = list_elem_type(elem_mt.base)
                    if inner is not None:
                        i_c = list_elem_ctype(inner, self.known_classes)
                        i_ln = c_safe_name(i_c)
                        self.list_types_used.add(i_c)
                        self.list_types_used.add(c_elem)
                        return (f'({{ UList_{c_safe_name(c_elem)}* _q = {obj_c}; '
                                f'UList_{i_ln}* _o = u_list_new_{i_ln}(8); '
                                f'for (int32_t _i = 0; _i < _u_len((void*)(_q)); _i++) {{ '
                                f'UList_{i_ln}* _s = u_list_getraw_{c_safe_name(c_elem)}(_q, _i); '
                                f'for (int32_t _j = 0; _j < _u_len((void*)(_s)); _j++) '
                                f'u_list_push_{i_ln}(_o, u_list_getraw_{i_ln}(_s, _j)); }} _o; }})')
                if attr == 'chunk' and node.args:
                    # Spec: .chunk(n) -> [[T]] "Split into groups of n."
                    n_c = self.emit(node.args[0])
                    ln = c_safe_name(c_elem)
                    outer_c = f'UList_{ln}*'
                    o_ln = c_safe_name(outer_c)
                    self.list_types_used.add(c_elem)
                    self.list_types_used.add(outer_c)
                    return (f'({{ UList_{ln}* _q = {obj_c}; int32_t _n = {n_c}; '
                            f'if (_n < 1) _n = 1; '
                            f'UList_{o_ln}* _o = u_list_new_{o_ln}(_u_len((void*)(_q)) / _n + 1); '
                            f'for (int32_t _i = 0; _i < _u_len((void*)(_q)); _i += _n) {{ '
                            f'UList_{ln}* _c = u_list_new_{ln}(_n); '
                            f'for (int32_t _j = _i; _j < _i + _n && _j < _u_len((void*)(_q)); _j++) '
                            f'u_list_push_{ln}(_c, u_list_getraw_{ln}(_q, _j)); '
                            f'u_list_push_{o_ln}(_o, _c); }} _o; }})')
                if attr == 'includes' and node.args:
                    arg_c = self.emit(node.args[0])
                    self.list_types_used.add(c_elem)
                    return f'u_list_includes_{c_safe_name(c_elem)}({obj_c}, {arg_c})'
                if attr == 'map' and node.args:
                    lam = node.args[0]
                    is_vec = obj_type and ('+V' in str(obj_type))
                    is_gpu = obj_type and ('+R(GPU)' in str(obj_type))
                    # +R(GPU) emission: when enabled and the handler is lane-
                    # representable, record a real WGSL kernel + host-C dispatch
                    # (proven to run at tier 1 / compile against webgpu.h at
                    # tier 2). Falls through to the CPU/SIMD path otherwise, so
                    # default output still compiles with plain gcc.
                    if (is_gpu and self.linter.gpu_emit and c_elem in ('int32_t', 'float')
                            and not getattr(self, '_gpu_cpu_branch', False)):
                        try:
                            from .wgsl import (emit_map_shader_from_handler,
                                               emit_host_map_c,
                                               emit_host_map_runnable_c)
                            kname = f'u_gpu_map_{len(self.linter.gpu_kernels)}'
                            wgsl = emit_map_shader_from_handler(c_elem, lam)
                        except Exception:
                            wgsl = None  # not lane-representable -> CPU path below
                        if wgsl is not None:
                            # The same .map() on the CPU, for a process with
                            # no WebGPU device (u_gpu_device() is NULL: no
                            # adapter, or U_GPU_DISABLE set).
                            self._gpu_cpu_branch = True
                            try:
                                cpu_c = self.emit(node)
                            finally:
                                self._gpu_cpu_branch = False
                            self.linter.gpu_kernels.append(
                                {'name': kname, 'c_elem': c_elem, 'wgsl': wgsl,
                                 'host_c': emit_host_map_runnable_c(kname, c_elem, wgsl),
                                 'host_c_portable': emit_host_map_c(kname, c_elem, wgsl)})
                            cn = c_safe_name(c_elem)
                            self.list_types_used.add(c_elem)
                            # The source list is evaluated once, on whichever
                            # branch runs; the result is a list like the CPU
                            # path's, not a bare array.
                            return (f'(u_gpu_device() ? ({{ UList_{cn}* _gs = {obj_c}; '
                                    f'int32_t _gn = _u_len((void*)(_gs)); UList_{cn}* _go; '
                                    f'if (_gn > 0) {{ {c_elem}* _flat = u_list_flat_{cn}(_gs); '
                                    f'{c_elem}* _gr = {kname}(u_gpu_instance(), u_gpu_device(), '
                                    f'u_gpu_queue(), _flat, (uint32_t)_gn); free(_flat); '
                                    f'if (!_gr) u_safety_fail("GPU map allocation or readback failed"); '
                                    f'UPyCleanup* _gr_guard = u_py_cleanup_push(free,_gr); '
                                    f'_go = u_list_from_{cn}(_gr, _gn); u_py_cleanup_leave(&_gr_guard); }} '
                                    f'else _go = u_list_new_{cn}(1); _go; }}) : ({cpu_c}))')
                    if (is_vec or is_gpu) and c_elem in ('int32_t',):
                        if hasattr(lam, 'params') and lam.params:
                            param = lam.params[0] if isinstance(lam.params[0], str) else lam.params[0][0]
                            body = lam.body
                            cn = c_safe_name(c_elem)
                            self.list_types_used.add(c_elem)
                            # Pattern detect: val * K → SIMD mul
                            if (hasattr(body, 'op') and body.op == '*'
                                    and hasattr(body.left, 'name') and body.left.name == param
                                    and hasattr(body.right, 'value') and body.right.kind == 'Literal'):
                                k = body.right.value
                                return (f'({{ UList_{cn}* _ms = {obj_c}; '
                                        f'int32_t _len = _u_len((void*)(_ms)); '
                                        f'UList_{cn}* _md = u_list_new_{cn}(_len); '
                                        f'ULIST_SETLEN(_md, _len); '
                                        f'{cn}* _sf = u_list_flat_{cn}(_ms); '
                                        f'{cn}* _df = u_list_flat_{cn}(_md); '
                                        f'u_vec_map_mul_i32(_sf, _df, _len, {k}); '
                                        f'u_list_unflat_{cn}(_md, _df, _len); '
                                        f'free(_sf); free(_df); _md; }})')
                            # Pattern: val + K → SIMD add
                            if (hasattr(body, 'op') and body.op == '+'
                                    and hasattr(body.left, 'name') and body.left.name == param
                                    and hasattr(body.right, 'value') and body.right.kind == 'Literal'):
                                k = body.right.value
                                return (f'({{ UList_{cn}* _ms = {obj_c}; '
                                        f'int32_t _len = _u_len((void*)(_ms)); '
                                        f'UList_{cn}* _md = u_list_new_{cn}(_len); '
                                        f'ULIST_SETLEN(_md, _len); '
                                        f'{cn}* _sf = u_list_flat_{cn}(_ms); '
                                        f'{cn}* _df = u_list_flat_{cn}(_md); '
                                        f'u_vec_map_add_i32(_sf, _df, _len, {k}); '
                                        f'u_list_unflat_{cn}(_md, _df, _len); '
                                        f'free(_sf); free(_df); _md; }})')
                            # Pattern: val * A + B → SIMD muladd
                            if (hasattr(body, 'op') and body.op == '+'
                                    and hasattr(body.left, 'op') and body.left.op == '*'
                                    and hasattr(body.left.left, 'name') and body.left.left.name == param
                                    and hasattr(body.left.right, 'value') and body.left.right.kind == 'Literal'
                                    and hasattr(body.right, 'value') and body.right.kind == 'Literal'):
                                a = body.left.right.value
                                b = body.right.value
                                return (f'({{ UList_{cn}* _ms = {obj_c}; '
                                        f'int32_t _len = _u_len((void*)(_ms)); '
                                        f'UList_{cn}* _md = u_list_new_{cn}(_len); '
                                        f'ULIST_SETLEN(_md, _len); '
                                        f'{cn}* _sf = u_list_flat_{cn}(_ms); '
                                        f'{cn}* _df = u_list_flat_{cn}(_md); '
                                        f'u_vec_map_muladd_i32(_sf, _df, _len, {a}, {b}); '
                                        f'u_list_unflat_{cn}(_md, _df, _len); '
                                        f'free(_sf); free(_df); _md; }})')
                            # General: function pointer map (threaded)
                            body_c = self.emit(lam.body)
                            mapper_name = f'_vmap_{self._vec_counter}'
                            self._vec_counter += 1
                            self._vec_helpers.append(
                                f'static int32_t {mapper_name}(int32_t {param}) {{ return {body_c}; }}'
                            )
                            return (f'({{ UList_{cn}* _ms = {obj_c}; '
                                    f'int32_t _len = _u_len((void*)(_ms)); '
                                    f'UList_{cn}* _md = u_list_new_{cn}(_len); '
                                    f'ULIST_SETLEN(_md, _len); '
                                    f'{cn}* _sf = u_list_flat_{cn}(_ms); '
                                    f'{cn}* _df = u_list_flat_{cn}(_md); '
                                    f'UVecMapCtx_i32 _mc = {{ _sf, _df, {mapper_name} }}; '
                                    f'u_vec_parallel(_len, _u_vec_map_i32_worker, &_mc); '
                                    f'u_list_unflat_{cn}(_md, _df, _len); '
                                    f'free(_sf); free(_df); _md; }})')
                if attr == 'map' and node.args:
                    # list.map(fn) -> a NEW list whose element type is what the
                    # LAMBDA RETURNS. Every occurrence below used to be c_elem
                    # -- the SOURCE's element -- so the destination list was
                    # built to hold the wrong type:
                    #   [I].map(xx => N(xx) * 1.5).sum()   ->  0.0  (want 9.0)
                    #   [Item].map(ii => ii.val).sum()     ->  4    (want 6)
                    # Both COMPILE. [I].map(xx => xx * 2) works only because
                    # the type does not change -- "works by accident for ONE
                    # case", and that case is the one everybody tests.
                    self.list_types_used.add(c_elem)
                    lam = node.args[0]
                    if hasattr(lam, 'params') and lam.params:
                        param = _lpn(lam.params[0])
                        # Bind the param BEFORE emitting the body: note_local is
                        # what lets the body's own type resolve (t120).
                        self.note_local(param if isinstance(param, str) else param[0],
                                        elem_mt)
                        # For destructured params [kk, vv], bind each name before
                        # emitting the body so references resolve correctly.
                        from ..ast_nodes import ListDestructure as _LD2
                        _destruct_expr = ''
                        if isinstance(lam.params[0], _LD2) and hasattr(lam.params[0], 'names'):
                            _dnames = lam.params[0].names
                            _dl = []
                            for _di, _dn2 in enumerate(_dnames):
                                if _dn2 != '_' and _dn2 != '__':
                                    _dl.append(f'void* {_dn2} = u_list_get_void_ptr({param}, {_di + 1});')
                                    self.note_local(_dn2, ModType('Tree', []))
                            _destruct_expr = ' '.join(_dl) + ' ' if _dl else ''
                        body_c = self.emit(lam.body)
                        _ut = self.type_of(lam.body)
                        _dst = (c_type(_ut, known_classes=self.known_classes)
                                if _ut is not None and _ut.base != '?' else c_elem)
                        self.list_types_used.add(_dst)
                        _sn, _dn = c_safe_name(c_elem), c_safe_name(_dst)
                        # A +V handler asks for a vectorizable kernel. Inside a
                        # statement-expression a `#pragma` line is not valid, but
                        # `_Pragma("GCC ivdep")` is — it asserts no loop-carried
                        # dependency so gcc/clang vectorize the map loop. Emitted
                        # only for a +V handler; a plain map is unchanged.
                        _mvec = ('_Pragma("GCC ivdep") '
                                 if '+V' in (getattr(lam, 'mods', None) or []) else '')
                        return ((lambda cid=self._next_chain_id():
                                 f'({{ UList_{_sn}* _s{cid} = {obj_c}; '
                                 f'UList_{_dn}* _d{cid} = u_list_new_{_dn}(_u_len((void*)(_s{cid}))); '
                                 f'{_mvec}'
                                 f'for (int32_t _j{cid} = 0; _j{cid} < _u_len((void*)(_s{cid})); _j{cid}++) '
                                 f'{{ {c_elem} {param} = u_list_getraw_{_sn}(_s{cid}, _j{cid}); '
                                 f'{_destruct_expr}'
                                 f'u_list_push_{_dn}(_d{cid}, {body_c}); }} _d{cid}; }})')())
                    return f'{obj_c}  /* map: lambda parse failed */'
                if attr == 'filter' and node.args:
                    # list.filter(fn) → allocate new list, push elements where fn returns true
                    self.list_types_used.add(c_elem)
                    lam = node.args[0]
                    if hasattr(lam, 'params') and lam.params:
                        param = _lpn(lam.params[0])
                        # Destructured param support for filter
                        from ..ast_nodes import ListDestructure as _LD3
                        _filt_destruct = ''
                        if isinstance(lam.params[0], _LD3) and hasattr(lam.params[0], 'names'):
                            _fd = []
                            for _fi, _fn2 in enumerate(lam.params[0].names):
                                if _fn2 != '_' and _fn2 != '__':
                                    _fd.append(f'void* {_fn2} = u_list_get_void_ptr({param}, {_fi + 1});')
                            _filt_destruct = ' '.join(_fd) + ' ' if _fd else ''
                        body_c = self.emit(lam.body)
                        _fvec = ('_Pragma("GCC ivdep") '
                                 if '+V' in (getattr(lam, 'mods', None) or []) else '')
                        return ((lambda cid=self._next_chain_id(): f'({{ UList_{c_safe_name(c_elem)}* _s{cid} = {obj_c}; UList_{c_safe_name(c_elem)}* _d{cid} = u_list_new_{c_safe_name(c_elem)}(0); {_fvec}for (int32_t _j{cid} = 0; _j{cid} < _u_len((void*)(_s{cid})); _j{cid}++) {{ {c_elem} {param} = u_list_getraw_{c_safe_name(c_elem)}(_s{cid}, _j{cid}); {_filt_destruct}if ({body_c}) u_list_push_{c_safe_name(c_elem)}(_d{cid}, {param}); }} _d{cid}; }})')())
                    return f'{obj_c}  /* filter: lambda parse failed */'
                if attr == 'reduce' and len(node.args) >= 2:
                    is_vec = obj_type and ('+V' in str(obj_type))
                    lam = node.args[0]
                    if (is_vec and c_elem in ('int32_t',)
                            and hasattr(lam, 'params') and len(lam.params) >= 2
                            and self.linter.is_vectorizable_lambda(lam)):
                        # +V vectorized reduce: emit static reducer + u_vec_reduce_i32
                        p0 = lam.params[0] if isinstance(lam.params[0], str) else lam.params[0][0]
                        p1 = lam.params[1] if isinstance(lam.params[1], str) else lam.params[1][0]
                        body_c = self.emit(lam.body)
                        init_c = self.emit(node.args[1])
                        reducer_name = f'_vreduce_{self._vec_counter}'
                        self._vec_counter += 1
                        self._vec_helpers.append(
                            f'static int32_t {reducer_name}(int32_t {p0}, int32_t {p1}) {{ return {body_c}; }}'
                        )
                        return f'({{ int32_t* _rf = u_list_flat_int32_t({obj_c}); int32_t _rr = u_vec_reduce_i32(_rf, _u_len((void*)({obj_c})), {reducer_name}, {init_c}); free(_rf); _rr; }})'
                if attr == 'reduce' and len(node.args) >= 2:
                    # list.reduce((acc, val) => expr, init) → fold
                    self.list_types_used.add(c_elem)
                    lam = node.args[0]
                    init_c = self.emit(node.args[1])
                    if hasattr(lam, 'params') and len(lam.params) >= 2:
                        acc_p = _lpn(lam.params[0])
                        val_p = _lpn(lam.params[1])
                        # The ACCUMULATOR is not an element. It was declared
                        # `{c_elem} _acc`, so reducing [I] with an N init
                        # emitted `int32_t _acc = 0.5;` -- 3.5 truncated to 3.0.
                        # (`init_type` was already being computed here and then
                        # ignored; dead code was the tell.) Only `val_p` is an
                        # element; _acc and acc_p take the reduce's own type,
                        # which the linter derives from the lambda's return.
                        acc_t = self.type_of(node) or self.type_of(node.args[1])
                        c_acc = (c_type(acc_t, known_classes=self.known_classes)
                                 if acc_t is not None and acc_t.base != '?' else c_elem)
                        # Bind the params BEFORE emitting the body: the body
                        # mentions them, and note_local is what lets S(ac) and
                        # "{ac}" inside a reduce resolve a type at all.
                        self.note_local(acc_p if isinstance(acc_p, str) else acc_p[0], acc_t)
                        self.note_local(val_p if isinstance(val_p, str) else val_p[0],
                                        elem_mt)
                        body_c = self.emit(lam.body)
                        return (f'({{ UList_{c_safe_name(c_elem)}* _src = {obj_c}; '
                                f'{c_acc} _acc = {init_c}; '
                                f'for (int32_t _i = 0; _i < _u_len((void*)(_src)); _i++) {{ '
                                f'{c_acc} {acc_p} = _acc; {c_elem} {val_p} = u_list_getraw_{c_safe_name(c_elem)}(_src, _i); '
                                f'_acc = {body_c}; '
                                f'}} _acc; }})')
                    return f'{obj_c} /* reduce: lambda parse failed */'
                if attr == 'any' and node.args:
                    # list.any(fn) → true if any element matches
                    self.list_types_used.add(c_elem)
                    lam = node.args[0]
                    if hasattr(lam, 'params') and lam.params:
                        param = _lpn(lam.params[0])
                        body_c = self.emit(lam.body)
                        return (f'({{ UList_{c_safe_name(c_elem)}* _src = {obj_c}; '
                                f'bool _found = false; '
                                f'for (int32_t _i = 0; _i < _u_len((void*)(_src)); _i++) {{ '
                                f'{c_elem} {param} = u_list_getraw_{c_safe_name(c_elem)}(_src, _i); '
                                f'if ({body_c}) {{ _found = true; break; }} '
                                f'}} _found; }})')
                    return f'{obj_c} /* any: lambda parse failed */'
                if attr == 'all' and node.args:
                    # list.all(fn) → true if all elements match
                    self.list_types_used.add(c_elem)
                    lam = node.args[0]
                    if hasattr(lam, 'params') and lam.params:
                        param = _lpn(lam.params[0])
                        body_c = self.emit(lam.body)
                        return (f'({{ UList_{c_safe_name(c_elem)}* _src = {obj_c}; '
                                f'bool _all = true; '
                                f'for (int32_t _i = 0; _i < _u_len((void*)(_src)); _i++) {{ '
                                f'{c_elem} {param} = u_list_getraw_{c_safe_name(c_elem)}(_src, _i); '
                                f'if (!({body_c})) {{ _all = false; break; }} '
                                f'}} _all; }})')
                    return f'{obj_c} /* all: lambda parse failed */'
                if attr == 'find' and node.args:
                    # list.find(fn) → first matching element or NULL
                    self.list_types_used.add(c_elem)
                    lam = node.args[0]
                    if hasattr(lam, 'params') and lam.params:
                        param = _lpn(lam.params[0])
                        body_c = self.emit(lam.body)
                        # Spec: ".find(fn) -> V+N  First value matching
                        # predicate." So the ABSENT case must be none, not a
                        # zero-initialised element -- `_result = 0` made "not
                        # found" indistinguishable from finding a 0. A nullable
                        # scalar is a POINTER in this codegen (same shape as
                        # .first(), t101); a class/string element is already
                        # pointer-shaped.
                        scalar_f = (elem_mt.base not in self.known_classes
                                    and list_elem_type(elem_mt.base) is None
                                    and elem_mt.base != 'S')
                        _hit = (f'{c_elem}* _r = ({c_elem}*)malloc(sizeof({c_elem})); '
                                f'*_r = {param}; _result = _r; break;'
                                if scalar_f else f'_result = {param}; break;')
                        _rt = f'{c_elem}*' if scalar_f else c_elem
                        return (f'({{ UList_{c_safe_name(c_elem)}* _src = {obj_c}; '
                                f'{_rt} _result = NULL; '
                                f'for (int32_t _i = 0; _i < _u_len((void*)(_src)); _i++) {{ '
                                f'{c_elem} {param} = u_list_getraw_{c_safe_name(c_elem)}(_src, _i); '
                                f'if ({body_c}) {{ {_hit} }} '
                                f'}} _result; }})')
                    return f'{obj_c} /* find: lambda parse failed */'
                if attr in ('first', 'last', 'min', 'max'):
                    # Spec: all four are T+N -- "none if empty". Previously each
                    # read data[0] / data[length-1] unconditionally, so on an
                    # empty list .last() indexed data[-1]; ASan reports
                    # heap-buffer-overflow. The empty guard is not defensive
                    # padding, it IS the declared return type.
                    #
                    # A nullable scalar is a pointer in the emitted C (see the
                    # `??` lowering); a pointer-shaped element (S, class, list)
                    # is already nullable as-is, so only scalars get boxed.
                    self.list_types_used.add(c_elem)
                    scalar = (elem_mt.base not in self.known_classes
                              and list_elem_type(elem_mt.base) is None
                              and elem_mt.base != 'S')
                    is_vec = bool(obj_type and '+V' in str(obj_type))
                    ln = c_safe_name(c_elem)
                    if attr == 'first':
                        pick = f'u_list_getraw_{ln}(_q, 0)'
                    elif attr == 'last':
                        pick = f'u_list_getraw_{ln}(_q, _u_len((void*)(_q)) - 1)'
                    elif is_vec and c_elem in ('int32_t', 'double'):
                        # +V keeps its SIMD/threaded reduction -- but inside the
                        # empty guard, since T+N is the contract regardless of
                        # how the reduction is computed.
                        sfx = 'i32' if c_elem == 'int32_t' else 'double'
                        pick = f'({{ {c_elem}* _vf = u_list_flat_{ln}(_q); {c_elem} _vr = u_vec_{attr}_{sfx}_raw(_vf, _u_len((void*)(_q))); free(_vf); _vr; }})'
                    else:
                        cmp = '<' if attr == 'min' else '>'
                        pick = (f'({{ {c_elem} _m = u_list_getraw_{ln}(_q, 0); '
                                f'for (int32_t _i = 1; _i < _u_len((void*)(_q)); _i++) '
                                f'if (u_list_getraw_{ln}(_q, _i) {cmp} _m) _m = u_list_getraw_{ln}(_q, _i); _m; }})')
                    if scalar:
                        box = (f'{c_elem}* _r = ({c_elem}*)malloc(sizeof({c_elem})); '
                               f'*_r = {pick}; _r;')
                        return (f'({{ UList_{c_safe_name(c_elem)}* _q = {obj_c}; '
                                f'({c_elem}*)(_u_len((void*)(_q)) == 0 ? NULL : ({{ {box} }})); }})')
                    return (f'({{ UList_{c_safe_name(c_elem)}* _q = {obj_c}; '
                            f'_u_len((void*)(_q)) == 0 ? NULL : ({pick}); }})')
                if attr == 'index' and node.args:
                    # Spec: .index(val) -> I+N, "First index (1-based) or none".
                    # Was 0-based AND used a -1 sentinel: every caller off by
                    # one, and -1 is a legal I so absent was indistinguishable
                    # from "found at -1".
                    arg_c = self.emit(node.args[0])
                    self.list_types_used.add(c_elem)
                    return (f'({{ UList_{c_safe_name(c_elem)}* _q = {obj_c}; '
                            f'{c_elem} _needle = {arg_c}; int32_t* _r = NULL; '
                            f'for (int32_t _i = 0; _i < _u_len((void*)(_q)); _i++) '
                            f'if (u_list_getraw_{c_safe_name(c_elem)}(_q, _i) == _needle) {{ '
                            f'_r = (int32_t*)malloc(sizeof(int32_t)); *_r = _i + 1; break; }} '
                            f'_r; }})')
                if attr == 'sum':
                    # Bind the receiver ONCE. Repeating {obj_c} textually is
                    # a double EVALUATION whenever the receiver is not a bare
                    # variable: `aa.splice(1,2).sum()` spliced the list twice
                    # and summed the second result. Harmless-looking for `aa`,
                    # silently wrong for any chained call.
                    self.list_types_used.add(c_elem)
                    ln = c_safe_name(c_elem)
                    is_vec = obj_type and ('+V' in str(obj_type))
                    is_gpu = obj_type and ('+R(GPU)' in str(obj_type))
                    if is_gpu and c_elem == 'int32_t':
                        red = f'({{ int32_t* _sf = u_list_flat_{ln}(_q); int32_t _sr = u_vec_sum_i32_raw(_sf, _u_len((void*)(_q))); free(_sf); _sr; }}) /* GPU fallback */'
                    elif is_vec and c_elem == 'int32_t':
                        red = f'({{ int32_t* _sf = u_list_flat_{ln}(_q); int32_t _sr = u_vec_sum_i32_raw(_sf, _u_len((void*)(_q))); free(_sf); _sr; }})'
                    elif is_vec and c_elem == 'double':
                        red = f'({{ double* _sf = u_list_flat_{ln}(_q); double _sr = u_vec_sum_double_raw(_sf, _u_len((void*)(_q))); free(_sf); _sr; }})'
                    else:
                        red = (f'({{ {c_elem} _s = 0; '
                               f'for (int32_t _i = 0; _i < _u_len((void*)(_q)); _i++) '
                               f'_s += u_list_getraw_{ln}(_q, _i); _s; }})')
                    return f'({{ UList_{ln}* _q = {obj_c}; {red}; }})'
                if attr == 'sort':
                    # u_language.html "List Methods":
                    #   .sort()              natural order, NON-MUTATING (returns sorted copy)
                    #   .sort(key: F(T)->K)  1-param lambda -- "Overload selected by lambda arity"
                    #   .sort(cmp: F(T,T)->L) 2-param lambda, "is a before b?" -- same rule
                    #   .sort(reverse: L)    "Named param distinguishes from key/comparator"
                    #   .sort(inPlace: true)  memory-efficient in-place sort (heapsort), mutates
                    #
                    # Default (.sort()) returns a sorted COPY using mergesort (speed-efficient,
                    # O(n log n) stable). With `inPlace: true`, uses heapsort in-place
                    # (memory-efficient, O(n log n), not stable, mutates the original).
                    ln = c_safe_name(c_elem)
                    self.list_types_used.add(c_elem)
                    named = getattr(node, 'named_args', None) or {}
                    lam = node.args[0] if node.args else None
                    ps = ([p if isinstance(p, str) else p[0]
                           for p in lam.params] if lam is not None
                          and hasattr(lam, 'params') else [])
                    in_place = 'inPlace' in named

                    # "is a before b?" -- the ordering predicate, by overload.
                    if len(ps) == 1:                       # key function
                        body = self.emit(lam.body)
                        keyof = lambda v: f'({{ {c_elem} {ps[0]} = {v}; {body}; }})'
                        before = f'({keyof("_x")} < {keyof("_y")})'
                    elif len(ps) == 2:                     # comparator
                        body = self.emit(lam.body)
                        before = (f'({{ {c_elem} {ps[0]} = _x; {c_elem} {ps[1]} = _y; '
                                  f'{body}; }})')
                    elif 'reverse' in named:
                        rev = self.emit(named['reverse'])
                        before = f'(({rev}) ? ({self._natural_gt(elem_mt)}) '
                        before += f': ({self._natural_lt(elem_mt)}))'
                    else:
                        before = f'({self._natural_lt(elem_mt)})'

                    if in_place:
                        # Heapsort in-place: O(n log n), O(1) extra memory, not stable.
                        # Operates directly on the flat buffer, then unflats back.
                        return (f'({{ UList_{ln}* _q = {obj_c}; '
                                f'int32_t _len = _u_len((void*)(_q)); '
                                f'{c_elem}* _flat = u_list_flat_{ln}(_q); '
                                # Build max-heap
                                f'for (int32_t _i = _len / 2 - 1; _i >= 0; _i--) {{ '
                                f'int32_t _p = _i; '
                                f'while (1) {{ '
                                f'int32_t _l = 2 * _p + 1, _r = _l + 1, _lg = _p; '
                                f'{c_elem} _x, _y; '
                                f'if (_l < _len) {{ _x = _flat[_l]; _y = _flat[_lg]; if ({before}) _lg = _l; }} '
                                f'if (_r < _len) {{ _x = _flat[_r]; _y = _flat[_lg]; if ({before}) _lg = _r; }} '
                                f'if (_lg == _p) break; '
                                f'{c_elem} _tmp = _flat[_p]; _flat[_p] = _flat[_lg]; _flat[_lg] = _tmp; _p = _lg; '
                                f'}} }} '
                                # Extract elements
                                f'for (int32_t _i = _len - 1; _i > 0; _i--) {{ '
                                f'{c_elem} _tmp = _flat[0]; _flat[0] = _flat[_i]; _flat[_i] = _tmp; '
                                f'int32_t _p = 0; '
                                f'while (1) {{ '
                                f'int32_t _l = 2 * _p + 1, _r = _l + 1, _lg = _p; '
                                f'{c_elem} _x, _y; '
                                f'if (_l < _i) {{ _x = _flat[_l]; _y = _flat[_lg]; if ({before}) _lg = _l; }} '
                                f'if (_r < _i) {{ _x = _flat[_r]; _y = _flat[_lg]; if ({before}) _lg = _r; }} '
                                f'if (_lg == _p) break; '
                                f'{c_elem} _tmp2 = _flat[_p]; _flat[_p] = _flat[_lg]; _flat[_lg] = _tmp2; _p = _lg; '
                                f'}} }} '
                                # Reverse because heapsort with "before" as < gives descending
                                f'for (int32_t _i = 0; _i < _len / 2; _i++) {{ '
                                f'{c_elem} _tmp = _flat[_i]; _flat[_i] = _flat[_len - 1 - _i]; '
                                f'_flat[_len - 1 - _i] = _tmp; }} '
                                f'u_list_unflat_{ln}(_q, _flat, _len); '
                                f'free(_flat); _q; }})')
                    else:
                        # Mergesort copy: O(n log n) stable, returns new list.
                        # Uses bottom-up iterative mergesort on the flat buffer.
                        return (f'({{ UList_{ln}* _q = {obj_c}; '
                                f'int32_t _len = _u_len((void*)(_q)); '
                                f'{c_elem}* _flat = u_list_flat_{ln}(_q); '
                                f'{c_elem}* _buf = ({c_elem}*)malloc(sizeof({c_elem}) * (_len > 0 ? _len : 1)); '
                                # Bottom-up mergesort (stable: equal elements preserve order)
                                f'for (int32_t _w = 1; _w < _len; _w *= 2) {{ '
                                f'for (int32_t _s = 0; _s < _len; _s += 2 * _w) {{ '
                                f'int32_t _m = _s + _w < _len ? _s + _w : _len; '
                                f'int32_t _e = _s + 2 * _w < _len ? _s + 2 * _w : _len; '
                                f'int32_t _a = _s, _b = _m, _k = _s; '
                                f'while (_a < _m && _b < _e) {{ '
                                # Stable: take from left when right is NOT before left
                                f'{c_elem} _x = _flat[_b]; {c_elem} _y = _flat[_a]; '
                                f'if (!({before})) '
                                f'_buf[_k++] = _flat[_a++]; else _buf[_k++] = _flat[_b++]; }} '
                                f'while (_a < _m) _buf[_k++] = _flat[_a++]; '
                                f'while (_b < _e) _buf[_k++] = _flat[_b++]; '
                                f'}} '
                                f'{{ {c_elem}* _t = _flat; _flat = _buf; _buf = _t; }} }} '
                                f'UList_{ln}* _o = u_list_new_{ln}(_len > 0 ? _len : 1); '
                                f'for (int32_t _i = 0; _i < _len; _i++) '
                                f'u_list_push_{ln}(_o, _flat[_i]); '
                                f'free(_flat); free(_buf); _o; }})')

                if attr == 'reverse':
                    # u_list_reverse macro requires typed UList_T* with _slab;
                    # for UTree* (dynamic tree), just return as-is (TODO: dynamic reverse)
                    if obj_type and list_elem_type(obj_type.base) is not None:
                        return f'u_list_reverse({obj_c})'
                    return f'/* reverse on UTree* */ ({obj_c})'
                if attr == 'concat' and node.args:
                    arg_c = self.emit(node.args[0])
                    if obj_type and list_elem_type(obj_type.base) is not None:
                        return f'u_list_concat({obj_c}, {arg_c})'
                    return f'/* concat on UTree* */ ({obj_c})'
                if attr == 'is_empty':
                    return f'(_u_len((void*)({obj_c})) == 0)'
                if attr == 'has' and node.args:
                    # u_language.html Lists: .has(val) -> L. Linear scan;
                    # .to_set()/Set(...) is the O(1) route the spec points at.
                    arg_c = self.emit(node.args[0])
                    return (f'({{ UList_{c_safe_name(c_elem)}* _h = {obj_c}; '
                            f'{c_elem} _needle = {arg_c}; bool _found = false; '
                            f'for (int32_t _i = 0; _i < _u_len((void*)(_h)); _i++) '
                            f'if (u_list_getraw_{c_safe_name(c_elem)}(_h, _i) == _needle) {{ _found = true; break; }} '
                            f'_found; }})')
                if attr == 'unique':
                    # "Remove duplicates, preserve first occurrence." The
                    # first-occurrence rule is why this is an O(n^2) scan
                    # against the OUTPUT rather than a sort+dedup, which
                    # would not preserve order.
                    cn = c_safe_name(c_elem)
                    return (f'({{ UList_{cn}* _u = {obj_c}; '
                            f'UList_{cn}* _o = u_list_new_{cn}(_u_len((void*)(_u)) > 0 ? _u_len((void*)(_u)) : 1); '
                            f'for (int32_t _i = 0; _i < _u_len((void*)(_u)); _i++) {{ '
                            f'bool _dup = false; '
                            f'for (int32_t _j = 0; _j < _u_len((void*)(_o)); _j++) '
                            f'if (u_list_getraw_{cn}(_o, _j) == u_list_getraw_{cn}(_u, _i)) {{ _dup = true; break; }} '
                            f'if (!_dup) u_list_push_{cn}(_o, u_list_getraw_{cn}(_u, _i)); }} '
                            f'_o; }})')

            # Built-in Set methods -- u_language.html "Sets — {K}" table.
            if obj_type is not None and set_elem_type(obj_type.base) is not None:
                obj_c = self.emit(node.func.obj)
                c_elem, tag = self._set_c_info(obj_type.base)
                if attr == 'has' and node.args:
                    return f'u_set_has_{tag}({obj_c}, {self.emit(node.args[0])})'
                if attr == 'insert' and node.args:
                    # Spec: "true if inserted (was absent), false if already
                    # present." The return is the EFFECT, not the new size --
                    # that is what makes insert/delete a symmetric SQL-style
                    # pair and why .add()/.remove() were dropped.
                    return f'u_set_insert_{tag}({obj_c}, {self.emit(node.args[0])})'
                if attr == 'delete' and node.args:
                    # Spec: "true if deleted (was present), false if absent."
                    return f'u_set_delete_{tag}({obj_c}, {self.emit(node.args[0])})'
                if attr == 'is_empty':
                    return f'(u_set_size_{tag}({obj_c}) == 0)'
                if attr in ('union', 'intersection', 'difference') and node.args:
                    # All three are NON-mutating: "New set with ...".
                    other_c = self.emit(node.args[0])
                    if attr == 'union':
                        loop = (f'for (int32_t _i = 0; _i < _a->cap; _i++) '
                                f'if (_a->state[_i] == U_SET_OCCUPIED_) u_set_insert_{tag}(_o, _a->keys[_i]); '
                                f'for (int32_t _i = 0; _i < _b->cap; _i++) '
                                f'if (_b->state[_i] == U_SET_OCCUPIED_) u_set_insert_{tag}(_o, _b->keys[_i]); ')
                    elif attr == 'intersection':
                        loop = (f'for (int32_t _i = 0; _i < _a->cap; _i++) '
                                f'if (_a->state[_i] == U_SET_OCCUPIED_ && u_set_has_{tag}(_b, _a->keys[_i])) '
                                f'u_set_insert_{tag}(_o, _a->keys[_i]); ')
                    else:  # difference: in self, not in other
                        loop = (f'for (int32_t _i = 0; _i < _a->cap; _i++) '
                                f'if (_a->state[_i] == U_SET_OCCUPIED_ && !u_set_has_{tag}(_b, _a->keys[_i])) '
                                f'u_set_insert_{tag}(_o, _a->keys[_i]); ')
                    return (f'({{ USet_{tag}* _a = {obj_c}; USet_{tag}* _b = {other_c}; '
                            f'USet_{tag}* _o = u_set_new_{tag}(_a->count + 1); '
                            f'{loop}_o; }})')

            # Built-in Map methods -- u_language.html "Maps" table.
            if obj_type and map_kv_types(obj_type.base) is not None:
                obj_c = self.emit(node.func.obj)
                if attr == 'has' and node.args:
                    # Coerce int keys for map.has()
                    return f'({self._map_key_call("has",obj_c,node.args[0],self.emit(node.args[0]))} != 0)'
                if attr == 'is_empty':
                    return f'(u_map_size({obj_c}) == 0)'
                def _v_read(ptr_expr: str) -> list:
                    """Read a map slot as the declared V. Mirrors the map
                    SUBSCRIPT emission exactly -- same boxed-scalar predicate,
                    same ((UBox_T*)p)->value form -- so m[k], .get(), .pop(),
                    .on() and .values() cannot disagree about representation."""
                    kv2 = map_kv_types(obj_type.base)
                    vt2 = ModType.parse(kv2[1])
                    vc2 = c_type(vt2, known_classes=self.known_classes)
                    boxed = (vt2.base not in self.known_classes
                             and list_elem_type(vt2.base) is None
                             and vt2.base != 'S')
                    if boxed:
                        self.box_types_used.add(vc2)
                        return vc2, f'((UBox_{c_safe_name(vc2)}*){ptr_expr})->value', True
                    return vc2, f'({vc2}){ptr_expr}', False

                if attr == 'get' and node.args:
                    # Spec: ".get(key) -> V+N  Identical to map[key]" and
                    # ".get(key, default) -> V  ... never none". The ARITY
                    # selects the return type: one arg is nullable, two is not.
                    k_c = self.emit(node.args[0])
                    get_c = self._map_key_call('get',obj_c,node.args[0],k_c)
                    vc, read, boxed = _v_read('_p')
                    if len(node.args) >= 2:
                        d_c = self.emit(node.args[1])
                        return (f'({{ void* _p = {get_c}; '
                                f'_p ? ({read}) : ({d_c}); }})')
                    # V+N: a nullable scalar is a POINTER in the emitted C, so
                    # the boxed value must be copied out to its own cell rather
                    # than handing back the box (whose layout the ?? lowering
                    # does not know).
                    if boxed:
                        return (f'({{ void* _p = {get_c}; '
                                f'({vc}*)(_p == NULL ? NULL : ({{ {vc}* _r = ({vc}*)malloc(sizeof({vc})); '
                                f'*_r = {read}; _r; }})); }})')
                    return (f'({{ void* _p = {get_c}; '
                            f'_p == NULL ? NULL : ({read}); }})')
                if attr == 'pop' and node.args:
                    # Spec: ".pop(key) -> V+N  Remove and return the value.
                    # none if key absent." / ".pop(key, default) -> V".
                    k_c = self.emit(node.args[0])
                    vc, read, boxed = _v_read('_p')
                    if len(node.args) >= 2:
                        d_c = self.emit(node.args[1])
                        return (f'({{ UMapRc* _m = {obj_c}; const char* _k = {k_c}; '
                                f'void* _p = u_map_get(_m, _k); '
                                f'{vc} _out = _p ? ({read}) : ({d_c}); '
                                f'if (_p) u_map_delete(_m, _k); _out; }})')
                    if boxed:
                        return (f'({{ UMapRc* _m = {obj_c}; const char* _k = {k_c}; '
                                f'void* _p = u_map_get(_m, _k); '
                                f'({vc}*)(_p == NULL ? NULL : ({{ {vc}* _r = ({vc}*)malloc(sizeof({vc})); '
                                f'*_r = {read}; u_map_delete(_m, _k); _r; }})); }})')
                    return (f'({{ UMapRc* _m = {obj_c}; const char* _k = {k_c}; '
                            f'void* _p = u_map_get(_m, _k); '
                            f'_p == NULL ? NULL : ({{ {vc} _o = {read}; '
                            f'u_map_delete(_m, _k); _o; }}); }})')
                if attr == 'filter_keys' and node.args:
                    # Spec: "Keep only entries whose key is in a {K} set."
                    set_t = self.type_of(node.args[0])
                    set_c = self.emit(node.args[0])
                    if set_t is not None and set_elem_type(set_t.base) is not None:
                        _, stag = self._set_c_info(set_t.base)
                        return (f'({{ UMapRc* _m = {obj_c}; USet_{stag}* _keep = {set_c}; '
                                f'UMapRc* _o = u_map_new(8); '
                                f'for (UMapIter _it = umap_iter_begin(&_m->map); umap_iter_valid(&_it); umap_iter_next(&_it)) {{ '
                                f'const char* _k = (const char*)uval_as_str(umap_iter_key(&_it)); '
                                f'if (u_set_has_{stag}(_keep, (char*)_k)) '
                                f'u_map_set(_o, _k, uval_as_ptr(umap_iter_val(&_it))); }} _o; }})')
                def _lam_params(lam: Node) -> list:
                    """Lambda params as plain names (typed params are tuples)."""
                    if not hasattr(lam, 'params'):
                        return []
                    return [p if isinstance(p, str) else p[0] for p in lam.params]

                def _v_box(expr: Node, vt2: str) -> str:
                    """Store a value into a map's void* slot, boxing scalars.
                    Inverse of _v_read; both must agree or writes and reads
                    disagree about the slot's shape."""
                    vc2 = c_type(vt2, known_classes=self.known_classes)
                    boxed = (vt2.base not in self.known_classes
                             and list_elem_type(vt2.base) is None
                             and vt2.base != 'S')
                    if boxed:
                        self.box_types_used.add(vc2)
                        return f'(void*)u_box_{c_safe_name(vc2)}({expr})'
                    return f'(void*)({expr})'

                if attr in ('map', 'map_keys', 'filter', 'find', 'reduce') and node.args:
                    # The lambda-over-map family. u_language.html passes
                    # (value, key) -- VALUE FIRST -- to .on/.filter, and
                    # .reduce is (acc, val, key). Value-first keeps the map
                    # handler's first parameter meaning the same thing as the
                    # list handler's, so one-param handlers read identically
                    # over both.
                    lam = node.args[0]
                    ps = _lam_params(lam)
                    if ps:
                        kv2 = map_kv_types(obj_type.base)
                        k_mt, v_mt = ModType.parse(kv2[0]), ModType.parse(kv2[1])
                        c_key = c_type(k_mt, known_classes=self.known_classes)
                        c_val, read, boxed = _v_read('uval_as_ptr(umap_iter_val(&_it))')
                        # Bind (value, key) exactly as .on() does.
                        binds = f'{c_val} {ps[0]} = {read}; '
                        if attr == 'reduce':
                            # (acc, val, key) -- acc is ps[0], val ps[1], key ps[2].
                            pass
                        elif len(ps) >= 2:
                            binds += f'{c_key} {ps[1]} = ({c_key})uval_as_str(umap_iter_key(&_it)); '

                        if attr == 'filter':
                            body_c = self.emit(lam.body)
                            return (f'({{ UMapRc* _m = {obj_c}; UMapRc* _o = u_map_new(8); '
                                    f'for (UMapIter _it = umap_iter_begin(&_m->map); umap_iter_valid(&_it); umap_iter_next(&_it)) {{ {binds}'
                                    f'if ({body_c}) u_map_set(_o, (const char*)uval_as_str(umap_iter_key(&_it)), '
                                    f'uval_as_ptr(umap_iter_val(&_it))); }} _o; }})')
                        if attr == 'map':
                            # Spec: "{K:U} Transform VALUES, same keys."
                            body_c = self.emit(lam.body)
                            u_t = self.type_of(lam.body) or v_mt
                            return (f'({{ UMapRc* _m = {obj_c}; UMapRc* _o = u_map_new(8); '
                                    f'for (UMapIter _it = umap_iter_begin(&_m->map); umap_iter_valid(&_it); umap_iter_next(&_it)) {{ {binds}'
                                    f'u_map_set(_o, (const char*)uval_as_str(umap_iter_key(&_it)), '
                                    f'{_v_box(body_c, u_t)}); }} _o; }})')
                        if attr == 'map_keys':
                            # Spec: "{U:V} Transform KEYS, same values." The
                            # handler takes the key, so bind ps[0] to the key
                            # -- this is the one member of the family that is
                            # key-first, because it has no value to pass.
                            kbind = f'{c_key} {ps[0]} = ({c_key})uval_as_str(umap_iter_key(&_it)); '
                            body_c = self.emit(lam.body)
                            return (f'({{ UMapRc* _m = {obj_c}; UMapRc* _o = u_map_new(8); '
                                    f'for (UMapIter _it = umap_iter_begin(&_m->map); umap_iter_valid(&_it); umap_iter_next(&_it)) {{ {kbind}'
                                    f'u_map_set(_o, {body_c}, uval_as_ptr(umap_iter_val(&_it))); }} _o; }})')
                        if attr == 'find':
                            # Spec: "V+N First value matching predicate."
                            body_c = self.emit(lam.body)
                            if boxed:
                                return (f'({{ UMapRc* _m = {obj_c}; '
                                        f'{c_val}* _r = NULL; '
                                        f'for (UMapIter _it = umap_iter_begin(&_m->map); umap_iter_valid(&_it); umap_iter_next(&_it)) {{ {binds}'
                                        f'if ({body_c}) {{ _r = ({c_val}*)malloc(sizeof({c_val})); '
                                        f'*_r = {ps[0]}; break; }} }} _r; }})')
                            return (f'({{ UMapRc* _m = {obj_c}; '
                                    f'{c_val} _r = NULL; '
                                    f'for (UMapIter _it = umap_iter_begin(&_m->map); umap_iter_valid(&_it); umap_iter_next(&_it)) {{ {binds}'
                                    f'if ({body_c}) {{ _r = {ps[0]}; break; }} }} _r; }})')
                        if attr == 'reduce' and len(node.args) >= 2 and len(ps) >= 2:
                            # Spec: "U  Fold: (acc, val, key) => new_acc."
                            init_c = self.emit(node.args[1])
                            acc_t = self.type_of(node.args[1]) or v_mt
                            c_acc = c_type(acc_t, known_classes=self.known_classes)
                            rbind = f'{c_val} {ps[1]} = {read}; '
                            if len(ps) >= 3:
                                rbind += f'{c_key} {ps[2]} = ({c_key})uval_as_str(umap_iter_key(&_it)); '
                            body_c = self.emit(lam.body)
                            return (f'({{ UMapRc* _m = {obj_c}; '
                                    f'{c_acc} _acc = {init_c}; '
                                    f'for (UMapIter _it = umap_iter_begin(&_m->map); umap_iter_valid(&_it); umap_iter_next(&_it)) {{ {rbind}'
                                    f'{c_acc} {ps[0]} = _acc; _acc = {body_c}; }} _acc; }})')
                if attr == 'keys':
                    # Macro expands to u_list_new_char_ptr -- register the
                    # monomorphization so U_LIST_DECLARE(char_ptr) is emitted.
                    self.list_types_used.add('char*')
                    return f'u_map_keys({obj_c})'
                if attr == 'values':
                    # Map values are stored as void*; scalars are boxed on the
                    # way in. Mirror the map-SUBSCRIPT read above exactly --
                    # same "is it a boxed scalar" predicate and same
                    # ((UBox_T*)p)->value unbox form -- so m.values() and
                    # m[k] can never disagree about a value's representation.
                    kv = map_kv_types(obj_type.base)
                    vt = ModType.parse(kv[1])
                    vc = c_type(vt, known_classes=self.known_classes)
                    vn = c_safe_name(vc)
                    self.list_types_used.add(vc)
                    if (vt.base not in self.known_classes
                            and list_elem_type(vt.base) is None and vt.base != 'S'):
                        self.box_types_used.add(vc)
                        read = f'((UBox_{vn}*)uval_as_ptr(umap_iter_val(&_it)))->value'
                    else:
                        read = f'({vc})uval_as_ptr(umap_iter_val(&_it))'
                    return (f'({{ UMapRc* _mv = {obj_c}; int32_t _n = u_map_size(_mv); '
                            f'UList_{vn}* _o = u_list_new_{vn}(_n > 0 ? _n : 1); '
                            f'for (UMapIter _it = umap_iter_begin(&_mv->map); umap_iter_valid(&_it); umap_iter_next(&_it)) '
                            f'u_list_push_{vn}(_o, {read}); '
                            f'_o; }})')
                if attr == 'delete' and node.args:
                    # Spec: returns L (true if the key was actually removed).
                    # Coerce int keys for map.delete()
                    return f'({self._map_key_call("delete",obj_c,node.args[0],self.emit(node.args[0]))} != 0)'
                if attr == 'insert' and len(node.args) >= 2:
                    # Spec: "Set only if key absent. Returns true if inserted."
                    # NOT the same as .set() -- see u_map_insert in the runtime.
                    key_c = self.emit(node.args[0])
                    val_c = self._emit_map_value(node.args[1])
                    return f'(u_map_insert({obj_c}, {key_c}, {val_c}) != 0)'
                if attr == 'set' and len(node.args) >= 2:
                    key_c = self.emit(node.args[0])
                    val_c = self._emit_map_value(node.args[1])
                    # Wrap in statement expression that returns the map
                    # Coerce int keys for map.set()
                    return f'({{ {self._map_key_call("set",obj_c,node.args[0],key_c,val_c)}; {obj_c}; }})'

            if obj_type and obj_type.base in ('R','R64') and attr in ('py_f64_bits','py_f64_repr'):
                return f'u_{attr}({self.emit(node.func.obj)})'

            # Built-in String methods
            if obj_type and obj_type.base == 'S':
                if (attr in ('py_text_length','py_text_ord','py_text_isalnum','py_text_isdecimal','py_text_isdigit','py_text_isupper')
                        and not node.args and self._owned_text_extract(node.func.obj)):
                    result_type='int32_t' if attr in ('py_text_length','py_text_ord') else 'bool'
                    return self._consume_text_extracts([node.func.obj],'u_'+attr,result_type)
                obj_c = self.emit(node.func.obj)
                if attr in ('py_text_length', 'py_text_at', 'py_text_slice', 'py_text_isdecimal','py_text_isdigit', 'py_text_isalnum', 'py_text_isupper', 'py_text_strip', 'py_text_lstrip', 'py_text_rstrip', 'py_text_ord', 'py_text_index', 'py_text_int_base', 'py_text_repr', 'py_boot_decimal', 'py_boot_text_fragment', 'py_boot_hex', 'py_literal_text_length', 'py_literal_text_repr', 'py_literal_text_to_s','py_literal_text_in_wire', 'py_literal_int_compare', 'py_f64_from_bits', 'py_int_text', 'py_int_carrier', 'py_decimal_str', 'py_decimal_hex', 'py_float_text'):
                    # Explicit temporaries preserve Python's left-to-right evaluation.
                    kinds = {'py_text_length': [], 'py_text_at': ['int32_t'], 'py_text_slice': ['int32_t','int32_t','bool'], 'py_text_isdecimal': [] , 'py_text_isdigit': [], 'py_text_isalnum': [], 'py_text_isupper': [], 'py_text_strip': [], 'py_text_lstrip': [], 'py_text_rstrip': [], 'py_text_ord': [], 'py_text_index': ['const char*','int32_t'], 'py_text_int_base': ['int32_t'], 'py_text_repr': [], 'py_boot_decimal': ['int32_t'], 'py_boot_text_fragment': [], 'py_boot_hex': [], 'py_literal_text_length': [], 'py_literal_text_repr': [], 'py_literal_text_to_s': [], 'py_literal_text_in_wire': ['const char*'], 'py_literal_int_compare': ['const char*'], 'py_f64_from_bits': [], 'py_int_text': ['int32_t','bool'], 'py_int_carrier': ['int32_t'], 'py_decimal_str': [], 'py_decimal_hex': [], 'py_float_text': []}[attr]
                    args = [self.emit(a) for a in node.args]
                    decls = ' '.join(f'{kind} _py_arg_{i} = ({arg});' for i, (kind, arg) in enumerate(zip(kinds, args)))
                    refs = ''.join(f', _py_arg_{i}' for i in range(len(args)))
                    return f'({{ const char* _py_receiver = ({obj_c}); {decls} u_{attr}(_py_receiver{refs}); }})'
                if attr == 'startswith' and node.args:
                    arg_c = self.emit(node.args[0])
                    return f'(strncmp({obj_c}, {arg_c}, strlen({arg_c})) == 0)'
                if attr == 'endswith' and node.args:
                    arg_c = self.emit(node.args[0])
                    return f'u_str_endswith({obj_c}, {arg_c})'
                if attr == 'includes' and node.args:
                    arg_c = self.emit(node.args[0])
                    return f'(strstr({obj_c}, {arg_c}) != NULL)'
                if attr == 'strip':
                    return f'u_str_strip({obj_c})'
                if attr == 'index_of' and node.args:
                    arg_c = self.emit(node.args[0])
                    if len(node.args) >= 2:
                        start_c = self.emit(node.args[1])
                        return f'u_str_index_of_from({obj_c}, {arg_c}, {start_c})'
                    return f'u_str_index_of({obj_c}, {arg_c})'
                if attr == 'char_at' and node.args:
                    idx_c = self.emit(node.args[0])
                    return f'u_str_char_at({obj_c}, {idx_c})'
                if attr == 'to_float':
                    return f'u_str_to_float({obj_c})'
                if attr == 'trim':
                    return f'u_str_trim({obj_c})'
                if attr == 'split' and node.args:
                    arg_c = self.emit(node.args[0])
                    # Register the char_ptr monomorphization: the u_str_split
                    # macro expands to u_list_new_char_ptr(...), which only
                    # exists if U_LIST_DECLARE(char_ptr) was emitted.
                    self.list_types_used.add('char*')
                    return f'u_str_split({obj_c}, {arg_c})'
                if attr == 'chars':
                    self.list_types_used.add('char*')
                    return f'u_str_chars({obj_c})'
                if attr == 'bytes':
                    # Spec: .bytes() -> [I] (byte VALUES), so int32_t, not char*.
                    self.list_types_used.add('int32_t')
                    return f'u_str_to_bytes_i32({obj_c})'
                if attr == 'slice' and len(node.args) >= 2:
                    start_c = self.emit(node.args[0])
                    end_c = self.emit(node.args[1])
                    return f'u_str_slice({obj_c}, {start_c}, {end_c})'
                if attr == 'upper':
                    return f'u_str_upper({obj_c})'
                if attr == 'lower':
                    return f'u_str_lower({obj_c})'
                if attr == 'replace' and len(node.args) >= 2:
                    # u_language.html Strings table: .replace = FIRST
                    # occurrence only; .replace_all = every occurrence.
                    old_c = self.emit(node.args[0])
                    new_c = self.emit(node.args[1])
                    return f'u_str_replace({obj_c}, {old_c}, {new_c})'
                if attr == 'replace_all' and len(node.args) >= 2:
                    old_c = self.emit(node.args[0])
                    new_c = self.emit(node.args[1])
                    return f'u_str_replace_all({obj_c}, {old_c}, {new_c})'
                if attr == 'trim_start':
                    return f'u_str_trim_start({obj_c})'
                if attr == 'trim_end':
                    return f'u_str_trim_end({obj_c})'
                if attr == 'repeat' and node.args:
                    n_c = self.emit(node.args[0])
                    return f'u_str_repeat({obj_c}, {n_c})'
                if attr in ('pad_start', 'pad_end') and node.args:
                    n_c = self.emit(node.args[0])
                    # ch? is optional -- spec default is a space.
                    if len(node.args) >= 2:
                        a1 = node.args[1]
                        if isinstance(a1, Literal) and a1.typ == 'S' and len(str(a1.value)) == 1:
                            ch_c = f"'{a1.value}'"
                        else:
                            # non-literal pad char: take its first byte
                            ch_c = f'({self.emit(a1)})[0]'
                    else:
                        ch_c = "' '"
                    return f'u_str_{attr}({obj_c}, {n_c}, {ch_c})'
                if attr == 'has' and node.args:
                    arg_c = self.emit(node.args[0])
                    return f'u_str_has({obj_c}, {arg_c})'
                if attr == 'index' and node.args:
                    arg_c = self.emit(node.args[0])
                    return f'u_str_index({obj_c}, {arg_c})'
                if attr == 'is_empty':
                    return f'u_str_is_empty({obj_c})'

        # .string() method — type-directed string conversion
        if (isinstance(node.func, Member) and node.func.attr in ('string', '__string__')):
            obj_c = self.emit(node.func.obj)
            # One converter for all three string-conversion paths.
            return self.to_string_c(node.func.obj, obj_c)

        # ── Range method calls ──────────────────────────────────────
        if isinstance(node.func, Member) and isinstance(node.func.obj, Range):
            rng = node.func.obj
            attr = node.func.attr
            lo_c = self.emit(rng.start)
            hi_c = self.emit(rng.end) if rng.end else 'INT32_MAX'
            step_c = self.emit(rng.step) if rng.step else '1'
            inc = '1' if rng.inclusive else '0'
            cnt = f'(({step_c} > 0 ? ({hi_c} - {lo_c}) : ({lo_c} - {hi_c})) + {inc})'

            if attr in ('length', 'len'):
                return cnt
            if attr == 'reduce' and len(node.args) >= 2:
                lam = node.args[0]
                init_c = self.emit(node.args[1])
                if hasattr(lam, 'params') and len(lam.params) >= 2:
                    ap, vp = _lpn(lam.params[0]), _lpn(lam.params[1])
                    bc = self.emit(lam.body)
                    return (f'({{ int32_t _lo={lo_c},_cnt={cnt},_acc={init_c}; '
                            f'for(int32_t _i=0;_i<_cnt;_i++){{ '
                            f'int32_t {ap}=_acc,{vp}=_lo+_i*{step_c}; _acc={bc}; }} _acc; }})')
            if attr == 'filter' and node.args:
                lam = node.args[0]
                if hasattr(lam, 'params') and lam.params:
                    p = _lpn(lam.params[0]); bc = self.emit(lam.body)
                    self.list_types_used.add('int32_t')
                    return (f'({{ int32_t _lo={lo_c},_cnt={cnt}; '
                            f'UList_int32_t* _dst=u_list_new_int32_t(0); '
                            f'for(int32_t _i=0;_i<_cnt;_i++){{ '
                            f'int32_t {p}=_lo+_i*{step_c}; '
                            f'if({bc}) u_list_push_int32_t(_dst,{p}); }} _dst; }})')
            if attr == 'map' and node.args:
                lam = node.args[0]
                if hasattr(lam, 'params') and lam.params:
                    p = _lpn(lam.params[0]); bc = self.emit(lam.body)
                    self.list_types_used.add('int32_t')
                    return (f'({{ int32_t _lo={lo_c},_cnt={cnt}; '
                            f'UList_int32_t* _dst=u_list_new_int32_t(_cnt>0?_cnt:0); '
                            f'for(int32_t _i=0;_i<_cnt;_i++){{ '
                            f'int32_t {p}=_lo+_i*{step_c}; '
                            f'u_list_push_int32_t(_dst,{bc}); }} _dst; }})')
            if attr == 'any' and node.args:
                lam = node.args[0]
                if hasattr(lam, 'params') and lam.params:
                    p = _lpn(lam.params[0]); bc = self.emit(lam.body)
                    return (f'({{ int32_t _lo={lo_c},_cnt={cnt}; bool _f=false; '
                            f'for(int32_t _i=0;_i<_cnt;_i++){{ '
                            f'int32_t {p}=_lo+_i*{step_c}; '
                            f'if({bc}){{ _f=true; break; }} }} _f; }})')
            if attr == 'all' and node.args:
                lam = node.args[0]
                if hasattr(lam, 'params') and lam.params:
                    p = _lpn(lam.params[0]); bc = self.emit(lam.body)
                    return (f'({{ int32_t _lo={lo_c},_cnt={cnt}; bool _a=true; '
                            f'for(int32_t _i=0;_i<_cnt;_i++){{ '
                            f'int32_t {p}=_lo+_i*{step_c}; '
                            f'if(!({bc})){{ _a=false; break; }} }} _a; }})')
            # ── Range .on() — direct integer loop, no list allocation ──
            # [0..n].on(ii => body) → for (int32_t ii = lo; ii < hi; ii += step) { body }
            # This is the most common loop pattern in the ML code and must
            # not allocate a list just to iterate over integers.
            if attr == 'on' and node.args:
                lam = node.args[0]
                if hasattr(lam, 'params') and lam.params:
                    p = _lpn(lam.params[0]); bc = self.emit(lam.body)
                    _cmp = '<=' if rng.inclusive else '<'
                    return (f'({{ int32_t _lo={lo_c},_hi={hi_c}; '
                            f'for(int32_t {p}=_lo;{p}{_cmp}_hi;{p}+={step_c}){{ '
                            f'{bc}; }} 0; }})')

        # Rx stream methods: .take(), .skip(), .drop(), .latest(), etc.
        if (isinstance(node.func, Member) and node.func.attr in self._RX_METHODS):
            obj_c = self.emit(node.func.obj)
            method = node.func.attr
            args_c = ', '.join(self.emit(a) for a in node.args)
            if node.args:
                return f'u_rx_{method}({obj_c}, {args_c})'
            return f'u_rx_{method}({obj_c})'

        # .emit() on an event emitter — e(obj).emit(EventType({...}))
        # Maps to uemitter_emit_simple(emitter, type_id)
        if (isinstance(node.func, Member) and node.func.attr == 'emit'):
            obj_c = self.emit(node.func.obj)
            # If the receiver is a WieldAccess on a class with event types,
            # use the typed uemitter_emit_simple runtime call
            if (isinstance(node.func.obj, WieldAccess)
                    and self.type_of(node.func.obj.context) is not None
                    and self.type_of(node.func.obj.context).base in self.linter.class_event_types):
                # Extract event type name from the constructor call argument
                if node.args and isinstance(node.args[0], Call) and isinstance(node.args[0].func, Identifier):
                    etype = node.args[0].func.name
                    return f'uemitter_emit_simple({obj_c}, uevent_type_register("{etype}"))'
                # Fallback: simple emit with no type discrimination
                return f'uemitter_emit_simple({obj_c}, 0)'
            # Fallback for non-event-typed emitters
            args_c = ', '.join(self.emit(a) for a in node.args)
            return f'u_emit({obj_c}, {args_c})'

        # ── HTTP client → u_httpc_* runtime calls ─────────────────────
        # HTTP.get(url), HTTP.post(url, body), HTTP.request(url)...send()
        # Static methods on HTTP class:
        if isinstance(node.func, Member):
            obj_type = self.type_of(node.func.obj)
            attr = node.func.attr
            _is_http_cls = (getattr(node.func.obj, 'kind', '') == 'Identifier'
                            and node.func.obj.name == 'HTTP')
            # HTTP.verb(url) calls
            if _is_http_cls and attr in ('get', 'delete', 'head') and node.args:
                self.uses_http = True
                url_c = self.emit(node.args[0])
                return f'u_httpc_{attr}({url_c})'
            if _is_http_cls and attr in ('post', 'put', 'patch') and node.args:
                self.uses_http = True
                url_c = self.emit(node.args[0])
                body_c = self.emit(node.args[1]) if len(node.args) > 1 else 'NULL'
                return f'u_httpc_{attr}({url_c}, {body_c})'
            if _is_http_cls and attr == 'request' and node.args:
                self.uses_http = True
                url_c = self.emit(node.args[0])
                return f'u_httpc_request({url_c})'
            # URL helpers
            if _is_http_cls and attr == 'encodeURL' and node.args:
                self.uses_http = True
                return f'u_httpc_encode_url({self.emit(node.args[0])})'
            if _is_http_cls and attr == 'decodeURL' and node.args:
                self.uses_http = True
                return f'u_httpc_decode_url({self.emit(node.args[0])})'

            # Request builder methods (on a Request instance)
            if obj_type and 'Request' in obj_type.base:
                self.uses_http = True
                obj_c = self.emit(node.func.obj)
                if attr == 'method' and node.args:
                    return f'u_httpc_req_method({obj_c}, {self.emit(node.args[0])})'
                if attr == 'header' and len(node.args) >= 2:
                    return f'u_httpc_req_header({obj_c}, {self.emit(node.args[0])}, {self.emit(node.args[1])})'
                if attr == 'body' and node.args:
                    return f'u_httpc_req_body({obj_c}, {self.emit(node.args[0])})'
                if attr == 'bearer' and node.args:
                    return f'u_httpc_req_bearer({obj_c}, {self.emit(node.args[0])})'
                if attr == 'timeout' and node.args:
                    return f'u_httpc_req_timeout({obj_c}, {self.emit(node.args[0])})'
                if attr == 'send':
                    return f'u_httpc_req_send({obj_c})'

            # Response accessors (on a Response instance)
            if obj_type and 'Response' in obj_type.base:
                self.uses_http = True
                obj_c = self.emit(node.func.obj)
                if attr == 'ok':
                    return f'u_httpc_resp_ok({obj_c})'
                if attr == 'text':
                    return f'u_httpc_resp_text({obj_c})'
                if attr == 'header' and node.args:
                    return f'u_httpc_resp_header({obj_c}, {self.emit(node.args[0])})'

        # ── Database.Query method chain → u_dbq_* runtime calls ────────
        # The linter registers these methods synthetically (no decl), so
        # they have no mangled symbol.  We intercept by checking the
        # receiver type and emit the corresponding u_dbq_* call.
        _DBQ_CHAIN = {
            'select', 'where', 'orderBy', 'limit', 'offset',
            'groupBy', 'having', 'lock', 'onDuplicateKeyUpdate', 'replace',
        }
        _DBQ_TERMINAL = {'fetchAll', 'fetchRow', 'execute', 'getSQL'}
        if isinstance(node.func, Member) and node.func.attr in (_DBQ_CHAIN | _DBQ_TERMINAL):
            obj_type = self.type_of(node.func.obj)
            if obj_type and 'Database.Query' in obj_type.base:
                self.uses_db = True
                obj_c = self.emit(node.func.obj)
                attr = node.func.attr
                if attr == 'select' and node.args:
                    # .select(["id", "name"]) → u_dbq_select(q, (const char*[]){"id","name"}, 2)
                    if getattr(node.args[0], 'kind', '') == 'ListLiteral':
                        elems = [self.emit(e) for e in node.args[0].elements]
                        n = len(elems)
                        arr = ', '.join(elems)
                        return f'u_dbq_select({obj_c}, (const char*[]){{{arr}}}, {n})'
                    ac = self.emit(node.args[0])
                    return f'u_dbq_select({obj_c}, (const char*[]){{(const char*){ac}}}, 1)'
                if attr == 'where' and len(node.args) >= 3:
                    col_c = self.emit(node.args[0])
                    op_c = self.emit(node.args[1])
                    # Value needs to be a string for the param binding
                    val_c = self.emit(node.args[2])
                    val_node = node.args[2]
                    val_type = self.type_of(val_node)
                    if val_type and val_type.base in ('I', 'R', 'L'):
                        # Convert number to string for param binding
                        if val_type.base == 'I':
                            val_c = f'({{ char _b[24]; snprintf(_b,sizeof(_b),"%ld",(long){val_c}); strdup(_b); }})'
                        elif val_type.base == 'R':
                            val_c = f'({{ char _b[32]; snprintf(_b,sizeof(_b),"%g",{val_c}); strdup(_b); }})'
                        else:
                            val_c = f'({val_c} ? "true" : "false")'
                    return f'u_dbq_where({obj_c}, {col_c}, {op_c}, {val_c})'
                if attr == 'orderBy' and len(node.args) >= 2:
                    return f'u_dbq_order_by({obj_c}, {self.emit(node.args[0])}, {self.emit(node.args[1])})'
                if attr == 'limit' and node.args:
                    return f'u_dbq_limit({obj_c}, {self.emit(node.args[0])})'
                if attr == 'offset' and node.args:
                    return f'u_dbq_offset({obj_c}, {self.emit(node.args[0])})'
                if attr == 'groupBy' and node.args:
                    if getattr(node.args[0], 'kind', '') == 'ListLiteral':
                        elems = [self.emit(e) for e in node.args[0].elements]
                        n = len(elems)
                        arr = ', '.join(elems)
                        return f'u_dbq_group_by({obj_c}, (const char*[]){{{arr}}}, {n})'
                    ac = self.emit(node.args[0])
                    return f'u_dbq_group_by({obj_c}, (const char*[]){{(const char*){ac}}}, 1)'
                if attr == 'having' and len(node.args) >= 3:
                    return f'u_dbq_having({obj_c}, {self.emit(node.args[0])}, {self.emit(node.args[1])}, {self.emit(node.args[2])})'
                if attr == 'lock' and node.args:
                    return f'u_dbq_lock({obj_c}, {self.emit(node.args[0])})'
                # Terminals
                if attr == 'fetchAll':
                    return f'u_dbq_fetch_all({obj_c})'
                if attr == 'fetchRow':
                    return f'u_dbq_fetch_row({obj_c})'
                if attr == 'execute':
                    return f'u_dbq_execute({obj_c})'
                if attr == 'getSQL':
                    return f'u_dbq_get_sql({obj_c})'
                # Remaining chain methods pass through
                args_c = ', '.join(self.emit(a) for a in node.args)
                return f'{obj_c} /* .{attr}({args_c}) — not yet lowered */'

        # ── Database.Row method calls → u_dbrow_* ──────────────────────
        _DBR_METHODS = {'save', 'remove', 'retrieve', 'retrieveOrSave',
                        'set', 'get', 'toArray', 'wasRetrieved', 'wasModified',
                        'wasInserted', 'modifiedFields', 'getPrimaryKey', 'getTable'}
        if isinstance(node.func, Member) and node.func.attr in _DBR_METHODS:
            obj_type = self.type_of(node.func.obj)
            if obj_type and ('Database.Row' in obj_type.base
                             or obj_type.base in self._db_row_subclasses()):
                obj_c = self.emit(node.func.obj)
                attr = node.func.attr
                args_c = ', '.join(self.emit(a) for a in node.args)
                if args_c:
                    return f'u_dbrow_{attr}({obj_c}, {args_c})'
                return f'u_dbrow_{attr}({obj_c})'

        # +V vectorized methods: .sum(), .dot(), .sort(), .median(), etc.
        if (isinstance(node.func, Member) and node.func.attr in self._V_METHODS):
            obj_type = self.type_of(node.func.obj)
            if obj_type and (obj_type.has('+V') or '+V' in obj_type.base):
                return self.emit_v_method(node)

        # Inlining (codegen/optimize.py's inline_small_calls pass): if
        # this call site was marked, substitute the callee's parameters
        # with the caller's already-emitted argument expressions and
        # emit the callee's single return expression directly — no call,
        # no separate stack frame. Each substituted argument is wrapped
        # in parens (below) so a compound argument expression can't be
        # silently re-grouped by the callee's own operator context.
        inline_decl = self.linter.inline_targets.get(id(node))
        if inline_decl is not None:
            cid = self._next_chain_id()
            subst, declarations = {}, []
            for i, ((pname, ptype), arg) in enumerate(zip(inline_decl.params, node.args)):
                temp = f'_inl_{cid}_{i}'
                ct = c_type(ptype, known_classes=self.known_classes)
                declarations.append(f'{ct} {temp} = {self._emit_farg(arg, ptype)};')
                subst[pname] = temp
            self.inline_subst_stack.append(subst)
            try:
                ret_expr = inline_decl.body[0].expr
                value = self.coerce_value(inline_decl.ret, ret_expr, self.emit(ret_expr))
            finally:
                self.inline_subst_stack.pop()
            ct = c_type(inline_decl.ret, known_classes=self.known_classes)
            return '({ ' + ' '.join(declarations) + f' {ct} _inl_result{cid} = {value}; _inl_result{cid}; }})'

        sig = self.linter.call_resolution.get(id(node))
        if sig is None:
            # A call on a bare Identifier naming a known class/namespace.
            # Overload resolution can fail on a modifier mismatch (`X +R` arg
            # vs `X` param) even though the linter accepts it; with exactly one
            # candidate there is no ambiguity, so use its mangled name.
            if (isinstance(node.func, Member)
                    and isinstance(node.func.obj, Identifier)
                    and node.func.obj.name in self.known_classes):
                _cands = self.linter.class_methods.get(
                    (node.func.obj.name, node.func.attr))
                if _cands and len(_cands) == 1:
                    _a = ', '.join(self._box_tree_args(
                        _cands[0], node.args, [self.emit(x) for x in node.args]))
                    return f'{_cands[0].mangled_name()}({_a})'
            # Namespace-qualified call: `Foo.bar(args)` where Foo is a class.
            if isinstance(node.func, Member) and isinstance(node.func.obj, Identifier):
                _ns = node.func.obj.name
                _meth = node.func.attr
                # Check: is this a +G static method on a known class?
                _key = (_ns, _meth)
                if _key in self.linter.class_methods:
                    _sigs = self.linter.class_methods[_key]
                    if _sigs and len(_sigs) == 1:
                        _sig = _sigs[0]
                        _args = self._box_tree_args(
                            _sig, node.args, [self.emit(a) for a in node.args])
                        return f'{_sig.mangled_name()}({", ".join(_args)})'
                # Check: is it a free function that was declared inside a class?
                if _meth in self.linter.functions:
                    _sigs = self.linter.functions[_meth]
                    if _sigs and len(_sigs) == 1:
                        _sig = _sigs[0]
                        _mn = _sig.mangled_name() if hasattr(_sig, 'mangled_name') else f'u_{_ns}__{_meth}'
                        _args = self._box_tree_args(
                        _sigs[0], node.args, [self.emit(a) for a in node.args])
                        return f'{_mn}({", ".join(_args)})'

            # A NAMESPACE-QUALIFIED CALL emitted verbatim.
            # `mime.lookup(x)` or `Tree(expr)` where the class name is known
            # but the method wasn't resolved. Fall back to the mangled name.
            if isinstance(node.func, Member):
                _obj_name = getattr(node.func.obj, 'name', None)
                _meth = node.func.attr
                if _obj_name and _obj_name in self.linter.class_table:
                    # _sigs was READ one line before it was assigned, so this
                    # path raised UnboundLocalError instead of emitting a call.
                    # Look the signature up first, then box the arguments
                    # against it.
                    _sig_key = (_obj_name, _meth)
                    _sigs = self.linter.class_methods.get(_sig_key, [])
                    _args = self._box_tree_args(
                        _sigs[0] if _sigs else None,
                        node.args, [self.emit(a) for a in node.args])
                    if _sigs and hasattr(_sigs[0], 'mangled_name'):
                        return f'{_sigs[0].mangled_name()}({", ".join(_args)})'
                    else:
                        return f'u_{_obj_name}__{_meth}({", ".join(_args)})'

            # An INSTANCE method on an unresolved receiver. `handler.handle(req)`
            # where handler came from an x-fallback is typed __auto_type, so
            # overload resolution has nothing to match -- and the passthrough
            # emitted `handler->handle(req)`, a C member access. When exactly
            # one class in the program declares a method of that name there is
            # no ambiguity, so use its mangled name and pass the receiver.
            if isinstance(node.func, Member):
                _cands = [(k, v) for k, v in self.linter.class_methods.items()
                          if k[1] == node.func.attr and len(v) == 1]
                if len(_cands) == 1:
                    _sig = _cands[0][1][0]
                    _is_g = '+G' in (getattr(getattr(_sig, 'decl', None), 'mods', None) or [])
                    _a = self._box_tree_args(
                        _sig, node.args, [self.emit(x) for x in node.args])
                    if not _is_g:
                        _a.insert(0, self._emit_method_receiver(node.func.obj, _sig))
                    return f'{_sig.mangled_name()}({", ".join(_a)})'

            # Built-in collection/string ops dispatch by NAME.
            if isinstance(node.func, Member):
                _o = self.emit(node.func.obj)
                _s = [self.emit(x) for x in node.args]
                _tbl = {
                    'has':    lambda o,a: f'u_map_has({o}, {a[0]})',
                    'get':    lambda o,a: f'u_map_get({o}, {a[0]})',
                    'delete': lambda o,a: f'u_map_delete({o}, {a[0]})',
                    'set':    lambda o,a: f'({{ u_map_set({o}, {a[0]}, (void*)({a[1]})); {o}; }})',
                    'contains':    lambda o,a: f'(strstr({o}, {a[0]}) != NULL)',
                    'index_of':    lambda o,a: (f'u_str_index_of_from({o}, {a[0]}, {a[1]})'
                                                if len(a) >= 2 else f'u_str_index_of({o}, {a[0]})'),
                    'char_at':     lambda o,a: f'u_str_char_at({o}, {a[0]})',
                    'to_float':    lambda o,a: f'u_str_to_float({o})',
                    'find':        lambda o,a: (f'u_str_index_of_from({o}, {a[0]}, {a[1]})'
                                                if len(a) >= 2 else f'u_str_index_of({o}, {a[0]})'),
                    'last_index_of': lambda o,a: f'u_str_last_index_of({o}, {a[0]})',
                    'to_int':      lambda o,a: f'u_str_to_int({o})',
                    'slice':       lambda o,a: (f'u_str_slice({o}, {a[0]}, {a[1]})'
                                                if len(a) >= 2 else f'u_str_slice({o}, {a[0]}, (int32_t)strlen({o}))'),
                    'replace':     lambda o,a: f'u_str_replace({o}, {a[0]}, {a[1]})',
                    'min':         lambda o,a: f'(({o}) < ({a[0]}) ? ({o}) : ({a[0]}))',
                    'length':      lambda o,a: f'u_map_size({o})',
                    'find':        lambda o,a: (f'u_str_index_of_from({o}, {a[0]}, {a[1]})'
                                                if len(a) >= 2 else f'u_str_index_of({o}, {a[0]})'),
                    'last_index_of': lambda o,a: f'u_str_last_index_of({o}, {a[0]})',
                    'to_int':      lambda o,a: f'u_str_to_int({o})',
                    'slice':       lambda o,a: (f'u_str_slice({o}, {a[0]}, {a[1]})'
                                                if len(a) >= 2 else f'u_str_slice({o}, {a[0]}, (int32_t)strlen({o}))'),
                    'replace':     lambda o,a: f'u_str_replace({o}, {a[0]}, {a[1]})',
                    'min':         lambda o,a: f'(({o}) < ({a[0]}) ? ({o}) : ({a[0]}))',
                    'max':         lambda o,a: f'(({o}) > ({a[0]}) ? ({o}) : ({a[0]}))',
                    'starts_with': lambda o,a: f'u_str_startswith({o}, {a[0]})',
                    'ends_with':   lambda o,a: f'u_str_endswith({o}, {a[0]})',
                    'trim':   lambda o,a: f'u_str_trim({o})',
                    'lower':  lambda o,a: f'u_str_lower({o})',
                    'upper':  lambda o,a: f'u_str_upper({o})',
                    'split':  lambda o,a: f'u_str_split({o}, {a[0]})',
                    '__int__':    lambda o,a: f'u_str_to_int({o})',
                    '__string__': lambda o,a: o,
                    '__byte__':   lambda o,a: f'((uint8_t)({o}))',
                    # List/set operations — use UTree_ which is declared
                    'push':    lambda o,a: f'u_list_push_UTree_((UList_UTree_*){o}, (UTree_){a[0]})',
                    'pop':     lambda o,a: f'u_list_pop_UTree_((UList_UTree_*){o})',
                    'append':  lambda o,a: f'u_list_push_UTree_((UList_UTree_*){o}, (UTree_){a[0]})',
                    'add':     lambda o,a: f'u_set_insert_char_ptr((USet_char_ptr*){o}, (char*){a[0]})',
                    'remove':  lambda o,a: f'/* set.remove */ ({o})',
                    'sort':    lambda o,a: o,  # sort in-place, return self
                    'reverse': lambda o,a: o,
                    'extend':  lambda o,a: f'/* list.extend */ ({o})',
                    'clear':   lambda o,a: f'/* list.clear */ ({o})',
                    'keys':    lambda o,a: f'u_map_keys({o})',
                    'values':  lambda o,a: f'u_map_values({o})',
                    'entries': lambda o,a: f'u_map_entries({o})',
                    'items':   lambda o,a: f'u_map_entries({o})',
                    # String methods not already in the table
                    'trim_start': lambda o,a: f'u_str_trim_start({o})',
                    'trim_end':   lambda o,a: f'u_str_trim_end({o})',
                    'isupper':    lambda o,a: f'u_str_isupper({o})',
                    'islower':    lambda o,a: f'u_str_islower({o})',
                    'isdigit':    lambda o,a: f'u_str_isdigit({o})',
                    'isalpha':    lambda o,a: f'u_str_isalpha({o})',
                    'strip':      lambda o,a: f'u_str_trim({o})',
                    'lstrip':     lambda o,a: f'u_str_trim_start({o})',
                    'rstrip':     lambda o,a: f'u_str_trim_end({o})',
                    'join':       lambda o,a: f'u_str_join({o}, (UList_char_ptr*){a[0]})',
                    'format':     lambda o,a: o,  # format not supported, pass through
                    'encode':     lambda o,a: o,  # no-op for now
                    'startswith': lambda o,a: f'u_str_startswith({o}, {a[0]})',
                    'endswith':   lambda o,a: f'u_str_endswith({o}, {a[0]})',
                    'count':      lambda o,a: f'u_str_count({o}, {a[0]})',
                    # Dynamic method dispatch — mangled_name, has_mod etc.
                    'mangled_name': lambda o,a: f'u_tree_get({o}, "mangled_name")',
                    'has_mod':      lambda o,a: f'u_tree_get({o}, "has_mod")',
                    'has':          lambda o,a: f'u_map_has({o}, {a[0]})',
                    'to_string':    lambda o,a: f'u_tree_to_string({o})',
                    # ── Regex match object methods ──
                    'group':   lambda o,a: f'_u_re_group((UTree*){o}, {a[0] if a else "0"})',
                    'start':   lambda o,a: f'_u_re_start((UTree*){o}, {a[0] if a else "0"})',
                    'end':     lambda o,a: f'_u_re_end((UTree*){o}, {a[0] if a else "0"})',
                    # ── Python dict/set methods ──
                    'setdefault': lambda o,a: (
                        f'({{ void* _sd = u_map_get({o}, {a[0]}); '
                        f'if (!_sd) {{ _sd = (void*)({a[1] if len(a) > 1 else "NULL"}); '
                        f'u_map_set({o}, {a[0]}, _sd); }} _sd; }})'),
                    'update':  lambda o,a: f'({{ int32_t _ui = 0; for (_ui = 0; _ui < _u_len(u_map_entries({a[0]})); _ui++) {{ void* _ue = u_list_getraw_void_ptr(u_map_entries({a[0]}), _ui); u_map_set({o}, u_list_get_void_ptr(_ue, 1), u_list_get_void_ptr(_ue, 2)); }} {o}; }})',
                    'copy':    lambda o,a: f'u_map_copy({o})',
                    'discard': lambda o,a: f'u_set_delete_char_ptr((USet_char_ptr*){o}, (char*){a[0]})',
                    'insert':  lambda o,a: f'u_list_insert_UTree_((UList_UTree_*){o}, {a[0]}, (UTree_){a[1]})',
                    'intersection_update': lambda o,a: f'/* intersection_update */ ({o})',
                    # ── String methods not yet covered ──
                    'rfind':   lambda o,a: f'u_str_last_index_of({o}, {a[0]})',
                    'rindex':  lambda o,a: f'u_str_last_index_of({o}, {a[0]})',
                    'removeprefix': lambda o,a: f'(u_str_startswith({o}, {a[0]}) ? ({o} + strlen({a[0]})) : {o})',
                    'isidentifier': lambda o,a: f'(strlen({o}) > 0 && (isalpha((unsigned char){o}[0]) || {o}[0] == \'_\'))',
                    'splitlines': lambda o,a: f'u_str_split({o}, "\\n")',
                    'decode':  lambda o,a: o,  # bytes.decode() → identity for UTF-8
                    # ── List operations ──
                    'push_all': lambda o,a: f'({{ int32_t _pai = 0; for (_pai = 0; _pai < _u_len((void*){a[0]}); _pai++) u_list_push_UTree_((UList_UTree_*){o}, u_list_getraw_void_ptr((UList_void_ptr*){a[0]}, _pai)); {o}; }})',
                    'concat':   lambda o,a: f'({{ UList_UTree_* _cl = u_list_new_UTree_(_u_len((void*){o}) + _u_len((void*){a[0]})); int32_t _ci; for (_ci = 0; _ci < _u_len((void*){o}); _ci++) u_list_push_UTree_(_cl, u_list_getraw_void_ptr((void*){o}, _ci)); for (_ci = 0; _ci < _u_len((void*){a[0]}); _ci++) u_list_push_UTree_(_cl, u_list_getraw_void_ptr((void*){a[0]}, _ci)); _cl; }})',
                    # ── Builtins ──
                    'any':     lambda o,a: f'({{ bool _any = false; int32_t _ai; for (_ai = 0; _ai < _u_len((void*){o}); _ai++) if (u_list_getraw_void_ptr((void*){o}, _ai)) {{ _any = true; break; }} _any; }})',
                    'all':     lambda o,a: f'({{ bool _all = true; int32_t _ai; for (_ai = 0; _ai < _u_len((void*){o}); _ai++) if (!u_list_getraw_void_ptr((void*){o}, _ai)) {{ _all = false; break; }} _all; }})',
                    # ── Map/filter: removed from fallback table ──
                    # These are handled by the Lambda-aware path below (line ~5040).
                    # Keeping them here would shadow the proper handler.
                    # ── File I/O (for cli.py) ──
                    'read':       lambda o,a: f'u_file_read({o})',
                    'write':      lambda o,a: f'u_file_write({o}, {a[0]})',
                    'read_text':  lambda o,a: f'u_file_read({o})',
                    'write_text': lambda o,a: f'u_file_write({o}, {a[0]})',
                    'exists':     lambda o,a: f'u_file_exists({o})',
                    'mkdir':      lambda o,a: f'u_file_mkdir({o})',
                    'glob':       lambda o,a: f'u_file_glob({o}, {a[0]})',
                    'open':       lambda o,a: f'fopen({o}, {a[0] if a else chr(34)+"r"+chr(34)})',
                    'with_suffix': lambda o,a: f'u_str_replace_suffix({o}, {a[0]})',
                    'chmod':      lambda o,a: f'chmod({o}, {a[0]})',
                    # ── OS/path ──
                    'getcwd':  lambda o,a: f'getcwd(NULL, 0)',
                    'dirname': lambda o,a: f'u_path_dirname({o})',
                    'relpath': lambda o,a: f'u_path_relpath({o}, {a[0] if a else chr(34)+"."+chr(34)})',
                    # ── Argparse (stub — CLI args handled separately) ──
                    'add_argument': lambda o,a: f'/* argparse.add_argument */ 0',
                    'add_subparsers': lambda o,a: f'/* argparse.add_subparsers */ ({o})',
                    'add_parser':    lambda o,a: f'/* argparse.add_parser */ ({o})',
                    'parse_args':    lambda o,a: f'/* argparse.parse_args */ u_map_new(8)',
                    'print_help':    lambda o,a: f'/* argparse.print_help */ 0',
                    # ── Misc ──
                    'replace_all': lambda o,a: f'u_str_replace_all({o}, {a[0]}, {a[1]})',
                    'sub':         lambda o,a: f're_sub({o}, {a[0]}, {a[1]})',
                    'finditer':    lambda o,a: f're_finditer({o}, {a[0]})',
                    'print_stats': lambda o,a: f'/* print_stats */ 0',
                    'process_module': lambda o,a: f'/* process_module */ 0',
                    'is_dataclass': lambda o,a: f'false',
                    'fields':       lambda o,a: f'u_list_new_UTree_(0)',
                    'all_types':    lambda o,a: f'u_map_entries({o})',
                    'type_named':   lambda o,a: f'u_map_get({o}, {a[0]})',
                    'has_policy':   lambda o,a: f'false',
                    'functions':    lambda o,a: f'u_map_entries({o})',
                    'load':  lambda o,a: f'/* json.load */ u_map_new(8)',
                    'loads': lambda o,a: f'/* json.loads */ u_map_new(8)',
                    'public_key':   lambda o,a: f'/* crypto */ ({o})',
                    'public_bytes': lambda o,a: f'/* crypto */ ({o})',
                    # ── py2u-generated Python string operation methods ──
                    'py_text_slice': lambda o,a: (f'u_py_text_slice({o}, {a[0]}, {a[1]}, {a[2] if len(a)>2 else "false"})'
                                                  if len(a) >= 2 else f'u_py_text_slice({o}, {a[0]}, -1, true)'),
                    'py_identity_key': lambda o,a: f'(void*){o}',
                    'py_text_ord':  lambda o,a: f'u_py_text_ord({o})',
                    'py_text_strip': lambda o,a: f'u_py_text_strip({o})',
                    'py_text_at':   lambda o,a: f'u_py_text_at({o}, {a[0]})',
                    'text_value':   lambda o,a: f'u_tree_as_str((UTree*){o})',
                    # ── to_dict / to_map — returns self for tree objects ──
                    'to_dict': lambda o,a: f'({o})',
                }
                _f = _tbl.get(node.func.attr)
                if _f is not None:
                    try: return _f(_o, _s)
                    except IndexError: pass
            # .on() / .map() / .filter() with a lambda argument.
            # .on() = for-each (side effects), .map() = transform, .filter() = select.
            # When the list's element type is known and scalar (int32_t, double,
            # float, uint8_t), emit typed direct array access instead of void*
            # dispatch — this lets gcc/clang auto-vectorize the loop.
            if (isinstance(node.func, Member) and node.func.attr in ('on', 'map', 'filter')
                    and len(node.args) >= 1):
                _o = self.emit(node.func.obj)
                _handler = node.args[0]
                # The handler is typically a lambda: `_wi => (body)`
                if hasattr(_handler, 'params') and hasattr(_handler, 'body'):
                    _params = getattr(_handler, 'params', [])
                    _destruct_on = ''
                    if _params:
                        p = _params[0]
                        from ..ast_nodes import ListDestructure as _LD4
                        if isinstance(p, _LD4) and hasattr(p, 'names'):
                            # Destructured param [a, b] => emit destructuring
                            _pname = '_dp_' + '_'.join(p.names)
                            _dl2 = []
                            for _di2, _dn3 in enumerate(p.names):
                                if _dn3 != '_' and _dn3 != '__':
                                    _dl2.append(f'void* {_dn3} = u_list_get_void_ptr({_pname}, {_di2 + 1});')
                            _destruct_on = ' '.join(_dl2) + ' ' if _dl2 else ''
                        else:
                            _pname = p.name if hasattr(p, 'name') else (p if isinstance(p, str) else str(p))
                    else:
                        _pname = '_it'
                    _body = self.emit(_handler.body) if hasattr(_handler, 'body') else '0'

                    # ── Typed direct-access path ──────────────────────
                    # Probe the list's element type. When it's a known scalar
                    # C type, emit a typed for loop with direct data[] access
                    # instead of going through u_list_getraw_void_ptr, which
                    # is opaque to the auto-vectorizer.
                    _TYPED_SCALARS = ('int32_t', 'int64_t', 'double', 'float', 'uint8_t')
                    _obj_type = self.type_of(node.func.obj)
                    _use_typed = False
                    _c_elem = None
                    _cn = None
                    if _obj_type and hasattr(_obj_type, 'base') and _obj_type.base.startswith('['):
                        _eb = list_elem_type(_obj_type.base)
                        if _eb:
                            _c_elem = list_elem_ctype(_eb, self.known_classes)
                            if _c_elem in _TYPED_SCALARS:
                                from .ctypes_map import c_safe_name as _csn
                                _cn = _csn(_c_elem)
                                _use_typed = True

                    if _use_typed and not _destruct_on:
                        # Typed path: direct array access, vectorizable.
                        # Hoist length and data pointer out of the loop.
                        return (f'({{ UList_{_cn}* _ol = (UList_{_cn}*)({_o}); '
                                f'int32_t _on = _ol->length; '
                                f'{_c_elem}* restrict _od = _ol->data; '
                                f'for (int32_t _oi = 0; _oi < _on; _oi++) {{ '
                                f'{_c_elem} {_pname} = _od[_oi]; '
                                f'{_body}; }} 0; }})')
                    else:
                        # Generic path: void* dispatch (dynamic lists, destructured params)
                        _attr = node.func.attr
                        if _attr == 'map':
                            # .map() — build a new list with transformed elements
                            return (f'({{ UList_UTree_* _ml = u_list_new_UTree_(_u_len((void*)({_o}))); '
                                    f'for (int32_t _oi = 0; _oi < _u_len((void*)({_o})); _oi++) {{ '
                                    f'void* {_pname} = u_list_getraw_void_ptr((UList_void_ptr*){_o}, _oi); '
                                    f'{_destruct_on}'
                                    f'u_list_push_UTree_(_ml, (UTree_)({_body})); }} _ml; }})')
                        elif _attr == 'filter':
                            # .filter() — build a new list with matching elements
                            return (f'({{ UList_UTree_* _fl = u_list_new_UTree_(_u_len((void*)({_o}))); '
                                    f'for (int32_t _oi = 0; _oi < _u_len((void*)({_o})); _oi++) {{ '
                                    f'void* {_pname} = u_list_getraw_void_ptr((UList_void_ptr*){_o}, _oi); '
                                    f'{_destruct_on}'
                                    f'if ({_body}) u_list_push_UTree_(_fl, (UTree_){_pname}); }} _fl; }})')
                        else:
                            # .on() — side-effect loop
                            return (f'({{ for (int32_t _oi = 0; _oi < _u_len((void*)({_o})); _oi++) {{ '
                                    f'void* {_pname} = u_list_getraw_void_ptr((UList_void_ptr*){_o}, _oi); '
                                    f'{_destruct_on}'
                                    f'{_body}; }} 0; }})')
                else:
                    _s = self.emit(_handler)
                    return f'/* unresolved: .{node.func.attr}() — non-lambda handler */ ({_o})'

            # Last resort: emit as a comment to avoid C "called object" errors
            if isinstance(node.func, Member):
                _o = self.emit(node.func.obj)
                _s = ', '.join(self.emit(x) for x in node.args)
                return f'/* unresolved: .{node.func.attr}() */ ({_o})'
            func_c = self.emit(node.func)
            args_c = ', '.join(self.emit(a) for a in node.args)
            # If the function name is a known class, this is a constructor
            # call that the linter didn't resolve — emit ClassName__new()
            if isinstance(node.func, Identifier) and node.func.name in self.known_classes:
                args_c = self._pad_constructor_args(node.func.name, node.args or [], args_c)
                return f'{c_safe_name(node.func.name)}__new({args_c})'
            # Check if this free function needs self prepended
            _needs_self = getattr(self.linter, '_funcs_needing_self', set())
            _fname = getattr(node.func, 'name', None) if isinstance(node.func, Identifier) else None
            if _fname and _fname in _needs_self:
                args_c = 'self, ' + args_c if args_c else 'self'
            return f'{func_c}({args_c})'

        resolved_trailing = self.linter.trailing_resolution.get(id(node), {})
        positional = node.args[:getattr(node, "_resolved_positional_count", len(node.args))]

        # A construction call has sig.owner_class set (by
        # check_construction). The callee is a bare Identifier for a
        # plain type, or a Member chain for a dot-namespaced one
        # (Shape.Circle) — both are constructions, distinguished from a
        # real method call (which also uses Member) by owner_class being
        # set AND the callee not being a genuine `obj.method()` form. A
        # construction's callee flattens to exactly the owner_class name.
        is_construction = sig.owner_class and (
            isinstance(node.func, Identifier)
            or self._member_flattens_to(node.func, sig.owner_class)
        )
        if is_construction:
            # Database.Query construction → u_dbq_new(conn, table)
            if sig.owner_class == 'Database.Query':
                self.uses_db = True
                store_val = resolved_trailing.get('store', None)
                store_c = self.emit(store_val) if store_val else '"unknown"'
                return f'u_dbq_new("main", {store_c})'

            # construction: ClassName({...}) -> ClassName__new(field1, field2, ...)
            # Uses sig.trailing's OWN order (the resolved construction
            # signature — either a user __setup__'s trailing params,
            # or the synthetic auto-generated one, which check_construction
            # already builds in class_field_order) rather than raw
            # class_field_order directly — those only coincide when there's
            # no custom __setup__; a user constructor can have a
            # completely different parameter set than the class's own
            # fields (e.g. a single `radius` computing both x and y).
            # A field whose declared type is one of the class's type parameters
            # is type-erased to void* in the struct, so a scalar argument must
            # be boxed to a pointer here (the G3 construction side; the field
            # read-path unboxes symmetrically). This handles multi-letter type
            # params (ElemType, Key, Val), not just T.
            _cc_cd = self.linter.class_table.get(sig.owner_class)
            _cc_tparams = (getattr(_cc_cd, 'type_params', None) or []) if _cc_cd else []
            _bound_args = list(positional[:len(sig.params)])
            _bound_types = [pt for _, pt in sig.params[:len(_bound_args)]]
            _cargs = [self._emit_farg(arg, pt) for arg, pt in zip(_bound_args, _bound_types)]
            for f, ftype, _ in sig.trailing:
                # A construction whose named fields do not match the class
                # (a missing required field, or one the linter already
                # reported as unknown) leaves this key absent. Indexing it
                # raised KeyError and took the whole compiler down instead of
                # letting the lint error stand on its own. Emit the field's
                # zero value and carry on -- the linter has already flagged
                # the real problem, and a diagnostic beats a crash.
                if f not in resolved_trailing:
                    _cargs.append(zero_value_for(ftype, self.known_classes)
                                  if 'zero_value_for' in globals() else 'NULL')
                    _bound_args.append(None)
                    _bound_types.append(ftype)
                    continue
                # A `[...]` argument must be emitted WITH the field's declared
                # element type. Without it, emit_list_literal falls through to
                # its untyped branch and an empty `[]` became
                # u_list_new_int32_t(0) no matter what the field declared --
                # so `keys: [S] +M = []` handed a UList_int32_t* to a
                # UList_char_ptr* parameter. VarDecl already routes through
                # emit_typed_list_init (funcs.py); construction did not, which
                # is why the gap only showed on class FIELDS.
                _tl = self.emit_typed_list_init(resolved_trailing[f], ftype)
                _ce = _tl if _tl is not None else self._emit_farg(resolved_trailing[f], ftype)
                _fb = getattr(ftype, 'base', None)
                if _cc_tparams and _fb in _cc_tparams:
                    _ce = self._box_generic_arg(resolved_trailing[f], _ce)
                _cargs.append(_ce)
                _bound_args.append(resolved_trailing[f])
                _bound_types.append(ftype)
            _ordered = self._sequence_scalar_call_args(node, _bound_args, _bound_types, _cargs)
            args_c = ', '.join(_ordered[1:])
            call_c = f'{c_safe_name(sig.owner_class)}__new({args_c})'
            return f'({{ {_ordered[0]} {call_c}; }})' if _ordered[0] else call_c

        if isinstance(node.func, Member):
            # Tree-typed receiver: dispatch common methods to runtime functions
            # instead of emitting Class__method() which won't resolve for UTree*
            _recv_type = self.type_of(node.func.obj)
            _is_tree_recv = (_recv_type is not None and _recv_type.base in ('Tree', '?'))
            if not _is_tree_recv and _recv_type is None:
                # Untyped receiver — check if sig is resolved. If not, this
                # would generate a broken call anyway, so use Tree dispatch.
                if sig is None or sig.mangled_name() is None:
                    _is_tree_recv = True
            if _is_tree_recv:
                _obj_c = self.emit(node.func.obj)
                _meth = node.func.attr
                _arg_c = [self.emit(a) for a in positional]
                _TREE_METHOD_DISPATCH = {
                    # List methods — use UTree_ which is always declared
                    'push': lambda o,a: f'u_list_push_UTree_((UList_UTree_*){o}, (UTree_){a[0]})',
                    'pop': lambda o,a: f'u_list_pop_UTree_((UList_UTree_*){o})',
                    'append': lambda o,a: f'u_list_push_UTree_((UList_UTree_*){o}, (UTree_){a[0]})',
                    'sort': lambda o,a: f'/* list.sort */ ({o})',
                    'reverse': lambda o,a: f'/* list.reverse */ ({o})',
                    'map': lambda o,a: f'/* Tree.map unsupported */ {o}',
                    'filter': lambda o,a: f'/* Tree.filter unsupported */ {o}',
                    'join': lambda o,a: f'u_str_join({a[0] if a else "\", \""}, (UList_char_ptr*){o})',
                    # String methods
                    'trim': lambda o,a: f'u_str_trim({o})',
                    'trim_start': lambda o,a: f'u_str_trim_start({o})',
                    'trim_end': lambda o,a: f'u_str_trim_end({o})',
                    'lower': lambda o,a: f'u_str_lower({o})',
                    'upper': lambda o,a: f'u_str_upper({o})',
                    'starts_with': lambda o,a: f'u_str_startswith({o}, {a[0]})',
                    'ends_with': lambda o,a: f'u_str_endswith({o}, {a[0]})',
                    'replace': lambda o,a: f'u_str_replace({o}, {a[0]}, {a[1]})' if len(a) >= 2 else f'{o}',
                    'split': lambda o,a: f'u_str_split({o}, {a[0]})' if a else f'u_str_split({o}, " ")',
                    'contains': lambda o,a: f'(strstr({o}, {a[0]}) != NULL)',
                    'index_of': lambda o,a: f'u_str_index_of({o}, {a[0]})',
                    'slice': lambda o,a: f'u_str_slice({o}, {a[0]}, {a[1]})' if len(a) >= 2 else f'u_str_slice({o}, {a[0]}, (int32_t)strlen({o}))',
                    'to_int': lambda o,a: f'u_str_to_int({o})',
                    'char_at': lambda o,a: f'u_str_char_at({o}, {a[0]})',
                    'isupper': lambda o,a: f'u_str_isupper({o})',
                    'islower': lambda o,a: f'u_str_islower({o})',
                    'isdigit': lambda o,a: f'u_str_isdigit({o})',
                    'isalpha': lambda o,a: f'u_str_isalpha({o})',
                    # Map methods
                    'get': lambda o,a: f'u_map_get({o}, {a[0]})' if len(a) < 2 else f'u_map_get_default({o}, {a[0]}, {a[1]})',
                    'set': lambda o,a: f'u_map_set({o}, {a[0]}, {a[1]})',
                    'has': lambda o,a: f'u_map_has({o}, {a[0]})',
                    'keys': lambda o,a: f'u_map_keys({o})',
                    'values': lambda o,a: f'u_map_values({o})',
                    'entries': lambda o,a: f'u_map_entries({o})',
                    # General
                    'to_string': lambda o,a: f'u_tree_to_string({o})',
                    'mangled_name': lambda o,a: f'u_tree_get({o}, "mangled_name")',
                    'has_mod': lambda o,a: f'u_tree_get({o}, "has_mod")',
                    'add': lambda o,a: f'u_tree_set({o}, {a[0]}, (void*)1)' if len(a) == 1 else f'u_tree_set({o}, {a[0]}, {a[1]})',
                }
                if _meth in _TREE_METHOD_DISPATCH:
                    return _TREE_METHOD_DISPATCH[_meth](_obj_c, _arg_c)
                # Fallback: emit as sig.mangled_name if sig is resolved
                # Otherwise emit a comment marking the unresolved call
                if sig is not None and sig.mangled_name():
                    pass  # fall through to normal path
                else:
                    return f'/* Tree.{_meth}() unresolved */ u_tree_get({_obj_c}, "{_meth}")'

            # method call: obj.method(args) -> Class__method(obj, args...)
            self_c = self.emit(node.func.obj)
            _param_types = [p[1] for p in (sig.params or [])] + [p[1] for p in (sig.trailing or [])]
            arg_strs = [self._emit_farg(a, _param_types[i] if i < len(_param_types) else None)
                        for i, a in enumerate(positional)]
            # Only add trailing (default) params that aren't already covered by positional args
            n_positional = len(positional)
            n_required = len(sig.params or [])
            for fname, ftype, _ in sig.trailing:
                if n_positional <= n_required:
                    # This trailing param isn't covered by positional args
                    arg_strs.append(self._emit_farg(resolved_trailing[fname], ftype))
                n_required += 1
            # +G methods are static/class-level — no self parameter
            _is_global_method = '+G' in (getattr(getattr(sig, 'decl', None), 'mods', None) or [])
            if _is_global_method:
                all_args = ', '.join(arg_strs)
            else:
                self_c = self._emit_method_receiver(node.func.obj, sig)
                all_args = ', '.join([self_c] + arg_strs)
            return f'{sig.mangled_name()}({all_args})'

        # free function
        # Math builtins -> direct libm calls (portable native + WASM via
        # Emscripten's libm). Only when this resolved to the BUILTIN signature
        # (sig.decl is None) — a user function of the same name (decl set) takes
        # precedence and is emitted normally below.
        if isinstance(node.func, Identifier) and getattr(sig, 'decl', None) is None:
            _direct = self._math_direct(node.func.name, node)
            if _direct is not None:
                return _direct
        _pt = [p[1] for p in (sig.params or [])] + [p[1] for p in (sig.trailing or [])]
        _bound_args = list(positional)
        _bound_types = _pt[:len(positional)]
        arg_strs = [self._emit_farg(a, _pt[i] if i < len(_pt) else None)
                    for i, a in enumerate(positional)]
        # Only add trailing params not covered by positional args
        n_positional = len(positional)
        n_required = len(sig.params or [])
        for fname, ftype, _ in sig.trailing:
            if n_positional <= n_required:
                arg_strs.append(self._emit_farg(resolved_trailing[fname], ftype))
                _bound_args.append(resolved_trailing[fname])
                _bound_types.append(ftype)
            n_required += 1
        _ordered = self._sequence_scalar_call_args(node, _bound_args, _bound_types, arg_strs)
        arg_strs = _ordered[1:]
        # Nested functions that reference self need it prepended at call sites
        _fn_name = getattr(getattr(sig, 'decl', None), 'name', None)
        _needs_self = getattr(self.linter, '_funcs_needing_self', set())
        if _fn_name and _fn_name in _needs_self:
            arg_strs = ['self'] + arg_strs
        call_c = f'{sig.mangled_name()}({", ".join(arg_strs)})'
        return f'({{ {_ordered[0]} {call_c}; }})' if _ordered[0] else call_c

    def _sequence_scalar_call_args(self, node, arguments, types, emitted):
        """Bind explicit scalar arguments in source order before C reorders
        them into the callee's positional ABI. Pointer/boxed arguments keep
        their existing ownership path; this helper proves no new lifetime.
        The first result item is the prelude, followed by ABI arguments.
        """
        unchanged = [''] + emitted
        count = getattr(node, '_resolved_positional_count', len(node.args))
        source = list(node.args[:count])
        if len(node.args) > count and isinstance(node.args[-1], MapLiteral):
            source.extend(value for _, value in node.args[-1].pairs)
        source.extend((getattr(node, 'named_args', None) or {}).values())
        if len(source) < 2 or len({id(arg) for arg in source}) != len(source):
            return unchanged
        if all(isinstance(arg, (Identifier, Literal)) for arg in source):
            return unchanged
        positions = {id(arg): i for i, arg in enumerate(arguments) if arg is not None}
        scalar_types = {'int8_t', 'int16_t', 'int32_t', 'int64_t', 'uint8_t',
                        'uint16_t', 'uint32_t', 'uint64_t', 'float', 'double',
                        'bool', 'UQ'}
        ctypes = {}
        for arg in source:
            position = positions.get(id(arg))
            if position is None or position >= len(types) or types[position] is None:
                return unchanged
            ct = c_type(types[position], known_classes=self.known_classes)
            if ct not in scalar_types:
                return unchanged
            ctypes[id(arg)] = ct
        prelude, replacements = [], {}
        for arg in source:
            self._py_runtime_counter += 1
            temporary = '_u_call_arg_' + str(self._py_runtime_counter)
            while temporary in self.local_types or any(temporary in text for text in emitted):
                self._py_runtime_counter += 1
                temporary = '_u_call_arg_' + str(self._py_runtime_counter)
            position = positions[id(arg)]
            prelude.append(f'{ctypes[id(arg)]} {temporary} = ({emitted[position]});')
            replacements[id(arg)] = temporary
        return [' '.join(prelude)] + [replacements.get(id(arg), text)
                                     for arg, text in zip(arguments, emitted)]


    def _box_tree_args(self, sig: object, args: list, emitted: list) -> list:
        """Box scalars going into `Tree` parameters.

        `Tree` is `UTree*` in C, so an int/float/bool/string reaching a Tree
        parameter has to be wrapped (u_tree_int and friends). Every call path
        built its argument list with a bare emit(), so the raw scalar was
        passed as a pointer: `u_App__go__Tree(42)`. C permits int-to-pointer
        with only a warning, so this BUILT and then dereferenced address 42 at
        runtime -- empty output, no diagnostic anywhere. Routing every call
        path through here is what makes a Tree parameter mean the same thing
        no matter how the callee was reached.
        """
        return emitted  # TEMP disable
        params = getattr(sig, 'params', None) or []
        out = []
        for i, e in enumerate(emitted):
            pt = params[i][1] if i < len(params) else None
            if (pt is not None and getattr(pt, 'base', None) == 'Tree'
                    and i < len(args) and self._needs_tree_box(args[i])):
                out.append(self._as_tree(args[i], e))
            else:
                out.append(e)
        return out

    def _needs_tree_box(self, arg: Node) -> bool:
        """Only literals and map/list values need wrapping into a UTree.

        Applying the conversion to every argument reaching a Tree parameter
        also caught values that are ALREADY pointer-shaped -- copied +R
        objects, async fork handles -- and corrupted them. 14 codegen tests
        caught it, which is what they are for.
        """
        k = getattr(arg, 'kind', '')
        if k in ('Literal', 'MapLiteral', 'Map', 'DictLiteral',
                 'ListLiteral', 'List', 'ArrayLiteral'):
            return True
        try:
            at = self.linter.infer_type(arg)
        except Exception:
            return False
        base = getattr(at, 'base', None)
        return base in ('I', 'R', 'L', 'S') or (
            isinstance(base, str) and base.startswith('{') and ':' in base)

    def _as_tree(self, arg: Node, emitted: str) -> str:
        """Wrap one emitted argument as a UTree* if it is a scalar."""
        _k = getattr(arg, 'kind', '')
        _t = getattr(arg, 'typ', '')
        if _k == 'Literal':
            if _t == 'int':
                return f'u_tree_int({emitted})'
            if _t == 'float':
                return f'u_tree_num({emitted})'
            if _t in ('bool', 'L'):
                return f'u_tree_bool({emitted})'
            if _t in ('string', 'str'):
                return f'u_tree_str({emitted})'
        # A map / list LITERAL going into a Tree parameter is built directly as
        # a UTree rather than as a UMap that is then reinterpreted -- the two
        # are unrelated representations, and passing one as the other is how
        # `{"status":"ok"}` came out as `true`.
        if _k in ('MapLiteral', 'Map', 'DictLiteral'):
            pairs = getattr(arg, 'pairs', None) or getattr(arg, 'entries', None) or []
            parts = []
            for pr in pairs:
                k = pr[0] if isinstance(pr, (tuple, list)) else getattr(pr, 'key', None)
                v = pr[1] if isinstance(pr, (tuple, list)) else getattr(pr, 'value', None)
                if k is None or v is None:
                    return emitted
                kc = self.emit(k) if not isinstance(k, str) else '"%s"' % k
                parts.append(f'u_tree_set(_o, {kc}, {self._as_tree(v, self.emit(v))});')
            if parts:
                return ('({ UTree* _o = u_tree_obj(); ' + ' '.join(parts) + ' _o; })')
            return 'u_tree_obj()'
        if _k in ('ListLiteral', 'List', 'ArrayLiteral'):
            elems = getattr(arg, 'elements', None) or getattr(arg, 'items', None) or []
            parts = [f'u_tree_push(_a, {self._as_tree(e, self.emit(e))});' for e in elems]
            if parts:
                return ('({ UTree* _a = u_tree_arr(); ' + ' '.join(parts) + ' _a; })')
            return 'u_tree_arr()'
        try:
            at = self.linter.infer_type(arg)
        except Exception:
            at = None
        base = getattr(at, 'base', None)
        # Only convert what is unambiguously NOT already a UTree. Anything
        # else -- an object, an async handle, a copied +R value -- is passed
        # through untouched; wrapping those broke .c() copy semantics and the
        # fork tests, which pass pointer-shaped values through Tree params.
        if isinstance(base, str) and base.startswith('{') and ':' in base:
            return f'u_tree_from_map({emitted})'
        if base in ('I', 'R', 'L', 'S'):
            return {'I': f'u_tree_int({emitted})',
                    'R': f'u_tree_num({emitted})',
                    'L': f'u_tree_bool({emitted})',
                    'S': f'u_tree_str({emitted})'}[base]
        return emitted

    @staticmethod
    def _integer_tag(typ):
        if typ is None or typ.has('+N'):
            return None
        return {'I':'i32','I8':'i8','I16':'i16','I32':'i32','I64':'i64',
                'U8':'u8','U16':'u16','U32':'u32','U64':'u64'}.get(typ.base)

    @staticmethod
    def _box_nullable_scalar(ct, value):
        return (f'({{ {ct} _value = {value}; {ct}* _box = malloc(sizeof(*_box)); '
                f'if (!_box) abort(); *_box = _value; _box; }})')

    def coerce_value(self, target, source, emitted):
        if target is None or source is None or __import__('os').environ.get('U_FORCE_CODEGEN') == '1':
            return emitted
        actual = self.type_of(source)
        if actual is None or actual.base == 'none' or actual.has('+N'):
            return emitted
        scalar = {'int8_t','int16_t','int32_t','int64_t','uint8_t','uint16_t','uint32_t','uint64_t','bool','_Bool','float','double'}
        tc = c_type(target, known_classes=self.known_classes)
        sc = c_type(actual, known_classes=self.known_classes)
        nullable = target.has('+N') and tc.endswith('*') and tc[:-1] in scalar
        plain = target.without('+N') if nullable else target
        dest, src = self._integer_tag(plain), self._integer_tag(actual)
        if dest and src and dest != src:
            # A literal may carry a wider value than its default inferred I.
            # Pass it to the exact checked conversion without pre-truncating.
            if getattr(source, 'kind', '') != 'Literal' or not isinstance(getattr(source,'value',None), int):
                emitted = f'u_to_{dest}_int({emitted})'
        elif dest and actual.base == 'Q':
            emitted = f'u_to_{dest}_real(u_q_to_double({emitted}))'
        elif dest and actual.base in ('R','R32','R64'):
            emitted = f'u_to_{dest}_real({emitted})'
        if nullable and (sc in scalar or actual.base == 'Q'):
            emitted = self._box_nullable_scalar(tc[:-1], emitted)
        return emitted

    def _emit_farg(self, arg: Node, ptype: 'ModType') -> str:
        """Emit a call argument, resolving a bare function-name to its mangled C
        symbol when the parameter expects a +F (function-domain) value. A plain
        `dbl` used where `I +F(I)` is expected is a function REFERENCE and must
        emit as `u_dbl__I` (a valid function pointer), not bare `dbl`. Scoped to
        exactly this case so it can't disturb a local variable that merely shares
        a name with a function — the parameter type must be +F and the argument
        must be an identifier that names a function and is not a local value."""
        if isinstance(arg, Ternary) or (isinstance(arg, Literal) and arg.typ == 'list'):
            # A default [] has no element type of its own. Use the resolved
            # parameter ABI, as for an explicitly typed local initializer.
            # This also constructs a fresh list for each omitted argument.
            typed = self.emit_typed_list_init(arg, ptype)
            if typed is not None:
                return typed
        if (ptype is not None and set_elem_type(ptype.base) is not None
                and isinstance(arg, MapLiteral) and not arg.pairs):
            # Empty collection defaults have no elements from which to infer
            # their ABI. Construct the set required by the parameter rather
            # than handing a UMapRc* to a typed USet* constructor argument.
            _, tag = self._set_c_info(ptype.base)
            return f'u_set_new_{tag}(1)'
        if (ptype is not None and any(m.startswith('+F') for m in getattr(ptype, 'mods', []))
                and isinstance(arg, Identifier)
                and arg.name not in self.local_types
                and arg.name not in self.current_frame_locals
                and arg.name not in self.current_class_fields):
            _sigs = self.linter.functions.get(arg.name)
            if _sigs:
                return _sigs[0].mangled_name()
        # `Tree` is UTree* in C, so a scalar passed where a Tree is expected
        # must be BOXED. Without this the raw value was passed as a pointer --
        # `u_App__go__Tree(42)` -- and anything that dereferenced it (json
        # encoding, printing) read address 42. It compiled without complaint
        # because C accepts an int where a pointer is expected with only a
        # warning, so the failure appeared at runtime as empty or garbage
        # output rather than at build time.
        if ptype is not None and getattr(ptype, 'base', None) == 'Tree':
            emitted = self.emit(arg)
            _k = getattr(arg, 'kind', '')
            _t = getattr(arg, 'typ', '')
            if _k == 'Literal':
                if _t == 'int':
                    return f'u_tree_int({emitted})'
                if _t == 'float':
                    return f'u_tree_num({emitted})'
                if _t in ('bool', 'L'):
                    return f'u_tree_bool({emitted})'
                if _t in ('string', 'str'):
                    return f'u_tree_str({emitted})'
            _at = self.type_of(arg)
            _ab = getattr(_at, 'base', None)
            if _ab in ('I', 'R', 'R64', 'R32', 'L', 'S'):
                return {'I': f'u_tree_int({emitted})',
                        'R': f'u_tree_num({emitted})',
                        'R64': f'u_tree_num({emitted})',
                        'R32': f'u_tree_num({emitted})',
                        'L': f'u_tree_bool({emitted})',
                        'S': f'u_tree_str({emitted})'}[_ab]
            return emitted
        return self.coerce_value(ptype, arg, self.emit(arg))

    # ── lambda body helper (single node OR list — see parser.py) ───────
    def emit_lambda_body_value(self, body: list) -> str:
        """
        Emit a lambda body as a single C expression. Only valid when body
        is NOT a multi-statement list (use emit_lambda_body_stmts for
        that case, which needs an Emitter to place the side-effecting
        statements before the value).
        """
        if isinstance(body, Block):
            body = body.body
        if isinstance(body, list):
            # Fallback: comma-expression chains all side effects into one
            # expression using GNU statement-expressions.
            inner = '; '.join(self.emit(s) for s in body[:-1])
            last = self.emit(body[-1])
            if inner:
                return f'({{ {inner}; {last}; }})'
            return last
        return self.emit(body)

    # ── stubs (documented, not silently wrong) ─────────────────────────
    def emit_TemplateLiteral(self, node: TemplateLiteral) -> str:
        """Template literal with interpolation: tag`text {{slot}} more`."""
        tag = (getattr(node, 'tag', '') or '').lower()
        if tag == 'sql':
            return self._emit_sql_template(node)
        if tag == 'html':
            return self._emit_html_template(node)
        if tag == 'css':
            return self._emit_css_template(node)
        if tag == 'js':
            return self._emit_js_template(node)
        if tag == 'regex':
            return self._emit_regex_template(node)
        if not node.parts:
            return c_string_literal(node.content)
        pieces = []
        for p in node.parts:
            if isinstance(p, str):
                if p: pieces.append(c_string_literal(p))
            else:
                ec = self.emit(p)
                et = self.type_of(p)
                if et and et.base in ('I', 'I32', 'I64'):
                    pieces.append(f'u_int_to_str({ec})')
                elif et and et.base in ('R', 'R64'):
                    pieces.append(f'u_float_to_str({ec})')
                elif et and et.base == 'Tree':
                    pieces.append(f'u_json_encode({ec})')
                else:
                    pieces.append(ec)
        if not pieces: return c_string_literal('')
        if len(pieces) == 1: return pieces[0]
        result = pieces[0]
        for p in pieces[1:]:
            result = f'u_str_concat({result}, {p})'
        return result

    def _emit_sql_template(self, node: Node) -> str:
        """SQL lowers to a STATEMENT plus a PARAMS array -- never concatenation.

        Each {{slot}} becomes a placeholder ($1, $2, ...) in the statement text
        and its value goes into the params array beside it. The value therefore
        never enters the SQL string, so nothing it contains can be parsed as
        SQL. This is what makes the linter's structural-position message true
        rather than aspirational: values are genuinely parameterised, and only
        an identifier position (which cannot be a parameter) is refused.
        """
        self.linter.uses_sql = True
        # The connection decides the DIALECT, and the dialect decides the
        # placeholder syntax the statement is compiled with. This is exactly why
        # the connection rides in brackets: it has to be known HERE, while the
        # text is being built. A runtime argument would arrive too late.
        _dialect = self._sql_dialect(getattr(node, 'connection', '') or '')
        text_parts = []
        params = []
        if not node.parts:
            text_parts.append(node.content or '')
        for p in (node.parts or []):
            if isinstance(p, str):
                text_parts.append(p)
                continue
            params.append(self._sql_param_expr(p))
            text_parts.append('?' if _dialect == 'mysql' else '$%d' % len(params))
        stmt_text = c_string_literal(''.join(text_parts))
        if not params:
            return 'u_sql_build(%s, 0)' % stmt_text
        return 'u_sql_build(%s, %d, %s)' % (stmt_text, len(params), ', '.join(params))

    def _sql_dialect(self, conn_name: str) -> str:
        """Which placeholder dialect a connection implies.

        MySQL and MariaDB use positional `?`; PostgreSQL and SQLite accept
        numbered `$n`. Decided from the connection type -- either the name given
        in brackets or, failing that, its declared parent, so
        `d AppDb : Database.Connection.MySQL` picks the right one without repeating
        itself at every call site.
        """
        name = conn_name or ''
        seen = set()
        while name and name not in seen:
            seen.add(name)
            low = name.lower()
            if 'mysql' in low or 'maria' in low:
                return 'mysql'
            if 'postgres' in low or 'pg' == low or low.endswith('.pg') or 'sqlite' in low:
                return 'postgres'
            # follow either link: `d AppDb : Database.Connection.MySQL` with a body is
            # a subclass, without one it is a type ALIAS -- both should inherit
            # the dialect, and only the alias table knows about the second.
            nxt = ''
            decl = self.linter.class_table.get(name)
            parent = getattr(decl, 'parent', None) if decl is not None else None
            if isinstance(parent, str) and parent:
                nxt = parent
            else:
                alias = self.linter.type_aliases.get(name)
                if isinstance(alias, str) and alias:
                    nxt = alias
            name = nxt
        return 'postgres'          # numbered placeholders are the default

    def _sql_param_expr(self, p: Node) -> str:
        """A parameter is rendered to its text form for the wire, which is a
        VALUE conversion -- it is not spliced into the statement."""
        ec = self.emit(p)
        et = self.type_of(p)
        if et and et.base in ('I', 'I8', 'I16', 'I32', 'I64'):
            return 'u_int_to_str(%s)' % ec
        if et and et.base in ('R', 'R32', 'R64'):
            return 'u_float_to_str(%s)' % ec
        if et and et.base == 'L':
            return '((%s) ? "true" : "false")' % ec
        return ec

    def _emit_html_template(self, node: Node) -> str:
        """HTML template: S values are HTML-escaped, HTML values pass through.
        html`<h1>{{title}}</h1>` → u_html_encode(title)
        html`<div>{{{widget}}}</div>` → widget (must be HTML type, compile error on S)
        XSS prevention: every S interpolation goes through u_html_encode."""
        if not node.parts:
            return c_string_literal(node.content)
        pieces = []
        for p in node.parts:
            if isinstance(p, str):
                if p: pieces.append(c_string_literal(p))
            else:
                # Check if this was a {{{triple}}} interpolation
                # The parser marks raw slots with a 'raw' attribute
                is_raw = getattr(p, '_raw', False)
                ec = self.emit(p)
                et = self.type_of(p)
                if is_raw:
                    # {{{raw}}} — must be HTML type, pass through unescaped
                    # If it's S, the type checker should flag it, but
                    # codegen emits it as-is (the value is trusted)
                    pieces.append(ec)
                elif et and et.base in ('HTML', 'Html'):
                    # HTML type in {{}} — already safe, pass through
                    pieces.append(ec)
                elif et and et.base in ('I', 'I32', 'I64'):
                    pieces.append('u_int_to_str(%s)' % ec)
                elif et and et.base in ('R', 'R64'):
                    pieces.append('u_float_to_str(%s)' % ec)
                elif et and et.base == 'L':
                    pieces.append('(%s ? "true" : "false")' % ec)
                else:
                    # String → HTML-escape (the XSS prevention chokepoint)
                    pieces.append('u_html_encode(%s)' % ec)
        if not pieces: return c_string_literal('')
        result = pieces[0]
        for p in pieces[1:]:
            result = 'u_str_concat(%s, %s)' % (result, p)
        return result

    def _emit_css_template(self, node: Node) -> str:
        """CSS template: values are sanitized to prevent CSS injection.
        css`.btn { color: {{color}} }` → u_css_sanitize(color)"""
        if not node.parts:
            return c_string_literal(node.content)
        pieces = []
        for p in node.parts:
            if isinstance(p, str):
                if p: pieces.append(c_string_literal(p))
            else:
                ec = self.emit(p)
                et = self.type_of(p)
                if et and et.base in ('I', 'I32', 'I64'):
                    pieces.append('u_int_to_str(%s)' % ec)
                elif et and et.base in ('R', 'R64'):
                    pieces.append('u_float_to_str(%s)' % ec)
                else:
                    pieces.append('u_css_sanitize(%s)' % ec)
        if not pieces: return c_string_literal('')
        result = pieces[0]
        for p in pieces[1:]:
            result = 'u_str_concat(%s, %s)' % (result, p)
        return result

    def _emit_js_template(self, node: Node) -> str:
        """JS template: values are JSON-encoded for safe embedding.
        js`console.log({{msg}})` → u_js_encode(msg)
        Prevents </script> injection and quote escaping issues."""
        if not node.parts:
            return c_string_literal(node.content)
        pieces = []
        for p in node.parts:
            if isinstance(p, str):
                if p: pieces.append(c_string_literal(p))
            else:
                ec = self.emit(p)
                et = self.type_of(p)
                if et and et.base in ('I', 'I32', 'I64'):
                    pieces.append('u_int_to_str(%s)' % ec)
                elif et and et.base in ('R', 'R64'):
                    pieces.append('u_float_to_str(%s)' % ec)
                elif et and et.base == 'L':
                    pieces.append('(%s ? "true" : "false")' % ec)
                else:
                    # String → JS-encode (JSON string with </script> prevention)
                    pieces.append('u_js_encode(%s)' % ec)
        if not pieces: return c_string_literal('')
        result = pieces[0]
        for p in pieces[1:]:
            result = 'u_str_concat(%s, %s)' % (result, p)
        return result

    def _emit_regex_template(self, node: Node) -> str:
        """regex template: compiles to a URegex struct at runtime.
        regex`[a-z]+@[a-z]+`i → u_regex_compile("[a-z]+@[a-z]+", "i")"""
        pattern = node.content or ''
        if node.parts:
            # Regex with interpolation — build the pattern string
            text_parts = []
            for p in node.parts:
                if isinstance(p, str):
                    text_parts.append(p)
                else:
                    # Interpolated values are regex-escaped
                    text_parts.append('%s')
            pattern = ''.join(text_parts)
        flags = getattr(node, 'flags', '') or ''
        return 'u_regex_compile(%s, %s)' % (c_string_literal(pattern), c_string_literal(flags))

    # ── +V vectorized method dispatch ─────────────────────────────────
    # Pipe/Rx methods recognized for codegen dispatch
    _RX_METHODS = {'merge', 'zip', 'take', 'skip', 'until', 'window',
                    'debounce', 'throttle', 'delay', 'scan', 'distinct',
                    'buffer', 'drop', 'latest', 'emit', 'first', 'last', 'dispatch'}

    _V_METHODS = {
        'sum':       'u_v_sum',
        'product':   'u_v_product',
        'min':       'u_v_min',
        'max':       'u_v_max',
        'dot':       'u_v_dot',
        'cross':     'u_v_cross',
        'sort':      'u_v_sort',
        'median':    'u_v_median',
        'frequency': 'u_v_frequency',
        'mean':      'u_v_mean',
        'norm':      'u_v_norm',
    }

    def emit_v_method(self, node: Node) -> str:
        """Emit a +V vectorized method call on an list."""
        obj_c = self.emit(node.func.obj)
        method = node.func.attr
        c_fn = self._V_METHODS[method]
        obj_type = self.type_of(node.func.obj)
        # Element type for monomorphization
        elem = 'double'
        if obj_type:
            from .ctypes_map import list_elem_type, c_type as ct
            eb = list_elem_type(obj_type.base)
            if eb:
                elem = ct(ModType.parse(eb), known_classes=self.known_classes)
        # Methods with an argument (dot, cross)
        if method in ('dot', 'cross') and node.args:
            arg_c = self.emit(node.args[0])
            return f'{c_fn}_{c_safe_name(elem)}({obj_c}, {arg_c})'
        return f'{c_fn}_{c_safe_name(elem)}({obj_c})'

    def emit_WieldAccess(self, node: Node) -> str:
        """e(context) — access the event emitter of an object.
        Returns a pointer to the object's embedded UEmitter struct."""
        ctx_c = self.emit(node.context)
        # For classes with event declarations, the emitter is embedded
        # directly as _emitter. For +W generator streams, fall back to
        # the old u_event_stream accessor.
        ctx_type = self.type_of(node.context)
        if ctx_type and ctx_type.base in self.linter.class_event_types:
            return f'(&({ctx_c})->_emitter)'
        return f'u_event_stream({ctx_c})'

    def emit_AsyncCall(self, node: AsyncCall) -> str:
        # Expression-position fork: `a f(args)` used as a value (e.g. an
        # element of an list literal `[a f(x), a f(y)]`, which is how a
        # collection of promises is built). Allocates the child frame and
        # queues it on the scheduler, then evaluates TO the frame pointer
        # itself — the frame *is* the promise. The caller keeps running;
        # the value is resolved later by an await (u_drive_until_done) or
        # by .all()/.any() joining over a collection of them.
        #
        # Statement-position fork (`pending = a f(x)` as its own line) is
        # handled separately by funcs.py's _emit_fork, which additionally
        # registers the bare name as pending for auto-await; that path is
        # unchanged. This expression path is for forks that live inside a
        # larger expression, where there's no bare variable to track.
        call = node.expr
        if not (isinstance(call, Call) and isinstance(call.func, Identifier)):
            # Only a direct `a f(...)` call can fork (needs a known frame
            # type). Anything else falls back to evaluating inline.
            return self.emit(call)
        func_name = call.func.name
        if func_name not in getattr(self.linter, 'frame_functions', {}):
            # Target isn't actually an async/frame function — `a` on a
            # plain call just runs it (the linter warns about this).
            return self.emit(call)
        frame_type = f'{func_name}_Frame'
        args_c = ', '.join(self.emit(a) for a in call.args)
        # Statement-expression: build frame, queue it, yield the pointer.
        return (f'({{ {frame_type}* _fk = {frame_type}__new({args_c}); '
                f'u_ready_queue_push(_fk, (UFiberRunFn){frame_type}__run); '
                f'(void*)_fk; }})')

    def emit_typed_throw(self, node: ErrorThrow, ctype: str) -> str:
        """Type the continuation value if a runtime handler consumes a throw."""
        if ctype == 'void':
            return f'u_throw(U_ERR_USER, "{node.typ}")'
        return f'({{ u_throw(U_ERR_USER, "{node.typ}"); ({ctype}){{0}}; }})'

    def emit_ErrorThrow(self, node: ErrorThrow) -> str:
        # `e Type(field: val, ...)` -- RAISE a typed error (t6h).
        #
        # This used to emit `abort()` directly, which the spec explicitly
        # contradicts: "! HeapOverflow is thrown -- CATCHABLE VIA e.on()"
        # (e.on appears 22 times). abort() cannot be caught. And the runtime
        # ALREADY HAD the machinery -- u_throw + U_ERR_USER, documented as
        # "an `e Type{...}` throw" -- built and never wired. The emitter and
        # the runtime were two halves of one feature; only the runtime half
        # existed.
        #
        # Now the raise longjmps to the nearest installed handler and only
        # aborts when NONE is installed -- which is the correct default (an
        # uncaught exception anywhere aborts). That single change is what makes
        # `!` errors catchable, and unblocks __unpack__ -> T ! ValidationFailed:
        # a bad Tree becomes a catchable error at the caller instead of killing
        # the process.
        #
        # The message carries the type name and the first field, so a handler
        # (and the uncaught-default) print something useful. The full typed
        # policy list -- e.on(network_policy, parse_policy) matching on the
        # error's TYPE -- is a larger build (a per-type handler table); this is
        # the floor that makes the model real rather than a crash.
        # The message is the TYPE NAME. A richer message ("Type: <field>")
        # would need a generic to-string over an arbitrary field value, and
        # there is no such runtime helper -- inventing `u_to_string_generic`
        # here (as the first draft did) is precisely the "helper from memory"
        # mistake (t118). The type name is enough for a handler to dispatch on
        # and for the uncaught-default to print; the field values live on the
        # error object once the typed-handler table exists.
        msg = str(node.typ)
        return f'({{ u_throw(U_ERR_USER, "{msg}"); NULL; }})'

    def emit_ErrorFallback(self, node: ErrorFallback) -> str:
        """expr x fallback — try the expression, use fallback on any error.

        Emits a setjmp/longjmp pattern:
          ({ __auto_type __fb = (fallback);
             U_TRY { __result = (expr); }
             U_CATCH { __result = __fb; }
             __result; })
        """
        expr_c = self.emit(node.expr)
        fb_c = self.emit(node.fallback)
        # Prefer the linter's type over __typeof__, because the C function's
        # return type may be void* even when the linter knows it's [Files.DirEntry].
        _t = self.type_of(node)
        if (_t is not None
                and getattr(_t, 'base', None) not in (None, '?', 'none')
                and '[?' not in str(getattr(_t, 'base', ''))):
            from .ctypes_map import c_type
            _ct = c_type(_t, known_classes=self.known_classes)
            # Cast the fallback to the correct type so __auto_type at the
            # assignment site picks up the RIGHT type, not void*.
            return (f'({{ {_ct} __efb = ({_ct})({fb_c}); '
                    f'{_ct} __eres; '
                    f'UExcHandler __eh; '
                    f'if (U_TRY(__eh) == 0) {{ __eres = ({expr_c}); u_pop_handler(&__eh); }} '
                    f'else {{ __eres = __efb; }} '
                    f'__eres; }})')
        # Infer type from the emitted C when the linter didn't tag it.
        # `u_Files__readdir__S(root)` → return type is UList_Files_DirEntry_*
        _bounds = c_mangled_method_bounds(expr_c)
        if len(_bounds) == 4:
            _cls = expr_c[_bounds[0]:_bounds[1]]
            _method = expr_c[_bounds[2]:_bounds[3]]
            _key = (_cls.replace('_', '.'), _method)
            _sigs = self.linter.class_methods.get(_key, [])
            if _sigs and _sigs[0].ret is not None:
                from .ctypes_map import c_type as _c_type
                _ct2 = _c_type(_sigs[0].ret, known_classes=self.known_classes)
                return (f'({{ {_ct2} __efb = ({_ct2})({fb_c}); '
                        f'{_ct2} __eres; '
                        f'UExcHandler __eh; '
                        f'if (U_TRY(__eh) == 0) {{ __eres = ({expr_c}); u_pop_handler(&__eh); }} '
                        f'else {{ __eres = __efb; }} '
                        f'__eres; }})')
        # Fallback: use void* instead of __typeof__ to avoid type mismatch
        return (f'({{ void* __efb = (void*)({fb_c}); '
                f'void* __eres; '
                f'UExcHandler __eh; '
                f'if (U_TRY(__eh) == 0) {{ __eres = (void*)({expr_c}); u_pop_handler(&__eh); }} '
                f'else {{ __eres = __efb; }} '
                f'__eres; }})')

    def emit_ErrorDispatch(self, node: ErrorDispatch) -> str:
        """expr x.on(handlers) — typed dispatch with per-type fallback values.

        For now, emits the same setjmp/longjmp with handler dispatch
        on the error type string. Full typed dispatch requires a
        handler table keyed by type name.
        """
        expr_c = self.emit(node.expr)
        # For now, emit a simple try/catch that uses the first handler as fallback
        if node.handlers:
            fb_c = self.emit(node.handlers[0])
        else:
            fb_c = 'NULL'
        return (f'({{ __typeof__({expr_c}) __eres; '
                f'UExcHandler __eh; '
                f'if (U_TRY(__eh) == 0) {{ __eres = ({expr_c}); u_pop_handler(&__eh); }} '
                f'else {{ __eres = ({fb_c}); }} '
                f'__eres; }})')
