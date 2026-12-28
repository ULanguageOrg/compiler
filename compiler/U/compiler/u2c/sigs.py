"""
u2c.sigs — the function-signature registry shared by the linter and codegen.

A FuncSig is the resolved, checked shape of one overload of one function
or method: its positional parameters, its optional trailing named-field
block (with defaults), and its return type. The linter builds these in a
collection pass before checking bodies (so forward references and mutual
recursion work), and the codegen walks the same table to pick mangled C
names and struct layouts.
"""

from dataclasses import dataclass, field
from typing import List, Optional, Tuple

from .ast_nodes import ModType, FuncDecl, Node

# u_language.html's type table:
#   "All primitive types are single uppercase letters. WIDTH SPECIFIERS SUFFIX
#    THE LETTER. No verbosity — I not int32_t."
#     I  Signed integer    I8 I16 I32 I64      42 -7 0xff
#     U  Unsigned integer  U8 U16 U32 U64      255u 0b1010u
#     R  Float (number)    R32 R64             3.14 1.0e-9
#
# NONE of the widths existed until t6b. `R32` appears 32 times in the spec --
# it is all over the vectorization examples ([[R32+V]], matmul's signature) --
# and `I8` is the entire schema argument: Qbix generates
#     beforeSet_readLevel: if ($value < -128 or $value > 127) throw ...
# on EVERY assignment, forever, because PHP cannot prove the range. U's answer
# is `readLevel: I8` -- one declaration, checked at the boundary. Every schema
# turn (8-15) rests on it.
#
# `I` is I32 and `R` is R64: the bare letter is the common width, which is what
# "no verbosity" means -- you write I, not int32_t, and I8 only when you mean 8.
WIDTH_TYPES = {'I8', 'I16', 'I32', 'I64',
               'U8', 'U16', 'U32', 'U64',
               'R32', 'R64'}
SCALAR_TYPES = {'I', 'U', 'R', 'S', 'L', 'B', 'D', 'Q'} | WIDTH_TYPES

# Tree -- THE one untyped type. u_language.html says __pack__ produces
# "format-agnostic plain data" and then types it `{S: JsonValue}`: a type named
# after a FORMAT, in the API whose whole point is that it is not one. Greg:
# "since it *is* a Tree, then let's use Tree... our general purpose way to
# interact with web, blockchain, signing, etc."
#
# And JsonValue cannot do the job: JSON's number is a float64, protobuf has
# int64. `Tree` IS {S: Tree.Value}, so it is ordered for free (Map's insertion
# order is "a language guarantee, not an implementation detail"), and its
# leaves are U's types, not JSON's -- Int is I64, and Bytes exists.
#
# Both names are BUILT-IN, not user classes, so they must be nameable in a
# signature without being declared. Neither is a SCALAR (Tree.Value is a tagged
# union over scalars, lists and nodes), which is why they live here rather than
# in SCALAR_TYPES -- putting them there would let them through checks that
# assume a scalar's C representation.
#
# `JsonValue` is RETIRED. It is not kept as an alias: two names for one concept
# is the bug class this project has hit most.
BUILTIN_TYPES = {'Tree', 'Tree.Value', 'PyTextIndex', 'PyJson', 'PyTextFile'}

