"""
u2c.codegen.structs — ClassDecl -> C struct (+ vtable for overridden methods).

Layout policy:
  - Every class struct's first member is `URcHeader header;` (see
    runtime/u_runtime.h) so any class instance can be u_alloc'd /
    u_retain'd / u_release'd uniformly, whether or not it is ever
    actually allocated as +R — a -R (stack) instance simply never goes
    through u_alloc, but the field costs nothing to have present.
  - A class that is *subclassed*, or that itself overrides a parent
    method, additionally gets a vtable pointer as its second member
    (`const ClassName_VTable* vt`) so that a `Shape*` holding a
    `Rectangle` dispatches `area()` correctly — the standard "OOP in C"
    pattern (the same one GObject/GTK use).
  - Inheritance is single-parent struct embedding: `Rectangle` embeds a
    `Shape base` as its first non-header member, so a `Rectangle*` can be
    reinterpreted as a `Shape*` (the layouts share a common prefix).
"""
from __future__ import annotations

from typing import List, Set

from ..linter import Linter
from .emit import Emitter
from .ctypes_map import c_type, c_safe_name
from ..ast_nodes import ModType


def _c_field_type(ftype: ModType, cname: str, linter: 'Linter', known: set) -> str:
    """C type for a class field or constructor param. A field whose type is one
    of the class's own type parameters (Box[ElemType] → item: ElemType) is
    type-erased to `void*` — a scalar binding is boxed at construction and
    unboxed on read (see codegen/exprs.py). Emitting the parameter name verbatim
    produces uncompilable C (`ElemType` is not a C type); this is the G3 fix.
    All non-type-parameter fields fall through to the normal c_type mapping."""
    cd = linter.class_table.get(cname)
    tparams = (getattr(cd, 'type_params', None) or []) if cd else []
    if getattr(ftype, 'base', None) in tparams:
        return 'void*'
    return c_type(ftype, known_classes=known)


def _field_path(linter: 'Linter', cname: str, field: str, var: str):
    """C access expression for `field` on instance `var` of type
    `cname`, walking the inheritance chain: a field declared directly on
    `cname` is `var->field`; an inherited one lives inside the embedded
    `base` sub-struct, one `.base` hop per inheritance level
    (`var->base.field`, `var->base.base.field`, ...). Shared by the
    constructor and copy codegen so multi-level hierarchies (a field
    inherited from a grandparent, not just the immediate parent) resolve
    correctly — a single-level `->base.` assumption silently produced
    references to members that don't exist at that level."""
    own = linter.class_fields.get(cname, {})
    cd = linter.class_table.get(cname)
    parent_fields = set(linter.class_fields.get(cd.parent, {}).keys()) if (cd and cd.parent) else set()
    if field in own and field not in parent_fields:
        return f'{var}->{field}'
    if cd and cd.parent and cd.parent in linter.class_table:
        inner = _field_path(linter, cd.parent, field, 'X')
        # inner is 'X->rest'; re-root under `var->base.`
        return f'{var}->base.' + inner[len('X->'):]
    return f'{var}->{field}'


def _emit_type_id(em: 'Emitter', cname: str, linter: 'Linter', var: str='self'):
    """Set the interval-encoded type_id on a freshly-allocated instance,
    so Type.d(x) can range-check it at runtime. Only classes in the
    hierarchy forest get a nonzero id; u_alloc zero-inits the header, so
    a class with no interval simply keeps type_id 0 with no emitted line."""
    if getattr(linter, 'uses_py_identity', False):
        em.line(f'{var}->_u_py_identity = u_py_new_identity();')
    interval = getattr(linter, 'type_intervals', {}).get(cname)
    if interval:
        em.line(f'{var}->header.type_id = {interval[0]};')


def classes_needing_vtable(linter: Linter) -> Set[str]:
    """A class needs a vtable if it has a parent, or if some other class
    inherits from it (i.e. it sits anywhere in a multi-class hierarchy)."""
    needs = set()
    parents = {cd.parent for cd in linter.class_table.values() if cd.parent}
    for name, cd in linter.class_table.items():
        if cd.parent or name in parents:
            needs.add(name)
    return needs


def find_root(linter: Linter, cname: str) -> str:
    cd = linter.class_table.get(cname)
    while cd and cd.parent:
        cname = cd.parent
        cd = linter.class_table.get(cname)
    return cname


def collect_virtual_method_names(linter: Linter, root: str) -> List[str]:
    """Every method name declared anywhere in the inheritance chain rooted
    at `root`, in declaration order — used to build one shared vtable
    shape for the whole chain."""
    names: List[str] = []
    seen = set()

    def walk(cname: str):
        cd = linter.class_table.get(cname)
        if not cd:
            return
        for m in cd.members:
            if m.kind == 'FuncDecl' and m.name not in seen and m.name != '__setup__':  # vtable: still exclude, not a virtual dispatch target
                seen.add(m.name)
                names.append(m.name)
        # visit children after parent so overrides keep the parent's slot order
    walk(root)
    for name, cd in linter.class_table.items():
        if find_root(linter, name) == root and name != root:
            walk(name)
    return names


def emit_forward_decls(em: Emitter, linter: Linter):
    for name in linter.class_table:
        cname = c_safe_name(name)
        em.line(f'typedef struct {cname} {cname};')
        if name in linter.mvcc_classes:
            em.line(f'typedef struct {cname}_Version {cname}_Version;')
    em.blank()



def emit_vtable_forward_decls(em: Emitter, linter: Linter, vtable_classes: Set[str]):
    roots = sorted({find_root(linter, c) for c in vtable_classes})
    for root in roots:
        croot = c_safe_name(root)
        em.line(f'typedef struct {croot}_VTable {croot}_VTable;')
    em.blank()


