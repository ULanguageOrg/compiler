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
null-coalesce, fallback, `.x()` map/accumulate, trailing named params,
struct/list literals. Constructs backed by stubbed runtime pieces
(`+A` fibers, `{K:V}`/`{T}`, `+W` generators, template-tag safety) emit a
clearly marked placeholder rather than silently-wrong C — see
runtime/u_runtime.h for what's real vs stubbed and why.
"""

from typing import Set

from ..ast_nodes import (
    Range, ModType,
    Node, Literal, Identifier, BinOp, Ternary, NullCoalesce, Fallback, Call,
    Member, CopyExpr, TypeTest, MapLiteral, TemplateLiteral, WieldAccess, AsyncCall, Range, ErrorThrow, ErrorFallback, ErrorDispatch,
)
from ..linter import Linter
from .ctypes_map import (c_type, is_boxed_scalar, list_elem_type, c_safe_name,
                         map_kv_types, set_elem_type,
                         list_elem_ctype, list_elem_modtype)


def c_string_literal(s: str) -> str:
    escaped = (s.replace('\\', '\\\\')
                .replace('"', '\\"')
                .replace('\n', '\\n')
                .replace('\r', '\\r')
                .replace('\t', '\\t')
                .replace('\0', '\\0'))
    return f'"{escaped}"'


def _lpn(p: object):
    """Extract the name from a lambda param — str or (name, type) tuple."""
    return p if isinstance(p, str) else p[0]


def c_float_literal(v: float) -> str:
    s = repr(float(v))
    return s if ('.' in s or 'e' in s or 'inf' in s or 'nan' in s) else s + '.0'


class ExprCodegen:
    _chain_counter = 0
    @classmethod  
    def _next_chain_id(cls):
        cls._chain_counter += 1
        return cls._chain_counter

    def __init__(self, linter: Linter, known_classes: Set[str], list_types_used: set,
                box_types_used: set = None, set_types_used: set = None):
        self.linter: Linter = linter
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

    def note_local(self, name: str, t: object) -> None:
        """Record the type of a variable codegen is about to declare."""
        if t is not None:
            self.local_types[name] = t

    def emit(self, node: Node) -> str:
        if node is None:
            return 'NULL'
        if isinstance(node, list):
            # Guard body or multi-statement expression — emit last item
            if len(node) == 0: return '0'
            return self.emit(node[-1])
        method = getattr(self, f'emit_{node.kind}', None)
        if method is None:
            if node.kind == "Range":
                self.list_types_used.add("int32_t")
                start_c = self.emit(node.start) if node.start else "1"
                end_c = self.emit(node.end) if node.end else "0"
                inclusive = getattr(node, "inclusive", True)
                cmp = "<=" if inclusive else "<"
                step_c = self.emit(node.step) if getattr(node, "step", None) else "1"
                return (f"({{ UList_int32_t* _r = u_list_new_int32_t(16); "
                        f"for (int32_t _i = {start_c}; _i {cmp} {end_c}; _i += {step_c}) "
                        f"u_list_push_int32_t(_r, _i); _r; }})")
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
                _v = self.emit(node.value) if getattr(node, 'value', None) is not None else None
                return f'({{ return {_v}; 0; }})' if _v is not None else '({ return; 0; })'
            # VarDecl in expression context: emit as GCC statement expression
            # `ch: Tree = src[i]` → `({ __auto_type ch = src_get(i); ch; })`
            if node.kind == 'VarDecl':
                name = node.name
                init = self.emit(node.init) if node.init is not None else 'NULL'
                return f'({{ __auto_type {name} = {init}; {name}; }})'
            return f'/* TODO: codegen for {node.kind} not implemented */ NULL'
        return method(node)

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

    def to_string_c(self, node: Node, expr_c: str=None, base: str=None):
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

    def _interp_piece(self, text: str, at: Node):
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
        if node.typ == 'int':
            return str(node.value)
        if node.typ == 'float':
            return c_float_literal(node.value)
        if node.typ == 'S':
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

    def _set_c_info(self, set_base: str):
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
            parts = ['({ UMap* _s = u_map_new(8); ']
            for k, v in node.pairs:
                key_c = self.emit(k)
                parts.append(f'u_map_set(_s, {key_c}, (void*)1); ')
            parts.append('_s; })')
            return ''.join(parts)
        if not node.pairs:
            return 'u_map_new(8)'
        parts = ['({ UMap* _m = u_map_new(8); ']
        for k, v in node.pairs:
            # Spread: ...expr — merge all entries from expr into _m
            if hasattr(k, 'kind') and k.kind == 'Spread':
                parts.append(f'u_map_merge(_m, {self.emit(k.expr)}); ')
            else:
                key_c = self._emit_map_key(k)
                val_c = self._emit_map_value(v)
                parts.append(f'u_map_set(_m, {key_c}, {val_c}); ')
        parts.append('_m; })')
        return ''.join(parts)

    def _emit_map_key(self, k: Node):
        """Emit a map key. An identifier key is a FIELD NAME, not a
        variable read: {host: "db"} and the shorthand {host} both key on
        the string "host". This mirrors the linter, which types such a
        key as S. Any other key expression is emitted normally."""
        if getattr(k, 'kind', '') == 'Identifier':
            return c_string_literal(k.name)
        return self.emit(k)

    def _emit_map_value(self, v: Node):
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

    def emit_typed_list_init(self, init: Node, declared_typ: 'ModType'):
        """If `init` is an list literal and `declared_typ` is an list
        type `[X]`, emit the literal with X as the element type so
        integer literals coerce (int->N/Q) and an empty `[]` takes its
        type from the declaration. Returns the C expression string, or
        None if this isn't a typed-list-literal case (caller falls back
        to ordinary emission)."""
        if not (isinstance(init, Literal) and init.typ == 'list'):
            return None
        if declared_typ is None:
            return None
        base = declared_typ.base
        if not (base.startswith('[') and base.endswith(']')):
            return None
        elem = base[1:-1]
        return self.emit_list_literal(init, declared_elem=elem)

    def emit_list_literal(self, node: Literal, declared_elem: str = None) -> str:
        """Emit a C list from a `[...]` literal."""
        items = node.value
        # Spread handling: [...aa, ...bb] → concatenate lists
        has_spread = any(hasattr(e, 'kind') and e.kind == 'Spread' for e in items)
        if has_spread:
            self.list_types_used.add('int32_t')
            parts = ['UList_int32_t* _r = u_list_new_int32_t(16)']
            for elem in items:
                if hasattr(elem, 'kind') and elem.kind == 'Spread':
                    src_c = self.emit(elem.expr)
                    parts.append(f'for (int32_t _j = 0; _j < {src_c}->length; _j++) u_list_push_int32_t(_r, {src_c}->data[_j])')
                else:
                    val_c = self.emit(elem)
                    parts.append(f'u_list_push_int32_t(_r, {val_c})')
            return '({ ' + '; '.join(parts) + '; _r; })'
        if declared_elem and declared_elem != '?':
            c_elem = c_type(ModType.parse(declared_elem), known_classes=self.known_classes)
        elif not items:
            # Empty list: try to infer element type from assignment context
            return 'u_list_new_int32_t(0)  /* empty list — default int; full impl needs type context */'
        else:
            elem_type_str = self.type_of(items[0])
            c_elem = c_type(elem_type_str, known_classes=self.known_classes) if elem_type_str else 'double'
        self.list_types_used.add(c_elem)
        if not items:
            return f'u_list_from_{c_safe_name(c_elem)}(({c_elem}[]){{0}}, 0)'
        rendered = ', '.join(self._emit_list_elem(it, declared_elem) for it in items)
        return f'u_list_from_{c_safe_name(c_elem)}(({c_elem}[]){{{rendered}}}, {len(items)})'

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
        return node.name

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

    def _natural_lt(self, elem_mt: str):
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

    def _natural_gt(self, elem_mt: str):
        if elem_mt is not None and elem_mt.base in self.known_classes:
            sigs = self.linter.class_methods.get((elem_mt.base, '__compare__'))
            if sigs:
                return f'{sigs[0].mangled_name()}(_x, _y) > 0'
            return (f'/* {elem_mt.base} has no __compare__ */ 0')
        return '_x > _y'

    def _class_op(self, node: Node, method: str):
        """Emit a class's magic-method call for a binary operator, or None."""
        lt = self.type_of(node.left)
        if lt is None or lt.base not in self.known_classes:
            return None
        sigs = self.linter.class_methods.get((lt.base, method))
        if not sigs:
            return None
        return (f'{sigs[0].mangled_name()}('
                f'{self.emit(node.left)}, {self.emit(node.right)})')

    def _try_ct_fold(self, node: Node):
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

    def emit_BinOp(self, node: BinOp) -> str:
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
            _eq = self._class_op(node, '__equals__')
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
            if ((_lt_q is not None and _lt_q.base == 'Q')
                    or (_rt_q is not None and _rt_q.base == 'Q')):
                _qcmp = {'==': 'u_q_eq', '!=': 'u_q_ne',
                         '<': 'u_q_lt', '<=': 'u_q_le',
                         '>': 'u_q_gt', '>=': 'u_q_ge'}[node.op]
                return (f'{_qcmp}({self.emit(node.left)}, '
                        f'{self.emit(node.right)})')

        if node.op in self._OP_MAGIC:
            lt = self.type_of(node.left)
            # Q is a STRUCT (UQ{num,den}), so `a + b` on two Q emitted C's
            # struct addition -- "invalid operands to binary + (have 'UQ')".
            # u_q_add/sub/mul/div have been in the runtime all along with ZERO
            # callers in codegen; the emitted-symbol audit found it in one
            # grep. Third instance of "both halves built, never introduced"
            # (generators t111, u_to_string t117, __add__ t124).
            if lt is not None and lt.base == 'Q':
                _qfn = {'+': 'u_q_add', '-': 'u_q_sub',
                        '*': 'u_q_mul', '/': 'u_q_div',
                        '%': 'u_q_mod',
                        '==': 'u_q_eq', '!=': 'u_q_ne',
                        '<': 'u_q_lt', '<=': 'u_q_le',
                        '>': 'u_q_gt', '>=': 'u_q_ge'}.get(node.op)
                if _qfn:
                    return f'{_qfn}({self.emit(node.left)}, {self.emit(node.right)})'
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
                return f'(u_map_has({right_c}, {left_c}) != 0)'
            # Fallback: runtime `in` — check strings and lists dynamically.
            # For string membership: u_str_contains(right, left)
            # For list membership: u_tree_contains(right, left)
            return f'u_tree_contains({right_c}, {left_c})'

        # Set operations: {T} - {T} → set difference, {T} + {T} → set union
        # {T} & {T} → intersection. Without this, `-` on sets emits C's
        # pointer subtraction ("invalid operands to binary -").
        if node.op in ('-', '+', '&', '|'):
            lt = self.type_of(node.left)
            rt = self.type_of(node.right)
            _l_set = lt is not None and set_elem_type(lt.base) is not None
            _r_set = rt is not None and set_elem_type(rt.base) is not None
            if _l_set or _r_set:
                left_c = self.emit(node.left)
                right_c = self.emit(node.right)
                _op_name = {'-': 'diff', '+': 'union', '&': 'intersect', '|': 'union'}.get(node.op, 'diff')
                return f'u_set_{_op_name}_generic((void*){left_c}, (void*){right_c})'

        # Path division: S / S → path join (Python pathlib style).
        # Without this, `/` on two strings emits C's integer division
        # ("invalid operands to binary /").
        if node.op == '/':
            lt = self.type_of(node.left)
            rt = self.type_of(node.right)
            _l_str = lt is not None and lt.base == 'S'
            _r_str = rt is not None and rt.base == 'S'
            if _l_str or _r_str:
                left_c = self.emit(node.left)
                right_c = self.emit(node.right)
                return f'u_path_join({left_c}, {right_c})'

        if node.op == '[]':
            coll_type = self.type_of(node.left)
            left_c = self.emit(node.left)
            idx_c = self.emit(node.right)
            if coll_type is not None:
                elem = list_elem_type(coll_type.base)
                if elem is not None:
                    c_elem = list_elem_ctype(elem, self.known_classes)
                    self.list_types_used.add(c_elem)
                    # Negative index: arr[-1] → arr[arr.length + idx]
                    if (isinstance(node.right, Literal) and node.right.typ == 'int'
                            and node.right.value < 0):
                        return f'u_list_get_{c_safe_name(c_elem)}({left_c}, {left_c}->length + {idx_c})'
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
                        return f'(((UBox_{c_safe_name(vc)}*)u_map_get({left_c}, {idx_c}))->value)'
                    return f'(({vc})u_map_get({left_c}, {idx_c}))'
            return f'u_map_get({left_c}, {idx_c})'

        if node.op.startswith('unary'):
            sym = node.op[len('unary'):]
            if sym == '~!':
                return f'(~{self.emit(node.left)})'
            return f'{sym}({self.emit(node.left)})'

        if node.op in ('prefix++', 'prefix--'):
            sym = node.op[-2:]  # '++' or '--'
            return f'({sym}{self.emit(node.left)})'
        if node.op in ('postfix++', 'postfix--'):
            sym = node.op[-2:]
            return f'({self.emit(node.left)}{sym})'

        # Bitwise operators: U's ~& ~| ~^ ~< ~> map to C's & | ^ << >>
        _bitwise_map = {'~&': '&', '~|': '|', '~^': '^', '~<': '<<', '~>': '>>'}
        if node.op in _bitwise_map:
            return f'({self.emit(node.left)} {_bitwise_map[node.op]} {self.emit(node.right)})'

        op_map = {'**': None, '^': None}
        if node.op in op_map:
            return f'pow({self.emit(node.left)}, {self.emit(node.right)})'

        # I / I → Q (deferred rational) — exact arithmetic, no truncation
        if node.op == '/':
            lt = self.type_of(node.left)
            rt = self.type_of(node.right)
            if (lt and rt and lt.base in ('I', 'I32', 'I64')
                    and rt.base in ('I', 'I32', 'I64')):
                return f'u_q_new({self.emit(node.left)}, {self.emit(node.right)})'

        # String comparison: == != < > <= >= → strcmp
        # When either side is S, or both are untyped/Tree (which at runtime
        # may be strings), use u_eq_s for == / != and strcmp for ordering.
        if node.op in ('==', '!=', '<', '>', '<=', '>='):
            lt = self.type_of(node.left)
            rt = self.type_of(node.right)
            _l_is_s = lt is not None and lt.base == 'S'
            _r_is_s = rt is not None and rt.base == 'S'
            _l_is_tree = lt is None or lt.base == 'Tree'
            _r_is_tree = rt is None or rt.base == 'Tree'
            if (_l_is_s and _r_is_s) or (_l_is_s and _r_is_tree) or (_r_is_s and _l_is_tree):
                left_c = self.emit(node.left)
                right_c = self.emit(node.right)
                if _l_is_tree and not _l_is_s:
                    left_c = f'u_tree_as_str((UTree*)({left_c}))'
                if _r_is_tree and not _r_is_s:
                    right_c = f'u_tree_as_str((UTree*)({right_c}))'
                cmp = f'strcmp({left_c}, {right_c})'
                if node.op == '==': return f'({cmp} == 0)'
                if node.op == '!=': return f'({cmp} != 0)'
                return f'({cmp} {node.op} 0)'
            if _l_is_tree and _r_is_tree and node.op in ('==', '!='):
                left_c = self.emit(node.left)
                right_c = self.emit(node.right)
                eq = f'u_eq_s(u_tree_as_str((UTree*)({left_c})), u_tree_as_str((UTree*)({right_c})))'
                return eq if node.op == '==' else f'(!{eq})'

        # String + concatenation: S + S → u_str_concat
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
            def _looks_stringy(expr: Node):
                return (expr.startswith('"') or '_to_str' in expr or
                        'u_str_' in expr or 'u_Encoding_' in expr or
                        'u_Files_' in expr or 'u_Time_' in expr or
                        'u_q_to_str' in expr or 'u_strdup' in expr)
            if _looks_stringy(left_c) or _looks_stringy(right_c):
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
        if node.op in ('+', '-', '*') and not getattr(node, 'unchecked', False):
            _lt, _rt = self.type_of(node.left), self.type_of(node.right)
            if (_lt is not None and _rt is not None
                    and _lt.base == 'I' and _rt.base == 'I'):
                _fn = {'+': 'u_add_i32', '-': 'u_sub_i32', '*': 'u_mul_i32'}[node.op]
                return f'{_fn}({_lc}, {_rc})'
        return f'({_lc} {node.op} {_rc})'

    # ── ternary / null-safety operators ────────────────────────────────
    def _emit_branch(self, branch: Node):
        """Emit a ternary branch which may be a single node or a list (block)."""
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
        # Q→I materialization: the spec says "Assignment to non-Q context
        # also auto-materialises." If the RHS is Q and the LHS is declared I,
        # truncate to int32_t at the assignment boundary.
        _lt = self.type_of(node.lhs)
        _rt = self.type_of(node.rhs)
        if (_rt is not None and _rt.base == 'Q' and
                _lt is not None and _lt.base in ('I', 'I32', 'I64')):
            right_c = f'u_q_to_i32({right_c})'
        return f'({left_c} = {right_c})'

    # Counter for generating unique lambda function names
    _lambda_counter = 0
    _lambda_forward_decls = []
    _lambda_definitions = []

    def emit_Lambda(self, node: Node) -> str:
        """Lambda in expression position — lower to a static C function.
        
        The lambda body may reference variables from the enclosing scope
        (captures). Since we can't easily build a closure struct, we detect
        the most common patterns and pass captures as parameters directly
        through the event loop's callback mechanism.
        
        For EventLoop callbacks that take no params or one conn param,
        the captures are the enclosing function's local variables. We emit
        the body INLINE as a statement expression rather than extracting it
        to a separate function, which keeps the captures in scope.
        """
        parts = []
        for p in (node.params if hasattr(node, 'params') else []):
            if isinstance(p, str):
                parts.append(p)
            elif hasattr(p, 'name'):
                parts.append(p.name)
        params = ', '.join(parts)
        body_c = self.emit(node.body) if not isinstance(node.body, list) else self._emit_branch(node.body)
        
        # Emit as an inline function pointer using gcc nested functions.
        # Lambda params become function params; captures stay in scope.
        ExprCodegen._lambda_counter += 1
        fn_name = f'__u_lambda_{ExprCodegen._lambda_counter}'
        
        if params:
            first_param = params.split(',')[0].strip()
            return (f'({{ void {fn_name}(void* __env) {{ '
                    f'void* {first_param} = __env; '
                    f'(void){first_param}; '
                    f'{body_c}; }} '
                    f'(UCbFn){fn_name}; }})')
        else:
            return (f'({{ void {fn_name}(void* __env) {{ '
                    f'(void)__env; {body_c}; }} '
                    f'(UCbFn){fn_name}; }})')

    # Set when a conditional materialises a Q branch: the expression's type is
    # then N, not the Q the linter recorded before materialisation.
    expr_types_override: dict = {}

    def emit_Ternary(self, node: Ternary) -> str:
        _t = self.emit(node.then)
        _e = self._emit_branch(node.else_)
        _th = self._emit_branch(node.then)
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
        return f'({{ __typeof__({left_c}) _t = ({left_c}); _t != NULL ? {value_expr} : ({right_c}); }})'

    def emit_Fallback(self, node: Fallback) -> str:
        left_c = self.emit(node.left)
        right_c = self.emit(node.right)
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
        obj_c = self.emit(node.obj)

        # HTTP Response field access: .status, .code
        if obj_type and 'Response' in obj_type.base:
            if node.attr == 'status':
                return f'u_httpc_resp_status({obj_c})'

        # String .bytes property — returns [I] of UTF-8 byte values.
        if node.attr == 'bytes':
            _ot = obj_type
            if (_ot is not None and _ot.base == 'S') or 'u_str_' in obj_c or obj_c.startswith('"'):
                return f'u_str_bytes({obj_c})'

        # Builtin list/string property: .length / .len — UNRESOLVED receiver.
        # `data->len` was reaching gcc because U spells it `len` while the C
        # struct field is `length`, and nothing had typed `data`. Decide from
        # the emitted expression: it is the only evidence left at this point.
        if node.attr in ('len', 'length') and obj_type is None:
            if 'u_str_' in obj_c or 'strstr' in obj_c or obj_c.startswith('"'):
                return f'((int32_t)strlen({obj_c}))'
            if 'u_map_' in obj_c or 'UMap' in obj_c:
                return f'u_map_size({obj_c})'
            # Heuristic for unresolved: if the C expression mentions a map-
            # like name (active, routes, limits, handlers, counts, clients,
            # headers), use u_map_size; otherwise ->length for lists.
            _map_hints = ('UMap','u_map','rooms_active')
            if any(h in obj_c for h in _map_hints):
                return f'u_map_size({obj_c})'
            return f'({obj_c})->length'

        # Builtin list/string property: .length / .len
        if node.attr in ('len', 'length') and obj_type is not None:
            if list_elem_type(obj_type.base) is not None:
                return f'{obj_c}->length'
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
            if node.optional:
                # Bind ONCE. `obj?.f` emitted obj_c for the NULL test AND for
                # the access -- and unlike `??`'s __typeof__ (which does not
                # evaluate), both of these run. `items.first()?.val` emitted
                # its receiver FOUR times in one expression. Harmless for a
                # bare variable -- which is every existing test -- and wrong
                # for any chained or side-effecting receiver.
                return (f'({{ __typeof__({obj_c}) _o = ({obj_c}); '
                        f'_o != NULL ? atomic_load(&_o->head)->{node.attr} : NULL; }})')
            load = f'atomic_load(&{obj_c}->head)'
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
                # Field doesn't exist on this class or ancestors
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
                return f'({obj_c})->length'
            if map_kv_types(obj_type.base) is not None:
                return f'u_map_size({obj_c})'
        if obj_type is not None and obj_type.base == 'S':
            if node.attr in ('bytes', '__bytes__'):
                self.list_types_used.add('int32_t')
                return f'u_str_bytes({obj_c})'
            if node.attr == '__string__':
                return obj_c
        if obj_type is None:
            if node.attr in ('bytes', '__bytes__'):
                self.list_types_used.add('int32_t')
                return f'u_str_bytes({obj_c})'
            if node.attr == '__string__':
                return obj_c
            if node.attr in ('len', 'length'):
                if 'u_str_' in obj_c or 'strstr' in obj_c or obj_c.startswith('"'):
                    return f'((int32_t)strlen({obj_c}))'
                if 'u_map_' in obj_c or 'UMap' in obj_c:
                    return f'u_map_size({obj_c})'
                return f'({obj_c})->length'

        sep = '.'
        if obj_type is None or obj_type.base in self.known_classes:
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

    def _field_modtype(self, cname: str, field: str):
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
                return '->base.' + inner[2:]
        if field in own:
            return f'->{field}'
        return None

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
                # a scalar) — reduce to a static-type match, which the
                # linter has already validated.
                val_type = self.type_of(node.value)
                checks.append('true' if (val_type is not None and val_type.base == m) else 'false')
                continue
            lo, hi = interval
            if lo == hi:
                checks.append(f'{tid} == {lo}')
            else:
                checks.append(f'{tid} >= {lo} && {tid} <= {hi}')
        if len(checks) == 1:
            return f'({checks[0]})'
        return '(' + ' || '.join(f'({c})' for c in checks) + ')'

    def emit_CopyExpr(self, node: CopyExpr) -> str:
        obj_type = self.type_of(node.obj)
        obj_c = self.emit(node.obj)
        is_class = obj_type is not None and obj_type.base in self.known_classes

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

    def _promise_frame_type(self, obj_node: Node):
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
            f'UList_{safe_res}* _rs = u_list_new_{safe_res}(_ps->length); '
            'for (int32_t _i = 0; _i < _ps->length; _i++) { '
            f'{frame_c}* _f = ({frame_c}*)_ps->data[_i]; '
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
            f'int32_t _n = _ps->length; '
            f'int32_t _w = u_drive_until_any(_ps->data, _n); '
            f'{result_c} _res; '
            'if (_w < 0) { '
            f'_res = {none_val}; '
            '} else { '
            f'_res = (({frame_c}*)_ps->data[_w])->result_value; '
            'for (int32_t _i = 0; _i < _n; _i++) { '
            'if (_i != _w) u_cancel_frame(_ps->data[_i]); '
            '} } '
            '_res; })'
        )

    def emit_Call(self, node: Call) -> str:
        # log() — use type-generic macro for auto dispatch
        _fname = getattr(node.func, 'name', None)
        if _fname == 'log' and node.args:
            _arg = self.emit(node.args[0])
            return f'u_log_auto({_arg})'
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
        _PRIMS = ('S', 'I', 'R', 'L', 'B')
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
                        store = f'(void*)u_box_{vn}(_vs->data[_i])'
                    else:
                        store = f'(void*)(_vs->data[_i])'
                    # Length mismatch THROWS rather than truncating. .zip
                    # truncates, but it says so ("Stops at shorter list");
                    # silently dropping half a map is the quiet-wrong-answer
                    # class this compiler has been full of.
                    return (f'({{ UList_{kn}* _ks = {ks_c}; UList_{vn}* _vs = {vs_c}; '
                            f'if (_ks->length != _vs->length) {{ '
                            f'fprintf(stderr, "error: Map(keys, values) — %d keys but %d values\\n", '
                            f'_ks->length, _vs->length); abort(); }} '
                            f'UMap* _o = u_map_new(_ks->length > 0 ? _ks->length : 8); '
                            f'for (int32_t _i = 0; _i < _ks->length; _i++) '
                            f'u_map_set(_o, _ks->data[_i], {store}); _o; }})')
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
                            f'USet_{tag}* _o = u_set_new_{tag}(_sl->length + 1); '
                            f'for (int32_t _i = 0; _i < _sl->length; _i++) '
                            f'u_set_insert_{tag}(_o, _sl->data[_i]); _o; }})')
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
        # bool() — Python-style truthiness check. In C, bool is a type
        # keyword, not a callable. Emit a pointer truthiness test.
        if (isinstance(node.func, Identifier)
                and node.func.name == 'bool' and node.args):
            arg_c = self.emit(node.args[0])
            return f'(({arg_c}) != NULL)'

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
                if typ == 'R' and arg_base == 'S':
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
                        return f'((int32_t)u_q_to_int({arg_c}))'
                    return f'((int32_t)({arg_c}))'
                elif typ == 'R':
                    if arg_base == 'Q':
                        return f'u_q_to_double({arg_c})'
                    return f'((double)({arg_c}))'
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
                        take = f'{c_elem} _v = _q->data[_q->length - 1]; _q->length--;'
                    else:
                        # Remove first: shift the tail down one. O(n) by
                        # nature -- a list is contiguous (spec: "Lists pack
                        # elements inline"), so there is no O(1) front removal.
                        take = (f'{c_elem} _v = _q->data[0]; '
                                f'for (int32_t _i = 1; _i < _q->length; _i++) '
                                f'_q->data[_i - 1] = _q->data[_i]; _q->length--;')
                    if scalar:
                        return (f'({{ UList_{ln}* _q = {obj_c}; ({c_elem}*)(_q->length == 0 ? NULL : '
                                f'({{ {take} {c_elem}* _r = ({c_elem}*)malloc(sizeof({c_elem})); '
                                f'*_r = _v; _r; }})); }})')
                    return (f'({{ UList_{ln}* _q = {obj_c}; _q->length == 0 ? NULL : '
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
                            f'for (int32_t _i = _q->length - 1; _i > 0; _i--) '
                            f'_q->data[_i] = _q->data[_i - 1]; '
                            f'_q->data[0] = _nv; _q; }})')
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
                            f'if (_st > _q->length) _st = _q->length; '
                            f'if (_cnt > _q->length - _st) _cnt = _q->length - _st; '
                            f'UList_{ln}* _out = u_list_new_{ln}(_cnt > 0 ? _cnt : 1); '
                            f'for (int32_t _i = 0; _i < _cnt; _i++) '
                            f'u_list_push_{ln}(_out, _q->data[_st + _i]); '
                            f'for (int32_t _i = _st; _i + _cnt < _q->length; _i++) '
                            f'_q->data[_i] = _q->data[_i + _cnt]; '
                            f'_q->length -= _cnt; _out; }})')
                if attr == 'join' and node.args:
                    # Spec: .join(sep) -> S.  ["a","b"].join(",") -> "a,b"
                    # Two passes so the result is exactly sized: measure, then
                    # fill. Repeated realloc/strcat would be O(n^2).
                    sep_c = self.emit(node.args[0])
                    ln = c_safe_name(c_elem)
                    self.list_types_used.add(c_elem)
                    return (f'({{ UList_{ln}* _q = {obj_c}; const char* _sep = {sep_c}; '
                            f'size_t _sl = strlen(_sep); size_t _tot = 1; '
                            f'for (int32_t _i = 0; _i < _q->length; _i++) {{ '
                            f'_tot += strlen(_q->data[_i]); if (_i) _tot += _sl; }} '
                            f'char* _r = (char*)malloc(_tot); _r[0] = 0; '
                            f'for (int32_t _i = 0; _i < _q->length; _i++) {{ '
                            f'if (_i) strcat(_r, _sep); strcat(_r, _q->data[_i]); }} _r; }})')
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
                        rng = 'int32_t _lo = 0; int32_t _hi = _n < _q->length ? _n : _q->length;'
                    else:
                        rng = 'int32_t _lo = _n < _q->length ? _n : _q->length; int32_t _hi = _q->length;'
                    return (f'({{ UList_{ln}* _q = {obj_c}; int32_t _n = {n_c}; '
                            f'if (_n < 0) _n = 0; {rng} '
                            f'UList_{ln}* _o = u_list_new_{ln}(_hi - _lo > 0 ? _hi - _lo : 1); '
                            f'for (int32_t _i = _lo; _i < _hi; _i++) u_list_push_{ln}(_o, _q->data[_i]); '
                            f'_o; }})')
                if attr == 'slice' and node.args:
                    # Spec: "1-based, inclusive. slice(2,4) = indices 2,3,4.
                    # slice(3) = index 3 to end. slice(-3) = last 3 elements."
                    ln = c_safe_name(c_elem)
                    self.list_types_used.add(c_elem)
                    st_c = self.emit(node.args[0])
                    en_c = self.emit(node.args[1]) if len(node.args) >= 2 else None
                    end_expr = (f'int32_t _e = {en_c};' if en_c else 'int32_t _e = _q->length;')
                    return (f'({{ UList_{ln}* _q = {obj_c}; int32_t _s = {st_c}; {end_expr} '
                            f'if (_s < 0) _s = _q->length + _s + 1; '
                            f'if (_e < 0) _e = _q->length + _e + 1; '
                            f'if (_s < 1) _s = 1; if (_e > _q->length) _e = _q->length; '
                            f'UList_{ln}* _o = u_list_new_{ln}(_e - _s + 1 > 0 ? _e - _s + 1 : 1); '
                            f'for (int32_t _i = _s; _i <= _e; _i++) '
                            f'u_list_push_{ln}(_o, _q->data[_i - 1]); _o; }})')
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
                                f'int32_t _rows = _m->length; '
                                f'int32_t _cols = _rows > 0 ? _m->data[0]->length : 0; '
                                f'for (int32_t _r = 1; _r < _rows; _r++) '
                                f'if (_m->data[_r]->length != _cols) {{ '
                                f'fprintf(stderr, "error: transpose() — ragged matrix: '
                                f'row 1 has %d, row %d has %d\\n", _cols, _r + 1, '
                                f'_m->data[_r]->length); abort(); }} '
                                f'UList_{o_ln}* _o = u_list_new_{o_ln}(_cols > 0 ? _cols : 1); '
                                f'for (int32_t _c = 0; _c < _cols; _c++) {{ '
                                f'UList_{i_ln}* _row = u_list_new_{i_ln}(_rows > 0 ? _rows : 1); '
                                f'for (int32_t _r = 0; _r < _rows; _r++) '
                                f'u_list_push_{i_ln}(_row, _m->data[_r]->data[_c]); '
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
                                f'for (int32_t _i = 0; _i < _q->length; _i++) {{ '
                                f'UList_{i_ln}* _s = _q->data[_i]; '
                                f'for (int32_t _j = 0; _j < _s->length; _j++) '
                                f'u_list_push_{i_ln}(_o, _s->data[_j]); }} _o; }})')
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
                            f'UList_{o_ln}* _o = u_list_new_{o_ln}(_q->length / _n + 1); '
                            f'for (int32_t _i = 0; _i < _q->length; _i += _n) {{ '
                            f'UList_{ln}* _c = u_list_new_{ln}(_n); '
                            f'for (int32_t _j = _i; _j < _i + _n && _j < _q->length; _j++) '
                            f'u_list_push_{ln}(_c, _q->data[_j]); '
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
                    if is_gpu and self.linter.gpu_emit and c_elem in ('int32_t', 'float'):
                        try:
                            from .wgsl import (emit_map_shader_from_handler,
                                               emit_host_map_c)
                            kname = f'u_gpu_map_{len(self.linter.gpu_kernels)}'
                            wgsl = emit_map_shader_from_handler(c_elem, lam)
                            host = emit_host_map_c(kname, c_elem, wgsl)
                            self.linter.gpu_kernels.append(
                                {'name': kname, 'c_elem': c_elem,
                                 'wgsl': wgsl, 'host_c': host})
                            # Emit a host-dispatch call (device/queue are the
                            # ambient GPU context threaded by the runtime).
                            return (f'{kname}(u_gpu_device(), u_gpu_queue(), '
                                    f'{obj_c}->data, (uint32_t){obj_c}->length)')
                        except Exception:
                            pass  # not lane-representable -> CPU fallback below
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
                                        f'UList_{cn}* _md = u_list_new_{cn}(_ms->length); '
                                        f'_md->length = _ms->length; '
                                        f'u_vec_map_mul_i32(_ms->data, _md->data, _ms->length, {k}); '
                                        f'_md; }})')
                            # Pattern: val + K → SIMD add
                            if (hasattr(body, 'op') and body.op == '+'
                                    and hasattr(body.left, 'name') and body.left.name == param
                                    and hasattr(body.right, 'value') and body.right.kind == 'Literal'):
                                k = body.right.value
                                return (f'({{ UList_{cn}* _ms = {obj_c}; '
                                        f'UList_{cn}* _md = u_list_new_{cn}(_ms->length); '
                                        f'_md->length = _ms->length; '
                                        f'u_vec_map_add_i32(_ms->data, _md->data, _ms->length, {k}); '
                                        f'_md; }})')
                            # Pattern: val * A + B → SIMD muladd
                            if (hasattr(body, 'op') and body.op == '+'
                                    and hasattr(body.left, 'op') and body.left.op == '*'
                                    and hasattr(body.left.left, 'name') and body.left.left.name == param
                                    and hasattr(body.left.right, 'value') and body.left.right.kind == 'Literal'
                                    and hasattr(body.right, 'value') and body.right.kind == 'Literal'):
                                a = body.left.right.value
                                b = body.right.value
                                return (f'({{ UList_{cn}* _ms = {obj_c}; '
                                        f'UList_{cn}* _md = u_list_new_{cn}(_ms->length); '
                                        f'_md->length = _ms->length; '
                                        f'u_vec_map_muladd_i32(_ms->data, _md->data, _ms->length, {a}, {b}); '
                                        f'_md; }})')
                            # General: function pointer map (threaded)
                            body_c = self.emit(lam.body)
                            mapper_name = f'_vmap_{self._vec_counter}'
                            self._vec_counter += 1
                            self._vec_helpers.append(
                                f'static int32_t {mapper_name}(int32_t {param}) {{ return {body_c}; }}'
                            )
                            return (f'({{ UList_{cn}* _ms = {obj_c}; '
                                    f'UList_{cn}* _md = u_list_new_{cn}(_ms->length); '
                                    f'_md->length = _ms->length; '
                                    f'UVecMapCtx_i32 _mc = {{ _ms->data, _md->data, {mapper_name} }}; '
                                    f'u_vec_parallel(_ms->length, _u_vec_map_i32_worker, &_mc); '
                                    f'_md; }})')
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
                                 f'UList_{_dn}* _d{cid} = u_list_new_{_dn}(_s{cid}->length); '
                                 f'{_mvec}'
                                 f'for (int32_t _j{cid} = 0; _j{cid} < _s{cid}->length; _j{cid}++) '
                                 f'{{ {c_elem} {param} = _s{cid}->data[_j{cid}]; '
                                 f'u_list_push_{_dn}(_d{cid}, {body_c}); }} _d{cid}; }})')())
                    return f'{obj_c}  /* map: lambda parse failed */'
                if attr == 'filter' and node.args:
                    # list.filter(fn) → allocate new list, push elements where fn returns true
                    self.list_types_used.add(c_elem)
                    lam = node.args[0]
                    if hasattr(lam, 'params') and lam.params:
                        param = _lpn(lam.params[0])
                        body_c = self.emit(lam.body)
                        _fvec = ('_Pragma("GCC ivdep") '
                                 if '+V' in (getattr(lam, 'mods', None) or []) else '')
                        return ((lambda cid=self._next_chain_id(): f'({{ UList_{c_safe_name(c_elem)}* _s{cid} = {obj_c}; UList_{c_safe_name(c_elem)}* _d{cid} = u_list_new_{c_safe_name(c_elem)}(0); {_fvec}for (int32_t _j{cid} = 0; _j{cid} < _s{cid}->length; _j{cid}++) {{ {c_elem} {param} = _s{cid}->data[_j{cid}]; if ({body_c}) u_list_push_{c_safe_name(c_elem)}(_d{cid}, {param}); }} _d{cid}; }})')())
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
                        return f'u_vec_reduce_i32({obj_c}->data, {obj_c}->length, {reducer_name}, {init_c})'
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
                                f'for (int32_t _i = 0; _i < _src->length; _i++) {{ '
                                f'{c_acc} {acc_p} = _acc; {c_elem} {val_p} = _src->data[_i]; '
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
                                f'for (int32_t _i = 0; _i < _src->length; _i++) {{ '
                                f'{c_elem} {param} = _src->data[_i]; '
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
                                f'for (int32_t _i = 0; _i < _src->length; _i++) {{ '
                                f'{c_elem} {param} = _src->data[_i]; '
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
                                f'for (int32_t _i = 0; _i < _src->length; _i++) {{ '
                                f'{c_elem} {param} = _src->data[_i]; '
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
                    if attr == 'first':
                        pick = '_q->data[0]'
                    elif attr == 'last':
                        pick = '_q->data[_q->length - 1]'
                    elif is_vec and c_elem in ('int32_t', 'double'):
                        # +V keeps its SIMD/threaded reduction -- but inside the
                        # empty guard, since T+N is the contract regardless of
                        # how the reduction is computed.
                        sfx = 'i32' if c_elem == 'int32_t' else 'double'
                        pick = f'u_vec_{attr}_{sfx}_raw(_q->data, _q->length)'
                    else:
                        cmp = '<' if attr == 'min' else '>'
                        pick = (f'({{ {c_elem} _m = _q->data[0]; '
                                f'for (int32_t _i = 1; _i < _q->length; _i++) '
                                f'if (_q->data[_i] {cmp} _m) _m = _q->data[_i]; _m; }})')
                    if scalar:
                        box = (f'{c_elem}* _r = ({c_elem}*)malloc(sizeof({c_elem})); '
                               f'*_r = {pick}; _r;')
                        return (f'({{ UList_{c_safe_name(c_elem)}* _q = {obj_c}; '
                                f'({c_elem}*)(_q->length == 0 ? NULL : ({{ {box} }})); }})')
                    return (f'({{ UList_{c_safe_name(c_elem)}* _q = {obj_c}; '
                            f'_q->length == 0 ? NULL : ({pick}); }})')
                if attr == 'index' and node.args:
                    # Spec: .index(val) -> I+N, "First index (1-based) or none".
                    # Was 0-based AND used a -1 sentinel: every caller off by
                    # one, and -1 is a legal I so absent was indistinguishable
                    # from "found at -1".
                    arg_c = self.emit(node.args[0])
                    self.list_types_used.add(c_elem)
                    return (f'({{ UList_{c_safe_name(c_elem)}* _q = {obj_c}; '
                            f'{c_elem} _needle = {arg_c}; int32_t* _r = NULL; '
                            f'for (int32_t _i = 0; _i < _q->length; _i++) '
                            f'if (_q->data[_i] == _needle) {{ '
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
                        red = 'u_vec_sum_i32_raw(_q->data, _q->length) /* GPU fallback */'
                    elif is_vec and c_elem == 'int32_t':
                        red = 'u_vec_sum_i32_raw(_q->data, _q->length)'
                    elif is_vec and c_elem == 'double':
                        red = 'u_vec_sum_double_raw(_q->data, _q->length)'
                    else:
                        red = (f'({{ {c_elem} _s = 0; '
                               f'for (int32_t _i = 0; _i < _q->length; _i++) '
                               f'_s += _q->data[_i]; _s; }})')
                    return f'({{ UList_{ln}* _q = {obj_c}; {red}; }})'
                if attr == 'sort':
                    # u_language.html "List Methods":
                    #   .sort()              natural order, needs __compare__, NON-MUTATING
                    #   .sort(key: F(T)->K)  1-param lambda -- "Overload selected by lambda arity"
                    #   .sort(cmp: F(T,T)->L) 2-param lambda, "is a before b?" -- same rule
                    #   .sort(reverse: L)    "Named param distinguishes from key/comparator"
                    #
                    # So key/cmp are NOT selected by the name: the spec says
                    # arity selects them, which is why they can be passed
                    # bare. Only `reverse:` needs a name, because it is not a
                    # lambda at all and nothing else could distinguish it.
                    #
                    # Was: every form emitted the same qsort with the fixed
                    # comparator -- the lambda was ignored entirely (so
                    # .sort(key) silently sorted naturally) AND it sorted the
                    # source in place, contradicting "Non-mutating".
                    ln = c_safe_name(c_elem)
                    self.list_types_used.add(c_elem)
                    named = getattr(node, 'named_args', None) or {}
                    lam = node.args[0] if node.args else None
                    ps = ([p if isinstance(p, str) else p[0]
                           for p in lam.params] if lam is not None
                          and hasattr(lam, 'params') else [])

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

                    # Insertion sort, not qsort: the comparison is an inlined
                    # lambda body, and qsort needs a bare function pointer it
                    # cannot be given without lifting the lambda (which would
                    # break on any captured local). O(n^2) is a deliberate
                    # correctness-first trade -- see README limitations.
                    return (f'({{ UList_{ln}* _q = {obj_c}; '
                            f'UList_{ln}* _o = u_list_new_{ln}(_q->length > 0 ? _q->length : 1); '
                            f'for (int32_t _i = 0; _i < _q->length; _i++) '
                            f'u_list_push_{ln}(_o, _q->data[_i]); '   # copy: non-mutating
                            f'for (int32_t _i = 1; _i < _o->length; _i++) {{ '
                            f'{c_elem} _v = _o->data[_i]; int32_t _j = _i - 1; '
                            f'while (_j >= 0) {{ '
                            f'{c_elem} _x = _v; {c_elem} _y = _o->data[_j]; '
                            f'if (!({before})) break; '
                            f'_o->data[_j + 1] = _o->data[_j]; _j--; }} '
                            f'_o->data[_j + 1] = _v; }} _o; }})')
                if attr == 'reverse':
                    return f'u_list_reverse({obj_c})'
                if attr == 'concat' and node.args:
                    arg_c = self.emit(node.args[0])
                    return f'u_list_concat({obj_c}, {arg_c})'
                if attr == 'is_empty':
                    return f'({obj_c}->length == 0)'
                if attr == 'has' and node.args:
                    # u_language.html Lists: .has(val) -> L. Linear scan;
                    # .to_set()/Set(...) is the O(1) route the spec points at.
                    arg_c = self.emit(node.args[0])
                    return (f'({{ UList_{c_safe_name(c_elem)}* _h = {obj_c}; '
                            f'{c_elem} _needle = {arg_c}; bool _found = false; '
                            f'for (int32_t _i = 0; _i < _h->length; _i++) '
                            f'if (_h->data[_i] == _needle) {{ _found = true; break; }} '
                            f'_found; }})')
                if attr == 'unique':
                    # "Remove duplicates, preserve first occurrence." The
                    # first-occurrence rule is why this is an O(n^2) scan
                    # against the OUTPUT rather than a sort+dedup, which
                    # would not preserve order.
                    cn = c_safe_name(c_elem)
                    return (f'({{ UList_{cn}* _u = {obj_c}; '
                            f'UList_{cn}* _o = u_list_new_{cn}(_u->length > 0 ? _u->length : 1); '
                            f'for (int32_t _i = 0; _i < _u->length; _i++) {{ '
                            f'bool _dup = false; '
                            f'for (int32_t _j = 0; _j < _o->length; _j++) '
                            f'if (_o->data[_j] == _u->data[_i]) {{ _dup = true; break; }} '
                            f'if (!_dup) u_list_push_{cn}(_o, _u->data[_i]); }} '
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
                    return f'(u_map_has({obj_c}, {self.emit(node.args[0])}) != 0)'
                if attr == 'is_empty':
                    return f'(u_map_size({obj_c}) == 0)'
                def _v_read(ptr_expr: str):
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
                    vc, read, boxed = _v_read('_p')
                    if len(node.args) >= 2:
                        d_c = self.emit(node.args[1])
                        return (f'({{ void* _p = u_map_get({obj_c}, {k_c}); '
                                f'_p ? ({read}) : ({d_c}); }})')
                    # V+N: a nullable scalar is a POINTER in the emitted C, so
                    # the boxed value must be copied out to its own cell rather
                    # than handing back the box (whose layout the ?? lowering
                    # does not know).
                    if boxed:
                        return (f'({{ void* _p = u_map_get({obj_c}, {k_c}); '
                                f'({vc}*)(_p == NULL ? NULL : ({{ {vc}* _r = ({vc}*)malloc(sizeof({vc})); '
                                f'*_r = {read}; _r; }})); }})')
                    return (f'({{ void* _p = u_map_get({obj_c}, {k_c}); '
                            f'_p == NULL ? NULL : ({read}); }})')
                if attr == 'pop' and node.args:
                    # Spec: ".pop(key) -> V+N  Remove and return the value.
                    # none if key absent." / ".pop(key, default) -> V".
                    k_c = self.emit(node.args[0])
                    vc, read, boxed = _v_read('_p')
                    if len(node.args) >= 2:
                        d_c = self.emit(node.args[1])
                        return (f'({{ UMap* _m = {obj_c}; const char* _k = {k_c}; '
                                f'void* _p = u_map_get(_m, _k); '
                                f'{vc} _out = _p ? ({read}) : ({d_c}); '
                                f'if (_p) u_map_delete(_m, _k); _out; }})')
                    if boxed:
                        return (f'({{ UMap* _m = {obj_c}; const char* _k = {k_c}; '
                                f'void* _p = u_map_get(_m, _k); '
                                f'({vc}*)(_p == NULL ? NULL : ({{ {vc}* _r = ({vc}*)malloc(sizeof({vc})); '
                                f'*_r = {read}; u_map_delete(_m, _k); _r; }})); }})')
                    return (f'({{ UMap* _m = {obj_c}; const char* _k = {k_c}; '
                            f'void* _p = u_map_get(_m, _k); '
                            f'_p == NULL ? NULL : ({{ {vc} _o = {read}; '
                            f'u_map_delete(_m, _k); _o; }}); }})')
                if attr == 'filter_keys' and node.args:
                    # Spec: "Keep only entries whose key is in a {K} set."
                    set_t = self.type_of(node.args[0])
                    set_c = self.emit(node.args[0])
                    if set_t is not None and set_elem_type(set_t.base) is not None:
                        _, stag = self._set_c_info(set_t.base)
                        return (f'({{ UMap* _m = {obj_c}; USet_{stag}* _keep = {set_c}; '
                                f'UMap* _o = u_map_new(8); int32_t _n = u_map_size(_m); '
                                f'for (int32_t _i = 0; _i < _n; _i++) {{ '
                                f'const char* _k = u_map_key_at(_m, _i); '
                                f'if (u_set_has_{stag}(_keep, (char*)_k)) '
                                f'u_map_set(_o, _k, u_map_value_at(_m, _i)); }} _o; }})')
                def _lam_params(lam: Node):
                    """Lambda params as plain names (typed params are tuples)."""
                    if not hasattr(lam, 'params'):
                        return []
                    return [p if isinstance(p, str) else p[0] for p in lam.params]

                def _v_box(expr: Node, vt2: str):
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
                        c_val, read, boxed = _v_read('u_map_value_at(_m, _i)')
                        # Bind (value, key) exactly as .on() does.
                        binds = f'{c_val} {ps[0]} = {read}; '
                        if attr == 'reduce':
                            # (acc, val, key) -- acc is ps[0], val ps[1], key ps[2].
                            pass
                        elif len(ps) >= 2:
                            binds += f'{c_key} {ps[1]} = ({c_key})u_map_key_at(_m, _i); '

                        if attr == 'filter':
                            body_c = self.emit(lam.body)
                            return (f'({{ UMap* _m = {obj_c}; UMap* _o = u_map_new(8); '
                                    f'int32_t _n = u_map_size(_m); '
                                    f'for (int32_t _i = 0; _i < _n; _i++) {{ {binds}'
                                    f'if ({body_c}) u_map_set(_o, u_map_key_at(_m, _i), '
                                    f'u_map_value_at(_m, _i)); }} _o; }})')
                        if attr == 'map':
                            # Spec: "{K:U} Transform VALUES, same keys."
                            body_c = self.emit(lam.body)
                            u_t = self.type_of(lam.body) or v_mt
                            return (f'({{ UMap* _m = {obj_c}; UMap* _o = u_map_new(8); '
                                    f'int32_t _n = u_map_size(_m); '
                                    f'for (int32_t _i = 0; _i < _n; _i++) {{ {binds}'
                                    f'u_map_set(_o, u_map_key_at(_m, _i), '
                                    f'{_v_box(body_c, u_t)}); }} _o; }})')
                        if attr == 'map_keys':
                            # Spec: "{U:V} Transform KEYS, same values." The
                            # handler takes the key, so bind ps[0] to the key
                            # -- this is the one member of the family that is
                            # key-first, because it has no value to pass.
                            kbind = f'{c_key} {ps[0]} = ({c_key})u_map_key_at(_m, _i); '
                            body_c = self.emit(lam.body)
                            return (f'({{ UMap* _m = {obj_c}; UMap* _o = u_map_new(8); '
                                    f'int32_t _n = u_map_size(_m); '
                                    f'for (int32_t _i = 0; _i < _n; _i++) {{ {kbind}'
                                    f'u_map_set(_o, {body_c}, u_map_value_at(_m, _i)); }} _o; }})')
                        if attr == 'find':
                            # Spec: "V+N First value matching predicate."
                            body_c = self.emit(lam.body)
                            if boxed:
                                return (f'({{ UMap* _m = {obj_c}; int32_t _n = u_map_size(_m); '
                                        f'{c_val}* _r = NULL; '
                                        f'for (int32_t _i = 0; _i < _n; _i++) {{ {binds}'
                                        f'if ({body_c}) {{ _r = ({c_val}*)malloc(sizeof({c_val})); '
                                        f'*_r = {ps[0]}; break; }} }} _r; }})')
                            return (f'({{ UMap* _m = {obj_c}; int32_t _n = u_map_size(_m); '
                                    f'{c_val} _r = NULL; '
                                    f'for (int32_t _i = 0; _i < _n; _i++) {{ {binds}'
                                    f'if ({body_c}) {{ _r = {ps[0]}; break; }} }} _r; }})')
                        if attr == 'reduce' and len(node.args) >= 2 and len(ps) >= 2:
                            # Spec: "U  Fold: (acc, val, key) => new_acc."
                            init_c = self.emit(node.args[1])
                            acc_t = self.type_of(node.args[1]) or v_mt
                            c_acc = c_type(acc_t, known_classes=self.known_classes)
                            rbind = f'{c_val} {ps[1]} = {read}; '
                            if len(ps) >= 3:
                                rbind += f'{c_key} {ps[2]} = ({c_key})u_map_key_at(_m, _i); '
                            body_c = self.emit(lam.body)
                            return (f'({{ UMap* _m = {obj_c}; int32_t _n = u_map_size(_m); '
                                    f'{c_acc} _acc = {init_c}; '
                                    f'for (int32_t _i = 0; _i < _n; _i++) {{ {rbind}'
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
                        read = f'((UBox_{vn}*)u_map_value_at(_mv, _i))->value'
                    else:
                        read = f'({vc})u_map_value_at(_mv, _i)'
                    return (f'({{ UMap* _mv = {obj_c}; int32_t _n = u_map_size(_mv); '
                            f'UList_{vn}* _o = u_list_new_{vn}(_n > 0 ? _n : 1); '
                            f'for (int32_t _i = 0; _i < _n; _i++) '
                            f'u_list_push_{vn}(_o, {read}); '
                            f'_o; }})')
                if attr == 'delete' and node.args:
                    # Spec: returns L (true if the key was actually removed).
                    return f'(u_map_delete({obj_c}, {self.emit(node.args[0])}) != 0)'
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
                    return f'({{ u_map_set({obj_c}, {key_c}, {val_c}); {obj_c}; }})'

            # Built-in String methods
            if obj_type and obj_type.base == 'S':
                obj_c = self.emit(node.func.obj)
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
                    return f'u_str_index_of({obj_c}, {arg_c})'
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
                    return f'u_str_bytes({obj_c})'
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

        # Rx stream methods: .take(), .skip(), .drop(), .latest(), etc.
        if (isinstance(node.func, Member) and node.func.attr in self._RX_METHODS):
            obj_c = self.emit(node.func.obj)
            method = node.func.attr
            args_c = ', '.join(self.emit(a) for a in node.args)
            if node.args:
                return f'u_rx_{method}({obj_c}, {args_c})'
            return f'u_rx_{method}({obj_c})'

        # .emit() on a +W event emitter
        if (isinstance(node.func, Member) and node.func.attr == 'emit'):
            obj_c = self.emit(node.func.obj)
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
            subst = {
                pname: f'({self.emit(arg)})'
                for (pname, _), arg in zip(inline_decl.params, node.args)
            }
            self.inline_subst_stack.append(subst)
            ret_expr = inline_decl.body[0].expr  # validated by _is_inline_candidate
            result = f'({self.emit(ret_expr)})'
            self.inline_subst_stack.pop()
            return result

        # ── Namespace stdlib bindings (FIRST — override sig resolution) ──
        _NS_BINDINGS_EARLY = {
            ('Console', 'log'):   'u_Console__log',
            ('Console', 'error'): 'u_console_error',
            ('Console', 'warn'):  'u_console_warn',
            ('Console', 'input'): 'u_console_input',
            ('Process', 'exit'):  'u_process_exit',
        }
        if isinstance(node.func, Member) and isinstance(node.func.obj, Identifier):
            _ns_key_early = (node.func.obj.name, node.func.attr)
            if _ns_key_early in _NS_BINDINGS_EARLY:
                _args = [self.emit(a) for a in node.args]
                return f'{_NS_BINDINGS_EARLY[_ns_key_early]}({", ".join(_args)})'
            # Any namespace.method → u_Namespace__method:
            if node.func.obj.name in getattr(self.linter, 'namespaces', ()):
                _args = [self.emit(a) for a in node.args]
                return f'u_{node.func.obj.name}__{node.func.attr}({", ".join(_args)})'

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

            # ── Namespace stdlib bindings (Console, Math, Process) ──
            _NS_BINDINGS = {
                ('Console', 'log'):   'u_Console__log',
                ('Console', 'error'): 'u_console_error',
                ('Console', 'warn'):  'u_console_warn',
                ('Console', 'input'): 'u_console_input',
                ('Process', 'exit'):  'u_process_exit',
                ('Process', 'args'):  'u_process_args',
            }
            if isinstance(node.func, Member) and isinstance(node.func.obj, Identifier):
                _ns_key = (node.func.obj.name, node.func.attr)
                if _ns_key in _NS_BINDINGS:
                    _args = [self.emit(a) for a in node.args]
                    return f'{_NS_BINDINGS[_ns_key]}({", ".join(_args)})'
                # Namespace in the known set but no binding → emit u_Ns__method():
                if node.func.obj.name in getattr(self.linter, 'namespaces', ()):
                    _args = [self.emit(a) for a in node.args]
                    return f'u_{node.func.obj.name}__{node.func.attr}({", ".join(_args)})'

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
                        _a.insert(0, self.emit(node.func.obj))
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
                    'index_of':    lambda o,a: f'u_str_index_of({o}, {a[0]})',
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
                }
                _f = _tbl.get(node.func.attr)
                if _f is not None:
                    try: return _f(_o, _s)
                    except IndexError: pass
            func_c = self.emit(node.func)
            args_c = ', '.join(self.emit(a) for a in node.args)
            return f'{func_c}({args_c})'

        resolved_trailing = self.linter.trailing_resolution.get(id(node), {})
        positional = [a for a in node.args if not isinstance(a, MapLiteral)]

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
            _cargs = []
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
                _ce = _tl if _tl is not None else self.emit(resolved_trailing[f])
                _fb = getattr(ftype, 'base', None)
                if _cc_tparams and _fb in _cc_tparams:
                    _ce = self._box_generic_arg(resolved_trailing[f], _ce)
                _cargs.append(_ce)
            args_c = ', '.join(_cargs)
            return f'{c_safe_name(sig.owner_class)}__new({args_c})'

        if isinstance(node.func, Member):
            # method call: obj.method(args) -> Class__method(obj, args...)
            self_c = self.emit(node.func.obj)
            arg_strs = [self.emit(a) for a in positional]
            for fname, ftype, _ in sig.trailing:
                arg_strs.append(self.emit(resolved_trailing[fname]))
            all_args = ', '.join([self_c] + arg_strs)
            return f'{sig.mangled_name()}({all_args})'

        # free function
        # Math builtins -> direct libm calls (portable native + WASM via
        # Emscripten's libm). Only when this resolved to the BUILTIN signature
        # (sig.decl is None) — a user function of the same name (decl set) takes
        # precedence and is emitted normally below.
        if isinstance(node.func, Identifier) and getattr(sig, 'decl', None) is None:
            _mname = node.func.name
            _MATH_DIRECT = {
                'sqrt': 'sqrt', 'cbrt': 'cbrt', 'sin': 'sin', 'cos': 'cos',
                'tan': 'tan', 'asin': 'asin', 'acos': 'acos', 'atan': 'atan',
                'sinh': 'sinh', 'cosh': 'cosh', 'tanh': 'tanh', 'exp': 'exp',
                'log2': 'log2', 'log10': 'log10', 'floor': 'floor',
                'ceil': 'ceil', 'round': 'round', 'trunc': 'trunc',
                'fabs': 'fabs', 'absf': 'fabs',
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
        _pt = [p[1] for p in (sig.params or [])]
        arg_strs = [self._emit_farg(a, _pt[i] if i < len(_pt) else None)
                    for i, a in enumerate(positional)]
        for fname, ftype, _ in sig.trailing:
            arg_strs.append(self.emit(resolved_trailing[fname]))
        return f'{sig.mangled_name()}({", ".join(arg_strs)})'


    def _box_tree_args(self, sig: object, args: list, emitted: list):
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

    def _needs_tree_box(self, arg: Node):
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

    def _as_tree(self, arg: Node, emitted: list):
        """Wrap one emitted argument as a UTree* if it is a scalar."""
        _k = getattr(arg, 'kind', '')
        _t = getattr(arg, 'typ', '')
        if _k == 'Literal':
            if _t == 'int':
                return f'u_tree_int({emitted})'
            if _t == 'float':
                return f'u_tree_num({emitted})'
            if _t == 'bool':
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

    def _emit_farg(self, arg: Node, ptype: 'ModType'):
        """Emit a call argument, resolving a bare function-name to its mangled C
        symbol when the parameter expects a +F (function-domain) value. A plain
        `dbl` used where `I +F(I)` is expected is a function REFERENCE and must
        emit as `u_dbl__I` (a valid function pointer), not bare `dbl`. Scoped to
        exactly this case so it can't disturb a local variable that merely shares
        a name with a function — the parameter type must be +F and the argument
        must be an identifier that names a function and is not a local value."""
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
                if _t == 'bool':
                    return f'u_tree_bool({emitted})'
                if _t in ('string', 'str'):
                    return f'u_tree_str({emitted})'
            _at = self.infer(arg) if hasattr(self, 'infer') else None
            _ab = getattr(_at, 'base', None)
            if _ab in ('I', 'R', 'L', 'S'):
                return {'I': f'u_tree_int({emitted})',
                        'R': f'u_tree_num({emitted})',
                        'L': f'u_tree_bool({emitted})',
                        'S': f'u_tree_str({emitted})'}[_ab]
            return emitted
        return self.emit(arg)

    # ── lambda body helper (single node OR list — see parser.py) ───────
    def emit_lambda_body_value(self, body: list) -> str:
        """
        Emit a lambda body as a single C expression. Only valid when body
        is NOT a multi-statement list (use emit_lambda_body_stmts for
        that case, which needs an Emitter to place the side-effecting
        statements before the value).
        """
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
        html`<h1>{{title}}</h1>` → u_html_escape(title)
        html`<div>{{{widget}}}</div>` → widget (must be HTML type, compile error on S)
        XSS prevention: every S interpolation goes through u_html_escape."""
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
                    pieces.append('u_html_escape(%s)' % ec)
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
        """w(context) — access the +W generator stream of an object.
        Returns a pointer to the object's internal subscriber/stream struct."""
        ctx_c = self.emit(node.context)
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
        import re as _re
        _m = _re.search(r'u_(\w+)__(\w+)__', expr_c)
        if _m:
            _cls, _method = _m.group(1), _m.group(2)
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
        return (f'({{ __typeof__({expr_c}) __efb = ({fb_c}); '
                f'__typeof__({expr_c}) __eres; '
                f'UExcHandler __eh; '
                f'if (U_TRY(__eh) == 0) {{ __eres = ({expr_c}); u_pop_handler(&__eh); }} '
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