# ── Template tags ──────────────────────────────────────────────────────
#
# THE TAG IS THE CLASS NAME. u_language.html states both halves and they only
# fit together this way:
#
#   "Template literals are literals. The tag must appear literally at the call
#    site — not stored in a variable, not passed as a parameter."
#   "You cannot construct Html without html``."
#
# A tag is (a) a literal, not an expression, and (b) the ONLY constructor for
# its class. So it is a constructor, and every constructor in U is capitalised:
#
#     User({name: "x"})       // construct a User
#     HTML`<b>x</b>`          // construct an HTML
#
# Same shape, different bracket. That makes the spec's sentence a tautology
# rather than a rule to memorise, and it kills a real ambiguity -- `sql(x)` (a
# call) and `sql`x`` (a tag) used to be the same identifier doing two things.
#
# CASE: an acronym is ALL CAPS; a word is PascalCase.
#   acronyms  HTML SQL CSS URL SVG JSON        (6)
#   words     Regex Markdown Shell Dataframe Protobuf Command GraphQL
#
# The old lowercase set was 14 tags of which 8 were not in U.html at all --
# they came from the STANDARD LIBRARY (Df.u, Gql.u, Proto.u, Json.u, ...), so
# they are real. Two were genuinely ours: `msg` (no module, no spec -- dropped)
# and `shell` (the spec spells it `sh`; the module is Shell -- so Shell it is).
#
# Renames, each forced by something that already said so:
#   Proto -> Protobuf    the SPEC says "Protobuf.encode(obj)" x4
#   Gql   -> GraphQL     Gql.u's own line 1 says "compile-time GraphQL"
#   Df    -> Dataframe   Df.u's own line 1 says "compile-time dataframe"
#   Md    -> Markdown    a word, spelled out
#   Sh    -> Shell       ditto
TEMPLATE_TAGS = {
    # acronyms -- ALL CAPS
    'HTML', 'SQL', 'CSS', 'URL', 'SVG', 'JSON', 'JS',
    # words -- PascalCase
    'Regex', 'Markdown', 'Shell', 'Dataframe', 'Protobuf', 'Command', 'GraphQL',
    'Handlebars', 'Config',
}

# The tag IS the class, so this map is the identity. It is kept as a map
# because callers ask "what type does this tag produce?" and that question
# should not depend on knowing they are the same -- if a tag ever needs to
# produce a different type, this is where it goes.
# Stable insertion order for deterministic bootstrap and diagnostics.
TAG_RETURN_TYPE = {t: t for t in sorted(TEMPLATE_TAGS)}


@dataclass
class FrameInfo:
    """
    Everything codegen needs to emit the frame struct + switch-dispatched
    state machine for one a-f (or +W generator) function — see
    implementation.html §02. Built once by the linter's
    collect_frame_functions pass, consumed by codegen/fibers.py.
    """
    func_name: str
    locals: List[Tuple[str, ModType]]     # every param + declared local, in declaration order
    segments: List[list[Node | list | None]]                   # body split at each Wield: segments[i] is state i's statements
    yield_type: Optional[ModType] = None   # type of the value passed to `w` (None if no suspend points)
    unsupported_nested_wield: bool = False # True if a Wield was found outside the top-level statement list
    fork_locals: dict[str, str] = field(default_factory=dict)  # local_name -> forked function's name, for
                                                        # `pending: T+A = a other_fn(...)` declared
                                                        # inside this function — the field's REAL C
                                                        # type is `{other_fn}_Frame*`, not derivable
                                                        # from the declared +A type alone (a ModType
                                                        # doesn't know WHICH function produced it).


@dataclass
class FuncSig:
    decl: Optional[FuncDecl]
    name: str
    params: List[Tuple[str, ModType]]
    trailing: List[Tuple[str, ModType, Node | list | None]]
    ret: ModType
    is_async: bool = False
    owner_class: Optional[str] = None
    error_types: List[str] = field(default_factory=list)
    parent_func: Optional[str] = None  # hierarchical name of enclosing function

    def mangled_name(self) -> str:
        """Deterministic C-safe name for this overload.

        Nested functions get a hierarchical name derived from their
        parent: ``u_outer__inner`` (or ``u_Cls__outer__inner`` when the
        parent is a method).  The ``parent_func`` field already carries
        the *mangled* parent name (without the ``u_`` prefix), so we
        just prepend it.
        """
        prefix = ''
        owner = self.owner_class
        parent = self.parent_func
        if owner is not None:
            if owner != '':
                prefix = _c_safe(owner) + '__'
        if parent is not None:
            if parent != '':
                # parent_func is stored WITHOUT the 'u_' prefix.
                prefix = parent + '__'
        parts: List[str] = []
        for _, typ in self.params:
            parts.append(_c_safe(typ.base))
        suffix = '_'.join(parts)
        result = 'u_' + prefix + self.name
        if suffix != '':
            result += '__' + suffix
        return result


def _c_safe(base: str) -> str:
    result = ''
    pos = 0
    while pos < len(base):
        ch = base[pos]
        if ch.isalnum():
            result += ch
        else:
            result += '_'
        pos += 1
    return result