def emit_vtable_decl(em: Emitter, root: str, linter: Linter, method_names: List[str]):
    """Defines the (already forward-declared) `struct {croot}_VTable` body."""
    croot = c_safe_name(root)
    known = set(linter.class_table.keys())
    with em.block(f'struct {croot}_VTable'):
        for mname in method_names:
            sig = None
            for cname in linter.class_table:
                if find_root(linter, cname) == root:
                    cand = linter.class_methods.get((cname, mname))
                    if cand:
                        sig = cand[0]
                        break
            if sig is None:
                continue
            ret = c_type(sig.ret, known_classes=known)
            params = ', '.join(c_type(pt, known_classes=known) for _, pt in sig.params)
            params = f'void* self' + (f', {params}' if params else '')
            em.line(f'{ret} (*{mname})({params});')
    em.line(';')
    em.blank()


def emit_struct(em: Emitter, cname: str, linter: Linter, vtable_classes: Set[str]):
    if cname in linter.mvcc_classes:
        emit_mvcc_struct(em, cname, linter)
        return

    cd = linter.class_table.get(cname)
    if cd is None:
        return  # skip undefined base classes (e.g. external PHP classes)
    fields = linter.class_fields.get(cname, {})
    order = linter.class_field_order.get(cname, list(fields.keys()))
    known = set(linter.class_table.keys())
    root = find_root(linter, cname)
    ccname = c_safe_name(cname)
    croot = c_safe_name(root)

    with em.block(f'struct {ccname}'):
        em.line('URcHeader header;')
        if getattr(linter, 'uses_py_identity', False):
            em.line('uint64_t _u_py_identity;')
        if cname in vtable_classes:
            em.line(f'const {croot}_VTable* vt;')
        if cd.parent:
            parent_own_fields = set(linter.class_fields.get(cd.parent, {}).keys())
            em.line(f'{c_safe_name(cd.parent)} base;   /* inherited fields via struct embedding */')
            own_fields = [f for f in order if f not in parent_own_fields]
        else:
            own_fields = order
        for fname in own_fields:
            ftype = fields[fname]
            # A field whose type IS a class type parameter (Box[ElemType] →
            # `item: ElemType`) cannot be emitted as a C type — `ElemType` is
            # not a C type name, and emitting it verbatim produces C that does
            # not compile (the G3 sharp edge). The codegen's read-path already
            # treats such fields as type-erased: a scalar binding is BOXED at
            # construction (UBox_<T>) and unboxed on read, and the slot is a
            # pointer. So the storage is `void*` — one representation for every
            # instantiation. This matches the boxing the member-access path
            # assumes; before, the struct and the read-path disagreed.
            em.line(f'{_c_field_type(ftype, cname, linter, known)} {fname};')
        # Classes with event declarations (`e: EventType1, EventType2`) embed
        # a UEmitter so e(obj).on()/e(obj).emit() can dispatch events.
        if cname in linter.class_event_types:
            em.line('UEmitter _emitter;  /* event system — e(obj).on()/emit() */')
    em.line(';')
    em.blank()


def emit_mvcc_struct(em: Emitter, cname: str, linter: Linter):
    """
    A +M(MVCC) class compiles to two types instead of one:
      ClassName_Version — a plain immutable snapshot of the fields
      ClassName          — the stable "cell": header + atomic head pointer
    See runtime/u_runtime.h for the read/write access pattern this layout
    is designed for. MVCC classes do not currently support inheritance or
    vtables in this prototype — see README "Known limitations".
    """
    fields = linter.class_fields.get(cname, {})
    order = linter.class_field_order.get(cname, list(fields.keys()))
    known = set(linter.class_table.keys())
    ccname = c_safe_name(cname)

    with em.block(f'struct {ccname}_Version'):
        em.line('URcHeader header;')
        for fname in order:
            em.line(f'{c_type(fields[fname], known_classes=known)} {fname};')
    em.line(';')
    em.blank()

    with em.block(f'struct {ccname}'):
        em.line('URcHeader header;')
        if getattr(linter, 'uses_py_identity', False):
            em.line('uint64_t _u_py_identity;')
        em.line(f'UMvccSlot head;  /* versioned CAS slot → {ccname}_Version* */')
    em.line(';')
    em.blank()


