"""
u2c.codegen.funcs — FuncDecl -> C function, and statement-body codegen.

The one genuinely non-mechanical piece here is `.on()`: U's iteration
method compiles to a *loop*, not a single expression, so a `.on()` call
appearing as a VarDecl initializer or Assignment RHS is detected specially
and expanded into a preceding for-loop plus a final scalar/list result —
everywhere else in the language, one AST expression node becomes one C
expression, but `.on()` is inherently a statement-shaped construct wearing
an expression-shaped syntax.
"""

from typing import Set

from ..ast_nodes import (
    Block, expression_statements,
    Node, FuncDecl, VarDecl, Assignment, Return, ExprStmt, Wield, ErrorThrow,
    Guard, WieldAccess,
    Call, Member, Lambda, Identifier, Guard, BinOp, Literal, ModType, Patch, Identifier as Ident, CopyExpr,
    AsyncCall, AsyncYield, Range, ListDestructure,
)
from ..linter import Linter
from .emit import Emitter
from .ctypes_map import c_type, c_decl, list_elem_type, c_safe_name, map_kv_types, list_elem_ctype, list_elem_modtype, c_var_name
from .list_ownership import scoped_flat_owners
from .exprs import _lpn
from .exprs import ExprCodegen
from .c_lex import c_list_get_bounds, c_list_type_tag_bounds


def is_x_call(node: Node) -> bool:
    return isinstance(node, Call) and isinstance(node.func, Member) and node.func.attr == 'on'


def _body_has_t_ref(body: list) -> bool:
    """Check if a function body references 't' (the receiver variable that
    maps to 'self' in C). Used to detect nested functions that need self
    added as a parameter."""
    if not body:
        return False
    for n in body:
        if isinstance(n, Identifier) and n.name == 't':
            return True
        if isinstance(n, Member) and isinstance(n.obj, Identifier) and n.obj.name == 't':
            return True
        for a in ('body', 'then', 'else_', 'left', 'right', 'value',
                  'args', 'target', 'expr', 'items', 'cond', 'lhs', 'rhs',
                  'func', 'obj', 'pairs'):
            ch = getattr(n, a, None)
            if isinstance(ch, list):
                if _body_has_t_ref(ch):
                    return True
            elif ch and hasattr(ch, 'kind'):
                if _body_has_t_ref([ch]):
                    return True
    return False


