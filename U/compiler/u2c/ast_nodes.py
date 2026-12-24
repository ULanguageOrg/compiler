"""
u2c.ast_nodes — AST node dataclasses and the ModType value type.

ModType is the load-bearing type: every declaration, parameter, and
inferred expression type in U is a (base_name, modifier_set) pair, and
the linter's overload resolution and the codegen's C-type mapping both
key off it directly.
"""

from dataclasses import dataclass, field
from typing import List, Optional


def is_gpu_flat_policy(policy: str | None) -> bool:
    if policy is None:
        return False
    return ModType.gpu_flat_policy(policy)


@dataclass
class ModType:
    """A U type: base type name + modifier set, e.g. Point('+R','+M')."""
    base: str = ''
    mods: List[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        if self.base == 'U':
            self.base = 'U32'
        # Keep the bootstrap value type independent of module helper bindings.
        index = 0
        while index < len(self.mods):
            mod = self.mods[index]
            if ',' in mod and mod.startswith('+R(') and mod.endswith(')') and ModType.gpu_flat_policy(mod[3:-1]):
                normalized: List[str] = []
                for candidate in self.mods:
                    if ',' in candidate and candidate.startswith('+R(') and candidate.endswith(')') and ModType.gpu_flat_policy(candidate[3:-1]):
                        normalized.append('+R(GPU,Flat)')
                    else:
                        normalized.append(candidate)
                self.mods = normalized
                break
            index += 1

    @staticmethod
    def gpu_policy_word_end(policy: str, start: int, word: str) -> int:
        size = len(policy)
        if start < 0 or start > size:
            return -1
        while start < size and policy[start] in ' \t\r\n':
            start += 1
        index = 0
        while index < len(word):
            if start >= size or policy[start] != word[index]:
                return -1
            start += 1
            index += 1
        while start < size and policy[start] in ' \t\r\n':
            start += 1
        return start

    @staticmethod
    def gpu_flat_policy(policy: str) -> bool:
        first = ModType.gpu_policy_word_end(policy,0,'GPU')
        if first >= 0 and first < len(policy) and policy[first] == ',':
            return ModType.gpu_policy_word_end(policy,first+1,'Flat') == len(policy)
        first = ModType.gpu_policy_word_end(policy,0,'Flat')
        if first >= 0 and first < len(policy) and policy[first] == ',':
            return ModType.gpu_policy_word_end(policy,first+1,'GPU') == len(policy)
        return False

    def has(self, m: str) -> bool:
        for mm in self.mods:
            if mm == m:
                return True
            if mm.startswith(m + '('):
                return True
        return False

    def without(self, m: str) -> 'ModType':
        return ModType(self.base, [mm for mm in self.mods if not (mm == m or mm.startswith(m + '('))])

    def policy_of(self, m: str) -> Optional[str]:
        """Return the policy argument of a modifier, e.g. 'MVCC' for +M(MVCC).

        Scans ALL modifiers. It used to return None the moment it saw the BARE
        form -- but u_language.html writes both together:
            state: Config +R +M +M(MVCC) = Config()
        so `+M` came first and the policy was reported as absent. Any mod list
        following the spec's own example lost its policy.
        """
        for mm in self.mods:
            if mm.startswith(m + '(') and mm.endswith(')'):
                return mm[len(m) + 1:-1]
        return None

    def canonical_mods(self) -> List[str]:
        # Keep a fresh, sorted list of distinct modifiers. The simple
        # insertion loop also has a direct typed native representation.
        out: List[str] = []
        for mod in self.mods:
            if mod not in out:
                out.append(mod)
                pos = len(out) - 1
                while pos > 0 and out[pos] < out[pos - 1]:
                    prior = out[pos - 1]
                    out[pos - 1] = out[pos]
                    out[pos] = prior
                    pos -= 1
        return out

    def __repr__(self) -> str:
        return self.base + ''.join(self.canonical_mods())

    @staticmethod
    def parse(s: str) -> 'ModType':
        """
        Inverse of __repr__: re-split a string like 'I-M' or 'Point+R+M'
        back into (base, mods). Needed because list/map/set element
        types are stored as the bracket-interior STRING (e.g. the base
        of `[I-M]` is literally the string '[I-M]', and list_elem_type
        extracts 'I-M' as a plain string) — code that then does
        `ModType(base=elem)` without going through this parser loses
        the modifier entirely, silently treating 'I-M' as an opaque
        (and nonexistent) C type name instead of I with -M. Found by
        checking `[I]-M` vs `[I-M]` end to end, not by inspection.
        """
        # Match the old regex exactly, without a native regex dependency.
        # An unclosed policy suffix is left in the base, as before.
        mods: List[str] = []
        base = ''
        pos = 0
        size = len(s)
        while pos < size:
            if pos + 1 < size and s[pos] in '+-' and s[pos + 1] in 'RMNVCAFWG':
                end = pos + 2
                if end < size and s[end] == '(':
                    close = end + 1
                    while close < size and s[close] != ')':
                        close += 1
                    if close < size:
                        end = close + 1
                mods.append(s[pos:end])
                pos = end
            else:
                base += s[pos]
                pos += 1
        return ModType(base=base.strip(), mods=mods)

    def __eq__(self, other: object) -> bool:
        return isinstance(other, ModType) and self.base == other.base and self.same_modifiers(other)

    def same_modifiers(self, other: 'ModType') -> bool:
        for mod in self.mods:
            if mod not in other.mods:
                return False
        for candidate in other.mods:
            if candidate not in self.mods:
                return False
        return True

    def __hash__(self) -> int:
        # Hash is an implementation detail, not the Python process's
        # randomized tuple hash. Equal ModTypes must hash identically.
        # Bounded arithmetic keeps the portable bootstrap hash in I32.
        text = self.__repr__()
        value = 0
        pos = 0
        while pos < len(text):
            value = (value * 31 + ord(text[pos])) % 67108859
            pos += 1
        return value


@dataclass
class Node:
    kind: str = ''
    line: int = 0
    col: int = 0
    # Parser metadata is excluded from constructor, repr and structural equality.
    _raw: bool = field(default=False, init=False, repr=False, compare=False)


@dataclass
class Block(Node):
    """A statement sequence in an expression position, distinct from a list value."""
    kind: str = 'Block'
    body: list[Node | None] = field(default_factory=list)


def expression_statements(node: Node | None) -> list[Node | None]:
    """View an expression or Block as statements without copying its children."""
    if isinstance(node, Block):
        return node.body
    return [node]


@dataclass
class Program(Node):
    kind: str = 'Program'
    body: list[Node | None] = field(default_factory=list)


@dataclass
class FuncDecl(Node):
    kind: str = 'FuncDecl'
    name: str = ''
    # `f name[T](...)` / `z f getter[T_Out](...)`. ClassDecl has had this since
    # generics landed for `d Box[T]`; FuncDecl did not, so the function form
    # did not parse at all.
    type_params: List[str] = field(default_factory=list)   # ['T'] / ['K', 'V']
    params: List[tuple[str, ModType]] = field(default_factory=list)       # [(name, ModType)]
    trailing: List[tuple[str, ModType, Node | None]] = field(default_factory=list)      # [(name, ModType, default_or_None)]
    ret: Optional[ModType] = None
    body: list[Node | None] = field(default_factory=list)
    is_async: bool = False
    is_compiletime: bool = False
    error_types: List[str] = field(default_factory=list)   # declared ! ErrType ! ErrType2 ...
                                                         # (checked-exception-style declaration,
                                                         # u_language.html §13) — names only for
                                                         # now; not yet enforced by the linter.
    mods: List[str] = field(default_factory=list)          # function modifiers: +G, +C, +D, +V, etc.
    event_types: List[str] = field(default_factory=list, init=False, repr=False, compare=False)
    is_ai: bool = field(default=False, init=False, repr=False, compare=False)
    is_abstract: bool = field(default=False, init=False, repr=False, compare=False)


@dataclass
class ClassDecl(Node):
    kind: str = 'ClassDecl'
    name: str = ''
    parent: Optional[str] = None
    interfaces: List[str] = field(default_factory=list)  # comma-separated after parent
    event_types: List[str] = field(default_factory=list)  # d Foo +W !EventType !EventType2
    mods: List[str] = field(default_factory=list)
    members: list[Node | None] = field(default_factory=list)
    # Type-alias support (u_language.html §07.x): `d Foo : Bar` with no
    # body, or `d Foo : Bar | Baz | S`, declares Foo as a transparent
    # alias for the target type/union rather than a subclass. alias_target
    # is the target's name, or a '|'-joined union string.
    is_alias: bool = False
    alias_target: Optional[str] = None
    # Generic type parameters: `d Box[Elem]` -> ['Elem']. Registered by
    # the linter as valid type names within the class body so that field
    # and method signatures may reference them.
    type_params: List[str] = field(default_factory=list)
    parent_type_args: List[str] = field(default_factory=list, init=False, repr=False, compare=False)


@dataclass
class VarDecl(Node):
    kind: str = 'VarDecl'
    name: str = ''
    typ: Optional[ModType] = None
    init: Node | None = None


@dataclass
class Assignment(Node):
    kind: str = 'Assignment'
    lhs: Node | None = None
    rhs: Node | None = None
    force_materialize: bool = field(default=False, init=False, repr=False, compare=False)


@dataclass
class Return(Node):
    kind: str = 'Return'
    expr: Node | None = None


@dataclass
class ExprStmt(Node):
    kind: str = 'ExprStmt'
    expr: Node | None = None


@dataclass
class Ternary(Node):
    kind: str = 'Ternary'
    cond: Node | None = None
    then: Node | None = None
    else_: Node | None = None


@dataclass
class NullCoalesce(Node):
    kind: str = 'NullCoalesce'
    left: Node | None = None
    right: Node | None = None


@dataclass
class Guard(Node):
    kind: str = 'Guard'
    left: Node | None = None
    right: Node | None = None


@dataclass
class Fallback(Node):
    kind: str = 'Fallback'
    left: Node | None = None
    right: Node | None = None


@dataclass
class ErrorFallback(Node):
    """expr x fallback — catch any error, substitute fallback value.
    Also handles: (block) x fallback for block-level try/catch."""
    kind: str = 'ErrorFallback'
    expr: Node | None = None       # the expression or block that might throw
    fallback: Node | None = None   # the fallback value (must be same type as expr)


@dataclass
class ErrorDispatch(Node):
    """expr x.on((err: Type) => val, ...) — typed dispatch with per-type fallbacks.
    Each handler must return the same type as expr."""
    kind: str = 'ErrorDispatch'
    expr: Node | None = None             # the expression that might throw
    handlers: list[Node | None] = field(default_factory=list)  # lambda handlers


@dataclass
class Call(Node):
    kind: str = 'Call'
    func: Node | None = None
    args: list[Node | None] = field(default_factory=list)
    loud: bool = False   # .on!(...) — intentionally-infinite acknowledgment
    named_args: dict[str, Node | None] = field(default_factory=dict, init=False, repr=False, compare=False)
    explicit_z: bool = field(default=False, init=False, repr=False, compare=False)


@dataclass
class Lambda(Node):
    kind: str = 'Lambda'
    params: "List[str | tuple[str, ModType] | ListDestructure]" = field(default_factory=list)
    body: Node | None = None
    mods: List[str] = field(default_factory=list)   # e.g. ['+V'] for a f+V handler


@dataclass
class Member(Node):
    kind: str = 'Member'
    obj: Node | None = None
    attr: str = ''
    optional: bool = False


@dataclass
class BinOp(Node):
    kind: str = 'BinOp'
    op: str = ''
    left: Node | None = None
    right: Node | None = None


@dataclass
class Literal(Node):
    kind: str = 'Literal'
    value: str | int | float | bool | list[Node | None] | None = None
    typ: str = ''
    ascii: bool = False     # True for single-quoted '...' — compile-time ASCII guarantee,
                            # enables implicit [B] conversion and optimized comparisons.


@dataclass
class Identifier(Node):
    kind: str = 'Identifier'
    name: str = ''


@dataclass
class AsyncCall(Node):
    kind: str = 'AsyncCall'
    expr: Node | None = None


@dataclass
class AsyncYield(Node):
    """
    a;  — cooperative yield to the scheduler, only valid inside an a-f
    function. a 5 — timed variant (literal ms only), ms field set.
    Distinct from Wield (w, generator value-yield): this yields no value,
    it just hands control back to the scheduler at a suspend point. Per
    u_language.html's async section, this is ALSO the point where the
    compiler would insert copies of -R+M parent-frame captures held by a
    closure — not yet implemented here; see codegen/fibers.py's docstring
    for why that's scoped to a future sprint (async lambdas aren't a
    first-class suspend construct yet, only named a-f functions are).
    """
    kind: str = 'AsyncYield'
    ms: Node | int | None = None


@dataclass
class WieldAccess(Node):
    """w(context) — access the generator stream of a +W object."""
    kind: str = 'WieldAccess'
    context: Node | None = None

@dataclass
class Wield(Node):
    kind: str = 'Wield'
    expr: Node | None = None


@dataclass
class ErrorThrow(Node):
    """
    e ErrType(field: value, field2: value2) — u_language.html §13: throws
    at the definition site. Fields are NAMED (matching how error types are
    themselves classes: `d NetworkError : BaseError { msg: S, code: I }`),
    same convention as a class construction call's trailing map — not a
    flat positional-argument list. `pairs` holds (name, value) tuples.
    """
    kind: str = 'ErrorThrow'
    typ: str = ''
    pairs: List[tuple[str | None, Node | None]] = field(default_factory=list)   # [(field_name: str, value_expr)]


@dataclass
class Import(Node):
    kind: str = 'Import'
    module: str = ''
    items: List[str] = field(default_factory=list)
    scoped_body: list[Node | None] = field(default_factory=list)  # for o Mod ( ... ) scoped imports
    # o "github.com/u-lang/math" / o "./utils" -- a package path rather than a
    # dotted namespace. u_language.html, "External packages".
    is_package: bool = False
    connection: Optional[str] = field(default=None, init=False, repr=False, compare=False)

@dataclass
class Export(Node):
    """o Name => (...) export block, or o => d Name fused declare-and-export."""
    kind: str = 'Export'
    name: str = ''
    decl: Node | None = None      # for o => d Name — the class/func declaration
    body: list[Node | None] = field(default_factory=list)  # for o Name => ( ... ) export block
    # for o => { evens, Stack } — export a list of already-declared names.
    # u_language.html's keywords demo uses exactly this form.
    items: List[str] = field(default_factory=list)


@dataclass
class Range(Node):
    kind: str = 'Range'
    start: Node | None = None
    end: Node | None = None
    inclusive: bool = True
    step: Node | None = None
    infinite: bool = False   # [a..w] — w in bound position is infinity


@dataclass
class Interp(Node):
    """An interpolated string: "hi {name}, you are {age}".

    `parts` alternates literal text and PARSED expression nodes. Building the
    children at parse time is the whole point: the linter then walks and types
    them like any other expression. The previous design regex-matched the
    placeholder inside CODEGEN, where the linter's expr_types has no entry for
    the node and its scope is long gone -- so nothing could be typed, every
    placeholder fell through to "emit the raw C expression", and only strings
    survived that (an int32_t handed to u_str_concat as a char* segfaults).
    """
    kind: str = 'Interp'
    parts: List[str | Node] | None = None      # [str | Node, ...]


@dataclass
class TemplateLiteral(Node):
    kind: str = 'TemplateLiteral'
    tag: str = ''
    content: str = ''
    parts: List[str | Node] = field(default_factory=list)  # [str, Node, ...] interpolation
    # u_language.html: "Flags appear as a suffix after the closing backtick"
    #     email = regex`[a-z]+@[a-z]+\\.[a-z]+`i
    flags: str = ''
    invoked: bool = field(default=False, init=False, repr=False, compare=False)
    connection: Optional[str] = field(default=None, init=False, repr=False, compare=False)


@dataclass
class CopyExpr(Node):
    """
    c prefix operator — see u_language.html's copy section:
      c expr          -> target_mod=None   (shallow copy)
      c+R expr        -> target_mod='+R'   (copy to heap)
      c+R(GPU) expr   -> target_mod='+R(GPU)' (copy to GPU device memory)
      c+M(MVCC) expr  -> target_mod='+M(MVCC)' (copy into shared MVCC object)
    """
    kind: str = 'CopyExpr'
    obj: Node | None = None
    target_mod: str | None = None   # None (shallow) or a modifier string like '+R'
    depth: int = 1


@dataclass
class TypeTest(Node):
    """
    Type.i(expr) — runtime type test (u_language.html §07.5). Returns L.
    True if expr's runtime type IS-A `type_name` (the type itself or any
    subtype). `type_name` is the dotted type path being tested against
    (e.g. "Shape.Circle"); `value` is the expression whose runtime type
    is checked. A call rather than an operator, deliberately, to signal
    that this is a genuine runtime check (a polymorphic reference's
    dynamic type isn't knowable at compile time). Named `i` for "is-a" —
    a reserved built-in method name (like `c` for copy), whose meaning
    is fixed by the receiver being a type: `Foo.i(x)` asks whether x
    is-a Foo.
    """
    kind: str = 'TypeTest'
    type_name: str = ''
    value: Node | None = None


@dataclass
class MapLiteral(Node):
    """{} empty map, {a,b} shorthand/set, {k:v,...} map/struct literal."""
    kind: str = 'MapLiteral'
    pairs: List[tuple[Node | None, Node | None]] = field(default_factory=list)   # [(key_node, value_node_or_None)]
    is_set: bool = False
    from_shorthand: bool = False
    elements: List[Node | None] = field(default_factory=list)

@dataclass
class Spread(Node):
    """...expr — spread/splat inside a map or list literal."""
    kind: str = 'Spread'
    expr: Node | None = None

@dataclass
class ErrorHandler(Node):
    """e.on(policy1, policy2, ...) — register typed error handler policies."""
    kind: str = 'ErrorHandler'
    policies: list[Node | None] = field(default_factory=list)


@dataclass
class Patch(Node):
    """obj << { field: val, ... } — the MVCC write operator. Builds one
    new full version of `target` with the given fields overlaid on the
    current version, then CAS-swaps the object's head pointer. This is
    the ONLY legal write to a +M(MVCC) object — see linter.py's
    check_Assignment, which rejects plain `obj.field = x` on such values."""
    kind: str = 'Patch'
    target: Node | None = None
    fields: Node | None = None   # a MapLiteral (is_set=False)

@dataclass
class Destructure(Node):
    """{x, y, z} = expr — destructuring assignment. Extracts named fields
    from the RHS struct/object into local variables."""
    kind: str = 'Destructure'
    names: List[str] | None = None    # list of field names to extract
    rhs: Node | None = None       # expression to destructure


@dataclass
class ListDestructure(Node):
    """[a, b] = expr - list destructuring with positional assignment."""
    kind: str = 'ListDestructure'
    names: List[str] | None = None
    rhs: Node | None = None

@dataclass
class TransactionBlock(Node):
    """<< ( ... ) — MVCC transaction block. Groups multiple << patches
    into one atomic commit. Inside the block: only -C -D (pure,
    deterministic) calls allowed; no `a` (async); every << is buffered;
    at `)` all version checks run and either all patches commit or the
    entire block retries. `e Rollback(...)` exits without committing."""
    kind: str = 'TransactionBlock'
    body: list[Node | None] | None = None   # list of statements (Assignment, Patch, Call, etc.)

@dataclass
class EventHandler(Node):
    """e.on(handler, ...) — event subscription. Registers handlers on the
    enclosing event source. Distinct from ErrorHandler (x.on), which
    catches exceptions."""
    kind: str = 'EventHandler'
    handlers: list[Node | None] | None = None   # list of handler expressions (lambdas)