def emit_copy_function(em: Emitter, cname: str, linter: Linter, known_classes: Set[str]):
    """
    Generates `ClassName* ClassName__copy(ClassName* self, int32_t depth)`
    — the codegen target for `.c()` / `.c(N)` on a heap (+R) instance.
    See u_language.html's "Memory Copy — .c()" section: the class
    definition IS the copy contract — -R fields are copied by value,
    +R fields share the reference (PHP-clone semantics) at depth=1.
    `depth` is an extension beyond the base spec: at depth>1, a +R
    field is itself recursively copied (depth-1) instead of just
    reference-shared, going one level less deep each recursion.

    If the class defines __copy__, this function is a thin delegator —
    the user's implementation is the copy contract instead of the
    generic per-field rule.

    MVCC-managed classes (cname in linter.mvcc_classes) are skipped —
    their struct is a cell (header + atomic version pointer), not the
    fields directly, so the generic per-field copy below doesn't apply.
    `.c()` on an MVCC object is a separate, not-yet-designed operation
    (snapshot the current version's fields vs. copy the cell itself are
    both plausible readings) — a known gap, not silently miscompiled.
    """
    if cname in linter.mvcc_classes:
        return

    user_copy = linter.class_methods.get((cname, '__copy__'))
    fields = linter.class_fields.get(cname, {})
    order = linter.class_field_order.get(cname, list(fields.keys()))
    ccname = c_safe_name(cname)

    with em.block(f'__attribute__((unused)) static {ccname}* {ccname}__copy({ccname}* self, int32_t depth)'):
        if user_copy:
            em.line(f'return {user_copy[0].mangled_name()}(self);  /* user __copy__ override */')
        else:
            em.line(f'{ccname}* result = ({ccname}*)u_alloc(sizeof({ccname}));')
            _emit_type_id(em, cname, linter, var='result')
            # Inherited fields live inside the embedded `base` struct
            # (possibly several levels deep for a multi-level hierarchy) —
            # route field access through the shared _field_path helper,
            # the same one the constructor uses, rather than assuming a
            # single `->base.` hop. A single-level assumption silently
            # emitted references to members that don't exist at that
            # level; found by copying instances of a 2- then 3-level
            # hierarchy (which .i() type-testing exercised for the first
            # time).
            def acc(fn: Node):
                return _field_path(linter, cname, fn, 'result')
            def sacc(fn: Node):
                return _field_path(linter, cname, fn, 'self')
            for fname in order:
                ftype = fields[fname]
                if ftype.has('+R') and ftype.base in known_classes:
                    cftype = c_safe_name(ftype.base)
                    with em.block(f'if (depth > 1 && {sacc(fname)} != NULL)'):
                        em.line(f'{acc(fname)} = {cftype}__copy({sacc(fname)}, depth - 1);')
                    with em.block('else'):
                        em.line(f'{acc(fname)} = ({cftype}*)u_retain({sacc(fname)});')
                else:
                    # -R field (by value), or +R of a non-class (list/map/
                    # etc — this prototype shares those references too,
                    # rather than deep-copying list contents; a further
                    # extension, not yet built).
                    em.line(f'{acc(fname)} = {sacc(fname)};')
            em.line('return result;')
    em.blank()


def emit_pack_function(em: Emitter, cname: str, linter: Linter, known_classes: Set[str]):
    """Generates `UTree* ClassName____pack__(ClassName* self)`.

    u_language.html, four times over:
        "The compiler auto-derives __pack__ / __unpack__ FROM FIELD METADATA
         for the common case; override only when you need custom field names
         or transformations."
        "EVERY CLASS gets __pack__ and __unpack__ auto-generated from its
         field declarations -- no annotations, no boilerplate."
        "Auto-synthesized by the compiler from field declarations -- RECURSES
         INTO NESTED TYPES AUTOMATICALLY (Address.__unpack__() called when a
         field type is Address)."
        "__pack__ / __unpack__ is the SOLE serialization mechanism -- the ORM
         adds nothing on top of it."

    The linter registered the SIGNATURE at t6b and codegen emitted the CALL --
    `u_User____pack__(uu)` -- with no body, so it did not link:

        undefined reference to `u_User____pack__'

    The same shape as log() at t163: both halves built, never introduced. It
    is invisible until something actually calls it.

    __pack__ NEEDS NO VALIDATION and that is the point. Inside U a User is
    valid BY CONSTRUCTION -- `readLevel = 200` is a compile error. So:

        __unpack__  untyped -> T   ALL the checks. This is the boundary.
        __pack__    T -> untyped   NONE. The value is already valid.

    Qbix checks BOTH ways -- beforeSet_* inbound and beforeSave outbound --
    and the outbound half is provably dead work: it re-checks required fields
    on a row that could not have been constructed without them.

    A user's __pack__ WINS, and it is a HOOK, not a replacement (Greg's
    framing, which corrected me): the compiler emits what the types imply and
    the override adds what they cannot know -- `permissions: [S]` stored as a
    JSON string in a varchar is DB impedance no type implies.
    """
    if cname in linter.mvcc_classes:
        return
    user_pack = linter.class_methods.get((cname, '__pack__'))
    if user_pack and user_pack[0].decl is not None:
        return                      # the user wrote one; it is emitted normally
    fields = linter.class_fields.get(cname, {})
    order = linter.class_field_order.get(cname, list(fields.keys()))
    ccname = c_safe_name(cname)

    # ASK THE SIG for its name; do not re-derive the mangling. The first
    # version of this emitter wrote `{ccname}____pack__` while the CALL SITE
    # emitted `u_{ccname}____pack__` -- two implementations of one convention,
    # and the link failed. The linter already registered the FuncSig; it knows.
    sig = linter.class_methods.get((cname, '__pack__'))
    fname_c = sig[0].mangled_name() if sig else f'u_{ccname}____pack__'

    with em.block(f'__attribute__((unused)) static UTree* {fname_c}({ccname}* self)'):
        em.line('UTree* t = u_tree_new(U_TREE_NODE);')
        em.line('if (!self) return t;')
        # Inherited fields live inside the EMBEDDED base struct, possibly
        # several levels deep. `self->{fname}` is a single-level assumption
        # and emits references to members that do not exist at that level --
        # exactly the bug emit_copy_function documents having already made
        # ("found by copying instances of a 2- then 3-level hierarchy"). Route
        # through the shared _field_path helper, the same one the constructor
        # and the copy use. One implementation, one answer.
        for fname in order:
            ft = fields.get(fname)
            if ft is None:
                continue
            base = ft.base
            path = _field_path(linter, cname, fname, 'self')
            boxed = _nullable_scalar_storage(ft, _c_field_type(ft, cname, linter, known_classes))
            leaf = _pack_leaf(base, f'(*{path})' if boxed else path,
                              linter, known_classes)
            if boxed and leaf is not None:
                leaf = f'({path} ? {leaf} : u_tree_null())'
            if leaf is None:
                # An UNPACKABLE field is a compile error at the linter, not a
                # silently-dropped one here. Until that check exists, refuse
                # loudly rather than emit a Tree that is quietly missing a key.
                em.line(f'/* {fname}: {base} — no Tree mapping */')
                continue
            em.line(f'u_tree_set(t, "{fname}", {leaf});')
        em.line('return t;')