class FuncCodegen:
    def __init__(self, linter: Linter, known_classes: Set[str], list_types_used: set,
                box_types_used: set, mvcc_helpers_buf: 'Emitter' = None,
                set_types_used: set = None):
        self.linter: Linter = linter
        self.known_classes: Set[str] = known_classes
        self.ex: ExprCodegen = ExprCodegen(linter, known_classes, list_types_used, box_types_used,
                              set_types_used=set_types_used)
        self._tmp_counter: int = 0
        self._patch_counter: int = 0
        self.mvcc_helpers_buf: Emitter = mvcc_helpers_buf if mvcc_helpers_buf is not None else Emitter()

        # Set while emitting a fiber function's segments (codegen/fibers.py):
        # stmt_Return and stmt_Wield both need to write into the frame's
        # own status/result_value fields (see fibers.py's new protocol)
        # instead of a bare `return expr;`.
        self.in_frame_function: bool = False
        self.frame_result_type: str = ''
        self.frame_next_state: int = 0   # resume_point to store before a Wield's return

        # Return type info — set by emit_function before emit_block,
        # read by stmt_Return. Initialized here so py2u.py can
        # transpile self._return_c without needing getattr().
        self._return_c: str = 'void'
        self._return_type: object = None
        self._scoped_flat_owners: set = set()
        self._scoped_flat_reserved: set = set()

    def _scan_tern_names(self, nodes: list) -> set:
        """Collect _tern* and _wstop* variable names from body for hoisting."""
        from ..ast_nodes import VarDecl as _VD
        result = set()
        if not nodes:
            return result
        for n in nodes:
            if isinstance(n, _VD) and n.name and (n.name.startswith('_tern') or n.name.startswith('_wstop')):
                result.add(n.name)
            for a in ('body', 'then', 'else_', 'right', 'items'):
                ch = getattr(n, a, None)
                if isinstance(ch, list):
                    result.update(self._scan_tern_names(ch))
        return result

    def _tmp(self, prefix: str='_t') -> str:
        self._tmp_counter += 1
        return f'{prefix}{self._tmp_counter}'

    # ── function signature + body ──────────────────────────────────────
    def emit_function(self, em: Emitter, sig: object, body: list, owner_class: str=None):
        # An ABSTRACT method (`f draw()! -> I`, u_language.html 07.6) has no
        # body. It was emitted as `static int32_t u_Dr__draw(Dr* self) { }` --
        # falling off the end of a non-void function, which gcc warns about and
        # which is undefined behaviour if it is ever reached. And it IS
        # reachable: the vtable installs it as the DEFAULT slot, so a subclass
        # that failed to override would land here.
        #
        # The linter rejects an unimplemented abstract at compile time, so this
        # trap should be unreachable -- but "should be unreachable" is exactly
        # what a trap is for, and silent UB is not an acceptable floor.
        _abs = getattr(getattr(sig, 'decl', None), 'is_abstract', False)
        """sig: FuncSig (already resolved by the linter's collection pass)."""
        ret_c = c_type(sig.ret, known_classes=self.known_classes)
        # A function that produces a class produces a heap POINTER — constructors
        # return `Config*`, class-typed locals are `Config*`. But a bare class
        # return type renders as the by-value struct name (`Config`), so the
        # function signature and its `return <ptr>` body disagreed
        # ("incompatible types returning 'Config *' but 'Config' expected"). Add
        # the pointer when the return base is a known class and c_type didn't
        # already make it one (+R/+N would have). Scalars/lists/maps unaffected.
        if (ret_c in self.known_classes and not ret_c.endswith('*')):
            ret_c = f'{ret_c}*'
        params = []
        # A +G method is global/static: there is no receiver. Emitting a
        # `Cls* self` parameter for it made every call site pass one argument
        # too few ("too few arguments to function").
        _is_global = '+G' in (getattr(getattr(sig, 'decl', None), 'mods', None) or [])
        if owner_class and not _is_global:
            # c_safe_name, not the raw name. A nested type is `d Shape.Circle`
            # -- u_language.html's enum replacement / typed dispatch -- and its
            # C struct is `Shape_Circle`. This emitted `Shape.Circle* self`,
            # which is not C: "expected ';', ',' or ')' before '.' token". The
            # forward DECLARATION (structs.py) mangles it correctly, so the two
            # disagreed and every method on a nested type failed to compile.
            params.append(f'{c_safe_name(owner_class)}* self')
        elif not owner_class and body:
            # Nested/free functions that reference 't' (the receiver variable
            # mapped to 'self' in C) need self as a parameter.
            _param_names = {p for p, _ in (sig.params or [])}
            if 't' not in _param_names and _body_has_t_ref(body):
                params.append('UTree* self')
                # Track this function so call sites know to prepend self
                _fn_name = getattr(getattr(sig, 'decl', None), 'name', None)
                if _fn_name:
                    if not hasattr(self.linter, '_funcs_needing_self'):
                        self.linter._funcs_needing_self = set()
                    self.linter._funcs_needing_self.add(_fn_name)
        self.ex.local_types = {}
        for pname, ptype in sig.params:
            params.append(c_decl(ptype, pname, known_classes=self.known_classes))
            # Register the parameter's type so the body's codegen can query it
            # (e.g. the pointer-decl heuristic needs to know a `+F` param's base
            # class to pointer-declare a local receiving `param()`).
            self.ex.local_types[pname] = ptype
        for fname, ftype, _ in sig.trailing:
            params.append(c_decl(ftype, fname, known_classes=self.known_classes))
            self.ex.local_types[fname] = ftype
        # ── restrict emission ─────────────────────────────────────────
        # U's ownership model proves non-aliasing for immutable references:
        # two [N] params can't be the same mutable buffer, and +M can't
        # alias with non-+M. Emit restrict on pointer params where this
        # holds, so gcc/clang can vectorize loops over them.
        #
        # Rules:
        #   - Only on pointer params (lists, arrays, class pointers)
        #   - Not on 'self' (methods can read fields that alias params)
        #   - Not when there's only one pointer param (nothing to alias)
        #   - Not on +F (function pointer) params
        #   - Skip when owner_class is set and param index is 0 (that's self)
        _ptr_param_indices = []
        _self_offset = 1 if (owner_class and not _is_global) else 0
        for _pi, (pname, ptype) in enumerate(sig.params):
            _ct = c_type(ptype, known_classes=self.known_classes)
            # It's a pointer if the C type ends with * and isn't a function pointer
            if _ct.endswith('*') and '(*)(' not in _ct:
                _ptr_param_indices.append(_pi + _self_offset)
        # Add restrict when we have 2+ pointer params
        if len(_ptr_param_indices) >= 2:
            for _pi in _ptr_param_indices:
                if _pi < len(params):
                    _decl = params[_pi]
                    # Insert 'restrict' before the variable name:
                    # "const float* name" → "const float* restrict name"
                    # "UList_float* name" → "UList_float* restrict name"
                    _star_pos = _decl.rfind('*')
                    if _star_pos >= 0 and 'restrict' not in _decl:
                        params[_pi] = _decl[:_star_pos+1] + ' restrict' + _decl[_star_pos+1:]

        param_str = ', '.join(params) if params else 'void'

        # Wire up field-vs-local resolution for the body: bare names that
        # match a field of `owner_class` become `self->name`, unless
        # shadowed by a parameter of the same name.
        if owner_class:
            self.ex.current_class_fields = set(self.linter.class_fields.get(owner_class, {}).keys())
            param_names = {p for p, _ in sig.params} | {f for f, _, _ in sig.trailing}
            self.ex.current_shadowed = param_names
            self.ex.current_owner_class = owner_class
        else:
            self.ex.current_class_fields = set()
            self.ex.current_shadowed = set()
            self.ex.current_owner_class = ''

        # A `z f` may be folded away at EVERY call site, leaving a defined
        # function with no callers -- which is the SUCCESS case, not a mistake.
        # Marking it unused keeps -Wall meaningful: an unused-function warning
        # is this codebase's fingerprint for a symbol nobody calls (t125's
        # emitted-symbol audit), and a z f that folded completely would
        # otherwise raise that flag falsely on every build.
        _zq = ('__attribute__((unused)) '
               if getattr(getattr(sig, 'decl', None), 'is_compiletime', False)
               else '')
        # A +V (Vectorize) function asks the compiler to treat its body as
        # vectorizable computation (u_language.html: "compiles to CPU SIMD lanes
        # or GPU warps"). Full lane/warp lowering is out of scope for this pass,
        # but a real, portable, verifiable step is available: tag the function so
        # the C compiler auto-vectorizes the loops in its body regardless of the
        # translation unit's -O level. gcc/clang honour
        # __attribute__((optimize("tree-vectorize","O3"))) per-function, turning
        # element-wise loops into SIMD (verified: "loop vectorized using 16 byte
        # vectors"). This is a hint, not a guarantee, and it does NOT yet enforce
        # the spec's "+V forces an error if the handler can't vectorize" rule —
        # see FEATURE_MATRIX for the exact scope. Emitting it makes +V mean
        # something concrete in the output instead of being erased.
        _vec = ('__attribute__((optimize("tree-vectorize","O3"))) '
                if '+V' in (getattr(getattr(sig, 'decl', None), 'mods', None) or [])
                else '')
        # Set the current function scope for lambda naming (hierarchical names)
        from .exprs import ExprCodegen
        _prev_scope = ExprCodegen._current_func_scope
        _mn = sig.mangled_name()
        ExprCodegen._current_func_scope = _mn[2:] if _mn.startswith('u_') else _mn
        with em.block(f'{_zq}{_vec}static {ret_c} {_mn}({param_str})'):
            if _abs:
                # The trap. u_throw aborts when no handler is installed, so a
                # missed override fails loudly instead of returning garbage.
                em.line(f'u_throw(U_ERR_USER, "abstract method '
                        f'{owner_class or ""}.{sig.name} called — '
                        f'no implementation");')
                if ret_c != 'void':
                    em.line(f'return ({ret_c})0;   /* unreachable: u_throw aborts */')
                return
            # Track +R locals for RAII cleanup
            prev_rc_locals = self.ex.rc_locals.copy() if hasattr(self.ex, 'rc_locals') else set()
            if not hasattr(self.ex, 'rc_locals'):
                self.ex.rc_locals = set()
            # Mark function parameters as declared (prevents redeclaration on +=, etc.)
            prev_declared = self._declared_names
            self._declared_names = set()
            for pname, _ in sig.params:
                self._mark_declared(pname)
            for fname, _, _ in sig.trailing:
                self._mark_declared(fname)
            # A `...` body means "the implementation lives in C". Emit the
            # bound runtime call instead of the TODO stub that used to leave
            # the function with no return at all.
            # A binding IS the implementation. Deciding by body-shape meant a
            # module that documented "dead code -- the binding overrides this"
            # and wrote `r => ""` as a placeholder got its placeholder emitted:
            # JSON.encode compiled to `return "";` and every program using it
            # silently produced empty output. If stdlib_bind names a C
            # expression for this (class, method), that is what runs.
            _bound = None
            from .stdlib_bind import binding_for, render
            _pre = binding_for(owner_class or getattr(sig, 'owner_class', None),
                               getattr(sig, 'name', None))
            if _pre is not None:
                try:
                    self.linter._io_bindings_used.add(owner_class)
                except AttributeError:
                    self.linter._io_bindings_used = {owner_class}
                _bound = _pre
            elif _body_is_stub(body):
                try:
                    self.linter._io_bindings_used.add(owner_class)
                except AttributeError:
                    self.linter._io_bindings_used = {owner_class}
            if _bound is not None:
                _tmpl, _ret = _bound
                _expr = render(_tmpl, 'self', [p for p, _ in sig.params])
                em.line(f'return {_expr};' if _ret else f'{_expr};')
            elif _body_is_stub(body):
                # An unbound `...`. For px_ functions (the selfhost word
                # machine's foreign primitives), delegate to the C
                # implementation in px_runtime.h. For everything else,
                # fail loudly so silent zero-returns don't mask bugs.
                _fname = getattr(sig, 'name', '?')
                if _fname.startswith('px_'):
                    # Foreign function: call the C implementation directly
                    _c_name = _fname  # C name matches U name for px_ funcs
                    _c_params = [p for p, _ in sig.params]
                    _c_args = ', '.join(_c_params)
                    _has_ret = ret_c and ret_c != 'void'
                    if _has_ret:
                        em.line(f'return ({ret_c}){_c_name}({_c_args});')
                    else:
                        em.line(f'{_c_name}({_c_args});')
                else:
                    _qn = (f'{owner_class}.{_fname}'
                           if owner_class else _fname)
                    em.line(f'u_throw_not_implemented("{_qn}");')
            else:
                # Pre-declare _tern* variables at function scope so they're
                # accessible after guard blocks that declare them.
                _hoisted_terns = self._scan_tern_names(body)
                for _tv in sorted(_hoisted_terns):
                    em.line(f'UTree* {_tv} = NULL;')
                    self._mark_declared(_tv)
                # Set return type info BEFORE emit_block so stmt_Return
                # can access it. These MUST be simple assignments that
                # py2u.py can transpile (no getattr, no try/finally).
                _previous_return_c = self._return_c
                self._return_c = ret_c
                _previous_return_type = self._return_type
                self._return_type = sig.ret
                _previous_flat_owners = self._scoped_flat_owners
                _previous_flat_reserved = self._scoped_flat_reserved
                self._scoped_flat_owners, self._scoped_flat_reserved = scoped_flat_owners(body, self.linter, {p for p, _ in sig.params} | set(self.ex.current_class_fields))
                self.emit_block(em, body)
                self._scoped_flat_owners = _previous_flat_owners
                self._scoped_flat_reserved = _previous_flat_reserved
                self._return_c = _previous_return_c
                self._return_type = _previous_return_type
            # RAII cleanup: release all +R locals at scope exit
            for var_name in sorted(self.ex.rc_locals - prev_rc_locals):
                em.line(f'u_release({var_name});')
            self.ex.rc_locals = prev_rc_locals
            self._declared_names = prev_declared
        ExprCodegen._current_func_scope = _prev_scope
        em.blank()

    def emit_block(self, em: Emitter, stmts: list):
        """Emit a list of statements.  If an ErrorHandler (e.on()) node
        appears, wrap all subsequent statements in U_TRY/U_CATCH with
        type-directed dispatch in the catch block.

        U model (u_language.html §13, blocks 9/81/143):
            e.on((err: NetErr) => handle(err))
            result = risky()         ← these run inside U_TRY
            process(result)

        On throw, longjmp lands in U_CATCH; the catch block checks
        hh.message (the type name) against the registered handlers.
        Unmatched types re-throw.

        EDGE CASES (found by systematic testing):
        1. `return` inside the try block must pop the handler FIRST,
           otherwise the handler stack leaks on every call.
        2. After the catch block's handler body runs, the function needs
           a valid return path (can't fall off a non-void function).
        """
        if isinstance(stmts, Block):
            stmts = stmts.body
        i = 0
        while i < len(stmts):
            s = stmts[i]
            if getattr(s, 'kind', None) == 'ErrorHandler':
                # Collect typed handlers from this and any consecutive e.on() nodes
                handlers = []   # [(type_name, body_ast, param_name), ...]
                while i < len(stmts) and getattr(stmts[i], 'kind', None) == 'ErrorHandler':
                    for policy in getattr(stmts[i], 'policies', []):
                        if isinstance(policy, Lambda) and policy.params:
                            param = policy.params[0]
                            if isinstance(param, tuple) and len(param) == 2:
                                p_name, p_type = param
                                tname = str(p_type.base) if hasattr(p_type, 'base') else str(p_type)
                                handlers.append((tname, policy.body, p_name))
                    i += 1
                # Remaining statements go inside U_TRY
                remaining = stmts[i:]
                if not handlers:
                    for rs in remaining:
                        self.emit_stmt(em, rs)
                    return
                FuncCodegen._eon_counter += 1
                hvar = f'_eh{FuncCodegen._eon_counter}'

                # Track the handler variable so stmt_Return can pop it
                prev_eon_handler = getattr(self, '_active_eon_handler', None)
                self._active_eon_handler = hvar

                em.line(f'UExcHandler {hvar};')
                em.line(f'if (U_TRY({hvar}) == 0) {{')
                em._depth += 1
                for rs in remaining:
                    self.emit_stmt(em, rs)
                # If control falls through (no return), pop here
                em.line(f'u_pop_handler(&{hvar});')
                em._depth -= 1
                em.line('} else {')
                em._depth += 1
                # Pop the handler — longjmp left it on the stack
                em.line(f'u_pop_handler(&{hvar});')
                # Type-dispatch in catch block
                first = True
                for tname, body_ast, p_name in handlers:
                    kw = 'if' if first else 'else if'
                    em.line(f'{kw} ({hvar}.code == U_ERR_USER && '
                            f'strcmp({hvar}.message, "{tname}") == 0) {{')
                    em._depth += 1
                    body_c = self.ex.emit(body_ast) if body_ast else '(void)0'
                    em.line(f'{body_c};')
                    em._depth -= 1
                    em.line('}')
                    first = False
                # Unmatched — re-throw
                em.line(f'else {{ u_throw({hvar}.code, {hvar}.message); }}')
                em._depth -= 1
                em.line('}')

                self._active_eon_handler = prev_eon_handler
                return   # remaining statements already emitted inside try
            self.emit_stmt(em, s)
            i += 1

    # ── statements ───────────────────────────────────────────────────────
    def emit_stmt(self, em: Emitter, node: Node):
        if isinstance(node,Call) and isinstance(node.func,Member) and node.func.attr=='py_scope':
            self.stmt_ExprStmt(em,ExprStmt(expr=node))
            return
        # Expression-block parsing can produce bare Guard and Call nodes,
        # whereas ordinary statement parsing wraps them in ExprStmt. Both
        # must use the same statement lowering: expanding an iteration as
        # a generic callback expression loses nested declarations/captures.
        if isinstance(node, Guard):
            self.emit_guard_stmt(em, node)
            return
        if is_x_call(node):
            self.emit_x_call(em, node, result_var=None, result_type=None)
            return
        # Static dispatch — replaces getattr(self, f'stmt_{kind}') which
        # py2u.py cannot transpile (f-string interpolation in getattr).
        _kind = node.kind
        if _kind == 'Return': return self.stmt_Return(em, node)
        if _kind == 'VarDecl': return self.stmt_VarDecl(em, node)
        if _kind == 'Assignment': return self.stmt_Assignment(em, node)
        if _kind == 'ExprStmt': return self.stmt_ExprStmt(em, node)
        if _kind == 'Block': return self.stmt_Block(em, node)
        if _kind == 'ListDestructure': return self.stmt_ListDestructure(em, node)
        if _kind == 'Destructure': return self.stmt_Destructure(em, node)
        if _kind == 'FuncDecl': return self.stmt_FuncDecl(em, node)
        if _kind == 'Wield': return self.stmt_Wield(em, node)
        if _kind == 'ErrorHandler': return self.stmt_ErrorHandler(em, node)
        if _kind == 'AsyncYield': return self.stmt_AsyncYield(em, node)
        if _kind == 'ErrorThrow': return self.stmt_ErrorThrow(em, node)
        if _kind == 'TransactionBlock': return self.stmt_TransactionBlock(em, node)
        if _kind == 'Patch': return self.stmt_Patch(em, node)
        # Fallback: emit as expression statement
        em.line(f'{self._emit_discarded(node)};')

    def stmt_Block(self, em: Emitter, node: Block):
        self.emit_block(em, node.body)

    def stmt_ListDestructure(self, em: Emitter, node: Node):
        """[a, b] = [expr1, expr2] — list destructuring with temp vars."""
        from ..ast_nodes import Literal, ModType
        
        if isinstance(node.rhs, Literal) and getattr(node.rhs, 'typ', '') == 'list' and isinstance(node.rhs.value, list) and len(node.rhs.value) == len(node.names):
            # Emit temps for each RHS element:
            temps = []
            for i, item in enumerate(node.rhs.value):
                tmp_name = f'_swap_{node.line}_{i}'
                item_c = self.ex.emit(item)
                em.line(f'__auto_type {tmp_name} = {item_c};')
                temps.append(tmp_name)
            # Assign temps to LHS names:
            for name, tmp in zip(node.names, temps):
                _cn = c_var_name(name)
                if self._is_declared(name):
                    em.line(f'{_cn} = {tmp};')
                else:
                    em.line(f'__auto_type {_cn} = {tmp};')
                    self._mark_declared(name)
        else:
            # General case: evaluate RHS once, index into it
            rhs_c = self.ex.emit(node.rhs)
            tmp = f'_destruct_{node.line}'
            em.line(f'__auto_type {tmp} = {rhs_c};')
            for i, name in enumerate(node.names):
                _cn = c_var_name(name)
                if self._is_declared(name):
                    em.line(f'{_cn} = u_list_get_int32_t({tmp}, {i+1});')
                else:
                    em.line(f'__auto_type {_cn} = u_list_get_int32_t({tmp}, {i+1});')
                    self._mark_declared(name)

    def stmt_Destructure(self, em: Emitter, node: Node):
        """Destructuring: {x, y} = expr → extract fields from struct."""
        rhs_c = self.ex.emit(node.rhs)
        rhs_type = self.ex.type_of(node.rhs)
        for name in node.names:
            c_typ = 'int32_t'  # default
            if rhs_type and rhs_type.base not in ('?', 'none'):
                cls_name = rhs_type.base
                if cls_name in self.ex.linter.class_fields:
                    fields = self.ex.linter.class_fields[cls_name]
                    if name in fields:
                        from ..codegen.exprs import c_type
                        c_typ = c_type(fields[name], known_classes=self.ex.known_classes)
            em.line(f'{c_typ} {name} = {rhs_c}->{name};')

    def stmt_FuncDecl(self, em: Emitter, node: Node):
        """Nested function: already emitted as top-level static — skip in body."""
        pass  # emitted separately by generator.py's main loop

    def _emit_text_index_binding(self, em: Emitter, name: str, init: Node):
        # The heap cleanup record is also unwound by u_throw; C cleanup
        # handles ordinary returns, including returns inside guards/loops.
        value=c_var_name(name)
        guard=self._tmp('_py_index_guard')
        em.line(f'UPyCleanup *{guard} __attribute__((cleanup(u_py_cleanup_leave))) = u_py_cleanup_push(u_release, NULL);')
        em.line(f'UPyTextIndex *{value} = {self.ex.emit(init)};')
        em.line(f'{guard}->context = {value};')
        self.ex.note_local(name,ModType('PyTextIndex',['+R']))
        self._mark_declared(name)

    def _emit_scoped_flat_binding(self, em: Emitter, name: str, typ: ModType, init: Node):
        value = c_var_name(name)
        guard = self._tmp('_flat_owner_guard')
        while guard in self._scoped_flat_reserved or guard in self._declared_names or guard in self.ex.local_types:
            guard = self._tmp('_flat_owner_guard')
        em.line(f'UPyCleanup *{guard} __attribute__((cleanup(u_py_cleanup_leave))) = u_py_cleanup_push(u_list_request_destroy, NULL);')
        rhs = self.ex.emit_typed_list_init(init,typ)
        if rhs is None:
            rhs = self.ex.emit(init)
        em.line(f'{c_type(typ, known_classes=self.known_classes)} {value} = {rhs};')
        em.line(f'{guard}->context = {value};')
        self.ex.note_local(name,typ)
        self._mark_declared(name)

    def stmt_VarDecl(self, em: Emitter, node: VarDecl):
        if node.name in self._scoped_flat_owners:
            self._emit_scoped_flat_binding(em,node.name,node.typ,node.init)
            return
        if getattr(node,'_py_index_binding',False):
            self._emit_text_index_binding(em,node.name,node.init)
            return
        # Frame-local: the field already exists on the struct (declared by
        # fibers.py's frame-struct emission) — this is initialization, not
        # a fresh C declaration.
        if node.name in self.ex.current_frame_locals:
            if node.init is not None:
                if self._is_fork(node.init):
                    self._emit_fork(em, f'frame->{node.name}', node.init, declare=False)
                    return
                init_c=self.ex.emit_typed_list_init(node.init,node.typ)
                if init_c is None:init_c=self.ex.emit(node.init)
                em.line(f'frame->{node.name} = {init_c};')
            return

        if node.init is not None and self._is_fork(node.init):
            self._emit_fork(em, node.name, node.init, declare=True)
            return

        # Record the DECLARED type of this local. Parameters and fields were
        # registered (funcs.py ~98) but a method-local `parent: I +M = 0`
        # never was, so ex.local_types had no entry for it and anything
        # consulting it fell back to None. The visible consequence was in
        # stmt_Assignment: its Q -> I auto-materialization ("Assignment to
        # non-Q context also auto-materialises") tests the LHS type, got
        # None for every method-local, and so never fired for one. That is
        # how `parent =! idx / 2` in stdlib/Collections.u emitted
        # `parent = u_q_new(idx, 2);` — a UQ assigned to an int32_t, which
        # does not compile.
        self.ex.note_local(node.name, node.typ)
        # If the variable was pre-declared (hoisted _tern* vars), emit an
        # assignment instead of a new declaration to avoid redeclaration errors.
        if self._is_declared(node.name) and node.init is not None:
            _vn = c_var_name(node.name)
            init_c = self.ex.emit_typed_list_init(node.init,node.typ)
            if init_c is None:init_c=self.ex.emit(node.init)
            em.line(f'{_vn} = {init_c};')
            return
        c_ty = c_type(node.typ, known_classes=self.known_classes)
        # Object-typed local holding a construction: a class construction
        # `Point({...})` allocates on the heap and returns a POINTER
        # (Point*), so a local receiving it must be pointer-typed even when
        # the declared type carries no explicit +R. Without this the emitted
        # `Point p = Point__new(...)` is an invalid initializer (pointer into
        # a value slot). Detected here because only the VarDecl sees both the
        # declared class type and the construction initializer. Applies to a
        # bare class type (not +R/+N, which c_type already makes a pointer,
        # and not lists/maps) whose init is a direct construction call.
        if (node.typ is not None and isinstance(node.typ.base, str)
                and self._strip_type_args(node.typ.base) in self.known_classes
                and not node.typ.has('+R') and not node.typ.has('+N')
                and not c_ty.endswith('*')
                and (self._is_construction(node.init)
                     or self._is_copy_call(node.init)
                     or self._returns_class(node.init))):
            c_ty = f'{c_ty}*'
        self._mark_declared(node.name)  # must happen before any later bare
                                          # `name = expr` reassignment (e.g.
                                          # inside a nested Guard block), or
                                          # stmt_Assignment treats it as a
                                          # fresh declaration and silently
                                          # shadows this one instead of
                                          # writing to it — a real bug found
                                          # by actually compiling and running
                                          # the guard-pattern codegen, not by
                                          # inspection.
        _vn = c_var_name(node.name)
        # Function-pointer types in C require the variable name INSIDE the
        # `(*)`: `int32_t (*fn)(int32_t)`, not `int32_t (*)(int32_t) fn`.
        # Use c_decl which handles this correctly.
        _decl = c_decl(node.typ, node.name, known_classes=self.known_classes) if node.typ else f'{c_ty} {_vn}'
        if node.init is None:
            em.line(f'{_decl};')
            return
        if is_x_call(node.init):
            em.line(f'{_decl};')
            self.emit_x_call(em, node.init, result_var=_vn, result_type=node.typ)
            return
        # List-literal init with a declared list type: coerce the
        # literal's elements to the declared element type (int->N/Q) and
        # give an empty `[]` its type from the declaration. Detected here
        # because only the VarDecl knows the declared LHS type; the
        # literal alone would fall back to first-element inference.
        init_rhs = self.ex.emit_typed_list_init(node.init, node.typ)
        if init_rhs is not None:
            em.line(f'{_decl} = {init_rhs};')
            return
        # Q materialization: when declared type is N or I but init is Q,
        # wrap in u_q_to_double / u_q_to_int
        init_c = self.ex.emit(node.init)
        if node.typ and node.typ.base in ('R', 'R64'):
            init_type = self.ex.type_of(node.init)
            if init_type and init_type.base == 'Q':
                init_c = f'u_q_to_double({init_c})'
        elif node.typ and node.typ.base in ('I', 'I32', 'I64'):
            init_type = self.ex.type_of(node.init)
            if init_type and init_type.base == 'Q':
                init_c = f'u_q_to_int({init_c})'
        if not (self.ex.type_of(node.init) and self.ex.type_of(node.init).base == 'Q' and node.typ and node.typ.base in ('I','R')):
            init_c = self.ex.coerce_value(node.typ, node.init, init_c)
        else:
            init_c = self._nullable_scalar_value(node.typ, node.init, init_c)
        em.line(f'{_decl} = {init_c};')
        # Track +R locals for RAII cleanup at scope exit
        if hasattr(self.ex, 'rc_locals') and node.typ and node.typ.has('+R'):
            # A member/index/local read borrows an existing object reference.
            # Acquire the local's counted reference before its scope cleanup
            # can release it; the source container/alias must remain valid.
            borrowed=(isinstance(node.init,(Identifier,Member)) or isinstance(node.init,BinOp) and node.init.op=='[]')
            if borrowed and node.typ.base in self.known_classes:
                em.line(f'u_retain({_vn});')
            self.ex.rc_locals.add(_vn)

    def _nullable_scalar_value(self, target, source, emitted):
        """Promote a present scalar to the ordinary nullable scalar ABI."""
        import os
        if target is None or source is None or os.environ.get('U_FORCE_CODEGEN') == '1':
            return emitted
        ct = c_type(target, known_classes=self.known_classes)
        actual = self.ex.type_of(source)
        scalar = {'int8_t', 'int16_t', 'int32_t', 'int64_t', 'uint8_t', 'uint16_t',
                  'uint32_t', 'uint64_t', 'bool', '_Bool', 'float', 'double'}
        if (target.has('+N') and ct.endswith('*') and ct[:-1] in scalar
                and actual is not None and actual.base != 'none' and not actual.has('+N')):
            st = c_type(actual, known_classes=self.known_classes)
            if st in scalar or actual.base == 'Q':
                base = ct[:-1]
                # Evaluate once; heap lifetime matches string-parse nullable results.
                return (f'({{ {base} _value = {emitted}; {base}* _box = malloc(sizeof(*_box)); '
                        f'if (!_box) abort(); *_box = _value; _box; }})')
        return emitted

    def _strip_type_args(self, base: str) -> str:
        """`Box[I]` -> `Box`; `Point` -> `Point`; list `[I]` unchanged."""
        if not isinstance(base, str) or not base or base.startswith('['):
            return base
        i = base.find('[')
        return base[:i] if i > 0 else base

    def _is_construction(self, expr: Node) -> bool:
        """True if expr is a direct class construction `Cls({...})` or
        `Cls(...)` — a Call whose callee names a known class. Such a call
        heap-allocates and returns a pointer. Also recognizes the explicit
        generic form `Cls[I]({...})`, whose callee parses as a `[]` BinOp
        (left = the class identifier) rather than a plain Identifier; without
        this the explicit form emitted `Cls x = Cls__new(...)` — a non-pointer
        receiving a pointer, an "invalid initializer" that did not compile,
        while the annotation-driven `Cls({...})` form did. Found by a
        clean-room audit compiling both forms, not by inspection."""
        if not isinstance(expr, Call):
            return False
        callee = expr.func
        if isinstance(callee, Identifier):
            return self._strip_type_args(callee.name) in self.known_classes
        # Explicit generic construction: callee is `Cls[Arg]` — a `[]` BinOp.
        if (isinstance(callee, BinOp) and getattr(callee, 'op', None) == '[]'
                and isinstance(callee.left, Identifier)):
            return self._strip_type_args(callee.left.name) in self.known_classes
        return False

    def _is_copy_call(self, expr: Node) -> bool:
        """True if expr is a `.c()` copy-method call — `obj.c()`. Copy, like
        construction, heap-allocates and returns a POINTER, so a class-typed
        local receiving it must be pointer-declared. Without this,
        `d2: Base = d1.c()` emitted `Base d2 = d1.c()` (value slot) while the
        body used `d2->field` (pointer) — an invalid initializer that did not
        compile, even though the un-annotated `d2 = d1.c()` form did. Same
        heuristic family as _is_construction; found by the spec-vs-impl audit."""
        return isinstance(expr, CopyExpr)

    def _returns_class(self, expr: Node) -> bool:
        """True if expr is a call to a user function whose declared return type
        is a class — such a call yields a heap pointer (`Config*`), so a
        class-typed local receiving it must be pointer-declared. Completes the
        pointer-decl heuristic family (construction, copy) for the plain
        `cfg: Config = makeConfig()` case, which otherwise emitted
        `Config cfg = <ptr>` (invalid initializer)."""
        if not (isinstance(expr, Call) and isinstance(expr.func, Identifier)):
            return False
        # Case 1: a call to a named user function returning a class.
        sigs = self.linter.functions.get(expr.func.name)
        if sigs:
            ret = getattr(sigs[0], 'ret', None)
            if (ret is not None and isinstance(ret.base, str)
                    and self._strip_type_args(ret.base) in self.known_classes):
                return True
        # Case 2: a call THROUGH a +F callable (local or param) whose base type
        # is a class — `th()` where `th: Config +F()`. The +F value's base is
        # the return type, so `th()` yields `Config*`.
        callee_t = self.ex.local_types.get(expr.func.name)
        if callee_t is not None and any(m.startswith('+F') for m in getattr(callee_t, 'mods', [])):
            if (isinstance(callee_t.base, str)
                    and self._strip_type_args(callee_t.base) in self.known_classes):
                return True
        return False

    def _is_fork(self, expr: Node) -> bool:
        """If expr is `a some_func(...)` targeting a named async
        function, return that function's name — mirrors the linter's
        _fork_target_name but runs in codegen (needed here too since
        native-local forks, unlike frame-local ones, aren't pre-computed
        by the linter — a bare `pending = a fetch()` assignment with no
        type annotation is just an ordinary "infer type from RHS" local,
        determined inline at codegen time same as any other)."""
        if not isinstance(expr, AsyncCall):
            return None
        call = expr.expr
        if not (isinstance(call, Call) and isinstance(call.func, Identifier)):
            return None
        candidates = self.linter.functions.get(call.func.name)
        if candidates and candidates[0].is_async:
            return call.func.name
        return None

    def _emit_fork(self, em: Emitter, target_c: str, async_call: Node, declare: bool):
        """Emit the fork sequence: allocate the child frame, push it onto
        the scheduler's ready queue, and register the ORIGINAL bare
        variable name (not target_c, which may be `frame->name`) as
        pending so later plain references to it get await-wrapped by
        ExprCodegen.emit_Identifier."""
        call = async_call.expr
        func_name = call.func.name
        frame_type = f'{func_name}_Frame'
        args_c = ', '.join(self.ex.emit(a) for a in call.args)
        if declare:
            em.line(f'{frame_type}* {target_c} = {frame_type}__new({args_c});')
        else:
            em.line(f'{target_c} = {frame_type}__new({args_c});')
        em.line(f'u_ready_queue_push({target_c}, (UFiberRunFn){frame_type}__run);')
        bare_name = target_c.split('->')[-1]
        self.ex.pending_vars[bare_name] = func_name
        if declare:
            self._mark_declared(bare_name)

    def stmt_Assignment(self, em: Emitter, node: Assignment):
        if isinstance(node.lhs,Identifier) and node.lhs.name in self._scoped_flat_owners:
            self._emit_scoped_flat_binding(em,node.lhs.name,self.linter.infer_type(node.rhs),node.rhs)
            return
        if getattr(node,'_py_index_binding',False):
            self._emit_text_index_binding(em,node.lhs.name,node.rhs)
            return
        if isinstance(node.rhs, Block) and node.rhs.body:
            # Reuse statement lowering for the prefix so a new binding is a
            # declaration, not an assignment to an undeclared C identifier.
            # The final expression supplies the assignment's value.
            for statement in node.rhs.body[:-1]:
                self.emit_stmt(em, statement)
            tail = node.rhs.body[-1]
            if isinstance(tail, Assignment):
                self.stmt_Assignment(em, tail)
                tail = tail.lhs
            elif isinstance(tail, VarDecl):
                self.stmt_VarDecl(em, tail)
                value = Identifier(line=tail.line, col=tail.col, name=tail.name)
                self.linter.expr_types[id(value)] = tail.typ
                tail = value
            elif isinstance(tail, ExprStmt):
                tail = tail.expr
            self.stmt_Assignment(em, Assignment(line=node.line, col=node.col, lhs=node.lhs, rhs=tail))
            return
        if isinstance(node.lhs, Identifier):
            # Frame-local: total = ...  ->  frame->total = ...;
            if node.lhs.name in self.ex.current_frame_locals:
                if self._is_fork(node.rhs):
                    self._emit_fork(em, f'frame->{node.lhs.name}', node.rhs, declare=False)
                    return
                em.line(f'frame->{node.lhs.name} = {self.ex.emit(node.rhs)};')
                return
            # Bare-name field assignment inside a method: x = 5  ->  self->x = 5;
            if (node.lhs.name in self.ex.current_class_fields
                    and node.lhs.name not in self.ex.current_shadowed):
                field_type = self.linter.class_fields.get(self.ex.current_owner_class, {}).get(node.lhs.name)
                value = self.ex.emit_typed_list_init(node.rhs, field_type)
                if value is None:
                    value = self.ex.coerce_value(field_type, node.rhs, self.ex.emit(node.rhs))
                em.line(f'self->{node.lhs.name} = {value};')
                return
            if is_x_call(node.rhs):
                # Pass the linter's inferred type for the EXPRESSION (not the
                # fallback) so the result variable gets the right C type.
                # `entries = readdir(root) x []` should be UList_Files_DirEntry_*,
                # not UList_void_ptr* or UList_int32_t*.
                _x_type = self.linter.infer_type(node.rhs)
                self.emit_x_call(em, node.rhs, result_var=node.lhs.name,
                                 result_type=_x_type,
                                 declare=not self._is_declared(node.lhs.name))
                return
            if self._is_fork(node.rhs):
                self._emit_fork(em, node.lhs.name, node.rhs, declare=not self._is_declared(node.lhs.name))
                return
            lhs_c = c_var_name(node.lhs.name)
            rhs_c = self.ex.emit(node.rhs)
            if self._is_declared(node.lhs.name):
                # Q → I auto-materialization: the spec says "Assignment to
                # non-Q context also auto-materialises."
                _rhs_t = self.linter.expr_types.get(id(node.rhs)) or self.linter.infer_type(node.rhs)
                _lhs_t = self.ex.local_types.get(node.lhs.name)
                _typed_rhs = self.ex.emit_typed_list_init(node.rhs, _lhs_t) if _lhs_t else None
                if _typed_rhs is not None:
                    em.line(f'{lhs_c} = {_typed_rhs};')
                    return
                if (_rhs_t and getattr(_rhs_t, 'base', None) == 'Q'
                        and _lhs_t and getattr(_lhs_t, 'base', None) in ('I', 'R')):
                    if _lhs_t.base == 'I':
                        rhs_c = f'u_q_to_i32({rhs_c})'
                    else:
                        rhs_c = f'u_q_to_n({rhs_c})'
                else:
                    rhs_c = self.ex.coerce_value(_lhs_t, node.rhs, rhs_c)
                em.line(f'{lhs_c} = {rhs_c};')
            else:
                # first assignment to this name — infer C type from RHS
                rhs_type = self.linter.expr_types.get(id(node.rhs)) or self.linter.infer_type(node.rhs)
                # `void*` threw away whatever the RHS produced, so
                # `cur = stat(p) x none` declared a void* and every later
                # `cur.mtime` was a member access on void. __auto_type keeps
                # the real type and is valid wherever there is an initializer.
                # When the linter's type contains '?' (unknown element), use
                # __auto_type so the C compiler infers from the RHS expression,
                # which may have a more specific type from the binding.
                if rhs_type and '?' in str(getattr(rhs_type, 'base', '')):
                    c_ty = '__auto_type'
                    # Try to get a better type from the RHS AST (e.g. x-fallback
                    # whose guarded expression has a known return type).
                    from ..ast_nodes import ErrorFallback, Call
                    _rhs = node.rhs
                    if isinstance(_rhs, ErrorFallback) and isinstance(_rhs.expr, Call):
                        _call = _rhs.expr
                        if isinstance(_call.func, Member):
                            _cls = getattr(_call.func.obj, 'name', '')
                            _mth = _call.func.attr
                            _sigs = self.linter.class_methods.get((_cls, _mth), [])
                            if _sigs and _sigs[0].ret is not None:
                                if not hasattr(self, '_local_u_types'):
                                    self._local_u_types = {}
                                self._local_u_types[node.lhs.name] = _sigs[0].ret
                else:
                    c_ty = (c_type(rhs_type, known_classes=self.known_classes)
                            if rhs_type else '__auto_type')
                # If __auto_type with error fallback, prefer void* over GCC inference
                from ..ast_nodes import ErrorFallback, ErrorDispatch
                if c_ty == '__auto_type' and isinstance(node.rhs, (ErrorFallback, ErrorDispatch)):
                    # Try harder to find the type from the guarded expression
                    _rhs = node.rhs
                    _guard_expr = getattr(_rhs, 'expr', None)
                    if _guard_expr:
                        _gt = self.ex.type_of(_guard_expr)
                        if _gt:
                            _gc = c_type(_gt, known_classes=self.known_classes)
                            if _gc and _gc != 'void':
                                c_ty = _gc
                    if c_ty == '__auto_type':
                        # Only use void* if the fallback is a lambda (UCbFn issue)
                        from ..ast_nodes import Lambda
                        _has_lambda = False
                        _fb = getattr(_rhs, 'fallback', getattr(_rhs, 'handlers', None))
                        if _fb:
                            import ast as _ast_mod
                            _src = str(type(_fb))
                            _has_lambda = 'Lambda' in _src or 'Closure' in _src
                        if not _has_lambda and hasattr(_rhs, 'handlers'):
                            for _h in (_rhs.handlers if isinstance(_rhs.handlers, list) else []):
                                if hasattr(_h, 'body') and isinstance(_h.body, Lambda):
                                    _has_lambda = True; break
                        if _has_lambda:
                            c_ty = 'void*' 
                em.line(f'{c_ty} {lhs_c} = {rhs_c};')
                self._mark_declared(node.lhs.name)
            return

        # Member / index assignment — same textual form works as an l-value
        lhs_c = self.ex.emit(node.lhs)
        if isinstance(node.lhs, BinOp) and node.lhs.op == '[]':
            coll_type = self.ex.type_of(node.lhs.left)
            if coll_type is not None:
                elem = list_elem_type(coll_type.base)
                if elem is not None:
                    c_elem = list_elem_ctype(elem, self.known_classes)
                    self.ex.list_types_used.add(c_elem)
                    left_c = self.ex.emit(node.lhs.left)
                    idx_c = self.ex.emit(node.lhs.right)
                    rhs_c = self.ex.emit(node.rhs)
                    em.line(f'u_list_set_{c_safe_name(c_elem)}({left_c}, {idx_c}, {rhs_c});')
                    return
                # Map subscript write: m["k"] = v -> u_map_set, boxing a
                # scalar value into the void* slot (mirrors emit_MapLiteral).
                from .ctypes_map import map_kv_types
                if map_kv_types(coll_type.base) is not None:
                    left_c = self.ex.emit(node.lhs.left)
                    idx_c = self.ex.emit(node.lhs.right)
                    val_c = self.ex._emit_map_value(node.rhs)
                    em.line(self.ex._map_key_call('set',left_c,node.lhs.right,idx_c,val_c)+';')
                    return
        # Fallback for unresolved [] assignment: list[idx] = val
        # When the type is unknown, emit(lhs) gives u_list_get_*(list, idx)
        # which is not an lvalue. Use u_list_set_UTree_ for lists or u_map_set for
        # known classes (tree nodes).
        if isinstance(node.lhs, BinOp) and node.lhs.op == '[]':
            left_c = self.ex.emit(node.lhs.left)
            idx_c = self.ex.emit(node.lhs.right)
            rhs_c = self.ex.emit(node.rhs)
            # If the index is a string literal, this is a map/tree set, not a list set
            if (coll_type is not None and coll_type.base in self.known_classes) or \
               (isinstance(node.lhs.right, Literal) and isinstance(node.lhs.right.value, str)):
                em.line(f'u_map_set({left_c}, {idx_c}, {rhs_c});')
            else:
                em.line(f'u_list_set_UTree_({left_c}, {idx_c}, {rhs_c});')
            return
        # Member assignments have an existing declared type too. Use it for
        # empty/list literals instead of allocating a list of the default int type.
        lhs_type = self.ex.type_of(node.lhs)
        typed_rhs = self.ex.emit_typed_list_init(node.rhs, lhs_type) if isinstance(node.lhs, Member) else None
        rhs_c = typed_rhs if typed_rhs is not None else self.ex.emit(node.rhs)
        # u_tree_get(obj, "field") is not an lvalue in C.
        # Convert to u_tree_set(obj, "field", value) for assignment.
        if lhs_c.startswith('u_tree_get('):
            inner = lhs_c[len('u_tree_get('):-1]
            last_comma = inner.rfind(', ')
            if last_comma >= 0:
                _tobj = inner[:last_comma]
                _tfield = inner[last_comma+2:]
                em.line(f'u_tree_set({_tobj}, {_tfield}, (UTree*){rhs_c});')
                return
        # u_list_get_T(list, idx) is not an lvalue either.
        # Convert to u_list_set_T(list, idx, value).
        _bounds = c_list_get_bounds(lhs_c)
        if len(_bounds) == 4:
            _elem_tag = lhs_c[_bounds[0]:_bounds[1]]
            _inner = lhs_c[_bounds[2]:_bounds[3]]
            _lc = _inner.rfind(', ')
            if _lc >= 0:
                _lobj = _inner[:_lc]
                _lidx = _inner[_lc+2:]
                em.line(f'u_list_set_{_elem_tag}({_lobj}, {_lidx}, {rhs_c});')
                return
        # u_map_get(map, key) = value → u_map_set(map, key, value)
        if lhs_c.startswith('u_map_get('):
            inner = lhs_c[len('u_map_get('):-1]
            last_comma = inner.rfind(', ')
            if last_comma >= 0:
                _mobj = inner[:last_comma]
                _mkey = inner[last_comma+2:]
                em.line(f'u_map_set({_mobj}, {_mkey}, (void*){rhs_c});')
                return
        if typed_rhs is None:
            rhs_c = self.ex.coerce_value(lhs_type, node.rhs, rhs_c)
        em.line(f'{lhs_c} = {rhs_c};')

    _declared_names = None

    def _is_declared(self, name: str) -> bool:
        if self._declared_names is None:
            self._declared_names = set()
        return name in self._declared_names

    def _mark_declared(self, name: str):
        if self._declared_names is None:
            self._declared_names = set()
        self._declared_names.add(name)
        # A local variable shadows any class field of the same name.
        # Without this, `base` in a local scope would emit as `self->base`
        # if the class has a `base` field.
        if hasattr(self.ex, 'current_shadowed') and self.ex.current_shadowed is not None:
            self.ex.current_shadowed.add(name)

    def stmt_Return(self, em: Emitter, node: Return):
        if self.in_frame_function:
            value_c = self.ex.emit(node.expr) if node.expr is not None else '0'
            em.line(f'frame->result_value = {value_c};')
            em.line('frame->status = U_FIBER_DONE;')
            em.line('return U_FIBER_DONE;')
            return
        # Pop the e.on() handler BEFORE returning — otherwise the handler
        # stack leaks (the u_pop_handler after the try block is dead code
        # when a return exits the block early).
        active_handler = getattr(self, '_active_eon_handler', None)
        if active_handler:
            em.line(f'u_pop_handler(&{active_handler});')
        if node.expr is None or (isinstance(node.expr, Literal) and node.expr.typ == 'none'
                                  and getattr(self, '_return_c', None) == 'void'):
            em.line('return;')
            return
        if is_x_call(node.expr):
            tmp = self._tmp('_ret')
            result_type = self.linter.expr_types.get(id(node.expr))
            # emit_x_call performs the FULL declaration itself (it knows
            # the exact UList_T*/accumulator C type); do not pre-declare
            # here, or the two declarations of `tmp` conflict.
            self.emit_x_call(em, node.expr, result_var=tmp, result_type=result_type, declare=True)
            em.line(f'return {tmp};')
            return
        if isinstance(node.expr, ErrorThrow):
            ret = getattr(self, '_return_c', None)
            if ret == 'void':
                em.line(f'{self.ex.emit_typed_throw(node.expr, ret)};')
                em.line('return;')
            elif ret:
                em.line(f'return {self.ex.emit_typed_throw(node.expr, ret)};')
            else:
                em.line(f'return {self.ex.emit(node.expr)};')
            return
        ret_type = getattr(self, '_return_type', None)
        value = self.ex.emit_typed_list_init(node.expr, ret_type)
        if value is None:
            value = self.ex.coerce_value(ret_type, node.expr, self.ex.emit(node.expr))
        em.line(f'return {value};')

    def _emit_discarded(self, node: Node) -> str:
        # A discarded nullable scalar pop/shift has no observable box.
        # Preserve the mutation and empty-list behavior without allocating
        # a result that would immediately leak (including in inline loops).
        if isinstance(node,Call) and isinstance(node.func,Member) and node.func.attr in ('pop','shift') and not node.args and not node.named_args:
            typ=self.ex.type_of(node.func.obj)
            if typ is not None and not typ.has('+N') and typ.policy_of('+R') in (None,'Flat'):
                elem=list_elem_type(self.linter.resolve_alias(typ.base))
                if elem in ('I','I8','I16','I32','I64','U','U8','U16','U32','U64','R','R32','R64','B','L'):
                    c_elem=list_elem_ctype(elem,self.known_classes);ln=c_safe_name(c_elem)
                    self.ex.list_types_used.add(c_elem)
                    receiver=self.ex.emit(node.func.obj)
                    shift=''
                    if node.func.attr=='shift':
                        shift=f'for (int32_t _i=1; _i<ULIST_LEN(_q); _i++) u_list_setraw_{ln}(_q,_i-1,u_list_getraw_{ln}(_q,_i)); '
                    return f'({{ UList_{ln}* _q=({receiver}); if(ULIST_LEN(_q)>0) {{ {shift}ULIST_SETLEN(_q,ULIST_LEN(_q)-1); }} }})'
        return self.ex.emit(node)

    def stmt_ExprStmt(self, em: Emitter, node: ExprStmt):
        if isinstance(node.expr,Call) and isinstance(node.expr.func,Member) and node.expr.func.attr=='py_scope':
            call=node.expr
            receiver=self.ex.type_of(call.func.obj)
            if receiver.base=='PyRegexSplit':
                enter_name=None;wrapper='_u_py_regex_split_finish';context_type='UPyRegexSplit'
            elif receiver.base=='PyRegexMatch':
                enter_name=None;wrapper='_u_py_regex_match_finish';context_type='UPyRegexMatch'
            elif receiver.base=='PyRegexMatchIter':
                enter_name=None;wrapper='_u_py_regex_iter_finish';context_type='UPyRegexMatchIter'
            elif receiver.base=='PyRegexText':
                enter_name=None;wrapper='_u_py_regex_text_finish';context_type='UPyRegexText'
            elif receiver.base=='PyBinaryFile':
                enter_name=None;wrapper='_u_py_file_binary_finish';context_type='UPyBinaryFile'
            elif receiver.base=='PyBinaryData':
                enter_name=None;wrapper='free';context_type='UPyBinaryData'
            elif receiver.base=='PyTextFile':
                enter_name='_u_py_file_enter';wrapper='_u_py_file_finish';context_type='UPyTextFile'
            else:
                enter=self.linter.class_methods[(receiver.base,'py_context_enter')][0]
                leave=self.linter.class_methods[(receiver.base,'py_context_exit')][0]
                enter_name=enter.mangled_name();context_type=c_safe_name(receiver.base)
                wrapper='_u_py_context_cleanup_'+c_safe_name(receiver.base)
                if not hasattr(self,'_py_context_wrappers'):self._py_context_wrappers=set()
                if wrapper not in self._py_context_wrappers:
                    self._py_context_wrappers.add(wrapper)
                    self.mvcc_helpers_buf.line(f'static void {wrapper}(void *raw) {{ {leave.mangled_name()}(({c_safe_name(receiver.base)}*)raw); }}')
            context=self._tmp('_py_context')
            cleanup=self._tmp('_py_cleanup')
            em.line('{')
            em._depth+=1
            if receiver.base in ('PyRegexSplit','PyRegexText','PyRegexMatch','PyRegexMatchIter','PyBinaryFile','PyBinaryData'):
                em.line(f'UPyCleanup *{cleanup} __attribute__((cleanup(u_py_cleanup_leave))) = u_py_cleanup_push({wrapper}, NULL);')
            em.line(f'{context_type} *{context} = ({self.ex.emit(call.func.obj)});')
            if receiver.base in ('PyRegexSplit','PyRegexText','PyRegexMatch','PyRegexMatchIter','PyBinaryFile','PyBinaryData'):em.line(f'{cleanup}->context = {context};')
            body=call.args[0]
            previous_types=dict(self.ex.local_types)
            previous_shadowed=set(self.ex.current_shadowed)
            previous_declared=set(self._declared_names or ())
            try:
                if body.params:
                    name,typ=body.params[0]
                    ct=c_type(typ,known_classes=self.known_classes)
                    if ct in self.known_classes:ct+='*'
                    entered=f'{enter_name}({context})' if enter_name else context
                    em.line(f'{ct} {c_var_name(name)} = {entered};')
                    self.ex.local_types[name]=typ
                    self._mark_declared(name)
                else:
                    em.line(f'{enter_name}({context});')
                if receiver.base not in ('PyRegexSplit','PyRegexText','PyRegexMatch','PyRegexMatchIter','PyBinaryFile','PyBinaryData'):
                    em.line(f'UPyCleanup *{cleanup} __attribute__((cleanup(u_py_cleanup_leave))) = u_py_cleanup_push({wrapper}, {context});')
                self.emit_block(em,expression_statements(body.body))
            finally:
                self.ex.local_types=previous_types
                self.ex.current_shadowed=previous_shadowed
                self._declared_names=previous_declared
            em._depth-=1
            em.line('}')
            return
        if isinstance(node.expr, Guard):
            self.emit_guard_stmt(em, node.expr)
            return
        if is_x_call(node.expr):
            self.emit_x_call(em, node.expr, result_var=None, result_type=None)
            return
        em.line(f'{self._emit_discarded(node.expr)};')

    def stmt_Wield(self, em: Emitter, node: Wield):
        # w value — generator yield (inside frame function)
        # For event emission, use w(context).emit(value) instead.
        if self.in_frame_function:
            value_c = self.ex.emit(node.expr)
            em.line(f'frame->result_value = {value_c};')
            em.line(f'frame->resume_point = {self.frame_next_state};')
            em.line('frame->status = U_FIBER_SUSPENDED;')
            em.line('return U_FIBER_SUSPENDED;')
            return
        em.line(f'/* TODO: w (yield) not implemented outside a-f/+W frame functions */')

    # ── e.on() → typed error handlers ──────────────────────────────────
    _eon_counter: int = 0

    def stmt_ErrorHandler(self, em: Emitter, node: Node):
        """e.on() — handled by emit_block's try/catch restructuring.

        This method should never fire directly; emit_block detects
        ErrorHandler nodes and restructures the block into U_TRY/U_CATCH.
        If reached (e.g. nested in a conditional), emit a no-op comment.
        """
        em.line('/* e.on() — handler already installed by enclosing try/catch */')

    def stmt_AsyncYield(self, em: Emitter, node: Node):
        """a; / a 5 — cooperative yield, no value. Same suspend/resume
        shape as Wield, but result_value is left untouched (there's
        nothing to report at this specific suspend point — only the
        function's eventual Return sets a real result)."""
        if self.in_frame_function:
            em.line(f'frame->resume_point = {self.frame_next_state};')
            em.line('frame->status = U_FIBER_SUSPENDED;')
            em.line('return U_FIBER_SUSPENDED;')
            return
        em.line('/* TODO: a; outside an a-f frame function */')

    def stmt_ErrorThrow(self, em: Emitter, node: ErrorThrow):
        em.line(f'{self.ex.emit(node)};')

    def stmt_TransactionBlock(self, em: Emitter, node: Node):
        """<< ( ... ) transaction block — multi-object optimistic MVCC.
        Emits a setjmp/longjmp retry loop: all statements execute,
        all << patches are buffered (for MVCC objects) or executed
        sequentially (for +G +M scalars, which use CAS individually).
        At the end, u_txn_commit validates all versions and either
        commits or longjmps back to retry.
        The linter has already verified only -C -D calls appear inside."""
        txn_var = f'_txn_{id(node) & 0xFFFF}'
        em.line(f'/* << ( ... ) transaction block — optimistic MVCC */')
        em.line('{')
        em.indent += 1
        em.line(f'UTxnCtx {txn_var};')
        em.line(f'u_txn_begin(&{txn_var});')
        em.line(f'if (setjmp({txn_var}.retry_point) != 0) {{')
        em.indent += 1
        em.line(f'/* retry — re-execute the block with fresh snapshots */')
        em.indent -= 1
        em.line('}')
        # Push transaction context so Patch codegen can detect it
        prev_txn = getattr(self, '_active_txn', None)
        self._active_txn = txn_var
        for stmt in (node.body or []):
            self.emit_stmt(em, stmt)
        self._active_txn = prev_txn
        em.line(f'u_txn_commit(&{txn_var});')
        em.indent -= 1
        em.line('}')

    def stmt_Patch(self, em: Emitter, node: Patch):
        """
        obj << { field: val, ... }  ->  a per-call-site build function
        plus one u_mvcc_cas_retry call. See runtime/u_runtime.h for the
        CAS-retry loop itself.

        For class-name targets (Counter << { count: val }), the target
        is +G +M static fields.  For scalars, this emits a direct atomic
        store to the C global.  For objects, it uses the full MVCC path.

        Correctness-critical detail: each patched field's VALUE
        EXPRESSION is emitted fresh INSIDE the build function (which
        u_mvcc_cas_retry re-invokes on every CAS-retry attempt), with any
        reference to the target object's own fields substituted to read
        `_old` (the in-flight version for THIS attempt) rather than
        re-dispatching through the live atomic head. This is what makes
        a read-modify-write patch like `cnt << { value: cnt.value + 1 }`
        correct under contention: on retry, `cnt.value` re-reads against
        the version that just won the race, not a value computed once
        before the loop started (which would silently lose updates).
        Only variables genuinely free of the target (params, outer
        locals — which cannot change across the retry loop's lifetime)
        are captured once into the context struct.
        """
        target_type = self.ex.type_of(node.target)
        cname = target_type.base

        # ── Class-name target: +G +M static field patch ──────────────
        # Counter << { count: Counter.count + 1 }
        # For scalar +G +M fields, emit a direct assignment to the C
        # global variable (Log_calls = ...).  This will become a CAS
        # when we add the concurrency runtime; for now, a plain store
        # is correct for single-threaded execution.
        if cname.startswith('class:'):
            cls_base = cname[6:]
            if hasattr(node.fields, 'pairs'):
                for k, v in node.fields.pairs:
                    if isinstance(k, Ident):
                        val_c = self.ex.emit(v)
                        em.line(f'{cls_base}_{k.name} = {val_c};')
            return

        target_c = self.ex.emit(node.target)
        fields = self.linter.class_fields.get(cname, {})
        order = self.linter.class_field_order.get(cname, list(fields.keys()))
        known = set(self.linter.class_table.keys())

        patched = {}
        for k, v in node.fields.pairs:
            if isinstance(k, Ident):
                patched[k.name] = v

        target_name = node.target.name if isinstance(node.target, Ident) else None
        is_self_patch = (target_name == 't')

        captured = {}   # name -> ModType, for free variables referenced by any patched field
        for vexpr in patched.values():
            self._collect_captured_vars(vexpr, target_name, is_self_patch, captured)

        self._patch_counter += 1
        n = self._patch_counter
        ctx_type = f'{cname}_PatchCtx_{n}'
        build_fn = f'{cname}_patch_build_{n}'

        # ── context struct (captured free variables only) ──────────────────
        with self.mvcc_helpers_buf.block(f'typedef struct'):
            for vname, vtype in captured.items():
                self.mvcc_helpers_buf.line(f'{c_type(vtype, known_classes=known)} {vname};')
            if not captured:
                self.mvcc_helpers_buf.line('char _unused;  /* no captured variables */')
        self.mvcc_helpers_buf.line(f'{ctx_type};')
        self.mvcc_helpers_buf.blank()

        # ── build function — re-invoked on every CAS-retry attempt ────────
        prev_subst = self.ex.patch_subst_target
        self.ex.patch_subst_target = target_name or ''
        with self.mvcc_helpers_buf.block(f'static void* {build_fn}(void* _old_raw, void* _ctx_raw)'):
            self.mvcc_helpers_buf.line(f'{cname}_Version* _old = ({cname}_Version*)_old_raw; (void)_old;')
            self.mvcc_helpers_buf.line(f'{ctx_type}* _ctx = ({ctx_type}*)_ctx_raw; (void)_ctx;')
            self.mvcc_helpers_buf.line(f'{cname}_Version* _nv = ({cname}_Version*)u_alloc_heap(sizeof({cname}_Version));')
            for fname in order:
                if fname in patched:
                    # emit the field expression FRESH here, with target
                    # self-references resolved against `_old` and any
                    # captured free variables read from `_ctx`
                    value_c = self._emit_with_capture_redirect(patched[fname], captured)
                    self.mvcc_helpers_buf.line(f'_nv->{fname} = {value_c};')
                else:
                    self.mvcc_helpers_buf.line(f'_nv->{fname} = _old->{fname};')
            self.mvcc_helpers_buf.line('return _nv;')
        self.ex.patch_subst_target = prev_subst
        self.mvcc_helpers_buf.blank()

        # ── call site: snapshot captured free variables once, then retry-loop ──
        ctx_var = self._tmp('_ctx')
        em.line(f'{ctx_type} {ctx_var};')
        for vname in captured:
            em.line(f'{ctx_var}.{vname} = {vname};')
        em.line(f'u_mvcc_cas_retry_v2(&{target_c}->head, {build_fn}, &{ctx_var});')

    def _collect_captured_vars(self, node: Node, target_name: str, is_self_patch: bool, out: list):
        """Walk a patch field's value expression, collecting free
        variable names (with their linter-inferred types) that are NOT
        resolved by the patch-rebuild substitution — i.e. names that must
        be captured into the context struct because the build function
        can't re-derive them from `_old`."""
        if node is None:
            return
        if isinstance(node, Identifier):
            if is_self_patch and node.name in self.ex.current_class_fields \
                    and node.name not in self.ex.current_shadowed:
                return   # resolved via _old->name, not captured
            if node.name == target_name:
                return
            t = self.linter.expr_types.get(id(node)) or self.linter.infer_type(node)
            out[node.name] = t if t is not None else ModType(base='?')
            return
        if isinstance(node, Member):
            if isinstance(node.obj, Identifier) and node.obj.name == target_name:
                return   # resolved via _old->attr, not captured; don't descend into obj
            self._collect_captured_vars(node.obj, target_name, is_self_patch, out)
            return
        if isinstance(node, Node):
            for v in vars(node).values():
                if isinstance(v, Node):
                    self._collect_captured_vars(v, target_name, is_self_patch, out)
                elif isinstance(v, list):
                    for item in v:
                        if isinstance(item, Node):
                            self._collect_captured_vars(item, target_name, is_self_patch, out)

    def _emit_with_capture_redirect(self, node: Node, captured: dict) -> str:
        """Emit a patch field's value expression, redirecting references
        to captured free variables through `_ctx->name` instead of the
        bare variable name (which is out of scope inside build())."""
        if isinstance(node, Identifier) and node.name in captured:
            return f'_ctx->{node.name}'
        if isinstance(node, Member) and isinstance(node.obj, Identifier) and node.obj.name in captured:
            return f'_ctx->{node.obj.name}.{node.attr}'
        # For compound expressions we do a light textual substitution: emit
        # normally (patch_subst_target already handles target-field refs),
        # then any bare captured-var token is routed through emit_Identifier
        # naturally IF we temporarily rename it — simplest correct approach
        # for this prototype: emit via a small recursive rewrite for the
        # common BinOp/Ternary/Call cases; fall back to direct emission
        # (correct whenever the expression is just the target field itself
        # or a captured variable, the overwhelming majority of patches).
        if isinstance(node, BinOp):
            from .exprs import ExprCodegen
            left = self._emit_with_capture_redirect(node.left, captured)
            right = self._emit_with_capture_redirect(node.right, captured) if node.right is not None else None
            if node.op.startswith('unary'):
                return f'{node.op[len("unary"):]}({left})'
            return f'({left} {node.op} {right})'
        return self.ex.emit(node)

    # ── guard-as-statement: (x = foo()) != none & ( ... ) ────────────────
    def emit_guard_stmt(self, em: Emitter, guard: Guard):
        narrowing = self.linter.extract_narrowing(guard.left)
        if narrowing is not None and isinstance(guard.left, BinOp):
            name, base_type = narrowing
            assign_node = guard.left.left if isinstance(guard.left.left, type(guard.left.left)) else None
            # guard.left is BinOp(!=, Assignment_or_Identifier, none-literal)
            lhs_of_ne = guard.left.left
            from ..ast_nodes import Assignment as AssignNode
            if isinstance(lhs_of_ne, AssignNode):
                c_ty = c_type(base_type, known_classes=self.known_classes)
                rhs_c = self.ex.emit(lhs_of_ne.rhs)
                em.line(f'{c_ty} {name} = {rhs_c};')
                self._mark_declared(name)
                with em.block(f'if ({name} != NULL)'):
                    self.emit_narrowed_block(em, guard.right)
                return
        # Fallback: generic truthy-guard, no narrowing declaration needed
        cond_c = self.ex.emit(guard.left)
        with em.block(f'if ({cond_c})'):
            self.emit_narrowed_block(em, guard.right)

    def emit_narrowed_block(self, em: Emitter, right: Node):
        previous_rc=set(self.ex.rc_locals) if hasattr(self.ex,'rc_locals') else None
        previous_declared=set(self._declared_names)
        try:
            self._emit_narrowed_block_body(em,right)
            if previous_rc is not None:
                # These declarations live in the guard's C block. Releasing
                # them later at function scope names variables out of scope.
                for name in sorted(self.ex.rc_locals-previous_rc):em.line(f'u_release({name});')
        finally:
            if previous_rc is not None:self.ex.rc_locals=previous_rc
            self._declared_names=previous_declared

    def _emit_narrowed_block_body(self, em: Emitter, right: Node):
        if isinstance(right, Block):
            right = right.body
        if isinstance(right, list):
            self.emit_block(em, right)
        elif isinstance(right, Node):
            self.emit_stmt(em, right if right.kind in (
                'VarDecl', 'Assignment', 'Return', 'ExprStmt', 'Wield', 'ErrorThrow'
            ) else ExprStmt(line=right.line, col=right.col, expr=right))

    # ── .on() loop expansion ──────────────────────────────────────────────
    def emit_lambda_body_stmts(self, body: list, em: Emitter, result_var: str=None):
        """
        Emit a lambda body (used by .on()'s various arities) as C
        statements into `em`. If `body` is a list, every statement
        except the last is for side effects only; the last is the
        body's value (assigned to result_var if given).

        Lives on FuncCodegen, not ExprCodegen, specifically because a
        lambda body statement CAN be a bare Assignment — parse_body_expr
        only ever calls parse_expr() (never parse_stmt()), so the only
        statement-shaped node that can appear here is Assignment
        (produced directly by the expression parser's own `IDENT '='`
        detection) — every other lambda-body item is a plain expression.
        Assignment needs the real statement dispatcher (self.stmt_Assignment,
        which correctly handles frame-locals, class-fields, forks, x_calls)
        — routing it through plain expression emission has no handler for
        it at all and silently produces `/* TODO: codegen for Assignment
        not implemented */`. Found by testing a .on() lambda that
        accumulates into a closed-over variable — `total = total + val`
        — an extremely common, idiomatic pattern that had never been
        exercised by any prior test (every earlier .on() test used a
        lambda whose body was a pure expression, never an assignment).
        """
        if isinstance(body, Block):
            body = body.body
        stmts = body if isinstance(body, list) else [body]
        for i, s in enumerate(stmts):
            is_last = (i == len(stmts) - 1)
            if isinstance(s,Call) and isinstance(s.func,Member) and s.func.attr=='py_scope':
                if is_last and result_var is not None:
                    raise ValueError('native context scope has no expression result')
                self.emit_stmt(em,s)
                continue
            # emit_guard_stmt already emits a guard correctly as an `if`;
            # lambda bodies simply never routed to it.
            if isinstance(s, Guard) and not (is_last and result_var is not None):
                self.emit_guard_stmt(em, s)
                continue
            if isinstance(s, Assignment):
                if is_last and result_var is not None:
                    # An assignment as the FINAL statement, with a
                    # result expected: perform the assignment, then
                    # separately make its (already-known) value
                    # available as the block's result.
                    self.stmt_Assignment(em, s)
                    em.line(f'{result_var} = {self.ex.emit(s.lhs)};')
                else:
                    self.stmt_Assignment(em, s)
            elif isinstance(s, VarDecl):
                # VarDecl in lambda body: emit as a proper C statement so the
                # variable is visible to subsequent statements. Without this,
                # the expression emitter wraps it in ({ __auto_type x = ...; x; })
                # which scopes x to the compound expression and subsequent code
                # referencing x gets "undeclared".
                self.stmt_VarDecl(em, s)
                if is_last and result_var is not None:
                    em.line(f'{result_var} = {s.name};')
            elif is_x_call(s):
                # Nested .on() inside a lambda body — e.g.
                #   matrix.on(row => (row.on(val => (...)); none))
                # Must dispatch through emit_x_call for proper for-loop
                # emission rather than falling through to expression emit
                # which produces broken GCC statement expressions.
                _inner_rv = result_var if is_last else None
                self.emit_x_call(em, s, result_var=_inner_rv,
                                 result_type=None)
            elif is_last and result_var is not None:
                em.line(f'{result_var} = {self.ex.emit(s)};')
            else:
                em.line(f'{self._emit_discarded(s)};')

    def emit_x_call(self, em: Emitter, call: Call, result_var: str, result_type: str, declare: bool=False):
        if isinstance(call.func.obj, Range):
            self.emit_x_call_range(em, call, result_var, result_type, declare)
            return

        # e(obj).on(EventType, handler) → uemitter_on(emitter, type_id, fn, ctx)
        # e(obj).off(handler_id)        → uemitter_off(emitter, handler_id)
        # e(obj).off(EventType)         → uemitter_off_type(emitter, type_id)
        # When the receiver is a WieldAccess on a class with event types,
        # emit an event handler registration/removal instead of list iteration.
        if isinstance(call.func.obj, WieldAccess):
            ctx_type = self.ex.type_of(call.func.obj.context)
            if ctx_type and ctx_type.base in self.linter.class_event_types:
                emitter_c = self.ex.emit(call.func.obj)
                method = getattr(call.func, 'attr', 'on')

                if method == 'on':
                    # e(obj).on(EventType, handler_fn)
                    # First arg is the event type (Identifier), second is the handler (Lambda)
                    if call.args and isinstance(call.args[0], Identifier):
                        etype = call.args[0].name
                        type_id = f'uevent_type_register("{etype}")'
                        if len(call.args) >= 2 and isinstance(call.args[1], Lambda):
                            lam = call.args[1]
                            # Emit handler as a static callback function
                            handler_name = f'_ueh_{self._tmp_counter}'
                            self._tmp_counter += 1
                            # For now, emit inline: the handler is a no-op placeholder
                            # that calls the lambda body. Full closure capture is future work.
                            em.line(f'uemitter_on({emitter_c}, {type_id}, NULL, NULL);')
                            em.line(f'/* TODO: wire handler callback for {etype} */')
                        else:
                            em.line(f'uemitter_on({emitter_c}, {type_id}, NULL, NULL);')
                    else:
                        em.line(f'/* e(obj).on() — untyped event handler registration */')

                elif method == 'off':
                    # e(obj).off(EventType)  → uemitter_off_type(emitter, type_id)
                    # e(obj).off(handler_id) → uemitter_off(emitter, handler_id)
                    if call.args and isinstance(call.args[0], Identifier):
                        etype = call.args[0].name
                        type_id = f'uevent_type_register("{etype}")'
                        em.line(f'uemitter_off_type({emitter_c}, {type_id});')
                    elif call.args:
                        handler_id_c = self.ex.emit(call.args[0])
                        em.line(f'uemitter_off({emitter_c}, {handler_id_c});')
                    else:
                        em.line(f'/* e(obj).off() — no argument, nothing to remove */')

                return

        # A generator receiver -- `nums().on(vv => ...)` for `f nums() -> [I] +W`.
        #
        # The frame state machine (nums_Frame__new / nums_Frame__run) was real
        # and complete, but NOTHING connected a call site to it: `nums()` was
        # emitted as an ordinary call to `u_nums()`, a function never defined,
        # so any program consuming a generator failed to LINK ("undefined
        # reference to u_nums"). Both halves existed and had never been
        # introduced to each other. This is that introduction.
        _frames = getattr(self.linter, 'frame_functions', {})
        _chain = self._generator_chain(call.func.obj, _frames)
        if _chain is not None:
            _srcspec, _ops = _chain
            self.emit_x_call_generator(em, call, _srcspec, _ops)
            return

        obj_c = self.ex.emit(call.func.obj)
        obj_type = self.ex.type_of(call.func.obj)
        # Resolve member access types from class fields.
        # `state.routes` where state: ServerState and routes: {S: Route}
        from ..ast_nodes import Member as _Member
        if obj_type is None and isinstance(call.func.obj, _Member):
            _mem = call.func.obj
            _parent_t = self.ex.type_of(_mem.obj)
            if _parent_t and hasattr(_parent_t, 'base'):
                _fields = self.linter.class_fields.get(_parent_t.base, {})
                _ft = _fields.get(_mem.attr)
                if _ft is not None:
                    obj_type = _ft
        # Also try resolving from _local_u_types for x-fallback assigned variables
        if not hasattr(self, '_local_u_types'):
            self._local_u_types = {}
        if obj_type is None and isinstance(call.func.obj, Identifier):
            _recovered = self._local_u_types.get(call.func.obj.name)
            if _recovered is not None:
                obj_type = _recovered
        # When the linter typed the variable as [?] or None, try to recover
        # from our own tracked assignments. The x-fallback fix now emits
        # __auto_type, so the C type is correct, but the codegen's .on()
        # dispatcher needs the U type. Track it via _local_u_types.
        if not hasattr(self, '_local_u_types'):
            self._local_u_types = {}
        if (obj_type is None or (obj_type is not None and '?' in str(getattr(obj_type, 'base', '')))
                ) and hasattr(call.func.obj, 'name'):
            _vn = call.func.obj.name
            _recovered = self._local_u_types.get(_vn)
            if _recovered is not None:
                obj_type = _recovered
        # A map receiver has no list layout at all: this emitter would go on to
        # read obj->length and call u_list_getraw_T(UMap*), reinterpreting the
        # UMap as a UList. That does not even compile -- map .on() had no
        # implementation, it was silently borrowing the list one.
        if obj_type is not None and map_kv_types(obj_type.base) is not None:
            self.emit_x_call_map(em, call, obj_c, obj_type, result_var,
                                 result_type, declare)
            return
        # Element reads use the receiver's layout. A map may change its result
        # type, so using the output element here reads the wrong C list type.
        # Keep the result-type fallback for an unresolved source (e.g. an
        # x-fallback whose C function returns void*).
        _rt_elem = list_elem_type(result_type.base) if result_type else None
        _ot_elem = list_elem_type(obj_type.base) if obj_type else None
        elem_base = _ot_elem if _ot_elem and '?' not in _ot_elem else (_rt_elem or _ot_elem)
        if elem_base:
            elem_type = ModType.parse(elem_base)
        else:
            # Infer from the C expression when the linter can't type the receiver.
            _bounds = c_list_type_tag_bounds(obj_c)
            if len(_bounds) == 2:
                _raw = obj_c[_bounds[0]:_bounds[1]]
                # Check if this is a known class pointer type
                if _raw in self.known_classes or _raw.replace('_', '.') in self.known_classes:
                    elem_type = ModType(_raw + '*', [])
                else:
                    elem_type = ModType(_raw + '*', [])
            else:
                elem_type = ModType('void*', [])
        c_elem = c_type(elem_type, known_classes=self.known_classes)
        self.ex.list_types_used.add(c_elem)
        # Evaluate a computed list receiver once before iteration. Repeating
        # it in both the loop condition and element access repeats effects
        # and allocations (e.g. Python-transpiled split(...).on(...)). Keep
        # simple identifier receivers unchanged for now.
        if not isinstance(call.func.obj, Identifier):
            # Hoist computed receivers to avoid re-evaluation and to ensure
            # the receiver is declared before _u_len() uses it.
            receiver = self._tmp('_iterable')
            if _ot_elem is not None:
                em.line(f'__auto_type {receiver} = {obj_c};')
                obj_c = receiver

        # +V: SIMD vectorization hint before loop
        has_v = False
        if obj_type:
            has_v = obj_type.has('+V') or ('+V' in obj_type.base)
        if has_v:
            em.line('#pragma GCC ivdep  /* +V: vectorize */')
        # +W: streaming/chunked processing stub
        has_w = False
        if obj_type:
            has_w = obj_type.has('+W') or ('+W' in obj_type.base)
        if has_w:
            em.line('/* +W: lazy/streaming — chunk-at-a-time */')

        # Backpressure defaults based on +V and +R(GPU)
        max_in_flight = 1
        if has_v and obj_type and '+R(GPU)' in str(obj_type):
            max_in_flight = 1024
        elif has_v:
            max_in_flight = 16

        # Argument parsing: .on(handler) or .on([handlers], max_in_flight)
        # First arg: single Lambda or list Literal of Lambdas
        # Second arg (optional): integer for max_in_flight
        first_arg = call.args[0] if call.args else None
        mif_override = None
        if len(call.args) >= 2:
            last = call.args[-1]
            if hasattr(last, 'value') and isinstance(last.value, int):
                mif_override = last.value
        if mif_override is not None:
            max_in_flight = mif_override
        if max_in_flight > 1:
            em.line(f'/* backpressure: max_in_flight = {max_in_flight} */')

        # Multi-handler policy: .on([h1, h2, h3]) — list of lambdas
        if (isinstance(first_arg, Literal) and first_arg.typ == 'list'
                and isinstance(first_arg.value, list)
                and all(isinstance(v, Lambda) for v in first_arg.value)):
            self._emit_multi_handler(em, obj_c, c_elem, first_arg.value,
                                      result_var, result_type, declare)
            return

        lam = first_arg
        if not isinstance(lam, Lambda):
            # Parse error left a non-lambda (e.g. a Literal from failed [a,b]=> parse).
            # Skip codegen for this call.
            em.line(f'/* SKIP: .on() argument is not a lambda (parse error) */')
            return
        arity = len(lam.params)
        idx = self._tmp('_i')
        # A +V handler (`grid.on(f+V (px) => …)`, u_language.html) asks for a
        # lane/warp kernel. Full SIMD-intrinsic lowering is out of scope, but a
        # real, portable step is available: emit `#pragma GCC ivdep` before the
        # element loop so gcc/clang vectorize it (ivdep asserts no loop-carried
        # dependency across iterations, which is exactly the +V contract — a pure,
        # lane-representable handler). This makes an inline +V handler produce
        # vectorizable output instead of being erased. Correctness is unaffected:
        # the pragma is an optimization directive, and the loop body is unchanged.
        _vec_handler = '+V' in (getattr(lam, 'mods', None) or [])
        # Check if the lambda body is pure enough for SIMD. A body is
        # "SIMD-safe" when it doesn't mutate shared state: no .push(),
        # no assignment to variables outside the lambda, no I/O calls.
        # The +V modifier is the explicit form; this heuristic catches
        # the common case where the user didn't mark it +V but the body
        # is obviously pure (e.g. `sum = sum + x[i]` — a reduction).
        _lam_mods = getattr(lam, 'mods', None) or []
        _is_pure_body = ('-E' in _lam_mods or _vec_handler
                         or (hasattr(lam, 'decl') and
                             '-E' in (getattr(lam.decl, 'mods', None) or [])))
        def _emit_vec_pragma():
            if _vec_handler:
                em.line('#pragma GCC ivdep')
            if has_v or _vec_handler:
                # OpenMP SIMD: a portable vectorization directive honored
                # by both gcc (-fopenmp-simd) and clang. Lighter than ivdep
                # because it also communicates reduction patterns.
                em.line('#pragma omp simd')

        def _emit_destructure(em: 'Emitter', param_node: Node, parent_var: str, c_elem: str):
            """Emit destructuring assignments for a ListDestructure lambda param."""
            from ..ast_nodes import ListDestructure
            if isinstance(param_node, ListDestructure) and param_node.names:
                for i, dname in enumerate(param_node.names):
                    if dname == '_' or dname == '__':
                        continue
                    # Statically typed nested ULists use their real element
                    # getter. A void* getter changes integer/string payloads.
                    inner = list_elem_type(elem_type.base) if elem_type is not None else None
                    if inner is not None and c_elem.startswith('UList_'):
                        item_c = list_elem_ctype(inner, self.known_classes)
                        self.ex.list_types_used.add(item_c)
                        em.line(f'{item_c} {c_var_name(dname)} = u_list_get_{c_safe_name(item_c)}({parent_var}, {i+1});')
                    else:
                        em.line(f'void* {dname} = u_list_get_void_ptr({parent_var}, {i+1});')

        if arity <= 1:
            param = _lpn(lam.params[0]) if arity == 1 else self._tmp('_unused')
            # Track the lambda parameter's U type so nested .on() calls
            # can resolve it via _local_u_types (e.g. matrix.on(row => row.on(...))).
            if arity == 1 and elem_type is not None:
                if not hasattr(self, '_local_u_types'):
                    self._local_u_types = {}
                self._local_u_types[param] = elem_type
            param = c_var_name(param)
            if result_var is not None:
                # map: build a new list of results
                res_type = result_type
                if res_type is None:
                    res_elem = 'double'
                else:
                    inner = list_elem_type(res_type.base)
                    res_elem = list_elem_ctype(inner, self.known_classes) if inner else c_elem
                self.ex.list_types_used.add(res_elem)
                if declare or not self._is_declared(result_var):
                    em.line(f'UList_{c_safe_name(res_elem)}* {result_var} = '
                            f'u_list_new_{c_safe_name(res_elem)}(_u_len({obj_c}));')
                    self._mark_declared(result_var)
                _emit_vec_pragma()
                with em.block(f'for (int32_t {idx} = 0; {idx} < _u_len({obj_c}); {idx}++)'):
                    em.line(f'{c_elem} {param} = u_list_getraw_{c_safe_name(c_elem)}({obj_c}, {idx});')
                    if arity == 1:
                        _emit_destructure(em, lam.params[0], param, c_elem)
                    val_tmp = self._tmp('_v')
                    if isinstance(lam.body, Block):
                        em.line(f'{res_elem} {val_tmp};')
                        self.emit_lambda_body_stmts(lam.body, em, result_var=val_tmp)
                    else:
                        em.line(f'{res_elem} {val_tmp} = {self.ex.emit(lam.body)};')
                    em.line(f'u_list_push_{c_safe_name(res_elem)}({result_var}, {val_tmp});')
            else:
                # forEach: side effects only, no result captured.
                # ── Optimization: hoist list length out of loop condition ──
                # Evaluating _u_len() every iteration is redundant when the
                # list isn't modified inside the loop. Hoisting it into a
                # local variable lets the compiler treat the trip count as
                # invariant, which is a prerequisite for auto-vectorization.
                _cn_elem = c_safe_name(c_elem)
                _emit_vec_pragma()
                _len_var = self._tmp('_len')
                em.line(f'int32_t {_len_var} = _u_len({obj_c});')
                with em.block(f'for (int32_t {idx} = 0; {idx} < {_len_var}; {idx}++)'):
                    # Always declare the loop variable with its type, even if
                    # a variable of the same name exists in an outer scope —
                    # C block scoping allows redeclaration inside the for body.
                    em.line(f'{c_elem} {param} = u_list_getraw_{_cn_elem}({obj_c}, {idx});')
                    self._mark_declared(param)
                    if arity == 1:
                        _emit_destructure(em, lam.params[0], param, c_elem)
                    # Three-signal: if handler body ends with a signal expr,
                    # emit break/continue instead of just the expression
                    body = expression_statements(lam.body)
                    if len(body) > 1:
                        self.emit_lambda_body_stmts(body[:-1], em, result_var=None)
                    last = body[-1] if body else None
                    if last and self._is_signal_expr(last):
                        self._emit_exit_signal(last, em)
                    elif last:
                        self.emit_lambda_body_stmts([last], em, result_var=None)

        elif arity == 2 and len(call.args) >= 2:
            # accumulate: (acc, val) => body, init
            acc_name, val_name = [c_var_name(_lpn(p)) for p in lam.params]
            init_c = self.ex.emit(call.args[1])
            acc_type = result_type
            c_acc = c_type(acc_type, known_classes=self.known_classes) if acc_type else c_elem
            if declare or not self._is_declared(result_var):
                em.line(f'{c_acc} {result_var} = {init_c};')
                self._mark_declared(result_var)
            else:
                em.line(f'{result_var} = {init_c};')
            with em.block(f'for (int32_t {idx} = 0; {idx} < _u_len({obj_c}); {idx}++)'):
                em.line(f'{c_elem} {val_name} = u_list_getraw_{c_safe_name(c_elem)}({obj_c}, {idx});')
                em.line(f'{c_acc} {acc_name} = {result_var};')
                if isinstance(lam.body, Block):
                    self.emit_lambda_body_stmts(lam.body, em, result_var=result_var)
                else:
                    em.line(f'{result_var} = {self.ex.emit(lam.body)};')

        else:
            # enumerate: (idx, val) => body, no init — side effects only
            idx_name, val_name = [c_var_name(_lpn(p)) for p in lam.params]
            with em.block(f'for (int32_t {idx} = 0; {idx} < _u_len({obj_c}); {idx}++)'):
                em.line(f'int32_t {idx_name} = {idx} + 1;  /* U indices are 1-based */')
                em.line(f'{c_elem} {val_name} = u_list_getraw_{c_safe_name(c_elem)}({obj_c}, {idx});')
                self.emit_lambda_body_stmts(lam.body, em, result_var=None)

    # Rx operators that FUSE into the drive loop rather than allocating an
    # operator frame each. The whole chain is statically known at the .on(),
    # so `nums().take(2).filter(p).on(h)` becomes ONE loop over ONE frame --
    # no intermediate streams, no per-element indirection. This is the thing
    # a runtime Rx library cannot do and a compiler can.
    _RX_FUSABLE = ('take', 'drop', 'skip', 'filter', 'map', 'distinct', 'scan',
                   'window', 'buffer', 'throttle', 'until')

    def _generator_chain(self, node: Node, frames: list) -> 'tuple | None':
        """Walk a receiver back to its SOURCE, collecting fusable ops.

        Returns (source, [(op, call), ...] outermost-last) or None, where
        source is ('one', gname) or ('merge', gname_a, gname_b).

        .merge is the one op that is not a guard: it does not filter or
        transform what the loop pulls, it changes WHAT the loop pulls from.
        So it belongs to the source, not to the op list -- everything in the
        op list runs per-element on whatever the source produced.
        """
        ops = []
        cur = node
        while True:
            if (isinstance(cur, Call) and isinstance(cur.func, Ident)
                    and cur.func.name in frames and not cur.args):
                ops.reverse()
                return ('one', cur.func.name), ops
            if (isinstance(cur, Call) and isinstance(cur.func, Member)
                    and cur.func.attr == 'merge' and cur.args):
                a = cur.func.obj
                b = cur.args[0]
                if (isinstance(a, Call) and isinstance(a.func, Ident)
                        and a.func.name in frames and not a.args
                        and isinstance(b, Call) and isinstance(b.func, Ident)
                        and b.func.name in frames and not b.args):
                    ops.reverse()
                    return ('merge', a.func.name, b.func.name), ops
                return None
            if (isinstance(cur, Call) and isinstance(cur.func, Member)
                    and cur.func.attr in self._RX_FUSABLE):
                ops.append((cur.func.attr, cur))
                cur = cur.func.obj
                continue
            return None

    def emit_x_call_generator(self, em: Emitter, call: Call, srcspec: object, ops: list=None):
        """Drive a generator to exhaustion, fusing any Rx operators into the loop.

        A generator frame is (frame, run_fn, result_value): run_fn advances the
        state machine and returns SUSPENDED with a fresh result_value, or DONE.
        DONE is only reachable because emit_fiber_function emits the terminal
        transition -- before turn 111 this loop would have spun forever.

        Operators are FUSED rather than allocated: each becomes a guard or a
        rebind inside the single loop, in source order. So
        `nums().take(2).filter(p).on(h)` allocates exactly one frame and walks
        the source once, with no intermediate stream objects.
        """
        ops = ops or []
        kind = srcspec[0]
        gname = srcspec[1]          # the (first) source; drives element type
        gname_b = srcspec[2] if kind == 'merge' else None
        lam = call.args[0] if call.args else None
        if lam is None or not hasattr(lam, 'params') or not lam.params:
            em.line('/* generator .on(): handler not a lambda */')
            return
        p = _lpn(lam.params[0])
        pname = p if isinstance(p, str) else p[0]
        sig = self.linter.functions[gname][0]
        elem = list_elem_type(sig.ret.base) if sig.ret else None
        c_elem = (list_elem_ctype(elem, self.known_classes)
                  if elem else 'int32_t')

        f = self._tmp('_g')
        # Per-op state must live OUTSIDE the loop -- a counter declared inside
        # would reset every element and .take(n) would never stop.
        pre = []
        for i, (op, ocall) in enumerate(ops):
            if op in ('take', 'drop', 'skip'):
                pre.append(f'int32_t {f}_n{i} = 0;')
            elif op == 'distinct':
                pre.append(f'{c_elem} {f}_p{i}; bool {f}_h{i} = false;')
            elif op == 'until':
                # The signal is its own generator with its own frame, created
                # once and pulled once per element.
                sa = ocall.args[0] if ocall.args else None
                if (isinstance(sa, Call) and isinstance(sa.func, Ident)
                        and sa.func.name in getattr(self.linter, 'frame_functions', {})):
                    pre.append(f'{sa.func.name}_Frame* {f}_s{i} = {sa.func.name}_Frame__new();')
            elif op == 'throttle':
                # Last emission time survives across iterations. -1 (never)
                # rather than u_now_ms() so the FIRST element always passes:
                # "at most one per period" is a cap, not an initial delay.
                pre.append(f'int64_t {f}_t{i} = -1;')
            elif op in ('window', 'buffer'):
                # The partial chunk survives across iterations, so it is
                # allocated once here, not per element. Declared with the
                # SOURCE element type -- but note this is the one op whose
                # output type differs from its input ([T] -> [[T]]), so the
                # chunk list is what the handler ends up seeing.
                pre.append(f'UList_{c_safe_name(c_elem)}* {f}_w{i} = NULL;')
            elif op == 'scan':
                init_c = self.ex.emit(ocall.args[1]) if len(ocall.args) > 1 else '0'
                at = self.ex.type_of(ocall.args[1]) if len(ocall.args) > 1 else None
                ac = (c_type(at, known_classes=self.known_classes)
                      if at is not None else c_elem)
                pre.append(f'{ac} {f}_a{i} = {init_c};')
        em.line(f'{gname}_Frame* {f} = {gname}_Frame__new();')
        if kind == 'merge':
            # Spec: "Interleave both streams. Same element type in, same out."
            # Two independent frames; the interleave is a turn-taking pull, and
            # each side needs its own exhaustion flag so the other can drain.
            em.line(f'{gname_b}_Frame* {f}_b = {gname_b}_Frame__new();')
            em.line(f'bool {f}_ad = false; bool {f}_bd = false; int32_t {f}_turn = 0;')
        for line in pre:
            em.line(line)

        with em.block('for (;;)'):
            # .take's guard runs BEFORE the pull. Putting it after (the
            # natural `while (run(f) != DONE)` shape) makes .take(n) pull n+1
            # elements: harmless for a pure generator, but it breaks the
            # spec's "lazy" for an expensive or side-effecting source, and
            # over-pulling an infinite source by one is exactly the thing
            # laziness is supposed to prevent.
            for i, (op, ocall) in enumerate(ops):
                if op == 'take':
                    n_c = self.ex.emit(ocall.args[0]) if ocall.args else '0'
                    em.line(f'if ({f}_n{i} >= {n_c}) break;')
                elif op == 'until':
                    # Spec: "Stop when signal emits." A run() returning
                    # SUSPENDED means the signal YIELDED a value -- that is
                    # what "emits" means here; DONE means it is exhausted and
                    # can never fire, so the source runs to its own end.
                    #
                    # Checked BEFORE the source pull, for the same reason
                    # .take's guard is: once the signal has fired, the source
                    # must not be advanced again. Pulling first would consume
                    # an element the stream already ended before.
                    sa = ocall.args[0] if ocall.args else None
                    if (isinstance(sa, Call) and isinstance(sa.func, Ident)
                            and sa.func.name in getattr(self.linter, 'frame_functions', {})):
                        em.line(f'if ({sa.func.name}_Frame__run({f}_s{i}) '
                                f'!= U_FIBER_DONE) break;')
            if kind == 'merge':
                # Try each side at most once per element, starting with whose
                # turn it is. A side that is DONE is skipped, so the survivor
                # drains rather than the stream ending early -- "interleave"
                # must degrade to "the rest of the other one".
                em.line(f'{c_elem} {f}_cur;')
                em.line(f'bool {f}_got = false;')
                with em.block(f'for (int32_t {f}_t = 0; {f}_t < 2 && !{f}_got; {f}_t++)'):
                    with em.block(f'if ({f}_turn == 0 && !{f}_ad)'):
                        with em.block(f'if ({gname}_Frame__run({f}) == U_FIBER_DONE)'):
                            em.line(f'{f}_ad = true;')
                        with em.block('else'):
                            em.line(f'{f}_cur = {f}->result_value; {f}_got = true;')
                    with em.block(f'else if ({f}_turn == 1 && !{f}_bd)'):
                        with em.block(f'if ({gname_b}_Frame__run({f}_b) == U_FIBER_DONE)'):
                            em.line(f'{f}_bd = true;')
                        with em.block('else'):
                            em.line(f'{f}_cur = {f}_b->result_value; {f}_got = true;')
                    em.line(f'{f}_turn = 1 - {f}_turn;')
                em.line(f'if (!{f}_got) break;')
            else:
                em.line(f'if ({gname}_Frame__run({f}) == U_FIBER_DONE) break;')

            # The element TYPE flows through the chain and can change at any
            # stage -- .map(xx => S(xx)) turns [I] into [S]. Rebinding one
            # variable of the SOURCE's type (as this did) silently assigned a
            # char* into an int32_t: gcc only warns, and it "worked" solely by
            # truncating a 64-bit pointer to int and back. So each stage gets
            # a fresh variable of its own type, and cur_c/cur_v track them.
            cur_c, cur_v = c_elem, self._tmp('_v')
            cur_mt = ModType.parse(elem) if elem else None
            if kind == 'merge':
                em.line(f'{cur_c} {cur_v} = {f}_cur;')
            else:
                em.line(f'{cur_c} {cur_v} = {f}->result_value;')
            self.ex.note_local(cur_v, cur_mt)
            for i, (op, ocall) in enumerate(ops):
                a0 = ocall.args[0] if ocall.args else None
                if op == 'take':
                    em.line(f'{f}_n{i}++;')
                elif op in ('drop', 'skip'):
                    n_c = self.ex.emit(a0)
                    em.line(f'if ({f}_n{i} < {n_c}) {{ {f}_n{i}++; continue; }}')
                elif op in ('filter', 'map'):
                    ps = ([x if isinstance(x, str) else x[0] for x in a0.params]
                          if hasattr(a0, 'params') else [])
                    if not ps:
                        continue
                    # Each lambda param is bound inside its OWN statement-
                    # expression scope, so two stages may reuse a name
                    # (.map(xx => ..).filter(xx => ..)) -- they are separate
                    # lambdas and shadowing is correct, not a workaround.
                    bind = f'{{ {cur_c} {ps[0]} = {cur_v}; {self.ex.emit(a0.body)}; }}'
                    if op == 'filter':
                        em.line(f'if (!({bind})) continue;')
                    else:
                        bt = self.ex.type_of(a0.body)
                        new_c = (c_type(bt, known_classes=self.known_classes)
                                 if bt is not None else cur_c)
                        nv = self._tmp('_v')
                        em.line(f'{new_c} {nv} = ({bind});')
                        cur_c, cur_v = new_c, nv
                        self.ex.note_local(nv, bt)
                elif op == 'distinct':
                    # Spec: "Deduplicate CONSECUTIVE" -- not a global dedup, so
                    # one slot, not a set.
                    em.line(f'if ({f}_h{i} && {f}_p{i} == {cur_v}) continue;')
                    em.line(f'{f}_p{i} = {cur_v}; {f}_h{i} = true;')
                elif op == 'throttle':
                    # Spec: .throttle(ms) "At most one per period."
                    #
                    # Fusable TODAY: the runtime already has a monotonic clock
                    # (u_now_ms via clock_gettime). In a pull model "arrives"
                    # means "was pulled", so throttling is: pull, check the
                    # clock, skip if the period has not elapsed. No scheduler
                    # and no timer queue needed -- which is why this one lands
                    # and .debounce/.delay do not (see the cursor).
                    ms_c = self.ex.emit(a0) if a0 is not None else '0'
                    em.line(f'if ({f}_t{i} >= 0 && u_now_ms() - {f}_t{i} < ({ms_c})) continue;')
                    em.line(f'{f}_t{i} = u_now_ms();')
                elif op in ('window', 'buffer'):
                    # Spec: .window(n) "Group into chunks of n";
                    #       .buffer(n) "Collect n then emit as list".
                    # Both accumulate n elements and emit ONE list, so the
                    # element type changes [T] -> [[T]] here -- this is the
                    # only fusable op whose output type is not derived from a
                    # lambda. `continue` until the chunk is full is what makes
                    # the downstream stages (and the handler) see chunks
                    # rather than elements.
                    #
                    # A trailing partial chunk is DROPPED: both rows say n, and
                    # emitting a short final chunk would make the handler's
                    # "chunk of n" claim false exactly once per stream --
                    # precisely the kind of silent edge case this codebase has
                    # been full of.
                    n_c = self.ex.emit(a0) if a0 is not None else '1'
                    ln = c_safe_name(cur_c)
                    self.ex.list_types_used.add(cur_c)
                    em.line(f'if ({f}_w{i} == NULL) {f}_w{i} = u_list_new_{ln}({n_c});')
                    em.line(f'u_list_push_{ln}({f}_w{i}, {cur_v});')
                    em.line(f'if (_u_len({f}_w{i}) < ({n_c})) continue;')
                    nv = self._tmp('_v')
                    em.line(f'UList_{ln}* {nv} = {f}_w{i};')
                    em.line(f'{f}_w{i} = NULL;')
                    _previous_type = self.ex.local_types.get(cur_v) or cur_mt
                    cur_c, cur_v = f'UList_{ln}*', nv
                    # Chunks carry the element type, not the scalar source type.
                    if _previous_type is not None:
                        self.ex.note_local(nv, ModType(f'[{_previous_type.base}]', ['+R']))
                    self.ex.list_types_used.add(cur_c)
                elif op == 'scan':
                    # Spec: "Running fold, emits each intermediate" -- so it
                    # emits AFTER folding, and the accumulator outlives the
                    # iteration (declared in `pre`).
                    ps = ([x if isinstance(x, str) else x[0] for x in a0.params]
                          if hasattr(a0, 'params') else [])
                    if len(ps) >= 2:
                        em.line(f'{f}_a{i} = ({{ __typeof__({f}_a{i}) {ps[0]} = {f}_a{i}; '
                                f'{cur_c} {ps[1]} = {cur_v}; {self.ex.emit(a0.body)}; }});')
                        nv = self._tmp('_v')
                        em.line(f'__typeof__({f}_a{i}) {nv} = {f}_a{i};')
                        cur_v = nv
                        at = self.ex.type_of(ocall.args[1]) if len(ocall.args) > 1 else None
                        cur_c = (c_type(at, known_classes=self.known_classes)
                                 if at is not None else cur_c)
            em.line(f'{cur_c} {pname} = {cur_v};')
            # Record the handler param's type. This is the variable USER CODE
            # names, and its type is whatever the fused chain produced -- which
            # may be nothing like the source's element type after a .map or a
            # .window. Without this, S(vv) in the handler had no type by any
            # route and emitted a raw int32_t as a char*.
            _cur_mt = self.ex.local_types.get(cur_v)
            if _cur_mt is None and elem:
                _cur_mt = ModType.parse(elem)
            self.ex.note_local(pname, _cur_mt)
            body = expression_statements(lam.body)
            if len(body) > 1:
                self.emit_lambda_body_stmts(body[:-1], em, result_var=None)
            last = body[-1] if body else None
            if last is not None and self._is_signal_expr(last):
                self._emit_exit_signal(last, em)
            elif last is not None:
                self.emit_lambda_body_stmts([last], em, result_var=None)

    def emit_x_call_map(self, em: Emitter, call: Call, obj_c: str, obj_type: 'ModType',
                        result_var: str, result_type: str, declare: bool=False):
        """map.on(fn) -- u_language.html Map Methods: "Iterate. Passes
        (value, key) -- value first."

        Value-first is worth stating because it INVERTS the (key, value) order
        every other language uses. It is deliberate: the map handler's first
        parameter then means the same thing as the list handler's (the
        element), so `.on(vv => ...)` reads identically over both. Declaring
        one param drops the key.
        """
        kv = map_kv_types(obj_type.base)
        k_mt, v_mt = ModType.parse(kv[0]), ModType.parse(kv[1])
        c_key = c_type(k_mt, known_classes=self.known_classes)
        c_val = c_type(v_mt, known_classes=self.known_classes)

        lam = call.args[0] if call.args else None
        if lam is None or not hasattr(lam, 'params'):
            em.line('/* map .on(): handler is not a lambda */')
            return
        params = [p if isinstance(p, str) else p[0] for p in lam.params]
        idx, m_tmp, n_tmp = self._tmp('_i'), self._tmp('_m'), self._tmp('_n')

        it_tmp = self._tmp('_mit')
        kv_tmp = self._tmp('_mk')
        vv_tmp = self._tmp('_mv')
        em.line(f'UMapRc* {m_tmp} = {obj_c};')
        em.line(f'UMapIter {it_tmp} = umap_iter_begin(&{m_tmp}->map);')
        with em.block(f'while (umap_iter_valid(&{it_tmp}))'):
            em.line(f'UVal {kv_tmp} = umap_iter_key(&{it_tmp});')
            em.line(f'UVal {vv_tmp} = umap_iter_val(&{it_tmp});')
            # Values are stored as UVal; scalars were boxed on insertion.
            scalar_v = (v_mt.base not in self.known_classes
                        and list_elem_type(v_mt.base) is None
                        and v_mt.base != 'S')
            if scalar_v:
                self.ex.box_types_used.add(c_val)
                read = f'((UBox_{c_safe_name(c_val)}*)uval_as_ptr({vv_tmp}))->value'
            else:
                read = f'({c_val})uval_as_ptr({vv_tmp})'
            if len(params) >= 1:
                em.line(f'{c_val} {params[0]} = {read};')
            if len(params) >= 2:
                em.line(f'{c_key} {params[1]} = ({c_key})uval_as_str({kv_tmp});')
            body = expression_statements(lam.body)
            if len(body) > 1:
                self.emit_lambda_body_stmts(body[:-1], em, result_var=None)
            last = body[-1] if body else None
            if last is not None and self._is_signal_expr(last):
                self._emit_exit_signal(last, em)
            elif last is not None:
                self.emit_lambda_body_stmts([last], em, result_var=None)
            em.line(f'umap_iter_next(&{it_tmp});')

    def _is_signal_expr(self, e: Node) -> bool:
        """An EXPLICIT three-signal form: a true/false/none literal, or a
        ternary/guard/fallback built from them. Only these lower to
        break/continue; opaque expressions are not treated as signals in
        bounded loops (backward compatibility with effect-call tails)."""
        if isinstance(e, Block):
            e = e.body
        from ..ast_nodes import Literal, Ternary, Guard, Fallback
        if isinstance(e, list):
            return bool(e) and self._is_signal_expr(e[-1])
        if isinstance(e, Literal):
            return e.typ in ('L', 'none')
        if isinstance(e, Ternary):
            return self._is_signal_expr(e.then) and self._is_signal_expr(e.else_)
        if isinstance(e, Guard):
            return self._is_signal_expr(e.right)
        if isinstance(e, Fallback):
            return self._is_signal_expr(e.left) and self._is_signal_expr(e.right)
        return False

    def _emit_multi_handler(self, em: 'Emitter', obj_c: str, c_elem: str, handlers: list, result_var: str, result_type: str, declare: bool):
        """Multiple handlers dispatched by arity for each element.
        Each handler is tried in order. First matching arity wins.
        Result is an list; unmatched elements get none (NULL).

        .on(
            (val) => transform(val),       // 1-arg: map
            (idx, val) => indexed(idx, val) // 2-arg: enumerate
        )
        """
        idx = self._tmp('_i')
        # Result list: always void* to hold mixed results + NULL for none
        res_elem = 'void_ptr'
        if result_type:
            inner = list_elem_type(result_type.base)
            if inner:
                res_elem = list_elem_ctype(inner, self.known_classes)
        self.ex.list_types_used.add(res_elem)

        if result_var is not None:
            if declare or not self._is_declared(result_var):
                em.line(f'UList_{c_safe_name(res_elem)}* {result_var} = '
                        f'u_list_new_{c_safe_name(res_elem)}(_u_len({obj_c}));')
                self._mark_declared(result_var)

        with em.block(f'for (int32_t {idx} = 0; {idx} < _u_len({obj_c}); {idx}++)'):
            em.line(f'{c_elem} _elem = u_list_getraw_{c_safe_name(c_elem)}({obj_c}, {idx});')
            em.line(f'int32_t _handled = 0;')

            for hi, handler in enumerate(handlers):
                arity = len(handler.params)
                # Arity-based dispatch: try each handler
                em.line(f'/* handler {hi+1}: arity {arity} */')
                with em.block(f'if (!_handled)'):
                    if arity == 0:
                        # Catch-all: always matches
                        em.line(f'_handled = 1;')
                        self.emit_lambda_body_stmts(
                            expression_statements(handler.body),
                            em, result_var=None)
                    elif arity == 1:
                        param = handler.params[0]
                        em.line(f'{c_elem} {param} = _elem;')
                        em.line(f'_handled = 1;')
                        if result_var is not None:
                            val_tmp = self._tmp('_v')
                            body = handler.body
                            if isinstance(body, list):
                                em.line(f'{res_elem} {val_tmp};')
                                self.emit_lambda_body_stmts(body, em, result_var=val_tmp)
                            else:
                                em.line(f'{res_elem} {val_tmp} = {self.ex.emit(body)};')
                            em.line(f'u_list_push_{c_safe_name(res_elem)}({result_var}, {val_tmp});')
                        else:
                            self.emit_lambda_body_stmts(
                                expression_statements(handler.body),
                                em, result_var=None)
                    elif arity == 2:
                        idx_name, val_name = handler.params
                        em.line(f'int32_t {idx_name} = {idx} + 1;  /* 1-based */')
                        em.line(f'{c_elem} {val_name} = _elem;')
                        em.line(f'_handled = 1;')
                        self.emit_lambda_body_stmts(
                            expression_statements(handler.body),
                            em, result_var=None)

            # If no handler matched, push none (NULL) to result
            if result_var is not None:
                with em.block('if (!_handled)'):
                    em.line(f'u_list_push_{c_safe_name(res_elem)}({result_var}, ({res_elem})0); /* none */')



    def _emit_exit_signal(self, e: Node, em: 'Emitter'):
        """Lower a handler's final expression as the three-signal exit:
        true => break; none/false => continue (fall through); a ternary
        lowers to an if/else over its branches; anything opaque is
        tested dynamically with an int cast (NULL casts to 0)."""
        if isinstance(e, Block):
            e = e.body
        from ..ast_nodes import Literal, Ternary
        if isinstance(e, list):
            if e:
                self.emit_lambda_body_stmts(e[:-1], em, result_var=None)
                self._emit_exit_signal(e[-1], em)
            return
        if isinstance(e, Literal):
            if e.typ == 'L' and e.value:
                em.line('break;')
            return  # none / false: continue
        if isinstance(e, Ternary):
            with em.block(f'if ({self.ex.emit(e.cond)})'):
                self._emit_exit_signal(e.then, em)
            if not (isinstance(e.else_, Literal) and
                    (e.else_.typ == 'none' or (e.else_.typ == 'L' and not e.else_.value))):
                with em.block('else'):
                    self._emit_exit_signal(e.else_, em)
            return
        em.line(f'if ((int64_t)({self.ex.emit(e)})) break;')

    def emit_x_call_range(self, em: Emitter, call: Call, result_var: str, result_type: str, declare: bool=False):
        """
        u_language.html §11.5: ".on() on range — compiler emits tight
        loop, no allocation" — [1..n].on((val) => draw(val)) must NOT
        materialize an list first. Direction (ascending/descending) is
        runtime-determined ([5..1] descends per spec's own example, and
        with a variable bound like [1..n] the direction can't be known
        at compile time even when n happens to be a literal elsewhere),
        so the loop computes a step of +1/-1 and a trip count once,
        rather than assuming ascending.
        """
        rng: Range = call.func.obj
        lo_c = self.ex.emit(rng.start)
        lam = call.args[0]
        arity = len(lam.params)

        if getattr(rng, 'infinite', False):
            # [a..w].on(handler) — the spec's replacement for while loops.
            # Lowering: an unbounded counter loop whose ONLY exit is the
            # three-signal protocol (handler's final expression yields
            # true => break). The linter has already rejected the
            # unloopable shapes (fold, materialization, handler that can
            # never signal true), so this path is forEach-only, arity 0
            # or 1. int64_t index: an infinite loop over int32_t wraps.
            lo = self._tmp('_lo')
            idx = self._tmp('_i')
            em.line(f'int64_t {lo} = {lo_c};')
            # The step. This hardcoded `++`, so `[0..w]*2` -- the spec's own
            # example for evens ("[0..w]*2 — evens") -- silently walked every
            # integer instead of every OTHER one. It parsed correctly and the
            # bounded path honours the step; only the INFINITE emitter dropped
            # it. Same shape as the [Class] work: one operation, two emitters,
            # and the rarer one was never taught the rule.
            _inf_step = (self.ex.emit(rng.step)
                         if getattr(rng, 'step', None) is not None else '1')
            with em.block(f'for (int64_t {idx} = {lo}; ; {idx} += {_inf_step})'):
                if arity >= 1:
                    em.line(f'int64_t {_lpn(lam.params[0])} = {idx};')
                body = expression_statements(lam.body)
                if len(body) > 1:
                    self.emit_lambda_body_stmts(body[:-1], em, result_var=None)
                self._emit_exit_signal(body[-1], em)
            return

        hi_c = self.ex.emit(rng.end)

        lo = self._tmp('_lo')
        hi = self._tmp('_hi')
        step = self._tmp('_step')
        count = self._tmp('_n')
        idx = self._tmp('_i')

        # A range bound is an I. `[1..hex.len / 2]` produces a Q, because `/`
        # on two I values yields the exact rational -- correct, but a Q cannot
        # initialise an int32_t. Truncate at the boundary; a range index is
        # integral by definition, so this is the coercion the author meant.
        def _as_i(expr: Node, node: Node) -> str:
            _t = self.ex.type_of(node) if node is not None else None
            return f'u_q_to_i32({expr})' if (_t is not None and _t.base == 'Q') else expr
        em.line(f'int32_t {lo} = {_as_i(lo_c, rng.start)};')
        em.line(f'int32_t {hi} = {_as_i(hi_c, rng.end)};')
        if getattr(rng, 'step', None) is not None:
            step_c = self.ex.emit(rng.step)
            em.line(f'int32_t {step} = {step_c};')
        else:
            em.line(f'int32_t {step} = ({lo} <= {hi}) ? 1 : -1;')
        inclusive_adj = '1' if rng.inclusive else '0'
        em.line(f'int32_t {count} = ({step} > 0 ? ({hi} - {lo}) : ({lo} - {hi})) + {inclusive_adj};')

        if arity == 1:
            param = c_var_name(_lpn(lam.params[0]))
            if result_var is not None:
                # map over a range: still no allocation for the SOURCE,
                # but the RESULT is a real list (the output has to live
                # somewhere). result_type here is the RESULT ARRAY's own
                # type (e.g. [I]), not the element type — must extract
                # the element type the same way the list-based map
                # branch does, not hand the whole list type straight to
                # c_type() (which silently produced UList_UList_int32_t*
                # nonsense the first time this was tested end to end).
                if result_type is not None:
                    inner = list_elem_type(result_type.base)
                    res_elem = list_elem_ctype(inner, self.known_classes) if inner else 'int32_t'
                else:
                    body_expr = expression_statements(lam.body)[-1] if isinstance(lam.body, Block) else lam.body
                    body_type = self.linter.expr_types.get(id(body_expr))
                    res_elem = c_type(body_type, known_classes=self.known_classes) if body_type else 'int32_t'
                self.ex.list_types_used.add(res_elem)
                if declare or not self._is_declared(result_var):
                    em.line(f'UList_{c_safe_name(res_elem)}* {result_var} = '
                            f'u_list_new_{c_safe_name(res_elem)}({count} > 0 ? {count} : 0);')
                    self._mark_declared(result_var)
                with em.block(f'for (int32_t {idx} = 0; {idx} < {count}; {idx}++)'):
                    em.line(f'int32_t {param} = {lo} + {idx} * {step};')
                    val_tmp = self._tmp('_v')
                    if isinstance(lam.body, Block):
                        em.line(f'{res_elem} {val_tmp};')
                        self.emit_lambda_body_stmts(lam.body, em, result_var=val_tmp)
                    else:
                        em.line(f'{res_elem} {val_tmp} = {self.ex.emit(lam.body)};')
                    em.line(f'u_list_push_{c_safe_name(res_elem)}({result_var}, {val_tmp});')
            else:
                # forEach over a range — the exact case the spec
                # highlights: [1..n].on((val) => draw(val)), no
                # allocation anywhere, just a counter loop. If the
                # handler's final expression is an EXPLICIT signal form
                # (true/false/none literal, or a ternary over them),
                # lower it as the three-signal early exit; an opaque
                # final expression keeps the legacy emit-as-statement
                # behavior (existing handlers ending in effect calls
                # must not suddenly become aborts).
                with em.block(f'for (int32_t {idx} = 0; {idx} < {count}; {idx}++)'):
                    em.line(f'int32_t {param} = {lo} + {idx} * {step};')
                    body = expression_statements(lam.body)
                    if self._is_signal_expr(body[-1]):
                        if len(body) > 1:
                            self.emit_lambda_body_stmts(body[:-1], em, result_var=None)
                        self._emit_exit_signal(body[-1], em)
                    else:
                        self.emit_lambda_body_stmts(lam.body, em, result_var=None)

        elif arity == 2 and len(call.args) >= 2:
            # accumulate over a range
            acc_name, val_name = [c_var_name(_lpn(p)) for p in lam.params]
            init_c = self.ex.emit(call.args[1])
            c_acc = c_type(result_type, known_classes=self.known_classes) if result_type else 'int32_t'
            if declare or not self._is_declared(result_var):
                em.line(f'{c_acc} {result_var} = {init_c};')
                self._mark_declared(result_var)
            else:
                em.line(f'{result_var} = {init_c};')
            with em.block(f'for (int32_t {idx} = 0; {idx} < {count}; {idx}++)'):
                em.line(f'int32_t {val_name} = {lo} + {idx} * {step};')
                em.line(f'{c_acc} {acc_name} = {result_var};')
                if isinstance(lam.body, Block):
                    self.emit_lambda_body_stmts(lam.body, em, result_var=result_var)
                else:
                    em.line(f'{result_var} = {self.ex.emit(lam.body)};')

        else:
            # enumerate over a range: (idx, val) => body
            # idx = 1-based iteration count, val = range value
            idx_name, val_name = [c_var_name(_lpn(p)) for p in lam.params]
            with em.block(f'for (int32_t {idx} = 0; {idx} < {count}; {idx}++)'):
                em.line(f'int32_t {idx_name} = {idx} + 1;  /* 1-based */')
                em.line(f'int32_t {val_name} = {lo} + {idx} * {step};')
                self.emit_lambda_body_stmts(lam.body, em, result_var=None)


