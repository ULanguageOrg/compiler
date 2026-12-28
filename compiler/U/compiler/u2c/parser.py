"""
u2c.parser — recursive-descent parser producing the u2c.ast_nodes tree.

Grammar notes:
  - Assignment is parsed at the TOP of the expression grammar (not only at
    statement level) so that `(x = foo()) != none & (...)` — the guard
    pattern used throughout U for null-checked binding — parses correctly.
  - `{...}` is ambiguous between an empty set `{}`, an empty map `{:}`, a
    set literal `{a,b}`, and a map/struct literal `{k:v,...}`; resolved by
    one-token lookahead after the first parsed element.
  - Function parameter lists may end with a single trailing `{...}` block
    of named fields with optional defaults — this is U's typed replacement
    for **kwargs, parsed as part of the same parameter list.
"""
from __future__ import annotations

from typing import List
from dataclasses import dataclass

from .tokenizer import Token, TK_KW, TK_IDENT, TK_INT, TK_UINT, TK_FLOAT, TK_STR, TK_ASTR, TK_TEMPLATE, \
    TK_COMMENT, TK_OP, TK_NEWLINE, TK_INDENT, TK_DEDENT, TK_EOF, tokenize as _tok
from .int_text import hex_add, hex_subtract, hex_multiply
import os as _os
_TRANSPILED_PARSER = _os.environ.get('U_TRANSPILED') == '1'
from .ast_nodes import (
    Node, Block, ModType, Program, FuncDecl, ClassDecl, VarDecl, Assignment, Return, ExprStmt,
    Ternary, NullCoalesce, Guard, Fallback, Call, Lambda, Member, BinOp, Literal,
    Identifier, AsyncCall, Wield, WieldAccess, AsyncYield, ErrorThrow, ErrorHandler, ErrorFallback, ErrorDispatch, Import, Export, Range, TemplateLiteral,
    CopyExpr, TypeTest, MapLiteral, Spread, Patch,
 Interp, ListDestructure, TransactionBlock, Destructure,
)

# Binding power table for arithmetic/comparison operators, used by
# _parse_arith below via precedence climbing. NOTE: `<<` is
# deliberately excluded — it is U's MVCC patch operator
# (`obj << { field: val }`), parsed as a dedicated Patch statement,
# never a generic left-shift BinOp.
_BIN_PRECEDENCE: dict[str, int] = {
    '||': 1, '&&': 2,
    '..': 3,  # range: 0..10 — binds looser than comparison
    '==': 4, '!=': 4, '<': 4, '>': 4, '<=': 4, '>=': 4, '::': 4,
    '>>': 5, '~<': 5, '~>': 5,
    '+': 6, '-': 6,
    '*': 7, '/': 7, '%': 7, '@': 7,
    '**': 8, '^': 8, '~&': 8, '~|': 8, '~^': 8,
}
_RIGHT_ASSOC: set[str] = {'**', '^'}


def _desugar_compound_assignment(expr: Node, read_expr: Node | None,
                                 rhs: Node | None, op: str,
                                 line: int, col: int, op_line: int, op_col: int) -> Assignment:
    """Keep the lvalue distinct from the read-side expression in the AST.

    ``read_expr`` is reparsed from the same token slice as ``expr``. Parser
    outputs are typed trees, so this keeps the duplicate typed without a
    runtime reflection/deepcopy dependency.
    """
    return Assignment(line=line, col=col, lhs=expr,
                      rhs=BinOp(line=op_line, col=op_col, op=op,
                                left=read_expr, right=rhs))


def _modifier_prefix(text: str, signs: str, letters: str) -> bool:
    return len(text) >= 2 and text[0] in signs and text[1] in letters




@dataclass
class InterpChunk:
    text: str
    is_expression: bool
    is_raw: bool


def _scan_interp(text: str) -> list[InterpChunk]:
    """Typed placeholder scanner. Raw-ness is a tag, not a NUL byte."""
    parts: list[InterpChunk] = []
    buf = ''
    pos = 0
    size = len(text)
    while pos < size:
        width = 0
        if text[pos:pos + 3] == '{{{':
            width = 3
        elif text[pos:pos + 2] == '{{':
            width = 2
        if width == 0:
            buf += text[pos]
            pos += 1
            continue
        opening = '{{' if width == 2 else '{{{'
        closing = '}}' if width == 2 else '}}}'
        depth = 1
        cursor = pos + width
        while cursor < size and depth > 0:
            if text[cursor:cursor + width] == opening:
                depth += 1
                cursor += width
                continue
            if text[cursor:cursor + width] == closing:
                depth -= 1
                cursor += width
                continue
            cursor += 1
        if depth != 0:
            buf += text[pos]
            pos += 1
            continue
        parts.append(InterpChunk(buf, False, False))
        buf = ''
        parts.append(InterpChunk(text[pos + width:cursor - width], True, width == 3))
        pos = cursor
    parts.append(InterpChunk(buf, False, False))
    return parts


def _split_interp(text: str) -> list[InterpChunk]:
    r"""Split "a{{x}}b" into typed literal/expression chunks.

    THE placeholder scanner. Used by BOTH plain strings (_make_string) and
    templates (_parse_template_parts), so the two cannot drift apart -- they
    are the same idea and this codebase's most repeated bug is the same idea
    written twice.

    ── Why {{ }} and not { } ────────────────────────────────────────────────
    A single brace is LITERAL, always. `{ }` collided with the syntax of the
    very languages U interpolates into, and it was not a CSS-only problem:

        regex`\d{4}-\d{2}`          {4} is a QUANTIFIER   -> unwritable
        regex`a{2,3}`                 same
        css`body { color: red }`      { } is a RULE BLOCK   -> unwritable
        "cfg { a: 1 }"                a PLAIN STRING        -> SEGFAULT

    That last one is the decisive case: braces are not safe even in ordinary
    strings, which carry JSON, CSS, error text and code snippets. A split rule
    ({ } for strings, {{ }} for templates) was considered and rejected for
    exactly that reason.

    No heuristic can rescue `{ }`: "treat it as a placeholder only if it parses
    as an expression" fails because CSS declarations DO parse --
    `font-family: system-ui` is `font - family`. Measured, not assumed.

    So: {{ }} is the placeholder, everywhere. It is what Handlebars, Mustache,
    Jinja and Vue all converged on, for this same reason -- they embed in
    foreign syntax too. No target language uses `{{`.
    """
    # The private helper now exposes the scanner's tags. Raw expressions must
    # not be encoded by a NUL prefix that can leak into source text or output.
    return _scan_interp(text)


def _mk_call(call: Call, parser: Parser) -> Call:
    """Attach the named args parse_arglist just collected onto this Call.
    Named args live on the node (not in `args`) so every existing consumer
    that indexes args positionally keeps working unchanged."""
    named_args = parser._last_named_args
    call.named_args = named_args if named_args else {}
    parser._last_named_args = {}
    return call

def body_is_empty(b: list[Node | None] | None) -> bool:
    return b is None or len(b) == 0