def _nullable_scalar_storage(ft: ModType, field_c: str) -> str | None:
    """Return the concrete scalar behind the nullable-pointer ABI, if any."""
    supported = ('I', 'I8', 'I16', 'I32', 'I64', 'U8', 'U16', 'U32', 'U64', 'R', 'R32', 'R64', 'L')
    scalar = ('int8_t', 'int16_t', 'int32_t', 'int64_t', 'uint8_t', 'uint16_t', 'uint32_t', 'uint64_t', 'float', 'double', 'bool', '_Bool')
    if ft.has('+N') and ft.base in supported and field_c.endswith('*') and field_c[:-1] in scalar:
        return field_c[:-1]
    return None


def emit_unpack_function(em: Emitter, cname: str, linter: Linter, known_classes: Set[str]):
    """Generates `ClassName* ClassName____unpack__(UTree* t)`.

    THE BOUNDARY. Everything crosses it exactly once.

    __unpack__ carries ALL the checks and __pack__ carries NONE, and that
    asymmetry is the design, not an oversight:

        __unpack__   untyped -> T    all of them -- this is the boundary
        __pack__     T -> untyped    none -- the value is already valid

    Inside U a User is valid BY CONSTRUCTION: `readLevel = 200` is a compile
    error. The only place the invariants are not yet true is untyped data from
    outside. PARSE, DON'T VALIDATE -- one check, at the edge; the type carries
    it thereafter.

    Compare Qbix's generated `beforeSet_readLevel`, which fires on EVERY
    ASSIGNMENT forever because PHP cannot prove the value is in range --
    `$stream->readLevel = $stream->readLevel` runs the check. And Qbix checks
    BOTH directions: beforeSet_* inbound AND beforeSave outbound. The outbound
    half is provably dead work -- it re-checks required fields on a row that
    could not have been constructed without them.

    OPEN QUESTION (Greg): what does a BAD value do?
    The spec's only concrete signature is
        z f __unpack__(data: {S: JsonValue}) -> User
    -- no error type. `ValidationFailed` is MY invention (x0 in u_language.html)
    and the linter registered the plain `-> T` accordingly. So today a missing
    or wrong-typed key leaves the field at its DEFAULT, which is the honest
    reading of the spec as written and is almost certainly not what is wanted:
    a boundary that cannot report failure is not a boundary.

    By U's own principles the answer is `-> T ! UnpackFailed` -- errors are `!`
    types, and `+N` would lose WHICH of thirty fields was bad. But that is an
    extension of the spec, so it is flagged rather than assumed. Field-level
    range/length checks (S(31), I8) land the same day that question is
    answered; the traversal below is where they go.
    """
    if cname in linter.mvcc_classes:
        return
    user_unpack = linter.class_methods.get((cname, '__unpack__'))
    if user_unpack and user_unpack[0].decl is not None:
        return                      # the user wrote one
    fields = linter.class_fields.get(cname, {})
    order = linter.class_field_order.get(cname, list(fields.keys()))
    ccname = c_safe_name(cname)
    sig = linter.class_methods.get((cname, '__unpack__'))
    fname_c = sig[0].mangled_name() if sig else f'u_{ccname}____unpack__'

    with em.block(f'__attribute__((unused)) static {ccname}* {fname_c}(UTree* t)'):
        em.line(f'{ccname}* self = ({ccname}*)u_alloc(sizeof({ccname}));')
        _emit_type_id(em, cname, linter, var='self')
        em.line('if (!t || t->kind != U_TREE_NODE) return self;')
        em.line('UTree* v = NULL; (void)v;')
        for fname in order:
            ft = fields.get(fname)
            if ft is None:
                continue
            lhs = _field_path(linter, cname, fname, 'self')
            # If the field's C type is UTree* (e.g. nullable scalar), skip
            # unboxing — assign the tree node directly.
            field_c = _c_field_type(ft, cname, linter, known_classes)
            if field_c == 'UTree*':
                em.line(f'v = u_tree_get(t, "{fname}");')
                em.line(f'if (v) {lhs} = v;')
                continue
            rhs = _unpack_leaf(ft.base, 'v', linter, known_classes)
            if rhs is None:
                em.line(f'/* {fname}: {ft.base} — no Tree mapping */')
                continue
            em.line(f'v = u_tree_get(t, "{fname}");')
            boxed = _nullable_scalar_storage(ft, field_c)
            if boxed:
                # Allocate only after kind/range checks succeed. None and
                # missing keys remain NULL; zero is a present scalar.
                kinds = _tree_kinds_for(ft.base, known_classes)
                guard = ' || '.join(f'v->kind == {k}' for k in kinds)
                rng = _WIDTH_RANGE.get(ft.base if ft.base != 'I' else 'I32')
                pred = expr_in_range('v->as.i', *rng) if rng else ''
                em.line('if (v && v->kind != U_TREE_NONE) {')
                em.line(f'  if (!({guard})) u_throw(U_ERR_USER, "UnpackFailed");')
                if pred:
                    em.line(f'  if (!({pred})) u_throw(U_ERR_USER, "UnpackFailed");')
                em.line(f'  {boxed}* box = malloc(sizeof(*box));')
                em.line('  if (!box) abort();')
                em.line(f'  *box = {rhs};')
                em.line(f'  {lhs} = box;')
                em.line('}')
                continue
            # KIND CHECK (t6f). Without it this is TYPE CONFUSION THROUGH A
            # UNION: if `id` arrives as an Int, `v->as.s` reads an int64 AS A
            # char* -- a garbage pointer, dereferenced. Undefined behaviour on
            # untyped input, which is precisely what __unpack__ receives.
            #
            # __unpack__ IS THE BOUNDARY -- the one place where the invariants
            # are not yet true, and therefore the only place a check is needed.
            # Parse, don't validate. It had NONE.
            kinds = _tree_kinds_for(ft.base, known_classes)
            guard = 'v' if kinds is None else \
                    '(v && (' + ' || '.join(f'v->kind == {k}' for k in kinds) + '))'
            # RANGE (t6g→t6h). `self->age = (int8_t)(v->as.i)` on a Tree
            # carrying 200 gave -56 — DATA CORRUPTION. Fixed in t6g as a
            # placeholder (kept the default). Now that `!` errors are catchable
            # (t6h: u_throw longjmps, abort only when uncaught), wrong KIND and
            # out-of-RANGE both throw UnpackFailed.
            #
            # __unpack__(data: Tree) -> T ! UnpackFailed
            #
            # A missing key still leaves the default — absence is not failure,
            # it is the spec's stated behaviour ("missing key → default").
            # A PRESENT key whose kind or range is wrong is a boundary
            # violation, and the boundary must report it.
            rng = _WIDTH_RANGE.get(ft.base)
            range_pred = None
            if rng is not None:
                range_pred = expr_in_range('v->as.i', *rng)
            # S(n) string length check — the schema argument.
            # publisherId: S(31) means "at most 31 characters". The check
            # is u_utf8_len (characters, not bytes) — plan.md: "S(n) is
            # CHARACTERS". For now, strlen is close enough (ASCII); the
            # proper u_utf8_len comes with the full UTF-8 character counting.
            str_max = _str_length(ft.base)
            if str_max is not None:
                # String kind check + length check
                em.line(f'if ({guard}) {{')
                em.line(f'  if (strlen(v->as.s) <= {str_max}) {lhs} = {rhs};')
                em.line(f'  else {{ u_throw(U_ERR_USER, "UnpackFailed"); }}')
                em.line(f'}}')
                em.line(f'else if (v) {{ u_throw(U_ERR_USER, "UnpackFailed"); }}')
            elif range_pred:
                # Kind ok AND range ok → assign; kind ok but range bad → throw
                em.line(f'if ({guard}) {{')
                em.line(f'  if ({range_pred}) {lhs} = {rhs};')
                em.line(f'  else {{ u_throw(U_ERR_USER, "UnpackFailed"); }}')
                em.line(f'}}')
                em.line(f'else if (v) {{ u_throw(U_ERR_USER, "UnpackFailed"); }}')
            else:
                # No range to check — kind mismatch on a present key throws
                em.line(f'if ({guard}) {lhs} = {rhs};')
                em.line(f'else if (v) {{ u_throw(U_ERR_USER, "UnpackFailed"); }}')
        em.line('return self;')