_STDLIB_NS = {'Files','Encoding','JSON','Network','HTTP','DNS','SMTP','FTP',
              'WebSocket','TLS','SSH','DHT','Time','Database','System','Crypto',
              'RegEx','URL','SQL','EventLoop','Net'}

def _body_is_stub(body: list) -> bool:
    """True when a function body is exactly `...` — or when it's the
    default return that the linter generates from `...` (e.g. `r => Type({})`)."""
    if isinstance(body, Block):
        body = body.body
    stmts = body if isinstance(body, list) else [body]
    if len(stmts) != 1:
        return False
    s = stmts[0]
    e = getattr(s, 'expr', None)
    # Check for literal `...`
    if (getattr(s, 'kind', None) == 'ExprStmt'
            and e is not None
            and getattr(e, 'kind', None) == 'Literal'):
        return True
    # Check for `return Type({})` — the linter's default return for `...`
    if getattr(s, 'kind', None) == 'Return' and e is not None:
        if getattr(e, 'kind', None) == 'Call':
            args = getattr(e, 'args', [])
            if len(args) == 1 and getattr(args[0], 'kind', None) == 'MapLiteral':
                pairs = getattr(args[0], 'pairs', None)
                if pairs is not None and len(pairs) == 0:
                    return True
    # Check for just `none` as ExprStmt (common for void functions with ...)
    if (getattr(s, 'kind', None) == 'ExprStmt' and e is not None
            and getattr(e, 'kind', None) == 'Identifier'
            and getattr(e, 'name', None) == 'none'):
        return True
    return False