class Parser:
    def __init__(self, tokens: List[Token]) -> None:
        self.tokens: List[Token] = tokens
        self.pos: int = 0
        self.errors: List[str] = []
        self._layout_indent_balance: int = 0  # INDENT/DEDENT balance for skip_layout
        self._in_bracket: bool = False
        self._stmt_col: int | None = None
        self._last_named_args: dict[str, Node | None] = {}

    # ── token stream helpers ────────────────────────────────────────────
    def peek_at(self, offset: int) -> 'Token | None':
        """Token at pos+offset, skipping nothing — None past the end."""
        p = self.pos + offset
        return self.tokens[p] if p < len(self.tokens) else None

    def _is_signal_comment(self, tok: Token) -> bool:
        """// break and // continue are loop-control signals, not comments.
        They must survive the comment-skip so the parser can turn them into
        AST nodes (Literal true / Literal none) that the three-signal
        codegen lowers to C break/continue."""
        return (tok.kind == TK_COMMENT
                and (tok.text_value().lstrip().startswith('// break')
                     or tok.text_value().lstrip().startswith('// continue')))

    def peek(self, offset: int = 0) -> Token:
        p = self.pos + offset
        while (p < len(self.tokens) and self.tokens[p].kind == TK_COMMENT
               and not self._is_signal_comment(self.tokens[p])):
            p += 1
        if p < len(self.tokens):
            return self.tokens[p]
        return Token(TK_EOF, None, 0, 0)

    def advance(self) -> Token:
        # peek skips ordinary comments without moving the cursor. Consume the
        # same prefix before advancing the returned token, so an inline block
        # comment cannot make an operator get parsed a second time.
        while (self.pos < len(self.tokens) and self.tokens[self.pos].kind == TK_COMMENT
               and not self._is_signal_comment(self.tokens[self.pos])):
            self.pos = self.pos + 1
        t = self.peek(0)
        self.pos = self.pos + 1
        while (self.pos < len(self.tokens) and self.tokens[self.pos].kind == TK_COMMENT
               and not self._is_signal_comment(self.tokens[self.pos])):
            self.pos = self.pos + 1
        return t

    def _op_at(self, offset: int, value: str) -> bool:
        token = self.peek_at(offset)
        if token is None:
            return False
        return token.kind == TK_OP and token.value == value

    def _layout_at(self, offset: int) -> bool:
        token = self.peek_at(offset)
        if token is None:
            return False
        return token.kind in (TK_NEWLINE, TK_DEDENT)

    def _clone_expression_tokens(self, start: int, end: int) -> Node | None:
        """Reparse a token span to make an independent, typed expression tree.

        This is used only for syntax that needs the expression in two AST
        positions, currently compound assignment. A parsed expression has no
        shared/cyclic children, so reparsing its original tokens preserves its
        node classes, fields, source locations, and parser-created metadata.
        The isolated parser also keeps its recovery state away from the main
        parser.
        """
        boundary: Token = self.tokens[end] if end < len(self.tokens) else self.peek(0)
        copied_tokens: List[Token] = []
        pos = start
        while pos < end:
            copied_tokens.append(self.tokens[pos])
            pos = pos + 1
        boundary_line: int = boundary.line
        boundary_col: int = boundary.col
        copied_tokens.append(Token(TK_EOF, None, boundary_line, boundary_col))
        parser = Parser(copied_tokens)
        parser._in_bracket = self._in_bracket
        parser._stmt_col = self._stmt_col
        parser._layout_indent_balance = self._layout_indent_balance
        return parser.parse_expr()


    def skip_newlines(self) -> None:
        while self.peek(0).kind == TK_NEWLINE or (self.peek(0).kind == TK_OP and self.peek(0).value == ';'):
            self.advance()

    def skip_layout(self) -> None:
        """
        Skip NEWLINE, INDENT, and DEDENT together. Only safe to call
        where indentation is NOT structurally meaningful — i.e. while
        scanning content already inside ( ), [ ], or { }. Outside such a
        context (ordinary statement-level parsing), INDENT/DEDENT define
        block structure and must NOT be skipped; use skip_newlines there.

        Without this, a multi-line parenthesized block like

            (x != none) & (
                foo(x)
            )

        leaves an INDENT token sitting right before `foo`, which no
        primary-expression branch recognizes — it falls through to the
        catch-all "unknown literal" case and silently replaces the
        entire block's content with a garbage placeholder. This is not
        a hypothetical: it was found by tracing why a passing linter
        test's Guard.right turned out to hold a meaningless Literal
        instead of the code actually written — the test only checked
        for zero lint errors, and a discarded/garbled body doesn't
        happen to trigger one, so the bug shipped silently.
        """
        # Track indent depth locally: only eat a DEDENT if a matching
        # INDENT was already eaten in THIS call.  A DEDENT without a
        # prior INDENT means we'd cross a structural block boundary
        # (e.g. exiting a method body) and must stop.
        local_indent_depth = 0
        while True:
            k = self.peek(0).kind
            if k == TK_NEWLINE or (k == TK_OP and self.peek(0).value == ';'):
                self.advance()
            elif k == TK_INDENT:
                local_indent_depth += 1
                self.advance()
            elif k == TK_DEDENT:
                if local_indent_depth > 0:
                    local_indent_depth -= 1
                    self.advance()
                else:
                    break  # structural DEDENT — don't eat it
            else:
                break

    def expect(self, kind: str, value: str | None=None) -> Token:
        self.skip_newlines()
        t = self.peek(0)
        if t.kind != kind or (value is not None and t.value != value):
            if not _TRANSPILED_PARSER:
                self.errors.append("Line " + str(t.line) + ": expected " + kind + "(" + repr(value) + "), got " + t.kind + "(" + repr(t.value) + ")")
            return t
        return self.advance()

    def match(self, kind: str, value: str | None=None) -> Token | None:
        t = self.peek(0)
        if t.kind == kind and (value is None or t.value == value):
            return self.advance()
        return None

    def match_op(self, *values: str) -> Token | None:
        t = self.peek(0)
        if t.kind == TK_OP and t.value in values:
            return self.advance()
        return None

    def match_one_op(self, value: str) -> Token | None:
        """Typed one-operator form used by the grammar; no vararg packing."""
        t = self.peek(0)
        if t.kind == TK_OP and t.value == value:
            return self.advance()
        return None

    # ── types ────────────────────────────────────────────────────────────
    def parse_type(self) -> ModType:
        t = self.peek(0)
        base: str = ""

        # `F(I)->I` — the SPEC's function type in PARAM position:
        #     f apply_twice(fn: F(I)->I, val: I) -> I
        #
        # Why `F` exists at all: inside a param list `fn: (I)->I` is ambiguous.
        # The parser sees `(I)` then `->` and cannot tell the PARAM's arrow from
        # the FUNCTION's return arrow — `f ff(fn: (I)->I, v: I) -> I` reads as
        # "param list ended, return type follows". The `F` disambiguates, which
        # is why the spec uses it in param position and the bare form elsewhere:
        #     greet: (S)->S = (name) => "Hello, " + name       // value
        #     f make_multiplier(factor: I): (I)->I             // return
        #     policy: (NetworkError)->()+R = (err) => retry(err)
        #
        # Normalized to the SAME base string as `(I->I)`, so there is one
        # representation downstream, not two. (t162's lesson: one parser, one
        # answer — a second implementation is always missing a rule.)
        if (t.kind == TK_IDENT and t.value == 'F'
                and self.peek(1).kind == TK_OP and self.peek(1).value == '('):
            self.advance()                       # F
            self.advance()                       # (
            function_types: list[ModType] = []
            while not (self.peek(0).kind == TK_OP and self.peek(0).value == ')'):
                if self.peek(0).kind == TK_EOF:
                    break
                function_types.append(self.parse_type())
                if (self.match_one_op(',') is None):
                    break
            self.expect(TK_OP, ')')
            self.expect(TK_OP, '->')
            function_ret = self.parse_type()
            function_base = "(" + self._format_types(function_types) + ")->" + function_ret.__repr__()
            return ModType(base=function_base, mods=self._parse_trailing_mods())

        if t.kind == TK_OP and t.value == '(':
            self.advance()
            # Function type, spec form: `( PARAMS -> RET )` with the arrow
            # INSIDE the parens and PARAMS possibly empty — e.g. `(->S)`,
            # `(I->I)`, `(()->())`. (Previously the grammar put the arrow
            # outside — `(params)->ret` — which rejected the spec's own
            # `(->S)+F` and `(()->())+F` forms; found by the feature
            # inventory probe.) Collect param types until '->' or ')'.
            group_types: list[ModType] = []
            while not (self.peek(0).kind == TK_OP and self.peek(0).text_value() in ('->', ')')):
                if self.peek(0).kind == TK_EOF:
                    break
                group_types.append(self.parse_type())
                if (self.match_one_op(',') is None):
                    break
            if self.peek(0).kind == TK_OP and self.peek(0).value == '->':
                self.advance()
                inner_ret = self.parse_type()
                self.expect(TK_OP, ')')
                group_base = "(" + self._format_types(group_types) + ")->" + inner_ret.__repr__()
                return ModType(base=group_base, mods=self._parse_trailing_mods())
            # No arrow: a parenthesized single type grouping, e.g. `(I)`.
            self.expect(TK_OP, ')')
            if (self.match_one_op('->') is not None):
                arrow_ret = self.parse_type()
                return ModType(base="(" + self._format_types(group_types) + ")->" + arrow_ret.__repr__(), mods=self._parse_trailing_mods())
            if len(group_types) == 1:
                group_inner = group_types[0]
                return ModType(base=group_inner.base,
                               mods=group_inner.mods + self._parse_trailing_mods())
            return ModType(base="(" + self._format_types(group_types) + ")",
                           mods=self._parse_trailing_mods())

        if t.kind == TK_OP and t.value == '[':
            self.advance()
            inner = self.parse_type()
            self.expect(TK_OP, ']')
            # Trailing modifiers after `]` describe the ARRAY ITSELF
            # (container-level: can this binding be reassigned/appended
            # to?), distinct from modifiers INSIDE the brackets which
            # describe the ELEMENT type. `[I]-M` (immutable list of I)
            # and `[I-M]` (mutable list of immutable I) are different
            # types — this was previously silently dropping the `-M` in
            # the first form entirely, found by testing them side by
            # side rather than assuming the existing parse was complete.
            return ModType(base="[" + inner.__repr__() + "]", mods=self._parse_trailing_mods())

        if t.kind == TK_OP and t.value == '{':
            self.advance()
            k = self.parse_type()
            if (self.match_one_op(':') is not None):
                v = self.parse_type()
                self.expect(TK_OP, '}')
                return ModType(base="{" + k.__repr__() + ":" + v.__repr__() + "}", mods=self._parse_trailing_mods())
            self.expect(TK_OP, '}')
            return ModType(base="{" + k.__repr__() + "}", mods=self._parse_trailing_mods())

        if t.kind == TK_IDENT or (t.kind == TK_KW and t.value == 'none'):
            base = self.advance().text_value()
            # Dotted type names (Shape.Circle, NetworkError.Transport.Timeout)
            # — the type-hierarchy / enum-replacement form. Previously only
            # the first segment was consumed, silently leaving `.Circle` to
            # corrupt whatever followed (an empty function body, a broken
            # field decl). Consume the whole dotted path here.
            while self.peek(0).kind == TK_OP and self.peek(0).value == '.':
                self.advance()
                base += '.' + self.expect(TK_IDENT, None).text_value()
            # S(n) — string with a maximum character length (plan.md §8b).
            #   publisherId: S(31)          // varchar(31)
            #   name:        S(255)
            #   content:     S(64K)         // 65,536 characters
            # The `()` is a TYPE parameter, not a cast. In expression position
            # `S(255)` means "convert 255 to a string" — type vs expression
            # position disambiguates (we are in parse_type, so this is type).
            # The length is a compile-time constant expression (z already folds
            # these, so `S(16K-1)` works).
            if base == 'S' and self.peek(0).kind == TK_OP and self.peek(0).value == '(':
                base = self._parse_bounded_string_type()
            # Generic type arguments: `Box[I]`, `Pair[I, S]`. Capture them
            # into the base as `Box[I]` so the concrete argument is preserved
            # (previously discarded, leaving a generic method's T-typed return
            # unbindable). Distinguished from an list element type `[I]`,
            # which is handled by the leading-'[' branch above; here the '['
            # immediately follows a type NAME, so it is a type-argument list.
            if self.peek(0).kind == TK_OP and self.peek(0).value == '[':
                self.advance()
                args: list[str] = []
                while not (self.peek(0).kind == TK_OP and self.peek(0).value == ']'):
                    if self.peek(0).kind == TK_EOF:
                        break
                    args.append(self.parse_type().__repr__())
                    if (self.match_one_op(',') is None):
                        break
                self.expect(TK_OP, ']')
                # `List[S]`, `Set[S]`, `Map[S, I]` -- the spec's THIRD role for
                # the collection names:
                #     "The full generic forms List[S], Set[S], Map[S, I] are
                #      also valid. Use :: to test against the base type:
                #      val :: List matches any list regardless of element type"
                # The other two roles already worked: the CONSTRUCTORS
                # (`Set([a,b])`, `Map(keys, values)`, `List(set)` -- "the only
                # conversion form") and the `::` test. Only the generic spelling
                # was missing, so the name was load-bearing in two of three
                # places and undefined in the third.
                #
                # NORMALIZE onto the literal form -- List[S] IS [S], not a
                # parallel type. A second representation is how this codebase
                # got Rx map and list map disagreeing (t131) and the range step
                # disagreeing (t145): same idea, two implementations, and the
                # second is always missing a rule.
                if base == 'List' and len(args) == 1:
                    base = "[" + args[0] + "]"
                elif base == 'Set' and len(args) == 1:
                    base = "{" + args[0] + "}"
                elif base == 'Map' and len(args) == 2:
                    base = "{" + args[0] + ":" + args[1] + "}"
                else:
                    base = base + "[" + ",".join(args) + "]"
        else:
            return ModType(base='?', mods=[])

        mods = self._parse_trailing_mods()
        # Union type: T | S | ... (u_language.html §07.6). Members joined
        # with `|`; each may itself be dotted. The base string keeps the
        # `|` form so downstream (linter narrowing, Type.d dispatch) can
        # split on it.
        while self.peek(0).kind == TK_OP and self.peek(0).value == '|':
            self.advance()
            member = self.expect(TK_IDENT, None).text_value()
            while self.peek(0).kind == TK_OP and self.peek(0).value == '.':
                self.advance()
                member += '.' + self.expect(TK_IDENT, None).text_value()
            # Each ALTERNATIVE may carry its own modifiers -- `Cat +R | Dog +R`,
            # `S | I +N`. These were never consumed, so the modifier was left in
            # the token stream and corrupted everything after it (a union return
            # type reported "Return outside function"). Consume them and merge:
            # the base string stays flat (`Cat|Dog`), and the modifier set is the
            # union of the members', which is what the type check applies to each
            # alternative in turn.
            _member_mods = self._parse_trailing_mods()
            for _m in _member_mods:
                if _m not in mods:
                    mods.append(_m)
            base = base + "|" + member
        return ModType(base=base, mods=mods)

    def _parse_bounded_string_type(self) -> str:
        self.advance()  # consume (
        length_expr = self.parse_expr()
        # Keep compile-time integers exact, independently of the native I32 ABI.
        suffix_mult = '0x1'
        if (self.peek(0).kind == TK_IDENT
                and self.peek(0).text_value() in ('K', 'M', 'G')):
            sfx = self.advance().text_value()
            if sfx == 'K': suffix_mult = '0x400'
            elif sfx == 'M': suffix_mult = '0x100000'
            elif sfx == 'G': suffix_mult = '0x40000000'
        folded: str | None = None
        if self.peek(0).kind == TK_OP and self.peek(0).text_value() in ('+', '-', '*'):
            op = self.advance().text_value()
            right_expr = self.parse_expr()
            right_val = self._const_eval(right_expr)
            left_val = self._const_eval(length_expr)
            if left_val is not None:
                left_val = hex_multiply(left_val, suffix_mult)
                suffix_mult = '0x1'
            if left_val is not None:
                if right_val is not None:
                    if op == '+': folded = hex_add(left_val, right_val)
                    elif op == '-': folded = hex_subtract(left_val, right_val)
                    elif op == '*': folded = hex_multiply(left_val, right_val)
        self.expect(TK_OP, ')')
        length_val = folded
        if length_val is None:
            length_val = self._const_eval(length_expr)
        if length_val is not None:
            scaled = hex_multiply(length_val, suffix_mult)
            # Decimal formatting happens only at the observable result. Python's
            # decimal digit policy is not applied to intermediate arithmetic.
            return 'S(' + str(int(scaled, 16)) + ')'
        return 'S(?)'

    def _format_types(self, types: list[ModType]) -> str:
        parts: list[str] = []
        for item in types:
            parts.append(item.__repr__())
        return ",".join(parts)

    def _const_eval(self, node: Node | None) -> str | None:
        """Fold an integer constant to canonical signed hexadecimal text.

        None means unfoldable. Hex text avoids narrowing and the decimal
        formatting limit on intermediates; the public bounded type stays S(n).
        Handles exactly the prior literal, K/M/G identifier, +, -, * cases.
        """
        if node is None:
            return None
        if isinstance(node, Literal):
            if node.kind == 'Literal':
                value = node.value
                if isinstance(value, int):
                    return hex(value)
            return None
        if isinstance(node, Identifier):
            if node.kind == 'Identifier':
                name = node.name
                if name.endswith('K') and name[:-1].isdigit():
                    return hex_multiply(hex(int(name[:-1])), '0x400')
                if name.endswith('M') and name[:-1].isdigit():
                    return hex_multiply(hex(int(name[:-1])), '0x100000')
                if name.endswith('G') and name[:-1].isdigit():
                    return hex_multiply(hex(int(name[:-1])), '0x40000000')
            return None
        if isinstance(node, BinOp):
            if node.kind == 'BinOp':
                left = self._const_eval(node.left)
                right = self._const_eval(node.right)
                if left is not None:
                    if right is not None:
                        if node.op == '+': return hex_add(left, right)
                        if node.op == '-': return hex_subtract(left, right)
                        if node.op == '*': return hex_multiply(left, right)
            return None
        return None

    def _parse_trailing_mods(self) -> list[str]:
        mods = []
        while True:
            t = self.peek(0)
            if t.kind == TK_OP and _modifier_prefix(t.text_value(), '+-', 'RMNVCAFWG'):
                mods.append(self.advance().text_value())
            else:
                break
        return mods

    # ── expressions ──────────────────────────────────────────────────────
    def parse_expr(self) -> Node | None:
        """Top-level expression entry — handles assignment (lowest precedence)."""
        t = self.peek(0)
        if t.kind == TK_IDENT:
            nxt = self.peek(1)
            # `=` and `=!`. `=!` is force-materialize (U-primer.md: "`=!`
            # forces one IEEE division", since `I/I -> Q+N`). It is in the
            # tokenizer's operator table and in the primer's precedence
            # table, but it had no case HERE, so `parent =! idx / 2` did not
            # parse as an assignment at all: codegen emitted the bare `parent`
            # read, then `/* TODO: literal 'unknown' */ 0;`, and the write was
            # dropped with no diagnostic. stdlib/Collections.u line 338 is
            # exactly that, inside the heap sift-up.
            if nxt.kind == TK_OP and nxt.value in ('=', '=!'):
                name_tok = self.advance()
                op_tok = self.advance()  # consume '=' or '=!'
                rhs = self.parse_expr()
                lhs = Identifier(line=name_tok.line, col=name_tok.col, name=name_tok.text_value())
                _a = Assignment(line=name_tok.line, col=name_tok.col, lhs=lhs, rhs=rhs)
                _a.force_materialize = (op_tok.value == '=!')
                return _a
            # Compound assignment: +=, -=, *=, /=
            # Desugars: x += 5 → x = x + 5
            if nxt.kind == TK_OP and nxt.value in ('+=', '-=', '*=', '/='):
                name_tok = self.advance()
                op_tok = self.advance()  # consume +=/-=/*=//=
                base_op = op_tok.text_value()[0]  # '+' from '+='
                rhs = self.parse_expr()
                lhs = Identifier(line=name_tok.line, col=name_tok.col, name=name_tok.text_value())
                lhs_copy = Identifier(line=name_tok.line, col=name_tok.col, name=name_tok.text_value())
                desugared = BinOp(line=op_tok.line, col=op_tok.col, op=base_op, left=lhs_copy, right=rhs)
                return Assignment(line=name_tok.line, col=name_tok.col, lhs=lhs, rhs=desugared)
        return self.parse_binary_expr()


    def _parse_guard_level(self) -> Node | None:
        """Level 3: `&`, the guard / logical-AND. Binds TIGHTER than level 2
        (`? : | && ?? r =>`) and looser than comparison.

        u_language.html's precedence table:
            2   ? : | && ?? r =>     Conditional, fallback, null-coalesce, return.
            3   &                    Guard (short-circuit).
            4   == != < > <= >=      Comparison binds tighter than ? .

        Both `&` and `|` used to take `self.parse_expr()` as their RHS, which
        swallows the ENTIRE rest of the expression -- so
            false | true ? 1 ! 0
        parsed as `false | (true ? 1 ! 0)` instead of `(false | true) ? 1 ! 0`
        and failed to type-check ("'return value' expects I, got L"). Same for
        `&`. Parenthesising fixed it, which is exactly how a precedence bug
        hides: every example in the docs happens to be parenthesised or simple.
        """
        left = self._parse_arith(1)
        if left is None:
            return None
        while True:
            # Multi-line guard continuation: skip NEWLINE/INDENT before
            # checking for `&`.  If `&` doesn't follow, restore position.
            saved = self.pos
            self.skip_newlines()
            while self.peek(0).kind == TK_INDENT:
                self.advance()
            if not (self.peek(0).kind == TK_OP and self.peek(0).value == '&'):
                self.pos = saved  # not a continuation — restore
                break
            t = self.advance()
            # `cond & r => value` or `cond & x Error()` — the RHS is a
            # statement (return / throw), not an expression.  Same
            # treatment as `cond ? r => value` (see parse_binary_expr).
            nxt = self.peek(0)
            if nxt.kind == TK_KW and nxt.value in ('r', 'x'):
                right = self.parse_stmt()
            else:
                right = self._parse_arith(1)
            left = Guard(line=t.line, col=t.col, left=left, right=right)
        return left

    def parse_binary_expr(self) -> Node | None:
        """Entry point for the ??/?!/&/| layer, which wraps (and binds
        looser than) ordinary arithmetic/comparison, handled by
        _parse_arith via precedence climbing."""
        left = self._parse_arith(1)
        if left is None:
            return None

        while True:
            t = self.peek(0)
            if t.kind == TK_EOF:
                break

            if t.kind == TK_OP and t.value == '??':
                self.advance()
                right = self.parse_expr()
                left = NullCoalesce(line=t.line, col=t.col, left=left, right=right)
                continue

            if t.kind == TK_OP and t.value == '?':
                self.advance()
                # `cond ?` at end of line, body on the following indented
                # lines -- the block form:
                #
                #     xx > 0 ?
                #         res = 2
                #     r => res
                #
                # This had no case at all. parse_expr ran on across the layout
                # tokens, so the body became a SIBLING statement and the
                # DEDENT that should have closed the guard closed the FUNCTION
                # instead: the trailing `r => res` was ejected to class scope
                # and reported as "Return outside function", after which the
                # flow analysis correctly concluded the function never returns.
                # Every early-exit and accumulate-then-return in real code has
                # this shape, in hand-written U as much as in transpiled PHP.
                if (self.peek(0).kind in (TK_NEWLINE, TK_INDENT)
                        and not self._in_bracket):
                    _save = self.pos
                    saved_col = self._stmt_col
                    _gcol: int = t.col
                    if saved_col is not None:
                        _gcol = saved_col
                    self.skip_newlines()
                    if (self.peek(0).kind == TK_INDENT or
                            (self.peek(0).kind not in (TK_DEDENT, TK_EOF) and self.peek(0).col > _gcol)):
                        # Inside parentheses the tokenizer can suppress layout
                        # tokens. Columns still delimit the two guard arms.
                        guard_stop_col: int | None = None
                        if self.peek(0).kind != TK_INDENT:
                            guard_stop_col = _gcol
                        self.pos = _save
                        body = self._parse_guard_body(guard_stop_col)
                        # An `!` else arm may follow; the tokenizer emits no
                        # DEDENT before it, so it appears right here.
                        _save2 = self.pos
                        self.skip_newlines()
                        if self._at_else_arm() and not body_is_empty(body):
                            self.advance()
                            else_body = self._parse_guard_arm(guard_stop_col)
                            left = Ternary(line=t.line, col=t.col, cond=left,
                                           then=Block(line=t.line, col=t.col, body=body),
                                           else_=Block(line=t.line, col=t.col, body=else_body))
                            continue
                        self.pos = _save2
                        left = Guard(line=t.line, col=t.col, left=left, right=Block(line=t.line, col=t.col, body=body))
                        continue
                    self.pos = _save
                # Guard pattern: cond ? r => value  OR  cond ? x Error()
                # When ? is followed by a statement keyword (r, x), parse as guard
                nxt = self.peek(0)
                if nxt.kind == TK_KW and nxt.value in ('r', 'x'):
                    guard_stmt = self.parse_stmt()
                    left = Guard(line=t.line, col=t.col, left=left, right=guard_stmt)
                    continue
                # `cond ? lhs = rhs` — a guarded ASSIGNMENT on one line, the
                # single-line twin of the `? ( ... )` block below:
                #
                #     path.len == 1 ? t.fields = t.fields.set(path[1], val)
                #
                # parse_expr consumed `t.fields` and stopped, so the Guard's
                # body was just that member read and the `= …set(…)` behind it
                # fell out of the expression. It did not error: codegen emitted
                # the dangling read, then `/* TODO: literal 'unknown' */ 0;`,
                # and the assignment was dropped. stdlib/Tree.u shipped three
                # of these in `set` and `delete`, silently.
                #
                # `then` is REUSED when this is not an assignment, so nothing
                # is parsed twice; the error list is truncated on rewind so a
                # real diagnostic inside `lhs` is not reported twice.
                _save3 = self.pos
                _nerr = len(self.errors)
                then = self.parse_expr()
                if (self.peek(0).kind == TK_OP
                        and self.peek(0).value in ('=', '=!', '+=', '-=', '*=', '/=')):
                    self.pos = _save3
                    del self.errors[_nerr:]
                    guard_stmt = self.parse_stmt()
                    left = Guard(line=t.line, col=t.col, left=left, right=guard_stmt)
                    continue
                # Single-branch ternary: cond ? expr (no else arm — else is none)
                # The else separator is `!` or `:` — both are accepted.
                _nxt = self.peek(0)
                if not (_nxt.kind == TK_OP and _nxt.text_value() in ('!', ':')):
                    left = Guard(line=t.line, col=t.col, left=left, right=then)
                    continue
                self.advance()  # consume `!` or `:`
                else_ = self.parse_expr()
                left = Ternary(line=t.line, col=t.col, cond=left, then=then, else_=else_)
                continue

            if t.kind == TK_OP and t.value == '&':
                self.advance()
                # `cond & r => value` or `cond & x Error()` — the RHS is a
                # statement (return / throw), not an expression.  Same
                # treatment as `cond ? r => value` (see above).
                nxt = self.peek(0)
                if nxt.kind == TK_KW and nxt.value in ('r', 'x'):
                    right = self.parse_stmt()
                else:
                    right = self.parse_expr()
                left = Guard(line=t.line, col=t.col, left=left, right=right)
                continue

            if t.kind == TK_OP and t.value == '|':
                self.advance()
                # NOTE: this takes the WHOLE rest of the expression, so
                #     false | true ? 1 ! 0
                # parses as `false | (true ? 1 ! 0)` and does not type-check.
                # u_language.html's precedence table puts `|` at level 2 with
                # `?`, which would make it `(false | true) ? 1 ! 0`. Changing
                # it also changes `&`, and the existing tests encode the
                # OPPOSITE for `&` -- with a comment that contradicts itself.
                # Filed as a spec question rather than fixed unilaterally; see
                # the turn-147 cursor entry.
                right = self.parse_expr()
                left = Fallback(line=t.line, col=t.col, left=left, right=right)
                continue

            # 'in' containment: val in collection → BinOp('in', val, collection)
            if t.kind == TK_IDENT and t.value == 'in':
                self.advance()
                right = self._parse_arith(1)
                left = BinOp(line=t.line, col=t.col, op='in', left=left, right=right)
                continue

            break
        return left

    def _parse_arith(self, min_prec: int) -> Node | None:
        """Standard precedence-climbing for +,-,*,/,%,**,^ and comparisons.
        `*` binds tighter than `+`, so `x*x + y*y` groups as
        `(x*x) + (y*y)`, not left-to-right flat chaining."""
        left = self.parse_unary()
        if left is None:
            return None
        while True:
            t = self.peek(0)
            if t.kind != TK_OP:
                break
            operator = t.value
            if not isinstance(operator, str):
                break
            if operator not in _BIN_PRECEDENCE:
                break
            prec = _BIN_PRECEDENCE[operator]
            if prec < min_prec:
                break
            self.advance()
            if operator == '*' and isinstance(left, Range) and left.step is None:
                # u_language.html: "[0..w]*2 — evens", and the TOC's Ranges
                # entry is "1..5 · * step · scalar lift · list slicing".
                # The * binds to the RANGE as its step -- it is not
                # multiplication. Without this, `[0..w]*2` built
                # BinOp('*', Range, 2) and emitted C that multiplies a
                # UList pointer by an int: "invalid operands to binary *".
                # The spec's own example for evens did not compile.
                #
                # Only when step is None, so an explicit step is not silently
                # overwritten; and only for a Range, so `aa * 2` on a list
                # still reaches __mul__ / the type error it deserves.
                left.step = self._parse_arith(_BIN_PRECEDENCE['*'] + 1)
                continue
            if operator == '..':
                # Range operator: start..end → Range node
                # Only handle outside brackets — inside [...] the bracket
                # parser handles .. directly with inclusive/exclusive/step
                if not self._in_bracket:
                    if self.peek(0).kind == TK_KW and self.peek(0).value == 'w':
                        self.advance()
                        left = Range(line=t.line, col=t.col, start=left, end=None,
                                     inclusive=True, infinite=True)
                    else:
                        right = self._parse_arith(prec + 1)
                        left = Range(line=t.line, col=t.col, start=left, end=right,
                                     inclusive=True)
                    continue
                # Inside brackets: put .. back and let bracket parser handle
                self.pos = self.pos - 1
                break
            if operator == '::':
                # :: is-a operator: RHS is a TYPE, not an expression.
                # expr :: Type returns L (true if expr's runtime type is-a Type).
                #
                # This took ONE token, so `vv :: [I]` produced type_name='['
                # and left `I]` dangling in the token stream -- which then
                # derailed whatever followed (`vv :: [I] ? 1 ! 0` reported
                # "expects I, got L"). The spec's own forms all need more than
                # one token:
                #     val :: List        val :: [I]        val :: List[S]
                #     val :: {I}         val :: {S:I}      val :: Map[S, I]
                # parse_type() already handles every one of them and was simply
                # never called here. Turn 124 made these LINT clean by waving
                # through anything starting with '[' or '{' -- which hid this
                # rather than fixing it.
                type_name: str = ''
                if (self.peek(0).kind == TK_OP and self.peek(0).value in ('[', '{')):
                    type_name = str(self.parse_type().base)
                else:
                    type_tok = self.advance()
                    type_name = type_tok.text_value()
                    # A generic form: List[S], Map[S, I]. parse_type wants the
                    # whole thing, so rewind and let it read the name too.
                    if (self.peek(0).kind == TK_OP and self.peek(0).value == '['):
                        self.pos = self.pos - 1
                        type_name = str(self.parse_type().base)
                    else:
                        # Allow dotted type paths: Shape.Circle
                        while (self.peek(0).kind == TK_OP and self.peek(0).value == '.'):
                            self.advance()  # consume '.'
                            type_name += '.' + self.advance().text_value()
                left = TypeTest(line=t.line, col=t.col, type_name=type_name, value=left)
                continue
            next_min = prec if operator in _RIGHT_ASSOC else prec + 1
            right = self._parse_arith(next_min)
            left = BinOp(line=t.line, col=t.col, op=operator, left=left, right=right)
        return left

    def parse_unary(self) -> Node | None:
        t = self.peek(0)
        if t.kind == TK_KW and t.value == 'a':
            self.advance()
            expr = self.parse_postfix()
            return AsyncCall(line=t.line, col=t.col, expr=expr)

        if t.kind == TK_KW and t.value == 'c':
            self.advance()
            # Parse optional trailing modifier: c+R, c+R(GPU), c+M(MVCC)
            # The tokenizer combines these into single tokens like '+R', '+R(GPU)'
            target_mod: str | None = None
            nxt = self.peek(0)
            if nxt.kind == TK_OP and nxt.text_value().startswith('+') and len(nxt.text_value()) >= 2:
                target_mod = self.advance().text_value()  # '+R', '+R(GPU)', '+M(MVCC)', etc.
            expr = self.parse_unary()
            return CopyExpr(line=t.line, col=t.col, obj=expr, target_mod=target_mod)

        if t.kind == TK_KW and t.value == 'w':
            nullable_next_926 = self.peek_at(1)
            # w followed by `.` or end-of-expression tokens is the infinite
            # range literal, not a wield statement. Only parse as Wield when
            # a value-like token follows (identifiers, literals, `[`).
            # w(expr) is WieldAccess — handled in parse_primary.
            if nullable_next_926 is not None and nullable_next_926.kind == TK_OP and nullable_next_926.value == '(':
                pass  # w(expr) — fall through to parse_primary → parse_postfix
            elif nullable_next_926 is not None and nullable_next_926.kind == TK_OP and nullable_next_926.value == '.':
                pass  # w.on(...) — fall through to parse_primary
            elif (nullable_next_926 is None
                  or nullable_next_926.kind in (TK_NEWLINE, TK_EOF, TK_DEDENT)
                  or (nullable_next_926.kind == TK_OP and nullable_next_926.value in (
                      ')', ']', ',', '}', '==', '!=', '<', '>', '<=', '>=',
                      '+', '-', '*', '/', '%', '^', '&', '|', '??',
                      '~+', '~&', '~|', '~^', '~<', '~>', '<<',
                      '?', '!', '=>', '=!', '@'))):
                pass  # bare w — fall through to parse_primary (infinite range)
            else:
                pass  # w is just infinity — fall through to parse_primary

        if t.kind == TK_KW and t.value == 'e':
            # e(obj) — event emitter access: wraps obj, returns its
            # EventEmitter interface.  Call .on() / .off() on the result:
            #   e(button).on(click => handle(click), { owner: t })
            # Falls through to parse_primary → parse_postfix so method
            # chaining (.on, .off, .once) works naturally.
            if self.peek(1).kind == TK_OP and self.peek(1).value == '(':
                pass  # fall through to parse_primary → parse_postfix

            # e value — emit a value (yield from generator / push to
            # event stream).  Lowercase identifier, literal, or keyword.
            elif (self.peek(1).kind in (TK_INT, TK_FLOAT, TK_STR, TK_ASTR)
                  or (self.peek(1).kind == TK_IDENT and not self.peek(1).text_value()[0].isupper())
                  or (self.peek(1).kind == TK_KW and self.peek(1).value in ('true', 'false', 'none'))):
                self.advance()  # consume e
                expr = self.parse_expr()
                return Wield(line=t.line, col=t.col, expr=expr)

            # e followed by uppercase — this used to be error throw,
            # but that's now x.  Give a helpful error.
            elif (self.peek(1).kind == TK_IDENT and self.peek(1).text_value()[0].isupper()):
                self.errors.append(f"Line {t.line}: use 'x {self.peek(1).text_value()}(...)' "
                                   f"to throw errors — 'e' is for events/emit, "
                                   f"'x' is for exceptions")
                return self.parse_error_throw(t)  # parse anyway for recovery
            # else: e as bare identifier — fall through

        # x ErrorType(...) — throw exception (x = eXception)
        # x.on(handler) — catch exceptions
        # x is the ONLY keyword for errors. e is for events.
        if t.kind == TK_KW and t.value == 'x' and self._x_is_keyword_here():
            if (self.peek(1).kind == TK_OP and self.peek(1).value == '.'
                and self.peek(2).kind == TK_IDENT and self.peek(2).value == 'on'):
                self.advance(); self.advance(); self.advance()
                self.expect(TK_OP, '(')
                args = self.parse_arglist()
                self.expect(TK_OP, ')')
                return ErrorHandler(line=t.line, col=t.col, policies=args)
            elif (self.peek(1).kind == TK_IDENT and self.peek(1).text_value()[0].isupper()):
                return self.parse_error_throw(t)
            # else: x as identifier — falls through to parse_primary

        if t.kind == TK_OP and t.value in ('-', '!', '~!'):
            self.advance()
            operand = self.parse_unary()
            return BinOp(line=t.line, col=t.col, op='unary' + t.text_value(), left=operand, right=None)

        if t.kind == TK_OP and t.value in ('++', '--'):
            self.advance()
            operand = self.parse_unary()
            return BinOp(line=t.line, col=t.col, op='prefix' + t.text_value(), left=operand, right=None)

        return self.parse_postfix()

    def parse_error_throw(self, t: Token) -> ErrorThrow:
        """
        e ErrType(field: value, field2: value2) -- fields are NAMED, same
        convention as a class construction call, not flat positional
        args. An earlier version called plain parse_expr() per comma-
        separated item, which had no way to make sense of `msg: "x"` as
        a single unit -- it parsed `msg` as one item, then hit `:`
        completely unexpectedly and (via parse_primary's generic catch-
        all for unrecognized tokens) silently produced a garbage
        Literal(':', typ='unknown') as its own "argument", then
        continued on to parse `"x"` as YET ANOTHER separate argument.
        The resulting args list was a flat, meaningless jumble of
        identifiers/colons/values with no structure at all -- found by
        directly inspecting the parsed AST for a conditional-throw
        example, not by a failing test (there wasn't one). Shared by
        both the expression form (`x | e Err(...)`) and the statement
        form (`e Err(...)` on its own line) -- previously duplicated,
        buggy identically in both places.
        """
        self.advance()
        typ_name = self.expect(TK_IDENT, None).text_value()
        # A dot-namespaced error type: `x Files.Error({...})`. Only the first
        # segment was captured, so the throw resolved against the BUILTIN
        # `Error` and every named field came back "unknown named field". The
        # Call path already flattens dotted constructions; this one did not.
        while self.peek(0).kind == TK_OP and self.peek(0).value == '.':
            self.advance()
            typ_name += '.' + self.expect(TK_IDENT, None).text_value()
        pairs: list[tuple[str | None, Node | None]] = []
        if (self.match_one_op('(') is not None):
            while not (self.peek(0).kind == TK_OP and self.peek(0).value == ')'):
                if self.peek(0).kind == TK_EOF:
                    break
                if self.peek(0).kind in (TK_IDENT, TK_KW) and self.peek(1).kind == TK_OP and self.peek(1).value == ':':
                    fname = self.advance().text_value()
                    self.advance()  # consume ':'
                    fval = self.parse_expr()
                    pairs.append((fname, fval))
                else:
                    pairs.append((None, self.parse_expr()))
                if (self.match_one_op(',') is None):
                    break
            self.expect(TK_OP, ')')
        return ErrorThrow(line=t.line, col=t.col, typ=typ_name, pairs=pairs)

    def parse_postfix(self) -> Node | None:
        explicit_z = self.peek(0).kind == TK_KW and self.peek(0).value == 'z'
        if explicit_z:
            self.advance()
        left = self.parse_primary()
        if left is None:
            return None  # propagate — INDENT/DEDENT reached parse_primary
        if isinstance(left, Block):
            # A multi-statement (...) block (Guard.right / Ternary branch
            # shape) has no sensible postfix chain — `(a\nb).attr` or
            # `(a\nb)(...)` isn't meaningful the way a single-expression
            # block is. If postfix operators follow, that's a malformed
            # program; fail with a clear parser error here rather than
            # let a bare Python list flow into code that expects a Node
            # and crash with an unrelated AttributeError deeper in.
            t = self.peek(0)
            if t.kind == TK_OP and t.value in ('.', '?.', '(', '['):
                self.errors.append(f"Line {t.line}: a multi-statement (...) block cannot be "
                                    f"used as the target of '{t.text_value()}' — it's only valid as a "
                                    f"Guard/Ternary branch or lambda body")
            return left
        _chain_indents = 0  # track INDENTs consumed by dot-chain continuation
        while True:
            t = self.peek(0)

            # Multi-line dot chain: NEWLINE followed by '.' continues chain
            if t.kind == TK_NEWLINE:
                saved = self.pos
                new_indents = 0
                while self.peek(0).kind in (TK_NEWLINE, TK_INDENT):
                    if self.peek(0).kind == TK_INDENT:
                        new_indents += 1
                    self.advance()
                if self.peek(0).kind == TK_OP and self.peek(0).value in ('.', '?.'):
                    _chain_indents += new_indents
                    t = self.peek(0)  # continue with the dot
                else:
                    self.pos = saved  # restore — not a continuation
                    break

            if t.kind == TK_OP and t.value in ('.', '?.'):
                optional = (t.value == '?.')
                self.advance()
                # After '.', keywords are field/method names, not keywords
                if self.peek(0).kind in (TK_IDENT, TK_KW):
                    attr = self.advance().text_value()
                else:
                    attr = self.expect(TK_IDENT, None).text_value()
                if attr == 'c' and self.peek(0).kind == TK_OP and self.peek(0).value == '(':
                    self.advance()
                    target_mod: str | None = None
                    depth = 1
                    if self.peek(0).kind == TK_OP and self.peek(0).text_value().startswith('+'):
                        target_mod = self.advance().text_value()      # .c(+R) — promote
                    elif self.peek(0).kind == TK_INT:
                        depth_token = self.advance()
                        depth = self._copy_depth(depth_token)   # .c(N) — depth-N copy
                    self.expect(TK_OP, ')')
                    left = CopyExpr(line=t.line, col=t.col, obj=left,
                                    target_mod=target_mod, depth=depth)
                    continue
                if (attr == 'i' and self.peek(0).kind == TK_OP and self.peek(0).value == '('
                        and self._is_type_path(left)):
                    # Type.i(value) — type test. Recognized here when
                    # `left` is a pure name path (Identifier or dotted
                    # Member chain) — the only shape a type reference can
                    # take. Whether that path actually NAMES a declared
                    # type is a semantic question the parser can't answer
                    # (it has no symbol table), so this produces a
                    # TypeTest node whenever the shape fits, and the
                    # linter authoritatively rejects it if the receiver
                    # isn't a real type — at which point `.i()` on a
                    # value would instead need to resolve as an ordinary
                    # method. `i` is NOT a keyword, so unlike `.c()` this
                    # needs no keyword special-case.
                    type_name = self._flatten_type_path(left)
                    self.advance()  # consume '('
                    value = self.parse_expr()
                    self.expect(TK_OP, ')')
                    left = TypeTest(line=t.line, col=t.col, type_name=type_name, value=value)
                    continue
                left = Member(line=t.line, col=t.col, obj=left, attr=attr, optional=optional)
                # `.on!(h)` — the "forever loops are loud" acknowledgment
                # (spec): the ! before the arglist marks an intentionally
                # infinite iteration whose handler never signals true.
                loud = False
                if (attr in ('on', 'x') and self.peek(0).kind == TK_OP
                        and self.peek(0).value == '!'
                        and self._op_at(1, '(')):
                    self.advance()  # consume '!'
                    loud = True
                if self.peek(0).kind == TK_OP and self.peek(0).value == '(':
                    t2 = self.advance()
                    args = self.parse_arglist()
                    self.expect(TK_OP, ')')
                    left = _mk_call(Call(line=t2.line, col=t2.col, func=left, args=args, loud=loud), self)
                continue

            if t.kind == TK_OP and t.value == '(':
                self.advance()
                args = self.parse_arglist()
                self.expect(TK_OP, ')')
                left = _mk_call(Call(line=t.line, col=t.col, func=left, args=args), self)
                continue

            if t.kind == TK_OP and t.value == '[':
                self.advance()
                idx = self.parse_expr()
                self.expect(TK_OP, ']')
                left = BinOp(line=t.line, col=t.col, op='[]', left=left, right=idx)
                continue
            if t.kind == TK_OP and t.value in ('++', '--'):
                self.advance()
                left = BinOp(line=t.line, col=t.col, op='postfix' + t.text_value(), left=left, right=None)
                continue
            # ── Postfix x — error fallback / error dispatch ──────────
            # expr x fallback       → ErrorFallback(expr, fallback)
            # expr x.on(handlers)   → ErrorDispatch(expr, handlers)
            if t.kind == TK_KW and t.value == 'x':
                # Check what follows x: if it's .on( → dispatch; if it's an expression → fallback
                if (self.peek(1).kind == TK_OP and self.peek(1).value == '.'
                        and self.peek(2).kind in (TK_IDENT, TK_KW) and self.peek(2).value == 'on'):
                    # expr x.on(handlers)
                    self.advance()  # consume x
                    self.advance()  # consume .
                    self.advance()  # consume on
                    self.expect(TK_OP, '(')
                    handlers: list[Node | None] = []
                    self.skip_layout()
                    while not (self.peek(0).kind == TK_OP and self.peek(0).value == ')'):
                        if self.peek(0).kind == TK_EOF:
                            break
                        # The opening layout was consumed on an earlier call to
                        # skip_layout. A closing DEDENT belongs to this argument
                        # list only if an explicit ')' follows it. Otherwise keep
                        # the structural boundary for the surrounding parser.
                        end = self.pos
                        closing = self.peek_at(end - self.pos)
                        while closing is not None and closing.kind in (TK_NEWLINE, TK_DEDENT):
                            end += 1
                            closing = self.peek_at(end - self.pos)
                        if closing is not None and closing.kind == TK_OP and closing.value == ')':
                            self.pos = end
                            break
                        before = self.pos
                        handler = self.parse_expr()
                        if handler is not None:
                            handlers.append(handler)
                        if (self.match_one_op(',') is None):
                            self.skip_layout()
                            if self.peek(0).kind == TK_NEWLINE:
                                self.advance()
                                self.skip_layout()
                        if self.pos == before:
                            # expect() below reports the missing closer. Never
                            # append None forever on a structural token.
                            break
                    self.expect(TK_OP, ')')
                    left = ErrorDispatch(line=t.line, col=t.col, expr=left, handlers=handlers)
                    break  # x.on() is terminal — if handlers throw, propagate up
                else:
                    # expr x fallback — check it's not prefix x (throw)
                    nxt = self.peek(1)
                    if nxt.kind == TK_NEWLINE or nxt.kind == TK_EOF or nxt.kind == TK_DEDENT:
                        break  # bare x at end of line — not a postfix
                    if nxt.kind == TK_IDENT and nxt.text_value()[0].isupper() and not (
                            self.peek(2).kind == TK_OP and self.peek(2).value in ('.', '[', '(')):
                        break  # x ErrorType — prefix throw (no call/access after type name), not postfix
                    self.advance()  # consume x
                    # Right-associative: parse the fallback as a unary expr
                    # (which includes postfix chains and further x)
                    if nxt.kind == TK_KW and nxt.value == 'r' and self.peek(1).kind == TK_OP and self.peek(1).value == '=>':
                        fallback = self.parse_stmt()
                    else:
                        fallback = self.parse_unary()
                    left = ErrorFallback(line=t.line, col=t.col, expr=left, fallback=fallback)
                    continue
            break
        # Consume DEDENTs that match INDENTs consumed by dot-chain continuation
        while _chain_indents > 0 and self.peek(0).kind == TK_NEWLINE:
            self.advance()
            if self.peek(0).kind == TK_DEDENT:
                self.advance()
                _chain_indents -= 1
            else:
                break
        if explicit_z:
            if isinstance(left, Call):
                left.explicit_z = True
            else:
                error_line = left.line if left is not None else 0
                self.errors.append(f"Line {error_line}: z requires a compile-time function call")
        return left

    def _parse_interpolation_expr(self, source: str, require_clean: bool = False) -> Node | None:
        """Parse one placeholder with the existing catch-and-literal fallback."""
        try:
            parser = Parser(_tok(source))
            expression = parser.parse_expr()
            if require_clean and parser.errors:
                return None
            return expression
        except Exception:
            return None

    def _make_string(self, t: Token) -> Literal | Interp:
        """A string token -> Literal (plain) or Interp (has placeholders).

        The placeholders are PARSED HERE, into real expression nodes, so the
        linter types them on its normal walk. That is what makes "{t.rr}",
        "{a + b}" and "{arr.len}" work -- and it is why this cannot live in
        codegen, where the nodes would be invisible to the linter.
        """
        plain = self._plain_token_literal(t)
        if plain is not None:
            return plain
        line = t.line
        col = t.col
        raw = t.text_value()
        if '{' not in raw:
            return Literal(line=line, col=col, value=raw, typ='S')
        chunks = _split_interp(raw)
        if len(chunks) == 1:
            return Literal(line=line, col=col, value=raw, typ='S')
        parts: list[str | Node] = []
        first_text = ''
        current_text = ''
        for i in range(len(chunks)):
            chunk = chunks[i]
            ch = chunk.text
            if not chunk.is_expression:
                current_text = ch
                if i == 0:
                    first_text = ch
                parts.append(ch)
                continue
            src = ch.strip()
            if not src:
                # "{}" -- nothing to interpolate; keep the braces as text.
                opening = '{{{' if chunk.is_raw else '{'
                closing = '}}}' if chunk.is_raw else '}'
                current_text = current_text + opening + ch + closing
                parts[-1] = current_text
                if i == 1:
                    first_text = current_text
                continue
            sub = self._parse_interpolation_expr(src)
            if sub is None:
                opening = '{{{' if chunk.is_raw else '{'
                closing = '}}}' if chunk.is_raw else '}'
                current_text = current_text + opening + ch + closing
                parts[-1] = current_text
                if i == 1:
                    first_text = current_text
                continue
            if chunk.is_raw:
                sub._raw = True
            parts.append(sub)
        if len(parts) == 1:
            return Literal(line=line, col=col, value=first_text, typ='S')
        return Interp(line=line, col=col, parts=parts)

    def parse_arglist(self) -> list[Node | None]:
        """Positional args, plus named args (`reverse: true`).

        Named args are returned separately because the grammar collides with
        the typed single-param lambda `name: Type => body`: both are
        `IDENT ':' ...`. The typed-lambda rule in parse_primary is tried FIRST
        and backtracks when no `=>` follows, so `key: uu => uu.age` stays a
        lambda and `reverse: true` falls through to here. u_language.html only
        needs a named arg where the value is NOT a lambda (`.sort(reverse: L)`
        -- "Named param distinguishes from key/comparator overloads"), and
        key/cmp are "selected by lambda arity", so they are passed bare and the
        collision never actually arises in spec-conformant code.
        """
        args: list[Node | None] = []
        named: dict[str, Node | None] = {}
        self.skip_layout()
        while not (self.peek(0).kind == TK_OP and self.peek(0).value == ')'):
            if self.peek(0).kind == TK_EOF:
                break
            if (self.peek(0).kind == TK_IDENT
                    and self.peek(1).kind == TK_OP and self.peek(1).value == ':'):
                saved = self.pos
                saved_errors = len(self.errors)
                # parse_primary recognizes typed lambdas and rolls back its
                # own type probe if the arrow is absent.
                candidate = self.parse_primary()
                if isinstance(candidate, Lambda):
                    args.append(candidate)
                else:
                    self.pos = saved
                    del self.errors[saved_errors:]
                    name_token = self.advance()
                    name = name_token.text_value()
                    self.advance()  # ':'
                    if name in named:
                        self.errors.append(f"Line {name_token.line}: duplicate named argument '{name}'")
                    named[name] = self.parse_expr()
            else:
                args.append(self.parse_expr())
            if (self.match_one_op(',') is None):
                break
            self.skip_layout()
        self.skip_layout()
        # An argument-list's opening INDENT may have been consumed by an
        # earlier skip_layout call. Consume its closing DEDENT only when
        # the next non-layout token is the explicit closing parenthesis.
        end = self.pos
        while self._layout_at(end - self.pos):
            end += 1
        close = self.peek_at(end - self.pos)
        if close is not None and close.kind == TK_OP and close.value == ')':
            self.pos = end
        self._last_named_args = named
        return args

    def parse_brace_literal(self) -> MapLiteral:
        t = self.advance()  # consume {
        self.skip_layout()
        if self.peek(0).kind == TK_OP and self.peek(0).value == '}':
            self.advance()
            return MapLiteral(line=t.line, col=t.col, pairs=[], is_set=False)
        if (self.match_one_op(':') is not None):
            # The spec's explicit empty-map spelling must not become a set
            # containing an unknown ':' literal.
            self.skip_layout()
            self.expect(TK_OP, '}')
            return MapLiteral(line=t.line, col=t.col, pairs=[], is_set=False)

        pairs: list[tuple[Node | None, Node | None]] = []
        has_colon = False
        has_spread = False
        all_idents = True
        key: Node | None = None

        while True:
            self.skip_layout()
            if self.peek(0).kind == TK_OP and self.peek(0).value == '}':
                break
            # Spread: ...expr
            if self.peek(0).kind == TK_OP and self.peek(0).value == '...':
                self.advance()
                spread_expr = self.parse_expr()
                pairs.append((Spread(line=t.line, col=t.col, expr=spread_expr), None))
                has_spread = True
                all_idents = False
            else:
                # Allow keywords as map keys when followed by :
                if self.peek(0).kind == TK_KW and self.peek(1).kind == TK_OP and self.peek(1).value == ':':
                    kw_tok = self.advance()
                    key = Identifier(line=kw_tok.line, col=kw_tok.col, name=kw_tok.text_value())
                else:
                    key = self.parse_expr()
                if self.peek(0).kind == TK_OP and self.peek(0).value == ':':
                    # Explicit key: value
                    self.advance()
                    val = self.parse_expr()
                    pairs.append((key, val))
                    has_colon = True
                    all_idents = False
                else:
                    # Bare expression (identifier shorthand or set element)
                    pairs.append((key, None))
                    if key is None or not isinstance(key, Identifier) or key.kind != 'Identifier':
                        all_idents = False
            if (self.match_one_op(',') is None):
                break

        self.skip_layout()
        self.expect(TK_OP, '}')

        # Determine interpretation:
        # - Any colons or spreads → map
        # - All bare identifiers (no colons, no spread) → property shorthand (map)
        # - Literal values like {1, 2, 3} → set (type-directed)
        if has_colon or has_spread:
            # Expand shorthand entries: bare idents become key: key
            expanded: list[tuple[Node | None, Node | None]] = []
            for k, v in pairs:
                if isinstance(k, Spread):
                    expanded.append((k, None))
                elif v is None:
                    if k is not None:
                        if isinstance(k, Identifier) and k.kind == 'Identifier':
                            expanded.append((k, Identifier(line=k.line, col=k.col, name=k.name)))
                            continue
                    expanded.append((k, k))  # non-ident bare expr
                else:
                    expanded.append((k, v))
            return MapLiteral(line=t.line, col=t.col, pairs=expanded, is_set=False)
        if all_idents:
            # Property shorthand: {name, age} → {name: name, age: age}.
            # Spec: "{foo, bar} is type-directed: when the target type is
            # {T} (Set), it constructs a set; otherwise it is property
            # shorthand". The parser cannot know the target type, so it
            # defaults to shorthand and flags the node — the linter flips
            # it to a set when an annotation says {T}. Both readings stay
            # available: `elements` holds the bare identifiers.
            shorthand = self._make_shorthand_map(pairs, t.line, t.col)
            if shorthand is not None:
                return shorthand
            raise ValueError('internal shorthand key is not an identifier')
        # Literal values → set construction
        return MapLiteral(line=t.line, col=t.col, pairs=pairs, is_set=True)

    def _make_shorthand_map(self, pairs: list[tuple[Node | None, Node | None]],
                            line: int, col: int) -> MapLiteral | None:
        expanded: list[tuple[Node | None, Node | None]] = []
        elements: list[Node | None] = []
        for k, _ in pairs:
            if k is not None:
                if isinstance(k, Identifier):
                    expanded.append((k, Identifier(line=k.line, col=k.col, name=k.name)))
                    elements.append(k)
                else:
                    return None  # Explicit invalid-key result; never a partial map.
            else:
                return None
        return MapLiteral(line=line, col=col, pairs=expanded, is_set=False,
                          from_shorthand=True, elements=elements)

    def _copy_depth(self, token: Token) -> int:
        """Check the native I32 copy-depth slot before converting exact text.

        Invalid or oversized depths retain an explicit parse diagnostic. They
        must not silently truncate an arbitrary-precision token value.
        """
        value = token.value
        if isinstance(value, bool):
            return 1 if value else 0
        if isinstance(value, int):
            decimal = str(value)
            digits = decimal[1:] if decimal.startswith('-') else decimal
            limit = '2147483648' if decimal.startswith('-') else '2147483647'
            if len(digits) < 10 or (len(digits) == 10 and digits <= limit):
                return int(decimal)
        self.errors.append(f'Line {token.line}: copy depth requires an I32 integer')
        return 1

    def _uint_token_in_range(self, token: Token) -> bool:
        value = token.value
        if not isinstance(value, int):
            return False
        return value >= 0 and value <= 4294967295

    def _dedent_below(self, token: Token,
                      level: str | int | float | bool | None) -> bool:
        value = token.value
        if isinstance(level, int):
            if isinstance(value, int):
                return value < level
        self.errors.append(f'Line {token.line}: indentation tokens require integer levels')
        return False

    def _plain_token_literal(self, token: Token) -> Literal | None:
        value = token.value
        if isinstance(value, str):
            if '{' not in value:
                line = token.line
                col = token.col
                return Literal(line=line, col=col, value=value, typ='S')
        return None  # Caller retains the original interpolation/recovery path.

    def _token_literal(self, token: Token, typ: str, ascii: bool = False,
                       include_col: bool = False) -> Literal:
        line = token.line
        col = 0
        if include_col:
            col = token.col
        value = token.value
        return Literal(line=line, col=col, value=value, typ=typ, ascii=ascii)

    def _append_lambda_parameter(self,
                                 params: List[str | tuple[str, ModType] | ListDestructure],
                                 name: str | int | float | bool | None,
                                 typ: ModType | None = None) -> bool:
        """Append only a proven name, retaining the actual type object alias."""
        if not isinstance(name, str):
            return False
        if typ is None:
            params.append(name)
        else:
            params.append((name, typ))
        return True

    def _make_paren_block(self, first: Node | None, rest: list[Node | None],
                         line: int, col: int) -> Block:
        """Create the block's fresh sequence while preserving child aliases."""
        body: list[Node | None] = []
        body.append(first)
        for item in rest:
            body.append(item)
        return Block(line=line, col=col, body=body)

    def _make_export_block(self, name: str, body: list[Node | None],
                           line: int, col: int) -> Export:
        return Export(line=line, col=col, name=name, decl=None, body=body)

    def parse_primary(self) -> Node | None:
        self.skip_newlines()
        t = self.peek(0)

        # INDENT/DEDENT are structural tokens, never expressions.
        # Inside (...) they are layout noise — skip_layout eats them.
        # At statement level they belong to parse_block / parse_program.
        # If one reaches here, the upstream caller missed it. Return None
        # so the caller can detect the stall (pos unchanged) and handle it.
        if t.kind in (TK_INDENT, TK_DEDENT):
            return None

        # ── // break / // continue ──────────────────────────────────────
        # Loop-control signals: `// break` maps to true (three-signal:
        # true → C break;) and `// continue` maps to none (fall through).
        # See _is_signal_comment for why these survive the comment-skip.
        if self._is_signal_comment(t):
            self.advance()
            val = t.text_value().strip()
            if val.startswith('// break'):
                return Literal(line=t.line, col=t.col, value=True, typ='L')
            else:
                return Literal(line=t.line, col=t.col, value=None, typ='none')

        # Tag[Conn]`...` / Tag[Conn](`...`) — the connection rides in BRACKETS.
        # This is not decoration: the connection selects the DIALECT, and the
        # dialect decides the placeholder syntax the statement is compiled with
        # (Postgres writes $1, MySQL writes ?). That is a COMPILE-TIME decision,
        # so it cannot be a runtime first argument -- by the time you hold a
        # connection value the statement text is already built. Brackets are
        # already U's compile-time parameter syntax (Box[I]) and already how the
        # spec selects a connection: `o Database[DbConnection.Replica] { ... }`.
        if (t.kind == TK_IDENT and self.peek(1).kind == TK_OP
                and self.peek(1).value == '['):
            _save = self.pos
            _tag = self.advance().text_value()
            self.advance()                          # [
            _conn = ''
            while not (self.peek(0).kind == TK_OP and self.peek(0).value == ']'):
                if self.peek(0).kind in (TK_EOF, TK_NEWLINE):
                    break
                _conn += str(self.advance().value)
            if (self.peek(0).kind == TK_OP and self.peek(0).value == ']'
                    and self.peek(1).kind in (TK_TEMPLATE,)
                    or (self.peek(0).kind == TK_OP and self.peek(0).value == ']'
                        and self.peek(1).kind == TK_OP and self.peek(1).value == '('
                        and self.peek(2).kind == TK_TEMPLATE)):
                self.advance()                      # ]
                _invoked = False
                if self.peek(0).kind == TK_OP and self.peek(0).value == '(':
                    self.advance(); _invoked = True
                _tt = self.advance()                # the template
                _content = _tt.text_value()
                _parts = self._parse_template_parts(_content, t.line)
                if _invoked:
                    if self.peek(0).kind == TK_OP and self.peek(0).value == ')':
                        self.advance()
                _tl = TemplateLiteral(line=t.line, col=t.col, tag=_tag,
                                      content=_content, parts=_parts, flags='')
                _tl.invoked = _invoked
                _tl.connection = _conn
                return _tl
            self.pos = _save                        # not a tagged template

        # Tag(`...`) — the INVOKE sugar. Parens around the literal mean
        # "build this template and call it with the slot names in scope", so
        # Tag(...) yields the tag's value while Tag`...` yields the template
        # itself. Recognised here because the tag is a literal position, not an
        # ordinary call: `HTML` is not a variable that could hold a function.
        if (t.kind == TK_IDENT and self.peek(1).kind == TK_OP
                and self.peek(1).value == '(' and self.peek(2).kind == TK_TEMPLATE):
            # IDENT ( TEMPLATE is ambiguous: it is the invoke sugar only when
            # the template is the SOLE argument. `log(`hi`, 1)` is an ordinary
            # call whose first argument happens to be a template, and treating
            # it as Tag(`...`) then demanding ')' rejected valid code. Probe
            # for the closing paren and rewind if this is really a call.
            _tag_save = self.pos
            tag = self.advance().text_value()
            self.advance()                      # (
            tmpl_tok = self.advance()
            content = tmpl_tok.text_value()
            if not (self.peek(0).kind == TK_OP and self.peek(0).value == ')'):
                self.pos = _tag_save            # ordinary call — let it parse
            else:
                parts = self._parse_template_parts(content, t.line)
                self.advance()                  # )
                _tl = TemplateLiteral(line=t.line, col=t.col, tag=tag,
                                      content=content, parts=parts, flags='')
                _tl.invoked = True
                return _tl

        if t.kind == TK_IDENT and self.peek(1).kind == TK_TEMPLATE:
            tag = self.advance().text_value()
            tmpl_tok = self.advance()
            content = tmpl_tok.text_value()
            # Flags are a SUFFIX after the closing backtick -- u_language.html:
            # "Flags appear as a suffix after the closing backtick",
            #     email = regex`[a-z]+@[a-z]+\\.[a-z]+`i
            #     spaces = regex`\\s+`g
            # Without this the flag lexed as an ordinary identifier and the
            # program failed with "'i' is not defined". Only consumed when the
            # identifier is ADJACENT (same line, starts exactly where the
            # template ended) and is made purely of flag letters -- so
            # `regex`\\d+` and x` still parses `x` as a variable.
            flags = ''
            nxt = self.peek(0)
            if (nxt.kind == TK_IDENT and nxt.line == tmpl_tok.line
                    and set(nxt.text_value()) <= set('igmsxu')):
                flags = self.advance().text_value()
            parts = self._parse_template_parts(content, t.line)
            return TemplateLiteral(line=t.line, col=t.col, tag=tag,
                                   content=content, parts=parts, flags=flags)

        if t.kind == TK_UINT:
            self.advance()
            if not self._uint_token_in_range(t):
                self.errors.append(f'Line {t.line}: unsigned literal out of U32 range')
            return self._token_literal(t, 'uint')
        if t.kind == TK_INT:
            self.advance(); return self._token_literal(t, 'int')
        if t.kind == TK_FLOAT:
            self.advance(); return self._token_literal(t, 'float')
        if t.kind == TK_STR:
            self.advance()
            return self._make_string(t)
        if t.kind == TK_ASTR:
            # Single-quoted ASCII literal: typ='S', ascii=True, no interpolation.
            self.advance()
            return self._token_literal(t, 'S', True, True)
        if t.kind == TK_TEMPLATE:
            self.advance()
            content = t.text_value()
            parts = self._parse_template_parts(content, t.line)
            return TemplateLiteral(line=t.line, tag='', content=content, parts=parts)

        if t.kind == TK_KW and t.value in ('true', 'false'):
            self.advance()
            logical_value = t.value == 'true'
            return Literal(line=t.line, value=logical_value, typ='L')
        if t.kind == TK_KW and t.value == 'none':
            self.advance(); return Literal(line=t.line, value=None, typ='none')
        # e(obj) — event stream access
        if t.kind == TK_KW and t.value == 'e':
            nullable_next_1676 = self.peek_at(1)
            if nullable_next_1676 is not None and nullable_next_1676.kind == TK_OP and nullable_next_1676.value == '(':
                self.advance()  # consume e
                self.advance()  # consume (
                ctx = self.parse_expr()
                self.expect(TK_OP, ')')
                return WieldAccess(line=t.line, col=t.col, context=ctx)
        # x as identifier (field name, expression variable)
        # Reaches here when x is not exception throw (not followed by UpperCase/.on)
        if t.kind == TK_KW and t.value == 'x':
            self.advance()
            return Identifier(line=t.line, col=t.col, name='x')
        if t.kind == TK_KW and t.value == 'w':
            # w(expr) — generator access: returns the +W stream of an object
            nullable_next_1689 = self.peek_at(1)
            if nullable_next_1689 is not None and nullable_next_1689.kind == TK_OP and nullable_next_1689.value == '(':
                self.advance()  # consume w
                self.advance()  # consume (
                ctx = self.parse_expr()
                self.expect(TK_OP, ')')
                return WieldAccess(line=t.line, col=t.col, context=ctx)
            # w in expression position is the infinite source: w.on(h) is
            # exactly [1..w].on(h) (1-based, like everything else in U).
            self.advance()
            return Range(line=t.line, col=t.col,
                         start=Literal(line=t.line, value=1, typ='int'),
                         end=None, inclusive=True, infinite=True)
        if t.kind == TK_KW and t.value == 't':
            self.advance(); return Identifier(line=t.line, col=t.col, name='t')

        # An inline handler with a modifier prefix: `f+V (px) => px * gain`
        # (u_language.html: `grid.on(f+V (px) => px * gain)  // +V handler ⇒
        # lane/warp kernel`). The `f` introduces the handler and the modifier
        # (currently +V) rides on it; the rest is an ordinary lambda. Without
        # this the spec's flagship vectorization syntax was a hard parse error
        # ("expected ')', got '+V'"). We only take this branch when an `f` is
        # immediately followed by a modifier op or a `(` param list AND leads to
        # `=>`, so a bare `f` used as anything else is untouched.
        if (t.kind == TK_KW and t.value == 'f'
                and self.peek(1).kind == TK_OP
                and (self.peek(1).text_value().startswith('+') or self.peek(1).value == '(')):
            _save = self.pos
            self.advance()  # consume 'f'
            _lmods: list[str] = []
            while self.peek(0).kind == TK_OP and self.peek(0).text_value().startswith('+'):
                _lmods.append(self.advance().text_value())
            # Now expect a lambda: `(params) => body` or `() => body`.
            if self.peek(0).kind == TK_OP and self.peek(0).value == '(':
                _lam = self.parse_primary()  # reuses the ( ... ) => lambda path
                if isinstance(_lam, Lambda):
                    _lam.mods = _lmods
                    return _lam
                # Not actually a lambda (e.g. `f (x)` meant something else) —
                # back out and let the normal path handle `f`.
            self.pos = _save

        if t.kind == TK_OP and t.value == '{':
            return self.parse_brace_literal()

        if t.kind == TK_OP and t.value == '(':
            _paren_open = self.pos
            self.advance()
            if self.peek(0).kind == TK_OP and self.peek(0).value == ')':
                self.advance()
                # `() => body` is a ZERO-ARG lambda (the spec's evens()
                # drives [1..w].on(() => (...))) — must check for => before
                # concluding `()` is the unit/none literal.
                if self.peek(0).kind == TK_OP and self.peek(0).value == '=>':
                    self.advance()
                    body = self.parse_body_expr()
                    return Lambda(line=t.line, col=t.col, params=[], body=body)
                return Literal(line=t.line, col=t.col, value=None, typ='none')
            saved = self.pos
            lam_params: List[str | tuple[str, ModType] | ListDestructure] = []
            ok = True
            while True:
                pt = self.peek(0)
                if pt.kind == TK_OP and pt.value == ')':
                    break
                if pt.kind == TK_OP and pt.value == '[':
                    # Destructuring param: ([a, b], c) => ...
                    self.advance()  # consume '['
                    dnames: List[str] = []
                    while True:
                        dp = self.peek(0)
                        if dp.kind == TK_OP and dp.value == ']':
                            break
                        if dp.kind == TK_IDENT:
                            dname = dp.value
                            if not isinstance(dname, str):
                                ok = False
                                break
                            dnames.append(dname)
                            self.advance()
                            if (self.match_one_op(',') is None):
                                break
                        else:
                            ok = False
                            break
                    if not ok:
                        break
                    if (self.match_one_op(']') is None):
                        ok = False
                        break
                    lam_params.append(ListDestructure(line=pt.line, col=pt.col, names=dnames, rhs=None))
                    if (self.match_one_op(',') is None):
                        break
                elif pt.kind == TK_IDENT:
                    pname = pt.value
                    self.advance()
                    if (self.match_one_op(':') is not None):
                        ptyp = self.parse_type()
                        if not self._append_lambda_parameter(lam_params, pname, ptyp):
                            ok = False
                            break
                    else:
                        if not self._append_lambda_parameter(lam_params, pname):
                            ok = False
                            break
                    if (self.match_one_op(',') is None):
                        break
                else:
                    ok = False
                    break
            if ok and (self.match_one_op(')') is not None) and self.peek(0).kind == TK_OP and self.peek(0).value == '=>':
                self.advance()
                body = self.parse_body_expr()
                return Lambda(line=t.line, col=t.col, params=lam_params, body=body)
            else:
                self.pos = saved
                self.skip_layout()
                expr = self._parse_paren_item()
                extra: list[Node | None] = []
                # A multi-statement (...) block separates its statements
                # by NEWLINES (that's the fork/guard-block form). After an
                # expression, the only valid continuations are: a closing
                # ')', or a newline introducing another statement. A
                # non-')' token on the SAME line (no layout crossed) is a
                # syntax error — e.g. `(aa ! bb)`, where the `!` is a
                # dangling ternary-else with no `?`. Previously the loop
                # skipped layout unconditionally and collected such
                # trailing tokens as a second "statement", silently
                # producing a bogus list where an expression was expected
                # (a ternary branch would then hold a list, crashing
                # downstream). Require a real layout boundary.
                while True:
                    had_layout = (self.peek(0).kind in (TK_NEWLINE, TK_INDENT, TK_DEDENT)
                                  or (self.peek(0).kind == TK_OP and self.peek(0).value == ';'))
                    self.skip_layout()
                    # Closing a parenthesized block may cross its own DEDENT.
                    paren_end = self.pos
                    while paren_end < len(self.tokens) and self.tokens[paren_end].kind in (TK_NEWLINE, TK_DEDENT):
                        paren_end += 1
                    if paren_end < len(self.tokens) and self.tokens[paren_end].kind == TK_OP and self.tokens[paren_end].value == ')':
                        self.pos = paren_end
                    if self.peek(0).kind == TK_OP and self.peek(0).value == ')':
                        break
                    if self.peek(0).kind in (TK_EOF, TK_DEDENT):
                        break
                    if not had_layout:
                        if _TRANSPILED_PARSER:
                            # In transpiled mode, try to continue parsing
                            # despite missing layout boundaries — py2u.py
                            # emits multi-statement lambdas and declarations
                            # inside () that the parser normally rejects.
                            pass  # fall through to parse the item
                        else:
                            self.errors.append(
                                f"Line {self.peek(0).line}: unexpected '{str(self.peek(0).value)}' "
                                f"inside (...) — statements in a parenthesized block must be "
                                f"newline-separated (a bare '!' needs a matching '?')")
                            # Resume at this block's own ')' to avoid cascading,
                            # matched from its opening paren (see
                            # _seek_matching_paren): a forward scan from here can
                            # stop at a ')' of a call that failed to parse.
                            self._seek_matching_paren(_paren_open)
                            break
                    extra.append(self._parse_paren_item())
                self.match_one_op(')')
                if extra:
                    # Multiple newline-separated statements in a general
                    # (...) block (a Guard's right side, a Ternary branch,
                    # a fork block) — return the FULL list, not just the
                    # last. Same fix parse_body_expr got for lambda bodies;
                    # this is the general paren-block path.
                    block_line = t.line
                    block_col = t.col
                    return self._make_paren_block(expr, extra, block_line, block_col)
                return expr

        if t.kind == TK_OP and t.value == '[':
            self.advance()
            _was_in_bracket = self._in_bracket
            self._in_bracket = True
            # A list literal may span LINES. Nothing here skipped layout, so
            # even `[\n 1,\n 2\n]` failed with "expected ']' got INT(1)" --
            # a multi-line list literal has never parsed. u_language.html
            # writes its error policies exactly that way:
            #     network_policy = [
            #         (err: Timeout) => retry(),
            #         (err: DnsError) => fallback()
            #     ]
            # so the spec's headline error-handling idiom did not parse.
            # Inside brackets a newline is never significant -- the bracket IS
            # the grouping -- so layout is skipped wherever one may appear.
            self.skip_layout()
            # Empty list literal `[]` — its element type comes from the
            # declared type on the left (e.g. `xs: [S] = []`), so it needs
            # no elements to be well-typed.
            if self.peek(0).kind == TK_OP and self.peek(0).value == ']':
                self.advance()
                self._in_bracket = _was_in_bracket
                return Literal(line=t.line, value=[], typ='list')
            # Check for spread as first element: [...arr, extra]
            if self.peek(0).kind == TK_OP and self.peek(0).value == '...':
                sp_tok = self.advance()
                sp_expr = self.parse_expr()
                start: Node | None = Spread(line=sp_tok.line, col=sp_tok.col, expr=sp_expr)
            else:
                start = self.parse_expr()
            if not isinstance(start, Spread) and self.peek(0).kind == TK_OP and self.peek(0).value == '...':
                self.advance()
                # `w` in bound position is infinity (spec: [1..w] is the
                # unbounded loop — there are no while loops in U). NOT a
                # wield: wield is statement position; a range bound is
                # expression position, so the same letter is unambiguous.
                if self.peek(0).kind == TK_KW and self.peek(0).value == 'w':
                    self.advance()
                    self.expect(TK_OP, ']')
                    self._in_bracket = _was_in_bracket
                    return Range(line=t.line, col=t.col, start=start, end=None,
                                     inclusive=False, infinite=True)
                end = self.parse_expr()
                # Step: [0...10; 2]
                step: Node | None = None
                if self.peek(0).kind == TK_OP and self.peek(0).value == ';':
                    self.advance()
                    step = self.parse_expr()
                self.expect(TK_OP, ']')
                self._in_bracket = _was_in_bracket
                return Range(line=t.line, col=t.col, start=start, end=end, inclusive=False, step=step)
            elif not isinstance(start, Spread) and self.peek(0).kind == TK_OP and self.peek(0).value == '..':
                self.advance()
                if self.peek(0).kind == TK_KW and self.peek(0).value == 'w':
                    self.advance()
                    self.expect(TK_OP, ']')
                    self._in_bracket = _was_in_bracket
                    return Range(line=t.line, col=t.col, start=start, end=None,
                                     inclusive=True, infinite=True)
                # [1..] shorthand for infinite range
                if self.peek(0).kind == TK_OP and self.peek(0).value == ']':
                    self.advance()
                    self._in_bracket = _was_in_bracket
                    return Range(line=t.line, col=t.col, start=start, end=None, inclusive=True, infinite=True)
                end = self.parse_expr()
                # Step: [1..11; 2]
                step: Node | None = None
                if self.peek(0).kind == TK_OP and self.peek(0).value == ';':
                    self.advance()
                    step = self.parse_expr()
                self.expect(TK_OP, ']')
                self._in_bracket = _was_in_bracket
                return Range(line=t.line, col=t.col, start=start, end=end, inclusive=True, step=step)
            else:
                items: list[Node | None] = [start]
                self.skip_layout()          # newline BEFORE a comma or ]
                while (self.match_one_op(',') is not None):
                    self.skip_layout()      # newline AFTER a comma
                    if self.peek(0).kind == TK_OP and self.peek(0).value == ']':
                        break               # trailing comma before ]
                    if self.peek(0).kind == TK_OP and self.peek(0).value == '...':
                        sp_tok = self.advance()
                        sp_expr = self.parse_expr()
                        items.append(Spread(line=sp_tok.line, col=sp_tok.col, expr=sp_expr))
                    else:
                        items.append(self.parse_expr())
                    self.skip_layout()      # newline before the NEXT comma or ]
                self.expect(TK_OP, ']')
                # Destructuring lambda: [a, b] => body
                # If all items are identifiers and the next token is =>, parse as lambda
                if (self.peek(0).kind == TK_OP and self.peek(0).value == '=>'
                    and all(isinstance(it, Identifier) for it in items)):
                    self.advance()  # consume =>
                    dnames = [(it.name if isinstance(it, Identifier) else '') if it is not None else '' for it in items]
                    body = self.parse_body_expr()
                    self._in_bracket = _was_in_bracket
                    t_line = t.line
                    t_col = t.col
                    pattern = ListDestructure(line=t_line, col=t_col, names=dnames, rhs=None)
                    return Lambda(line=t_line, col=t_col, params=[pattern], body=body)
                # Also check if the first element was a spread
                self._in_bracket = _was_in_bracket
                return Literal(line=t.line, value=items, typ='list')

        if t.kind == TK_IDENT:
            name = self.advance().text_value()
            if self.peek(0).kind == TK_OP and self.peek(0).value == '=>':
                self.advance()
                body = self.parse_body_expr()
                return Lambda(line=t.line, col=t.col, params=[name], body=body)
            # Typed single-param lambda: name: Type => body
            # This is SPECULATIVE: `kk: [1,2]` in a map literal also starts
            # with `name:`, and parse_type() would consume `[` as a list-type,
            # emitting errors when `1` is not a type name.  Save+restore the
            # error list so a failed speculation leaves no trace.  (This was
            # the 4f bug: `{ kk: [1,2] }` in a function body failed because
            # the lambda speculation consumed `[`, parse_type saw `1` and
            # emitted "expected ']', got INT(1)", and the backtrack at line
            # 1220 restored pos but left the error.)
            if self.peek(0).kind == TK_OP and self.peek(0).value == ':':
                saved_pos = self.pos
                saved_errors = len(self.errors)
                self.advance()  # consume :
                typ = self.parse_type()
                if self.peek(0).kind == TK_OP and self.peek(0).value == '=>':
                    self.advance()  # consume =>
                    body = self.parse_body_expr()
                    return Lambda(line=t.line, col=t.col, params=[(name, typ)], body=body)
                else:
                    self.pos = saved_pos  # not a lambda — restore
                    del self.errors[saved_errors:]  # drop speculative errors
            # Nullable type constructor: `I+N("42")` / `N+N(s)`.
            # The bare form `I(s)` throws on a bad parse; the `+N` form
            # returns none instead. The modifier rides the type name exactly
            # as it does in a type annotation (`vv: I+N`), so the spelling
            # itself says which of the two you get -- no second method name.
            # Represented as a Call whose callee is the Identifier "I+N", so
            # the existing constructor dispatch handles both by name.
            if (name in ('I', 'R', 'S', 'L', 'B', 'Q')
                    and self.peek(0).kind == TK_OP and self.peek(0).value == '+N'
                    and self.peek(1).kind == TK_OP and self.peek(1).value == '('):
                self.advance()  # consume +N
                return Identifier(line=t.line, col=t.col, name=name + '+N')
            return Identifier(line=t.line, col=t.col, name=name)

        if t.kind == TK_OP and t.value == '...':
            # Preserve the established abstract-body marker, but recognize
            # its syntax explicitly rather than through unknown-token recovery.
            self.advance()
            return Literal(line=t.line, value='...', typ='unknown')
        self.advance()
        return self._token_literal(t, 'unknown')

    def _parse_paren_item(self) -> Node | None:
        """One item inside a parenthesised block: `? ( ... )`, a lambda body,
        a ternary arm, a fork block.

        These were parsed with parse_expr, so an ASSIGNMENT inside one could
        not parse at all:

            config.workers == 0 ? (
                pool.config.workers = process.cpu_count()
            )

        parse_expr consumed `pool.config.workers` and stopped, leaving `=` to
        trip "unexpected '=' inside (...)".  That shape is correct U and is
        all over the webserver source; `<< ( ... )` three screens up already
        parsed its body with parse_stmt, so the capability was there and this
        path simply did not use it.

        Routing through parse_stmt also makes `r => v` and `x Error()` inside
        a block parse as a Return and a Throw rather than as expressions.

        An expression statement is UNWRAPPED back to its expression, so an
        ordinary grouping paren `(a + b)` still yields `a + b` and not an
        ExprStmt where callers expect a value.
        """
        s = self.parse_stmt()
        if isinstance(s, ExprStmt):
            return s.expr
        return s

    def _seek_matching_paren(self, open_pos: int) -> None:
        """Error recovery: put the cursor on the `)` that matches the `(` at
        token index `open_pos`, counting nesting from there. Unlike
        _skip_to_paren_close this does not depend on where a failed inner
        parse happened to stop. Falls back to the forward scan if the
        tokens up to EOF never balance."""
        depth = 0
        i = open_pos
        toks = self.tokens
        while i < len(toks) and toks[i].kind != TK_EOF:
            tk = toks[i]
            if tk.kind == TK_OP and tk.text_value() in ('(', '[', '{'):
                depth += 1
            elif tk.kind == TK_OP and tk.text_value() in (')', ']', '}'):
                depth -= 1
                if depth == 0:
                    if tk.value == ')' and i >= self.pos:
                        self.pos = i
                        return
                    break
            i += 1
        self._skip_to_paren_close()

    def _skip_to_paren_close(self) -> None:
        """Error recovery: consume up to the `)` that closes the CURRENT
        paren, counting nesting.

        This used to scan for the first `)` of any kind, which is how a
        failed parse inside a guard block escaped and broke the enclosing
        class.  Given

            k == 0 ? (
                b.n = f()
            )

        the scan stopped at the `)` of `f()` and left the block's own `)`
        behind.  That stray token became an anonymous class member, the
        class body ended there, and every method after it was promoted to
        file scope — which is where 18 bogus "defined in more than one
        file" collisions came from, one per class with a method of this
        shape.  The misparse was silent; only the collisions downstream
        showed it.
        """
        depth = 0
        while self.peek(0).kind not in (TK_EOF, TK_DEDENT):
            t = self.peek(0)
            if t.kind == TK_OP and t.text_value() in ('(', '[', '{'):
                depth += 1
            elif t.kind == TK_OP and t.text_value() in (']', '}'):
                if depth > 0:
                    depth -= 1
            elif t.kind == TK_OP and t.value == ')':
                if depth == 0:
                    return          # leave it for the caller's match_op(')')
                depth -= 1
            self.advance()

    def parse_body_expr(self) -> Node | None:
        """
        Lambda body — a single expression, or a parenthesised block.
        A block with multiple statements returns a typed Block (not just
        the last statement) so side-effecting earlier statements are not
        silently discarded — e.g.
            img.on(x => (
                x.addEventListener(handler)
                x.setAttribute(caption)
            ))
        both calls must survive into the AST. A single-statement block
        still returns that one node directly (not wrapped in a Block) so
        existing single-expression lambda bodies are unaffected.
        """
        self.skip_newlines()
        if self.peek(0).kind == TK_OP and self.peek(0).value == '(':
            _open = self.pos
            self.advance()
            stmts: list[Node | None] = []
            self.skip_layout()
            while not (self.peek(0).kind == TK_OP and self.peek(0).value == ')'):
                if self.peek(0).kind == TK_EOF:
                    break
                # A closing DEDENT belongs to this parenthesized body only
                # when its explicit ')' follows. Keep other scope boundaries.
                end = self.pos
                while end < len(self.tokens) and self.tokens[end].kind in (TK_NEWLINE, TK_DEDENT):
                    end += 1
                if end < len(self.tokens) and self.tokens[end].kind == TK_OP and self.tokens[end].value == ')':
                    self.pos = end
                    break
                _pos = self.pos
                _nerr = len(self.errors)
                item = self._parse_paren_item()
                if item is not None:
                    stmts.append(item)
                if len(self.errors) > _nerr or self.pos == _pos:
                    # On an error inside a lambda's block body, resume at THIS
                    # block's `)`. Without recovery the parser resumed
                    # mid-statement, the block's `)` surfaced at class scope
                    # as an anonymous member, the class ended there, and every
                    # later method was promoted to file scope. Scanning
                    # forward from the error is not enough: a failure inside
                    # a nested call leaves unmatched `(`s behind the cursor,
                    # so the scan stops at the call's `)`. Match from the
                    # block's own opening paren instead.
                    self._seek_matching_paren(_open)
                    break
                self.skip_layout()
            self.match_one_op(')')
            if not stmts:
                return None
            if len(stmts) == 1:
                return stmts[0]
            return Block(line=self.tokens[_open].line, col=self.tokens[_open].col, body=stmts)
        # `(i) => pool.n = i` -- an assignment as the whole body. parse_expr
        # stopped at `=` and the enclosing call then failed on it. Same
        # treatment as the one-line guarded assignment `cond ? lhs = rhs`:
        # parse an expression, and if an assignment operator follows, rewind
        # and parse a statement. The result is the node `(i) => (pool.n = i)`
        # already produced, so codegen sees nothing new.
        if self.peek(0).kind == TK_KW and self.peek(0).value == 'r' and self.peek(1).kind == TK_OP and self.peek(1).value == '=>':
            return self.parse_stmt()
        _save = self.pos
        _nerr = len(self.errors)
        body = self.parse_expr()
        if (self.peek(0).kind == TK_OP
                and self.peek(0).value in ('=', '=!', '+=', '-=', '*=', '/=')):
            self.pos = _save
            del self.errors[_nerr:]
            return self._parse_paren_item()
        return body

    # ── statements ───────────────────────────────────────────────────────
    def parse_stmt(self) -> Node | None:
        self._stmt_col = self.peek(0).col
        self.skip_newlines()
        t = self.peek(0)
        if t.kind == TK_EOF:
            return None

        # Transaction block: << ( ... )
        if t.kind == TK_OP and t.value == '<<':
            saved = self.pos
            self.advance()  # consume <<
            if self.peek(0).kind == TK_OP and self.peek(0).value == '(':
                self.advance()  # consume (
                stmts: list[Node | None] = []
                self.skip_newlines()
                while not (self.peek(0).kind == TK_OP and self.peek(0).value == ')'):
                    if self.peek(0).kind == TK_EOF:
                        self.errors.append("unterminated << ( ... ) transaction block")
                        break
                    if self.peek(0).kind in (TK_INDENT, TK_DEDENT, TK_NEWLINE):
                        self.advance()
                        continue
                    pos = self.pos
                    s = self.parse_stmt()
                    if s is not None:
                        stmts.append(s)
                    if self.pos == pos:
                        self.errors.append("unexpected token in transaction block")
                        self.advance()
                    self.skip_newlines()
                if self.peek(0).kind == TK_OP and self.peek(0).value == ')':
                    self.advance()
                return TransactionBlock(line=t.line, col=t.col, body=stmts)
            self.pos = saved  # not a transaction — restore

        # List destructuring: [a, b] = expr
        if t.kind == TK_OP and t.value == '[':
            saved = self.pos
            self.advance()  # consume [
            names: list[str] = []
            ok = True
            while True:
                if self.peek(0).kind == TK_OP and self.peek(0).value == ']':
                    self.advance()  # consume ]
                    break
                if self.peek(0).kind not in (TK_IDENT, TK_KW):
                    ok = False; break
                names.append(self.advance().text_value())
                if self.peek(0).kind == TK_OP and self.peek(0).value == ',':
                    self.advance()
            if ok and names and self.peek(0).kind == TK_OP and self.peek(0).value == '=':
                self.advance()  # consume =
                rhs = self.parse_expr()
                return ListDestructure(line=t.line, col=t.col, names=names, rhs=rhs)
            self.pos = saved  # not a list destructure — restore

        # Destructuring: {x, y, z} = expr
        if t.kind == TK_OP and t.value == '{':
            saved = self.pos
            self.advance()  # consume {
            names: list[str] = []
            ok = True
            while True:
                if self.peek(0).kind == TK_OP and self.peek(0).value == '}':
                    self.advance()  # consume }
                    break
                if self.peek(0).kind not in (TK_IDENT, TK_KW):
                    ok = False; break
                names.append(self.advance().text_value())
                if self.peek(0).kind == TK_OP and self.peek(0).value == ',':
                    self.advance()
            if ok and names and self.peek(0).kind == TK_OP and self.peek(0).value == '=':
                self.advance()  # consume =
                rhs = self.parse_expr()
                return Destructure(line=t.line, col=t.col, names=names, rhs=rhs)
            self.pos = saved  # not a destructure — restore

        if t.kind == TK_KW and t.value == 'o':
            self.advance()
            # o "github.com/u-lang/math"   -- external, resolved by the package
            # o "./utils"                  -- relative, exposes utils/*.u
            #
            # u_language.html's "External packages" block writes both, and both
            # were a hard parse error: "expected IDENT, got STR". The namespace
            # path after `o` was assumed to be a dotted identifier, so a quoted
            # path had nowhere to go.
            if self.peek(0).kind in (TK_STR, TK_ASTR):
                path_tok = self.advance()
                return Import(line=t.line, col=t.col, module=path_tok.text_value(),
                              is_package=True)
            # o => d Name (fused declare-and-export)
            if self.peek(0).kind == TK_OP and self.peek(0).value == '=>':
                self.advance()  # consume =>
                if self.peek(0).kind == TK_KW and self.peek(0).value == 'd':
                    cls = self.parse_class()
                    return Export(line=t.line, col=t.col, name=cls.name, decl=cls)
                elif self.peek(0).kind == TK_KW and self.peek(0).value == 'f':
                    func = self.parse_func()
                    return Export(line=t.line, col=t.col, name=func.name, decl=func)
                elif self.peek(0).kind == TK_OP and self.peek(0).value == '{':
                    # o => { evens, Stack } -- export a list of already-declared
                    # names. u_language.html's own keywords demo uses it:
                    #   o Math.Linear      // import module
                    #   o { Network.HTTP } // with capability
                    #   o => { evens, Stack }
                    # Only `o => d` and `o => f` were accepted, so the spec's
                    # brace export was a hard parse error.
                    names = self._parse_cap_list()
                    return Export(line=t.line, col=t.col, name='', decl=None,
                                  items=names)
                else:
                    self.errors.append(f"Line {t.line}: o => must be followed by d (class), f (function), or {{ names }}")
                    return Import(line=t.line, col=t.col, module='?', items=[])

            # o { Network.HTTP } -- capability import with NO module path.
            # `expect(TK_IDENT)` below hard-failed on the brace: "expected
            # IDENT, got '{'".
            if self.peek(0).kind == TK_OP and self.peek(0).value == '{':
                caps = self._parse_cap_list()
                return Import(line=t.line, col=t.col, module='', items=caps)

            # Parse dotted module path: Math.Linear.Foo
            module = self.expect(TK_IDENT, None).text_value()
            while self.peek(0).kind == TK_OP and self.peek(0).value == '.':
                self.advance()  # consume .
                if self.peek(0).kind == TK_OP and self.peek(0).value == '*':
                    self.advance()  # consume *
                    module += '.*'
                    break
                module += '.' + self.advance().text_value()

            # o DB[DbConnection.Replica] { sql } -- the connection parameter.
            # u_language.html: "o Module[Connection] { capabilities }. The o
            # line is INSTANTIATION, not definition."
            conn: str | None = None
            if self.peek(0).kind == TK_OP and self.peek(0).value == '[':
                self.advance()
                conn = self.advance().text_value()
                while self.peek(0).kind == TK_OP and self.peek(0).value == '.':
                    self.advance()
                    conn += '.' + self.advance().text_value()
                self.expect(TK_OP, ']')

            # o DB { sql, migrate } -- capabilities on a named module. This had
            # no parser: the brace fell through and `sql` was linted as an
            # ordinary expression -> "'sql' is not defined".
            if self.peek(0).kind == TK_OP and self.peek(0).value == '{':
                caps = self._parse_cap_list()
                imp = Import(line=t.line, col=t.col, module=module, items=caps)
                if conn is not None:
                    imp.connection = conn
                return imp

            # o Name => (...) — export block
            if self.peek(0).kind == TK_OP and self.peek(0).value == '=>':
                self.advance()  # consume =>
                body: list[Node | None] = []
                if self.peek(0).kind == TK_OP and self.peek(0).value == '(':
                    self.advance()
                    body = self.parse_block()
                    self.match_one_op(')')
                export_line = t.line
                export_col = t.col
                return self._make_export_block(module, body, export_line, export_col)

            # o Math.Linear ( ... ) — scoped import
            items = []
            if self.peek(0).kind == TK_OP and self.peek(0).value == '(':
                self.advance()
                scoped_body = self.parse_block()
                self.match_one_op(')')
                return Import(line=t.line, col=t.col, module=module, items=[], scoped_body=scoped_body)

            return Import(line=t.line, col=t.col, module=module, items=[])

        if t.kind == TK_KW and t.value == 'd':
            return self.parse_class()

        if t.kind == TK_KW and t.value == 'a':
            nxt = self.peek(1)
            # If keyword followed by : → it's a field/variable declaration, not keyword usage
            if nxt.kind == TK_OP and nxt.value == ':':
                pass  # fall through to expression/assignment parsing below
            else:
                # a; and a N (cooperative/timed yield) removed — use
                # Process.yield() and Process.sleep(ms) library functions.
                # Only a expr (async fork) remains.
                pass

        # Keywords as field names: if any keyword is followed by :, treat as identifier
        if t.kind == TK_KW and t.value not in ('d', 'o') and self.peek(1).kind == TK_OP and self.peek(1).value == ':':
            pass  # fall through to expression/assignment parsing
        # ! f name() → abstract method (interface)
        elif t.kind == TK_OP and t.value == '!' and self.peek(1).kind == TK_KW and self.peek(1).value == 'f':
            self.advance()  # consume !
            fn = self.parse_func()
            fn.is_abstract = True
            fn.body = []  # abstract methods have no body
            return fn
        elif t.kind == TK_KW and t.value in ('f', 'a', 'z'):
            return self.parse_func()
        # u f — AI-managed function (u is TK_IDENT, not a keyword)
        elif t.kind == TK_IDENT and t.value == 'u' and self.peek(1).kind == TK_KW and self.peek(1).value == 'f':
            return self.parse_func()

        if t.kind == TK_KW and t.value == 'r':
            if self.peek(1).kind == TK_OP and self.peek(1).value == ':':
                pass  # r: is a field declaration, fall through
            else:
                self.advance()
                self.expect(TK_OP, '=>')
                expr = self.parse_expr()
                return Return(line=t.line, col=t.col, expr=expr)

        if t.kind == TK_KW and t.value == 'w':
            # w is ONLY the infinity literal — fall through to expression parsing
            pass

        if t.kind == TK_KW and t.value == 'e':
            # e(obj) in statement position — event stream, fall through
            if self.peek(1).kind == TK_OP and self.peek(1).value == '(':
                pass  # fall through to expression-statement
            # e.on(handler, ...) = error handler registration
            elif (self.peek(1).kind == TK_OP and self.peek(1).value == '.'
                and self.peek(2).kind == TK_IDENT and self.peek(2).value == 'on'):
                self.advance()  # consume e
                self.advance()  # consume .
                self.advance()  # consume on
                self.expect(TK_OP, '(')
                args = self.parse_arglist()
                self.expect(TK_OP, ')')
                return ErrorHandler(line=t.line, col=t.col, policies=args)
            # e value — generator yield
            elif (self.peek(1).kind in (TK_INT, TK_FLOAT, TK_STR, TK_ASTR)
                  or (self.peek(1).kind == TK_IDENT and not self.peek(1).text_value()[0].isupper())
                  or (self.peek(1).kind == TK_KW and self.peek(1).value in ('true', 'false', 'none'))):
                self.advance()
                expr = self.parse_expr()
                return Wield(line=t.line, col=t.col, expr=expr)
            else:
                return self.parse_error_throw(t)

        # x ErrorType(...) or x.on(handler) — exception throw/catch
        if t.kind == TK_KW and t.value == 'x':
            if (self.peek(1).kind == TK_OP and self.peek(1).value == '.'
                and self.peek(2).kind == TK_IDENT and self.peek(2).value == 'on'):
                self.advance(); self.advance(); self.advance()
                self.expect(TK_OP, '(')
                args = self.parse_arglist()
                self.expect(TK_OP, ')')
                return ErrorHandler(line=t.line, col=t.col, policies=args)
            elif self.peek(1).kind == TK_IDENT and self.peek(1).text_value()[0].isupper():
                return self.parse_error_throw(t)
            # else: x as field/var — fall through to expression-statement

        if t.kind in (TK_IDENT, TK_KW) and self.peek(1).kind == TK_OP and self.peek(1).value == ':':
            name = self.advance().text_value()
            self.advance()  # :
            typ = self.parse_type()
            init: Node | None = None
            if (self.match_one_op('=') is not None):
                init = self.parse_expr()
            return VarDecl(line=t.line, col=t.col, name=name, typ=typ, init=init)

        expr_start = self.pos
        expr = self.parse_expr()
        if expr is None:
            return None  # INDENT/DEDENT reached parse_primary — nothing to parse
        if isinstance(expr, Assignment):
            return expr
        # Identifier included: a bare-name assignment normally hits the
        # TK_IDENT fast path above, but a CONTEXTUAL keyword used as a name --
        # `x = 5` -- parses to an Identifier and reaches here instead. Without
        # it, `x = 5` fell through as an ExprStmt and the binding never
        # existed: "'x' is not defined".
        if (isinstance(expr, (Member, BinOp, Identifier))
                and self.peek(0).kind == TK_OP and self.peek(0).value in ('=', '=!')):
            _op = self.advance()
            rhs = self.parse_expr()
            _a = Assignment(line=t.line, col=t.col, lhs=expr, rhs=rhs)
            _a.force_materialize = (_op.value == '=!')
            return _a
        # Compound assignment on anything assignable. parse_expr desugars
        # `name += v` only when `name` is a plain identifier token, so
        # `t.n += 1`, `xs[i] += 1` and a contextual keyword used as a name
        # (`x += 1`) fell through to here and became THREE expression
        # statements -- `t.n; <unknown literal>; 1;` -- and the update was
        # dropped with no diagnostic. Desugar to `lhs = lhs op rhs`. The
        # target expression is evaluated twice, which only matters when it
        # has side effects (`f().n += 1`). The read-side AST is reconstructed
        # from the exact token span above so it stays an independent typed tree.
        if (isinstance(expr, (Member, BinOp, Identifier))
                and self.peek(0).kind == TK_OP and self.peek(0).value in ('+=', '-=', '*=', '/=')):
            expr_end = self.pos
            read_expr = self._clone_expression_tokens(expr_start, expr_end)
            _op = self.advance()
            rhs = self.parse_expr()
            return _desugar_compound_assignment(expr, read_expr, rhs, _op.text_value()[0],
                                                t.line, t.col, _op.line, _op.col)
        if self.peek(0).kind == TK_OP and self.peek(0).value == '<<':
            self.advance()
            fields = self.parse_expr()   # a { field: val, ... } MapLiteral
            return Patch(line=t.line, col=t.col, target=expr, fields=fields)

        return ExprStmt(line=t.line, col=t.col, expr=expr)



    def _at_else_arm(self) -> bool:
        """True only for a `!` or `:` that is an else arm.

        Both `!` and `:` are accepted as the block-level else separator,
        matching the inline ternary which also accepts both.

        A guard body statement may itself START with `!`:

            !regex`^[\\x20-\\x7e]*$`.test(fallback) ?
                x InvalidArgumentException(...)

        Treating every leading `!` as the else arm ended the body at the first
        negated condition, and the rest of the function -- including its
        trailing `r =>` -- was parsed as something else entirely. The else arm
        is a `!` or `:` ALONE on its line; a `!` followed by an expression is
        a negation, and a `:` followed by a type is a declaration.
        """
        t = self.peek(0)
        if not (t.kind == TK_OP and t.text_value() in ('!', ':')):
            return False
        nxt = self.peek(1)
        return nxt.kind in (TK_NEWLINE, TK_INDENT, TK_DEDENT, TK_EOF)

    def _parse_guard_arm(self, stop_col: int | None=None) -> list[Node | None]:
        """Statements of a `!` or `:` else arm.

        The tokenizer suppresses INDENT after the else separator as well as
        the DEDENT before it, so there is no INDENT to consume here -- the
        statements simply follow. Read until the real DEDENT that closes the
        guard.
        """
        stmts: list[Node | None] = []
        self.skip_newlines()
        if self.peek(0).kind == TK_INDENT:
            self.advance()
        while self.peek(0).kind not in (TK_DEDENT, TK_EOF):
            self.skip_newlines()
            if self.peek(0).kind in (TK_DEDENT, TK_EOF):
                break
            if stop_col is not None and self.peek(0).col <= stop_col:
                break
            before = self.pos
            stmt = self.parse_stmt()
            if (stmt is not None):
                stmts.append(stmt)
            if self.pos == before:
                stalled = self.peek(0)
                if stalled.kind in (TK_DEDENT, TK_EOF):
                    break
                self.errors.append("Line " + str(stalled.line) + ": unexpected token in guard block: " + stalled.kind)
                self.advance()
            self.skip_newlines()
        if self.peek(0).kind == TK_DEDENT:
            self.advance()
        return stmts

    def _parse_guard_body(self, stop_col: int | None=None) -> list[Node | None]:
        """Statements of a `cond ?` block, stopping at a bare `!` or `:`.

        The tokenizer suppresses the DEDENT before a guard's else separator
        so that the two arms stay one construct, which means parse_block runs
        straight through it and swallows the else arm as more body. This
        variant stops there and lets the caller decide.
        """
        stmts: list[Node | None] = []
        self.skip_newlines()
        if self.peek(0).kind != TK_INDENT and stop_col is None:
            return stmts
        if self.peek(0).kind == TK_INDENT:
            self.advance()
        while self.peek(0).kind not in (TK_DEDENT, TK_EOF):
            self.skip_newlines()
            if self.peek(0).kind in (TK_DEDENT, TK_EOF):
                break
            if self._at_else_arm():
                break                      # else arm — caller's business
            if stop_col is not None and self.peek(0).col <= stop_col:
                break
            before = self.pos
            stmt = self.parse_stmt()
            if (stmt is not None):
                stmts.append(stmt)
            if self.pos == before:
                stalled = self.peek(0)
                if stalled.kind in (TK_DEDENT, TK_EOF):
                    break
                self.errors.append("Line " + str(stalled.line) + ": unexpected token in guard block: " + stalled.kind)
                self.advance()
            self.skip_newlines()
            if self._at_else_arm():
                break
        if self.peek(0).kind == TK_DEDENT:
            self.advance()
        return stmts

    def parse_block(self) -> list[Node | None]:
        stmts: list[Node | None] = []
        self.skip_newlines()
        if self.peek(0).kind != TK_INDENT:
            return stmts
        block_indent = self.peek(0).value  # indent level we're entering
        self.advance()
        while self.peek(0).kind != TK_EOF:
            # Only stop at a DEDENT that leaves THIS block (goes below
            # block_indent).  A DEDENT back TO block_indent just closes a
            # deeper nested block (e.g. a parenthesized guard body) and the
            # function body continues.
            if self.peek(0).kind == TK_DEDENT and self._dedent_below(self.peek(0), block_indent):
                break
            # Skip DEDENTs that return to our level (from deeper nesting)
            if self.peek(0).kind == TK_DEDENT and not self._dedent_below(self.peek(0), block_indent):
                self.advance()
                continue
            self.skip_newlines()
            # Skip deeper INDENT tokens within this block — they are
            # continuation indentation for multi-line expressions, not
            # new sub-blocks (sub-blocks are entered by parse_block
            # calls inside parse_stmt).
            while self.peek(0).kind == TK_INDENT:
                self.advance()
            if self.peek(0).kind == TK_EOF:
                break
            if self.peek(0).kind == TK_DEDENT and self._dedent_below(self.peek(0), block_indent):
                break
            if self.peek(0).kind == TK_DEDENT and not self._dedent_below(self.peek(0), block_indent):
                self.advance()
                continue
            _pos = self.pos
            stmt = self.parse_stmt()
            if (stmt is not None):
                stmts.append(stmt)
            # Stall guard: if nothing was consumed, skip the token to
            # prevent infinite loops on unrecognized constructs.
            if self.pos == _pos:
                self.advance()
            self.skip_newlines()
        if self.peek(0).kind == TK_DEDENT:
            self.advance()
        return stmts

    def _parse_cap_list(self) -> list[str]:
        """Parse `{ a, B.c, c name: Path.fn }` -> a list of name strings.

        The CAPABILITY list, which u_language.html uses throughout its module
        system and which had no parser at all:

            o { Network.HTTP }                          // with capability
            o DB { sql, migrate }                       // injected at deploy
            o Api { Network.HTTP, c http_get: HttpClient.get, c HttpClient.post }
            o => { evens, Stack }                       // export

        Entries may be dotted (`Network.HTTP`), prefixed with `c` (a
        compile-time capability), and may bind (`c http_get: HttpClient.get`).
        Layout is skipped: these lists are written across lines.
        """
        self.expect(TK_OP, '{')
        self.skip_layout()
        items: list[str] = []
        while not (self.peek(0).kind == TK_OP and self.peek(0).value == '}'):
            if self.peek(0).kind == TK_EOF:
                break
            is_ct = False
            if self.peek(0).kind == TK_KW and self.peek(0).value == 'c':
                self.advance()
                is_ct = True
            if self.peek(0).kind not in (TK_IDENT, TK_KW):
                self.advance()          # skip anything unexpected
                continue
            name = self.advance().text_value()
            while self.peek(0).kind == TK_OP and self.peek(0).value == '.':
                self.advance()
                name += '.' + self.advance().text_value()
            if self.peek(0).kind == TK_OP and self.peek(0).value == ':':
                self.advance()          # `c http_get: HttpClient.get` -- the
                tgt = self.advance().text_value()          # bound target
                while self.peek(0).kind == TK_OP and self.peek(0).value == '.':
                    self.advance()
                    tgt += '.' + self.advance().text_value()
            items.append(('c ' if is_ct else '') + name)
            self.skip_layout()
            if (self.match_one_op(',') is None):
                break
            self.skip_layout()
        self.skip_layout()
        self.expect(TK_OP, '}')
        return items

    def _x_is_keyword_here(self) -> bool:
        """Is the `x` at the cursor a KEYWORD, or an ordinary identifier?

        u_language.html contradicts itself about `x`. Its keyword list gives
        TEN single-letter keywords -- a c d e f o r t w z -- and `x` is not
        among them. Its Error Handling section then uses `x` as a keyword in
        exactly two positions:

            x: NetworkError, TimeoutError     -- the declared error list
            x.on(net_policy)                  -- the handler registration

        ...while the rest of the spec writes `x` as an ordinary identifier:

            Vec2(x: 1.0, y: 2.0)      f bad(x: I, y: I = 5)      x = 5 ? ...

        Reserving it unconditionally cost users the most common variable name
        in programming -- `x = 5` was "'x' is not defined" and
        `aa.map(x => x * 2)` was a parse error. Removing it outright breaks the
        spec's error forms (the test suite caught that immediately).

        So: keyword ONLY in those two positions. Everywhere else it is a name.
        `x:` alone is not enough to decide -- `Vec2(x: 1.0)` and
        `f bad(x: I)` are both `x:` -- so the caller must only ask this at
        STATEMENT position, where a bare `x: Type` cannot be a field or param.
        """
        n1 = self.peek(1)
        if n1.kind == TK_OP and n1.value == '.':
            n2 = self.peek(2)
            return n2.kind == TK_IDENT and n2.value == 'on'      # x.on(...)
        if n1.kind == TK_OP and n1.value == ':':
            after_colon = self.peek(2)
            return after_colon.kind in (TK_IDENT, TK_KW) and after_colon.text_value()[:1].isupper()
        # `x ErrType(...)` -- a throw. Uppercase callee only, so `x foo` is not.
        if n1.kind == TK_IDENT and n1.text_value()[:1].isupper():
            return True
        return False

    def parse_func(self) -> FuncDecl:
        t = self.peek(0)
        is_async = False
        is_ct = False

        if t.kind == TK_KW and t.value == 'a':
            is_async = True; self.advance(); t = self.peek(0)
        if t.kind == TK_KW and t.value == 'z':
            is_ct = True; self.advance(); t = self.peek(0)
        # u f — AI-managed function. Parser accepts it; the is_ai flag
        # is stored on the FuncDef node for codegen/tooling to use.
        is_ai = False
        if t.kind == TK_IDENT and t.value == 'u' and self.peek(1).kind == TK_KW and self.peek(1).value == 'f':
            is_ai = True; self.advance(); t = self.peek(0)
        if t.kind == TK_KW and t.value == 'a':
            is_async = True; self.advance(); t = self.peek(0)

        self.expect(TK_KW, 'f')
        # Function modifiers: f+A (async), f+V (vectorized), f+C (capabilities),
        # f+U (unpredictable/nondeterministic), f+X(ErrType) (error contract), etc.
        func_mods = []
        while self.peek(0).kind == TK_OP and _modifier_prefix(self.peek(0).text_value(), '+', 'ABCDEFGHIJKLMNOPQRSTUVWXYZ'):
            mod = self.advance().text_value()
            func_mods.append(mod)
            if mod == '+A':
                is_async = True
        name_tok = self.expect(TK_IDENT, None)
        # GENERIC FUNCTIONS: `f name[T](...)`. u_language.html has two --
        #     z f getter[T_Out](original: F(…) -> T_Out, options: GetterOptions)
        #     f make_getter[T](query: F(I) -> T+A) -> F(I) -> T+A
        # -- and they are load-bearing: `make_getter` is a showcase example, and
        # the whole Database API (`Database.get[User](id)`, `Query[T]`) rests on
        # the same [Param] convention the language uses everywhere else
        # (List[S], DbConnection[...]).
        #
        # Generic CLASSES (`d Box[T]`) already worked; generic FUNCTIONS did not
        # parse at all -- "expected '(', got '['". This is the same block
        # parse_class already uses, applied at the one other place a [T] list
        # can appear, rather than a second implementation of the same idea
        # (the "SAME bug in a second implementation" row, avoided).
        func_type_params = self._parse_type_params()
        # str(): expect() RECORDS the error and returns the offending token
        # anyway, so `f 7()` gave name=7 (an int) and `f` gave name=None. Every
        # downstream consumer then crashed on `node.name.startswith('__')` --
        # the compiler died with an AttributeError on the user's source, hiding
        # every other error in the file. Coercing here fixes it ONCE, at the
        # site that makes the name, rather than defensively at each of the
        # dozens of places that read it.
        name = str(name_tok.value) if name_tok.value is not None else '<missing>'

        self.expect(TK_OP, '(')
        params: list[tuple[str, ModType]] = []
        trailing: list[tuple[str, ModType, Node | None]] = []
        while not (self.peek(0).kind == TK_OP and self.peek(0).value == ')'):
            if self.peek(0).kind == TK_EOF:
                break
            if self.peek(0).kind == TK_OP and self.peek(0).value == '{':
                self.advance()
                while not (self.peek(0).kind == TK_OP and self.peek(0).value == '}'):
                    if self.peek(0).kind == TK_EOF:
                        break
                    fname = self.advance().text_value() if self.peek(0).kind in (TK_IDENT, TK_KW) else self.expect(TK_IDENT, None).text_value()
                    self.expect(TK_OP, ':')
                    ftype = self.parse_type()
                    fdefault: Node | None = None
                    if (self.match_one_op('=') is not None):
                        fdefault = self.parse_expr()
                    trailing.append((fname, ftype, fdefault))
                    if (self.match_one_op(',') is None):
                        break
                self.expect(TK_OP, '}')
                break
            pname = self.advance().text_value() if self.peek(0).kind in (TK_IDENT, TK_KW) else self.expect(TK_IDENT, None).text_value()
            self.expect(TK_OP, ':')
            ptype = self.parse_type()
            # Default value: f greet(name: S = "World")
            if (self.match_one_op('=') is not None):
                pdefault = self.parse_expr()
                trailing.append((pname, ptype, pdefault))
            else:
                params.append((pname, ptype))
            if (self.match_one_op(',') is None):
                break
        self.expect(TK_OP, ')')

        # POSTFIX abstract marker -- u_language.html: "Append ! to an
        # individual method for an abstract method in a partial abstract
        # class", written `f method()!`.
        #
        # Only the PREFIX form `! f name()` was supported, so the spec's own
        # syntax silently fell apart: `f one()! -> I` parsed as FuncDecl(one)
        # plus TWO junk statements -- Literal('->') and Identifier('I'). Those
        # junk members then made _class_has_state() report True for a
        # signatures-only class, so EVERY interface counted as stateful and
        # `d Cc : Aa, Bb` was rejected with "inherits state from more than one
        # parent" even when neither parent had a field. One parser bug, three
        # symptoms.
        is_abstract_postfix = False
        if self.peek(0).kind == TK_OP and self.peek(0).value == '!':
            self.advance()
            is_abstract_postfix = True

        ret = ModType(base='none', mods=[])
        if (self.match_one_op('->') is not None):
            ret = self.parse_type()
        # Extract error types from +X(...) modifiers on the function.
        # e.g. f+X(InsufficientFunds, AccountLocked) withdraw(...)
        error_types = []
        for m in func_mods:
            if m.startswith('+X(') and m.endswith(')'):
                for raw_annotation_1 in m[3:-1].split(','):
                    annotation_name_1 = raw_annotation_1.strip()
                    if annotation_name_1:
                        error_types.append(annotation_name_1)
        # Keep legacy postfix error declarations readable alongside +X.
        while (self.match_one_op('!') is not None):
            error_types.append(self._parse_dotted_name())
        if (self.peek(0).kind == TK_NEWLINE and self.peek(1).value == 'x'
                and self.peek(2).kind == TK_OP and self.peek(2).value == ':'):
            self.advance(); self.advance(); self.advance()
            error_types.append(self._parse_dotted_name())
            while (self.match_one_op(',') is not None):
                error_types.append(self._parse_dotted_name())
        # Extract event types from +C(...) modifiers on the function.
        # Events are uppercase identifiers (RemoveEvent); capabilities are
        # lowercase (db, http); method grants start with dot (.read).
        # +E(...) on functions is accepted for backward compat but deprecated
        # — +E(...) should only appear on type declarations (d).
        event_types = []
        for m in func_mods:
            if m.startswith('+C(') and m.endswith(')'):
                for raw_annotation_2 in m[3:-1].split(','):
                    annotation_name_2 = raw_annotation_2.strip()
                    if annotation_name_2 and annotation_name_2[0].isupper():
                        event_types.append(annotation_name_2)
            elif m.startswith('+E(') and m.endswith(')'):
                # backward compat: +E on functions → treat as +C
                for raw_annotation_4 in m[3:-1].split(','):
                    annotation_name_4 = raw_annotation_4.strip()
                    if annotation_name_4:
                        event_types.append(annotation_name_4)

        # An abstract method has NO body -- parse_block() must not be called,
        # or it would swallow the NEXT member as this method's body.
        body: list[Node | None] = [] if is_abstract_postfix else self.parse_block()
        fn = FuncDecl(line=name_tok.line, col=name_tok.col,
                      name=name, type_params=func_type_params,
                      params=params, trailing=trailing, ret=ret,
                      body=body, is_async=is_async, is_compiletime=is_ct,
                      error_types=error_types, mods=func_mods)
        if event_types:
            fn.event_types = event_types
        if is_ai:
            fn.is_ai = True
        if is_abstract_postfix:
            fn.is_abstract = True
        return fn

    def _reject_annotations(self, members: list[Node | None] | None, cls_name: str) -> None:
        """`@doc("users")` / `@id id: S` are not U. Say so.

        u_language.html 09.1 writes them:

            d @doc("users")          // maps to "users" collection
            User
                @id id:    S         // document ID

        They cannot exist, for a reason stronger than taste: **`@` is already
        U's matrix-multiply operator** (precedence 6, beside `* / %`), bound to
        `__matmul__`. `a @ b` compiles and works. So `@id id: S` is not an
        annotation the parser has not learned yet -- it is `matmul` with a
        missing left operand, and `d @doc("users")` is `matmul` applied to a
        call.

        What it did instead of erroring: `@id id: S` produced TWO junk
        statements -- ExprStmt(Literal('@')) and ExprStmt(Identifier('id')) --
        then declared `id` WITHOUT its annotation, and LINTED CLEAN. The
        primary key silently vanished. (Same shape as t143's `f one()! -> I`:
        a parse failure that produces EXTRA nodes instead of an error.)

        The schema facts belong in `+G` statics, which U already has:

            d User
                store: S +G = "users"   // the collection/table
                key:   S +G = "id"      // the primary key
                id:    S
                age:   I+N              // -> a NULLABLE column, from the TYPE

        No new syntax, no operator collision, and one rule (statics) instead of
        two. It also cannot silently drop anything: `key: S +G = "id"` is an
        ordinary field the compiler already checks. And U's types ARE the
        schema -- `+N` IS the nullability, `= 0` IS the default -- so the only
        facts needing declaration are the two that are genuinely underivable.
        """
        if members is None:
            return
        for m in members:
            if m is not None:
                if isinstance(m, ExprStmt):
                    if m.kind == 'ExprStmt':
                        e: Node | None = m.expr
                        if e is not None:
                            if isinstance(e, Literal):
                                value = e.value
                                if isinstance(value, str):
                                    if e.kind == 'Literal' and value == '@':
                                        self.errors.append(
                                            f"Line {m.line}: "
                                            f"`@` is U's matrix-multiply operator, not an "
                                            f"annotation — `d {cls_name}` cannot use `@doc`/`@id`. "
                                            f"Declare the schema with statics instead: "
                                            f"`store: S +G = \"...\"` for the collection/table and "
                                            f"`key: S +G = \"...\"` for the primary key. "
                                            f"Nullability and defaults come from the field's own type "
                                            f"(`age: I+N`, `n: I = 0`).")
                                        return

    def _parse_type_params(self) -> list[str]:
        """`[T]` / `[T_Out]` / `[K, V]` after a class or function name.

        ONE implementation, used by BOTH `d Box[T]` and `f getter[T_Out](…)`.
        The class form worked and the function form did not parse at all; the
        obvious fix was to write the loop again in parse_func, which is exactly
        how this codebase got `Rx map` and `list map` disagreeing (t131) and the
        bounded/infinite range step disagreeing (t145). Same idea, one place.

        Returns [] when there is no `[`, so callers need no guard.
        """
        type_params: list[str] = []
        if not (self.peek(0).kind == TK_OP and self.peek(0).value == '['):
            return type_params
        self.advance()
        while not (self.peek(0).kind == TK_OP and self.peek(0).value == ']'):
            if self.peek(0).kind == TK_EOF:
                break
            tp = self.advance()
            if tp.kind in (TK_IDENT, TK_KW):
                type_params.append(tp.text_value())
            if self.peek(0).kind == TK_OP and self.peek(0).value == ',':
                self.advance()
        if self.peek(0).kind == TK_OP and self.peek(0).value == ']':
            self.advance()
        return type_params

    def parse_class(self) -> ClassDecl:
        t = self.advance()
        # Modifiers can appear right after d: d+E(TempReading) Thermostat
        # +E(...) on type declarations declares emittable events — stays +E.
        mods = []
        while self.peek(0).kind == TK_OP and _modifier_prefix(self.peek(0).text_value(), '+-', 'ABCDEFGHIJKLMNOPQRSTUVWXYZ'):
            mods.append(self.advance().text_value())
        name = self._parse_dotted_name()
        # Type parameters: `d Box[Elem]`, `d Map[Key, Val]`. Previously the
        # bracket was silently consumed and the parameter names discarded,
        # so a generic class's type-parameter names did not resolve as
        # types in field/method signatures. Capture them here so the
        # linter can register them as valid type names within the class.
        type_params = self._parse_type_params()
        # Modifiers also accepted after name for backward compat: d Foo +R
        while self.peek(0).kind == TK_OP and _modifier_prefix(self.peek(0).text_value(), '+-', 'ABCDEFGHIJKLMNOPQRSTUVWXYZ'):
            mods.append(self.advance().text_value())
        # Extract event types from +E(...) modifiers on the type
        event_types = []
        for m in mods:
            if m.startswith('+E(') and m.endswith(')'):
                for raw_annotation_3 in m[3:-1].split(','):
                    annotation_name_3 = raw_annotation_3.strip()
                    if annotation_name_3:
                        event_types.append(annotation_name_3)
        # !EventType or !(EventType1, EventType2) — shorthand for event types
        while self.peek(0).kind == TK_OP and self.peek(0).value == '!':
            self.advance()
            if self.peek(0).kind == TK_OP and self.peek(0).value == '(':
                self.advance()
                while self.peek(0).kind in (TK_IDENT, TK_KW):
                    event_types.append(self.advance().text_value())
                    if self.peek(0).kind == TK_OP and self.peek(0).value == ',':
                        self.advance()
                    else:
                        break
                if self.peek(0).kind == TK_OP and self.peek(0).value == ')':
                    self.advance()
            elif self.peek(0).kind in (TK_IDENT, TK_KW):
                event_types.append(self.advance().text_value())
        parent: str | None = None
        parent_union: list[str] | None = None
        interfaces = []
        parent_type_args = []
        if (self.match_one_op(':') is not None):
            parent_name = self._parse_dotted_name()
            parent = parent_name
            # A parent may be GENERIC: `d Crate[T] : Box[T]`. Those type
            # arguments were never consumed, so they fell out of the
            # declaration as loose expression statements and the parent was
            # left unattached -- the class silently inherited NOTHING, with no
            # diagnostic. Consume them and keep them on the declaration.
            parent_type_args = []
            if self.peek(0).kind == TK_OP and self.peek(0).value == '[':
                self.advance()
                while not (self.peek(0).kind == TK_OP and self.peek(0).value == ']'):
                    if self.peek(0).kind in (TK_IDENT, TK_KW):
                        parent_type_args.append(self._parse_dotted_name())
                    else:
                        self.advance()
                    if self.peek(0).kind == TK_OP and self.peek(0).value == ',':
                        self.advance()
                    elif not (self.peek(0).kind == TK_OP and self.peek(0).value == ']'):
                        break
                if self.peek(0).kind == TK_OP and self.peek(0).value == ']':
                    self.advance()
            # Union RHS: `d Foo : Bar | Baz | S`. A union can never be a
            # base class (you can't inherit from a union, and U has no
            # multiple inheritance), so a `|` after the first name means
            # this declaration is unambiguously a type ALIAS for the
            # union, not inheritance. Collect all members.
            if self.peek(0).kind == TK_OP and self.peek(0).value == '|':
                union_members: list[str] = []
                union_members.append(parent_name)
                parent_union = union_members
                while (self.match_one_op('|') is not None):
                    union_members.append(self._parse_dotted_name())
            # Comma-separated: `d Circle : Shape, Drawable, Printable`.
            # First = parent class, rest = interfaces. The compiler
            # later checks that at most one has state.
            elif self.peek(0).kind == TK_OP and self.peek(0).value == ',':
                while (self.match_one_op(',') is not None):
                    interfaces.append(self._parse_dotted_name())
        if (self.peek(0).kind == TK_NEWLINE and self.peek(1).value == 'e'
                and self.peek(2).kind == TK_OP and self.peek(2).value == ':'):
            self.advance(); self.advance(); self.advance()
            event_types.append(self._parse_dotted_name())
            while (self.match_one_op(',') is not None):
                event_types.append(self._parse_dotted_name())
        members = self.parse_block()
        self._reject_annotations(members, name)
        # Alias vs inheritance discriminator (u_language.html §07.x):
        #   - a union RHS  -> always an alias (handled above)
        #   - a single-name RHS with NO body -> alias (a distinct empty
        #     subclass would be pointless; starting as an alias lets it
        #     be "extended later" into a real subclass by adding members)
        #   - a single-name RHS WITH a body -> inheritance (unchanged)
        is_alias = (parent_union is not None) or (parent is not None and not members)
        alias_target = parent if is_alias else None
        if parent_union is not None:
            alias_target = '|'.join(parent_union)
        _cd = ClassDecl(line=t.line, col=t.col,
                        name=name, parent=(None if is_alias else parent),
                        interfaces=interfaces, event_types=event_types,
                        mods=mods, members=members,
                        is_alias=is_alias, alias_target=alias_target,
                        type_params=type_params)
        # the parent's type arguments, e.g. the [T] in `d Crate[T] : Box[T]`
        _cd.parent_type_args = parent_type_args
        return _cd

    def _parse_template_parts(self, content: str, line: int) -> list[str | Node]:
        r"""Split template content at {{expr}} boundaries into [str, Node, ...].

        Uses _split_interp -- THE one placeholder scanner, shared with plain
        strings. This used to carry its own copy, which is how it ended up
        taking the FIRST `}` and building an Identifier out of raw text while
        strings did the right thing. Same idea written twice; fixed once.

        A placeholder is a full EXPRESSION, parsed here. u_language.html says
        so -- "The {} blocks inside them are full U expressions (not just
        simple substitution)" -- and its flagship example needs it:

            html`<ul>{{users.map(u => html`<li>{{u.name}}</li>`)}}</ul>`

        Single braces are LITERAL, which is what makes the foreign languages
        work: `css`body { color: red }`` and `regex`\d{4}`` are now writable.
        See _split_interp for why {{ }} and not { }.
        """
        chunks = _split_interp(content)
        parts: list[str | Node] = []
        for idx in range(len(chunks)):
            chunk = chunks[idx]
            text = chunk.text
            if not chunk.is_expression:
                if text:
                    parts.append(text)
                continue
            src = text.strip()
            if not src:
                if chunk.is_raw:
                    parts.append('{{{' + text + '}}}')
                continue
            is_raw = chunk.is_raw
            sub = self._parse_interpolation_expr(src, True)
            if sub is None:
                # Preserve rejected placeholders verbatim, including braces.
                opening = '{{{' if is_raw else '{{'
                closing = '}}}' if is_raw else '}}'
                parts.append(opening + text + closing)
                continue
            if is_raw:
                sub._raw = True  # Mark as triple-brace (raw/unescaped)
            parts.append(sub)
        return parts

    def _is_type_path(self, node: Node | None) -> bool:
        """True if `node` is a pure name path — a bare Identifier or a
        dotted chain of them (Shape, Shape.Circle) — the only shape a
        type reference can take. `.i()` on such a receiver is the
        type-test; on anything else (a call result, an index, a field of
        a value) it falls through to an ordinary method call. Like `c`
        for `.c()`, `i` is thereby a reserved built-in method name: a
        user type can't define its own `i` method, since `Type.i(x)` is
        always the is-a test."""
        if isinstance(node, Identifier):
            return True
        if isinstance(node, Member):
            return not node.optional and self._is_type_path(node.obj)
        return False

    def _flatten_type_path(self, node: Node | None) -> str:
        """
        Reconstruct a dotted type name ("Shape.Circle") from the AST
        node the postfix parser built for it — an Identifier for a bare
        name, or a nested Member chain for a dot-namespaced one. Used by
        Type.d(value) type-test parsing, where the type being tested is
        whatever was parsed to the left of `.d(`.
        """
        if isinstance(node, Identifier):
            return node.name
        if isinstance(node, Member):
            return f'{self._flatten_type_path(node.obj)}.{node.attr}'
        # Anything else (e.g. a generic Index node Stack[I]) isn't
        # supported as a .d() target yet — return a marker the linter
        # will reject with a clear message rather than silently mangling.
        return '<unsupported-type-expr>'

    def _parse_dotted_name(self) -> str:
        """
        u_language.html §07.5: `d Foo.Bar : Foo` — U has no enum keyword;
        dot-namespaced nested type declarations are the replacement, and
        the dotted name IS the type's own full name (e.g. "Color.Red",
        "NetworkError.Transport.Timeout" — arbitrary nesting depth). The
        previous version consumed exactly one bare identifier for a
        class name/parent, silently leaving `.Red : Color` unconsumed —
        no error reported anywhere, the leftover tokens made parse_block()
        see a non-INDENT token and return an empty body, and the class's
        own name silently lost its namespace suffix entirely. Same class
        of silent-data-loss bug as the multiple-! ErrType case fixed
        last round, found the same way: by inspecting the parsed AST
        directly rather than trusting a zero-error result.
        """
        # str(): expect() RECORDS an error and returns the offending token
        # anyway, so on `d 5` the value here is the int 5 and '.'.join CRASHED
        # the compiler with a TypeError -- on the user's source, with a Python
        # traceback, hiding every other error in the file behind it. The parse
        # error is already reported by expect(); the crash added nothing except
        # taking the compiler down. Three standard-library modules did this.
        parts = [str(self.expect(TK_IDENT, None).value)]
        while self.peek(0).kind == TK_OP and self.peek(0).value == '.':
            self.advance()
            parts.append(str(self.expect(TK_IDENT, None).value))
        return '.'.join(parts)

    def parse_program(self) -> Program:
        prog = Program()
        while self.peek(0).kind != TK_EOF:
            self.skip_newlines()
            # At top level, DEDENT tokens are structural leftovers from
            # class/function blocks that have already been parsed by
            # parse_block.  Consume them silently rather than letting
            # parse_primary turn them into phantom Literal(true) nodes.
            while self.peek(0).kind in (TK_INDENT, TK_DEDENT):
                self.advance()
            if self.peek(0).kind == TK_EOF:
                break
            before = self.pos
            stmt = self.parse_stmt()
            if (stmt is not None):
                prog.body.append(stmt)
            if self.pos == before:
                stalled = self.peek(0)
                self.errors.append("Line " + str(stalled.line) + ": unexpected token at program level: " + stalled.kind)
                self.advance()
        return prog
    def _error(self, line_or_msg: int | str, msg: str | None=None) -> None:
        """Non-fatal parse error -- record and continue. Accepts either
        (msg) or (line, msg), so existing two-argument callers keep working."""
        if msg is None:
            self.errors.append(str(line_or_msg))
        else:
            self.errors.append('Line ' + str(line_or_msg) + ': ' + msg)

    def error(self, msg: str='Parse error') -> None:
        """Handle parse errors gracefully."""
        tok = self.peek(0)
        raise SyntaxError(f'Parse error at {tok.__repr__()}: {msg}')