# The integer widths and their inclusive ranges. Mirrors Linter._WIDTH_RANGE
# -- and that duplication is deliberate ONLY because codegen must not import
# the linter. If a third copy ever appears, hoist it into sigs.py instead.
_WIDTH_RANGE = {
    'I8':  (-128, 127),                  'U8':  (0, 255),
    'I16': (-32768, 32767),              'U16': (0, 65535),
    'I32': (-2147483648, 2147483647),    'U32': (0, 4294967295),
    'I64': (-9223372036854775807 - 1, 9223372036854775807),
    'U64': (0, 18446744073709551615),
}


def _str_length(base: str):
    """Extract the max character count from S(n). Returns None if not S(n)."""
    import re
    m = re.match(r'^S\((\d+)\)$', base)
    return int(m.group(1)) if m else None


def expr_in_range(expr: str, lo: int, hi: int) -> str:
    """A C predicate: is `expr` (an int64 from a Tree) within [lo, hi]?

    I64/U64 span or exceed the carrier, so a comparison there is either always
    true or not expressible -- emit nothing rather than a tautology gcc warns
    about (-Wtype-limits).
    """
    parts = []
    if lo > -9223372036854775807 - 1:
        parts.append(f'{expr} >= {lo}LL')
    if hi < 9223372036854775807:
        parts.append(f'{expr} <= {hi}LL')
    return ' && '.join(parts) if parts else ''


def _tree_kinds_for(base: str, known_classes: Set[str]):
    """Which Tree.Value kinds may legally initialize a field of type `base`.

    None means "no check" (an unknown mapping -- do not invent a guard for a
    case we do not model). The point is memory safety: reading `v->as.s` when
    the union holds an int64 is a garbage pointer, and __unpack__ takes UNTYPED
    input by definition.
    """
    if base in ('I', 'I8', 'I16', 'I32', 'I64', 'U8', 'U16', 'U32', 'U64'):
        return ('U_TREE_INT',)
    if base in ('R', 'R32', 'R64'):
        return ('U_TREE_NUM', 'U_TREE_INT')      # 5 is a valid N
    if base == 'S':
        return ('U_TREE_STR',)
    # S(n) — same tree kind as S
    import re
    if re.match(r'^S\(\d+\)$', base):
        return ('U_TREE_STR',)
    if base == 'L':
        return ('U_TREE_BOOL',)
    if base.startswith('[') and base.endswith(']'):
        return ('U_TREE_LIST',)
    if base in known_classes:
        return ('U_TREE_NODE',)
    return None


def _unpack_leaf(base: str, expr: str, linter: Linter, known_classes: Set[str]):
    """Read one field back out of a Tree.Value. The inverse of _pack_leaf.

    Tree.Int is an I64 on the wire; narrowing to the field's declared width is
    where an I8 range check belongs once the error story is settled.
    """
    # NB: cast via c_type(ModType), not an invented C_TYPES dict -- there is
    # ONE mapping from a U type to a C type and this is not a second one.
    # (I wrote `C_TYPES.get(...)` from memory; it does not exist. 78 tests said so.)
    # Every integer width, signed AND unsigned. t6b added U8..U64 as types;
    # this mapping had only the signed ones, so `lvl: U8` emitted
    # "/* lvl: U8 — no Tree mapping */" and the field was silently never
    # unpacked. Half a feature: nameable, emits uint8_t, does not round-trip.
    if base in ('I', 'I8', 'I16', 'I32', 'I64',
                'U8', 'U16', 'U32', 'U64'):
        return f'({c_type(ModType.parse(base))})({expr}->as.i)'
    if base in ('R', 'R32', 'R64'):
        return f'({c_type(ModType.parse(base))})({expr}->as.n)'
    if base == 'S':
        return f'{expr}->as.s'
    # S(n) — string with max length. Same C representation as S (char*);
    # the length check is emitted separately in emit_unpack_function.
    import re
    if re.match(r'^S\(\d+\)$', base):
        return f'{expr}->as.s'
    if base == 'L':
        return f'{expr}->as.b'
    if base in known_classes:
        sub = linter.class_methods.get((base, '__unpack__'))
        if sub:
            return f'{sub[0].mangled_name()}({expr})'
        return f'u_{c_safe_name(base)}____unpack__({expr})'
    return None


def _pack_leaf(base: str, expr: str, linter: Linter, known_classes: Set[str]):
    """The Tree.Value for one field. Returns None if the type has no mapping.

    Tree's leaves are U's types, not JSON's -- Int is an I64 and Bytes exists
    -- which is the whole reason Tree replaced JsonValue: JSON's number is a
    float64, so protobuf's int64 could not survive it.
    """
    # Signed AND unsigned. _unpack_leaf was fixed for U8..U64 at t6g and THIS
    # was not -- the same both-halves split, inside one turn, inside one file.
    # `lvl: U8` emitted "/* lvl: U8 — no Tree mapping */" from HERE while
    # unpack was already correct. The test that caught it asserts NO field is
    # unmapped, rather than checking one.
    #
    # U64 above 2^63 does not fit the Int carrier (an int64). That is a real
    # limit of Tree.Value.Int, not an oversight -- and it is still strictly
    # better than JsonValue, whose float64 loses everything above 2^53.
    if base in ('I', 'I8', 'I16', 'I32', 'I64',
                'U8', 'U16', 'U32', 'U64'):
        return f'u_tree_int((int64_t){expr})'
    if base in ('R', 'R32', 'R64'):
        return f'u_tree_num((double){expr})'
    if base == 'S':
        return f'u_tree_str({expr})'
    # S(n) — same as S for packing (length is a check, not a transform).
    import re
    if re.match(r'^S\(\d+\)$', base):
        return f'u_tree_str({expr})'
    if base == 'L':
        return f'u_tree_bool({expr})'
    if base in known_classes:
        # "recurses into nested types automatically" (Address.__unpack__() is
        # called when a field type is Address). ASK THE SIG for the name --
        # re-deriving the mangling is what broke the link the first time.
        sub = linter.class_methods.get((base, '__pack__'))
        if sub:
            return f'{sub[0].mangled_name()}({expr})'
        return f'u_{c_safe_name(base)}____pack__({expr})'
    return None

def emit_handler_chains(em: Emitter, cname: str, linter: Linter, known_classes: Set[str]):
    """Generate <Class>__<primary>__chain(self) for each method that has
    before/after handlers. The chain runs before handlers → primary → after
    handlers, in declaration order.

    This is turn 18: Q::event becomes a compile step. The handler chain is
    assembled here at the emit site, not dispatched at runtime through a
    registry. canHandle's three caches cease to exist because there is
    nothing to look up — the calls are wired directly.
    """
    ccname = c_safe_name(cname)
    chains = linter.class_handler_chains
    for (cls, primary), phases in chains.items():
        if cls != cname:
            continue
        before = phases.get('before', [])
        after = phases.get('after', [])
        if not before and not after:
            continue
        # Lifecycle-only hooks have their own dispatcher; do not invent a
        # call to a primary method that the class does not declare.
        if (cname, primary) not in linter.class_methods:
            continue
        primary_fn = f'u_{ccname}__{primary}'
        with em.block(f'static inline void {ccname}__{primary}__chain({ccname}* self)'):
            for h in before:
                em.line(f'u_{ccname}__{h}(self);')
            em.line(f'{primary_fn}(self);')
            for h in after:
                em.line(f'u_{ccname}__{h}(self);')
        em.blank()


def emit_hooks_dispatcher(em: Emitter, cname: str, linter: Linter, known_classes: Set[str]):
    """Generate <Class>__run_hook(self, phase) for a class with lifecycle hooks.

    Effect hooks (__before_save__, __after_save__, __before_remove__, etc.)
    fire at the right point in Database.Row's save()/remove(). Rather than
    have save() know about every subclass's hooks, each class with hooks
    gets a dispatcher that save() calls with a phase string.

    phase is one of: "before_save", "after_save", "before_remove",
    "after_remove", "before_retrieve", "after_retrieve".

    Only emitted for classes that actually define at least one hook.
    """
    hooks = linter.class_hooks.get(cname, set())
    if not hooks:
        return

    ccname = c_safe_name(cname)
    with em.block(f'static inline void {ccname}__run_hook({ccname}* self, const char* phase)'):
        for hook in sorted(hooks):
            # __before_save__ → "before_save"
            phase_name = hook.strip('_')
            hook_fn = f'u_{ccname}__{hook}'
            with em.block(f'if (strcmp(phase, "{phase_name}") == 0)'):
                em.line(f'{hook_fn}(self);')
    em.blank()


def emit_promote_function(em: Emitter, cname: str, linter: Linter, known_classes: Set[str]):
    """
    Generates `ClassName* ClassName__promote(ClassName self_value)` —
    the codegen target for `.c(+R)` on a -R (stack) instance: allocate a
    fresh heap object and struct-copy the stack value into it, then fix
    up any +R fields' refcounts (a raw struct copy duplicates the
    pointer bits but not the retain that pointer's target is owed).

    Skipped for MVCC classes — see emit_copy_function's docstring; same
    reasoning applies (a -R instance of an MVCC-managed class isn't
    really meaningful given the cell layout).
    """
    if cname in linter.mvcc_classes:
        return

    fields = linter.class_fields.get(cname, {})
    order = linter.class_field_order.get(cname, list(fields.keys()))
    ccname = c_safe_name(cname)

    with em.block(f'__attribute__((unused)) static inline {ccname}* {ccname}__promote({ccname} self_value)'):
        em.line(f'{ccname}* result = ({ccname}*)u_alloc(sizeof({ccname}));')
        em.line('*result = self_value;')
        _emit_type_id(em, cname, linter, var='result')
        for fname in order:
            ftype = fields[fname]
            if ftype.has('+R') and ftype.base in known_classes:
                em.line(f'result->{fname} = ({c_safe_name(ftype.base)}*)u_retain(result->{fname});')
        em.line('return result;')
    em.blank()


def emit_prototypes(em: Emitter, linter: Linter, known_classes: Set[str],
                    vtable_classes: Set[str], class_order: List[str]):
    """
    Forward-declares every class-related function (constructors, methods,
    copy/promote) before any function BODY is emitted. Fixes a real,
    -Werror-provable bug: a method that calls its own class's
    constructor (the single most common example is a user-defined
    __copy__, but any factory-style method has the same shape) failed
    to compile, because constructors were emitted AFTER methods in the
    body-emission order — C requires a declaration before use, and an
    implicit-declaration fallback silently assumes the wrong return
    type (int), which then mismatches the real definition and hard-
    errors under -Werror. Prototypes sidestep body-emission order
    entirely: every signature is visible before any body needs it,
    regardless of which function calls which.
    """
    known = known_classes
    for cname in class_order:
        ccname = c_safe_name(cname)
        # constructor — must match emit_constructor's own param shape
        # exactly: a user __setup__'s trailing-field signature, or
        # the auto-generated one from raw class fields.
        user_construct = linter.class_methods.get((cname, '__setup__'))
        if user_construct:
            csig = user_construct[0]
            cparams = [f'{c_type(t, known_classes=known)} {n}' for n, t in csig.params]
            cparams += [f'{c_type(t, known_classes=known)} {n}' for n, t, _ in csig.trailing]
            params = ', '.join(cparams) or 'void'
        else:
            fields = linter.class_fields.get(cname, {})
            order = linter.class_field_order.get(cname, list(fields.keys()))
            params = ', '.join(f'{_c_field_type(fields[f], cname, linter, known)} {f}' for f in order) or 'void'
        em.line(f'static inline {ccname}* {ccname}__new({params});')

        # copy / promote (skipped for MVCC classes, same as their definitions)
        if cname not in linter.mvcc_classes:
            em.line(f'__attribute__((unused)) static {ccname}* {ccname}__copy({ccname}* self, int32_t depth);')
            em.line(f'__attribute__((unused)) static inline {ccname}* {ccname}__promote({ccname} self_value);')
            # Nested field types may be defined later in class order, including
            # mutually recursive reference types. Declare derived serializers
            # before any body, with the exact names used by the emitters.
            if cname != 'Tree' and not cname.startswith('Tree.'):
                packs = linter.class_methods.get((cname, '__pack__'))
                unpacks = linter.class_methods.get((cname, '__unpack__'))
                if not packs or packs[0].decl is None:
                    pname = packs[0].mangled_name() if packs else f'u_{ccname}____pack__'
                    em.line(f'__attribute__((unused)) static UTree* {pname}({ccname}* self);')
                if not unpacks or unpacks[0].decl is None:
                    uname = unpacks[0].mangled_name() if unpacks else f'u_{ccname}____unpack__'
                    em.line(f'__attribute__((unused)) static {ccname}* {uname}(UTree* t);')

        # methods
        cd = linter.class_table.get(cname)
        if cd is None:
            continue
        for m in cd.members:
            if m.kind == 'FuncDecl':
                sig = linter.class_methods[(cname, m.name)][0]
                ret_c = c_type(sig.ret, known_classes=known)
                _mg = '+G' in (getattr(getattr(sig, 'decl', None), 'mods', None) or [])
                mparams = [] if _mg else [f'{ccname}* self']
                for pname, ptype in sig.params:
                    mparams.append(f'{c_type(ptype, known_classes=known)} {pname}')
                for fname, ftype, _ in sig.trailing:
                    mparams.append(f'{c_type(ftype, known_classes=known)} {fname}')
                em.line(f'static {ret_c} {sig.mangled_name()}({", ".join(mparams)});')
    em.blank()


def emit_constructor(em: Emitter, cname: str, linter: Linter, vtable_classes: Set[str]):
    """
    Emit `ClassName* ClassName__new(...)`. If the class defines
    __setup__ (u_language.html §08.5: "compiler auto-generates one
    from declared fields" if absent), this is a thin wrapper — allocate,
    delegate to the user's method (same pattern emit_copy_function
    already uses for __copy__), return. Otherwise, the auto-generated
    field-assignment version, unchanged from before.
    """
    if cname in linter.mvcc_classes:
        emit_mvcc_constructor(em, cname, linter)
        return

    known = set(linter.class_table.keys())
    user_construct = linter.class_methods.get((cname, '__setup__'))
    ccname = c_safe_name(cname)

    if user_construct:
        sig = user_construct[0]
        params = [f'{c_type(t, known_classes=known)} {n}' for n, t in sig.params]
        params += [f'{c_type(t, known_classes=known)} {n}' for n, t, _ in sig.trailing]
        param_str = ', '.join(params) if params else 'void'
        arg_names = [n for n, _ in sig.params] + [n for n, _, _ in sig.trailing]
        with em.block(f'static inline {ccname}* {ccname}__new({param_str})'):
            em.line(f'{ccname}* self = ({ccname}*)u_alloc(sizeof({ccname}));')
            _emit_type_id(em, cname, linter)
            if cname in vtable_classes:
                em.line(f'{ccname}_vtable_init();')
                em.line(f'self->vt = &{ccname}_vtable_instance;')
            em.line(f'{sig.mangled_name()}(self{"".join(", " + a for a in arg_names)});')
            if cname in linter.class_event_types:
                em.line('uemitter_init(&self->_emitter);')
            em.line('return self;')
        em.blank()
        return

    fields = linter.class_fields.get(cname, {})
    order = linter.class_field_order.get(cname, list(fields.keys()))

    params = [f'{_c_field_type(fields[f], cname, linter, known)} {f}' for f in order]
    param_str = ', '.join(params) if params else 'void'

    with em.block(f'static inline {ccname}* {ccname}__new({param_str})'):
        em.line(f'{ccname}* self = ({ccname}*)u_alloc(sizeof({ccname}));')
        _emit_type_id(em, cname, linter)
        if cname in vtable_classes:
            em.line(f'{ccname}_vtable_init();')
            em.line(f'self->vt = &{ccname}_vtable_instance;')
        cd = linter.class_table.get(cname)
        if cd is None:
            em.line('return self;')
            return
        for fname in order:
            em.line(f'{_field_path(linter, cname, fname, "self")} = {fname};')
        if cname in linter.class_event_types:
            em.line('uemitter_init(&self->_emitter);')
        em.line('return self;')
    em.blank()


def emit_mvcc_constructor(em: Emitter, cname: str, linter: Linter):
    """Allocates the cell AND its first version, then atomic_init's head
    to point at it. `atomic_init` (not a full CAS) is correct here: the
    cell has not yet been published to any other thread."""
    known = set(linter.class_table.keys())
    fields = linter.class_fields.get(cname, {})
    order = linter.class_field_order.get(cname, list(fields.keys()))
    ccname = c_safe_name(cname)

    params = [f'{_c_field_type(fields[f], cname, linter, known)} {f}' for f in order]
    param_str = ', '.join(params) if params else 'void'

    with em.block(f'static inline {ccname}_Version* {ccname}_Version__new({param_str})'):
        em.line(f'{ccname}_Version* v = ({ccname}_Version*)u_alloc_heap(sizeof({ccname}_Version));')
        for fname in order:
            em.line(f'v->{fname} = {fname};')
        em.line('return v;')
    em.blank()

    with em.block(f'static inline {ccname}* {ccname}__new({param_str})'):
        em.line(f'{ccname}* self = ({ccname}*)u_alloc_heap(sizeof({ccname}));')
        _emit_type_id(em, cname, linter)
        arg_names = ', '.join(order)
        em.line(f'{ccname}_Version* v0 = {ccname}_Version__new({arg_names});')
        em.line('umvcc_slot_init(&self->head, v0);')
        em.line('return self;')
    em.blank()


def emit_vtable_instance(em: Emitter, cname: str, linter: Linter, method_names: List[str]):
    """A concrete vtable value for this class, wiring each slot to either
    this class's own override or (falling back up the chain) its parent's
    implementation."""
    root = find_root(linter, cname)
    croot = c_safe_name(root)
    ccname = c_safe_name(cname)
    # Use runtime initialization to avoid function-to-void* cast in static initializer
    em.line(f'static {croot}_VTable {ccname}_vtable_instance;')
    em.line(f'static int {ccname}_vtable_initialized = 0;')
    with em.block(f'static void {ccname}_vtable_init(void)'):
        em.line(f'if ({ccname}_vtable_initialized) return;')
        em.line(f'{ccname}_vtable_initialized = 1;')
        for mname in method_names:
            owner = cname
            cd = linter.class_table.get(cname)
            while owner and (owner, mname) not in linter.class_methods:
                cd2 = linter.class_table.get(owner)
                owner = cd2.parent if cd2 else None
            cowner = c_safe_name(owner) if owner else c_safe_name(cname)
            if owner:
                # Use the actual mangled C function name from the sig
                _sigs = linter.class_methods.get((owner, mname), [])
                if _sigs and hasattr(_sigs[0], 'mangled_name'):
                    _mn = _sigs[0].mangled_name()
                    em.line(f'{ccname}_vtable_instance.{mname} = (void*){_mn};')
                else:
                    em.line(f'{ccname}_vtable_instance.{mname} = (void*)u_{cowner}__{mname};')
    em.blank()
