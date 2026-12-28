"""
u2c.tokenizer — state-machine lexer for the U language.

Handles nested block comments, string/template literal escaping, indentation
(Python-style INDENT/DEDENT), and the two-character operator set including
`?.` (optional chain), `??` (null coalesce), `=>` (arrow), `->` (return type)
and the compound modifier tokens `+R -M +M(MVCC)` etc.
"""

from dataclasses import dataclass
from typing import Any, List, Optional

TK_KW      = 'KW'
TK_IDENT   = 'IDENT'
TK_INT     = 'INT'
TK_UINT    = 'UINT'
TK_FLOAT   = 'FLOAT'
TK_STR     = 'STR'
TK_ASTR    = 'ASTR'       # ASCII string literal: '...' — compile-time ASCII-only, no interpolation
TK_TEMPLATE= 'TEMPLATE'
TK_COMMENT = 'COMMENT'
TK_OP      = 'OP'
TK_NEWLINE = 'NEWLINE'
TK_INDENT  = 'INDENT'
TK_DEDENT  = 'DEDENT'
TK_EOF     = 'EOF'

# u_language.html, "Keywords": "Thirteen keywords total: ten single-letter
# ( a c d e f o r t w z ) and three multi-letter literals ( none, true, false )."
#
# `x` is an ELEVENTH, and the spec CONTRADICTS ITSELF about it: the keyword
# list omits it, but the Error Handling section uses it as one --
#   "the compiler checks exhaustiveness against the function's declared
#    x: ErrType list"
#   "At the call site: x.on() (or e.on()) registers typed handlers"
# while ALSO writing x as an ordinary identifier throughout:
#   Vec2(x: 1.0, y: 2.0)   f bad(x: I, y: I = 5)   x = 5 ? ...
#
# Both readings are live, so `x` is CONTEXTUAL: a keyword only in the two
# statement positions the spec gives it (`x: ErrType, ...` and `x.on(...)`),
# and an ordinary identifier everywhere else. Removing it outright breaks the
# spec's error forms; keeping it unconditionally costs users the single most
# common variable name in programming. See _x_is_keyword_here in parser.py.
KEYWORDS = {'f', 'a', 'c', 'z', 'd', 'r', 'o', 'e', 'w', 't', 'x', 'none', 'true', 'false'}
MODIFIERS = {'+R', '-R', '+M', '-M', '+N', '-N', '+V', '-V', '+A', '-A', '+C', '-C', '+U', '-U', '+X', '-X'}


@dataclass
class Token:
    kind: str
    value: str | int | float | bool | None
    line: int
    col: int

    def text_value(self) -> str:
        """A lexical spelling for string-valued tokens only (not numeric values)."""
        value = self.value
        return value if isinstance(value, str) else ''

    def __repr__(self) -> str:
        value = self.value
        return self.kind + '(' + repr(value) + ')@' + str(self.line) + ':' + str(self.col)


def _ascii_alpha(c: str) -> bool:
    return ('a' <= c and c <= 'z') or ('A' <= c and c <= 'Z')


def _ascii_alnum(c: str) -> bool:
    return _ascii_alpha(c) or ('0' <= c and c <= '9')


def _hex_codepoint(ch: str) -> str:
    """Lowercase hexadecimal code point with at least two digits."""
    digits = "0123456789abcdef"
    number = ord(ch)
    result = digits[number % 16]
    number = number // 16
    while number > 0:
        result = digits[number % 16] + result
        number = number // 16
    if len(result) == 1:
        result = "0" + result
    return result


def tokenize(src: str) -> List[Token]:
    tokens: List[Token] = []
    i = 0
    line = 1
    col = 1
    n = len(src)
    indent_stack = [0]
    at_line_start = True
    bracket_depth = 0          # implicit line joining inside ( ) [ ] { }
    # Explicit function-scoped locals for mechanical translation. Their first
    # use on each token path follows an assignment.
    j: int = 0
    buf: List[int] = []
    raw: str = ""
    value: str | int | float | bool | None = 0


    while i < n:
        ch = src[i]

        # ── Indentation (TABS ONLY) ─────────────────────────────────────
        if at_line_start:
            j = i
            while j < n and src[j] == '\t':
                j += 1
            tabs = len(src[i:j])
            # Reject leading spaces (U is tabs-only)
            if j < n and src[j] == ' ' and src[j:j+1] not in ('\n', '\r', ''):
                # Check if the space is actual indentation before code
                rest_start = j
                while j < n and src[j] == ' ':
                    j += 1
                if j < n and src[j] not in '\n\r':
                    tokens.append(Token('ERROR', f"leading spaces are not allowed — "
                                 f"U uses tabs for indentation, not spaces", line, col))
            # OPERATOR-LED CONTINUATION. A line whose first token is a binary
            # operator continues the expression above it:
            #
            #     cmd: S +M = "certbot"
            #         + " -d " + domain        <-- continuation, not a block
            #
            # Without this the INDENT opened a block, the parser lost the
            # enclosing function, and every name declared in it read as
            # undefined -- the single largest source of "is not defined".
            # Deliberately NARROW: `<<` leads a transaction block and `=>`
            # follows `r`, so neither counts.
            _cont = False
            if j < n and src[j] not in '\n\r' and bracket_depth == 0:
                if src[j:j+2] in ('??', '~&', '~|', '~^'):
                    _cont = True
                elif src[j] in ('!', ':'):
                    # `!` and `:` both serve as the block-level else arm
                    # separator.  Each leads TWO different things:
                    #   a bare `!` or `:` on its own line is a guard's else
                    #   arm, and the INDENT/DEDENT around it must be
                    #   suppressed so the two arms stay one construct;
                    #   `!expr` is logical NOT starting a STATEMENT --
                    #     !rows ?
                    #     !regex`^[a-z]*$`.test(fb) ?
                    #   and `:` followed by a type is a declaration.
                    #   Suppressing indentation there loses the line's
                    #   block structure entirely. `if (!$x)` is ubiquitous, so
                    #   treating every leading `!` as a continuation dropped
                    #   the INDENT for the statement and the matching DEDENT
                    #   later closed the enclosing FUNCTION, ejecting whatever
                    #   followed -- reported as "Return outside function".
                    _k = j + 1
                    while _k < n and src[_k] in ' \t':
                        _k += 1
                    _cont = (_k >= n or src[_k] in '\n\r')
                elif src[j] in '+-*/%?' and src[j:j+2] != '//':
                    _cont = True

            if j < n and src[j] not in '\n\r' and bracket_depth == 0 and not _cont:
                # bracket_depth > 0: we are inside ( ) [ ] { }, where a newline
                # is just whitespace. Indentation there is alignment, not
                # structure. (Python's rule, and U's own spec relies on it.)
                cur = indent_stack[-1]
                if tabs > cur:
                    indent_stack.append(tabs)
                    tokens.append(Token(TK_INDENT, tabs, line, col))
                while tabs < indent_stack[-1]:
                    indent_stack.pop()
                    tokens.append(Token(TK_DEDENT, indent_stack[-1], line, col))
            i = j
            col = tabs + 1
            at_line_start = False
            continue

        # ── Nested block comment /* ... */ ──────────────────────────────
        if src[i:i + 2] == '/*':
            depth = 1
            j = i + 2
            start_line = line
            while j < n and depth > 0:
                if src[j:j + 2] == '/*':
                    depth += 1
                    j += 2
                elif src[j:j + 2] == '*/':
                    depth -= 1
                    j += 2
                else:
                    if src[j] == '\n':
                        line += 1
                        col = 1
                    j += 1
            tokens.append(Token(TK_COMMENT, src[i:j], (start_line if start_line else line), col))
            i = j
            continue

        # ── Line comment ─────────────────────────────────────────────────
        if src[i:i + 2] == '//':
            j = i
            while j < n and src[j] != '\n':
                j += 1
            tokens.append(Token(TK_COMMENT, src[i:j], line, col))
            i = j
            continue

        # ── Newline ──────────────────────────────────────────────────────
        if ch in '\n\r':
            tokens.append(Token(TK_NEWLINE, '\n', line, col))
            line += 1
            col = 1
            i += (2 if src[i:i + 2] == '\r\n' else 1)
            at_line_start = True
            continue

        if ch in ' \t':
            col += 1
            i += 1
            continue

        # ── Strings ──────────────────────────────────────────────────────
        # Double-quoted "..." → TK_STR: UTF-8, supports {{...}} interpolation.
        # Single-quoted '...' → TK_ASTR: ASCII-only (0x01–0x7F), no interpolation.
        # Both share escape sequences (\n \r \t \0 \\ \<quote>).
        if ch in '"\'':
            quote = ch
            is_ascii_lit = (quote == "'")
            j = i + 1
            buf = []
            while j < n and src[j] != quote:
                if src[j] == '\\' and j + 1 < n:
                    esc = src[j + 1]
                    if esc == 'n':
                        buf.append(10)
                    elif esc == 'r':
                        buf.append(13)
                    elif esc == 't':
                        buf.append(9)
                    elif esc == '0':
                        buf.append(0)
                    elif esc == '\\':
                        buf.append(92)
                    elif esc == quote:
                        buf.append(ord(quote))
                    else:
                        # Unknown escape — keep as-is (two chars)
                        buf.append(92)
                        buf.append(ord(esc))
                    j += 2
                else:
                    if is_ascii_lit and ord(src[j]) > 127:
                        message = (f"non-ASCII byte 0x{_hex_codepoint(src[j])} in single-quoted "
                                   f"string — '...' is ASCII-only (0x01–0x7F); use "
                                   f"\"...\" for UTF-8 text")
                        error_col = col + (j - i) if col + (j - i) else col
                        tokens.append(Token('ERROR', message, line, error_col))
                    buf.append(ord(src[j]))
                    j += 1
            tokens.append(Token(TK_ASTR if is_ascii_lit else TK_STR, ''.join(chr(code) for code in buf), line, col))
            i = j + 1
            col += (j - i + 1) + 1
            continue

        # ── Template literal tag`...` ───────────────────────────────────
        if ch == '`':
            j = i + 1
            buf = []
            while j < n and src[j] != '`':
                buf.append(ord(src[j]))
                if src[j] == '\n':
                    line += 1
                    col = 1
                j += 1
            tokens.append(Token(TK_TEMPLATE, ''.join(chr(code) for code in buf), line, col))
            i = j + 1
            continue

        # ── Numbers ──────────────────────────────────────────────────────
        if ch.isdigit() or (ch == '-' and i + 1 < n and src[i + 1].isdigit()
                             and (not tokens or not (tokens[-1].kind in (TK_IDENT, TK_INT, TK_UINT, TK_FLOAT, TK_STR, TK_ASTR, TK_TEMPLATE)
                                  or tokens[-1].kind == TK_OP and tokens[-1].value in (')',']','}')
                                  or tokens[-1].kind == TK_KW and tokens[-1].value in ('true','false','none')))):
            j = i
            if src[j] == '-':
                j += 1
            # Hex literal: 0x... or 0X...
            if j + 1 < n and src[j] == '0' and src[j + 1] in ('x', 'X'):
                j += 2  # skip 0x
                while j < n and (src[j].isdigit() or src[j] in 'abcdefABCDEF_'):
                    j += 1
                raw = src[i:j].replace('_', '')
                value = int(raw, 16)
                if j < n and src[j] == 'u' and (j+1 == n or not (src[j+1].isalnum() or src[j+1] == '_')):
                    j += 1
                    tokens.append(Token(TK_UINT, value, line, col))
                else:
                    tokens.append(Token(TK_INT, value, line, col))
            # Binary literal: 0b... or 0B...
            elif j + 1 < n and src[j] == '0' and src[j + 1] in ('b', 'B'):
                j += 2
                while j < n and src[j] in '01_':
                    j += 1
                raw = src[i:j].replace('_', '')
                value = int(raw, 2)
                if j < n and src[j] == 'u' and (j+1 == n or not (src[j+1].isalnum() or src[j+1] == '_')):
                    j += 1
                    tokens.append(Token(TK_UINT, value, line, col))
                else:
                    tokens.append(Token(TK_INT, value, line, col))
            else:
                # Decimal, with _ separators (200_000_000)
                while j < n and (src[j].isdigit() or src[j] == '_'):
                    j += 1
                if j < n and src[j] == '.' and j + 1 < n and src[j + 1].isdigit():
                    j += 1
                    while j < n and (src[j].isdigit() or src[j] == '_'):
                        j += 1
                    tokens.append(Token(TK_FLOAT, float(src[i:j].replace('_', '')), line, col))
                else:
                    value = int(src[i:j].replace('_', ''))
                    if j < n and src[j] == 'u' and (j+1 == n or not (src[j+1].isalnum() or src[j+1] == '_')):
                        j += 1
                        tokens.append(Token(TK_UINT, value, line, col))
                    else:
                        tokens.append(Token(TK_INT, value, line, col))
            col += j - i
            i = j
            continue

        # ── Modifier tokens +R -M +M(MVCC) ──────────────────────────────
        if ch in '+-' and i + 1 < n and src[i + 1].isupper():
            mod = src[i:i + 2]
            if mod in MODIFIERS or (ch == '+' and src[i + 1] in 'RMNVCAFWGOCUXE'):
                j = i + 2
                policy = ''
                # Which modifiers take a parenthesised policy is a fixed,
                # small set: +M(MVCC), +R(GPU|RAII), +A(500|w), +F(sig),
                # +C(caps) for capabilities (on functions and params),
                # +X(errors) for error contracts,
                # +E(events) for event declarations on types (d) only.
                # Policy contents are NOT uniform -- identifier, number, or
                # empty -- so the reliable discriminator is the modifier, not
                # the payload. +N/-N never take one, which is what makes the
                # nullable constructor `I+N("42")` lex as I / +N / ( / "42" / )
                # instead of collapsing into one bogus `+N("42")` token.
                if j < n and src[j] == '(' and mod not in ('+N', '-N'):
                    k = src.index(')', j)
                    policy = src[j:k + 1]
                    j = k + 1
                tokens.append(Token(TK_OP, mod + policy, line, col))
                col += j - i
                i = j
                continue

        # ── Multi-char operators ─────────────────────────────────────────
        two = src[i:i + 2]
        three = src[i:i + 3]
        if three in ('...', '<<=', '>>='):
            tokens.append(Token(TK_OP, three, line, col))
            col += 3
            i += 3
            continue
        if two in ('=>', '->', '??', '<<', '>>', '**', '&&', '||',
                   '==', '!=', '<=', '>=', '++', '--', '+=', '-=', '*=', '/=',
                   '?.', '=!', '!.', '..', '::', '~&', '~|', '~^', '~<', '~>', '~!'):
            tokens.append(Token(TK_OP, two, line, col))
            col += 2
            i += 2
            continue

        # ── Single-char operators & punctuation ─────────────────────────
        if ch in '?!&|=<>+-*/%^~,:;.()[]{}\\@#':
            # IMPLICIT LINE JOINING: track bracket depth so INDENT/DEDENT are
            # suppressed inside ( ) [ ] { }. u_language.html's own JIT example
            # spans lines inside a { } bag:
            #     plugin: SummaryPlugin+A = a o(llm_generated_path, {
            #         Templates,                   // grant
            #         Network.LLM.Summariser       // grant
            #     })
            # and the stdlib does the same for a trailing options bag and for
            # nested list-of-map literals. Without this the tokenizer emits
            # INDENT mid-expression and the parser reports
            # "expected IDENT, got INDENT".
            # ONLY [ and { -- NOT ( . U uses parens FOR BLOCKS:
            #     "No {} · () for blocks and grouping · last expr is value"
            # so `o Math.Linear => (` opens a block whose body IS indentation-
            # structured. Suppressing INDENT inside ( broke 10 tests with
            # "Return outside function" -- the namespace body lost its shape.
            #
            # `[` and `{` are pure data: list literals, map/set literals, and
            # the trailing options bag. A newline inside them is alignment.
            if ch in '[{':
                bracket_depth += 1
            elif ch in ']}':
                bracket_depth = max(0, bracket_depth - 1)
            tokens.append(Token(TK_OP, ch, line, col))
            col += 1
            i += 1
            continue

        # ── Identifiers / keywords ───────────────────────────────────────
        # ASCII-only by design: U identifiers are [A-Za-z_][A-Za-z0-9_]*
        # (the multi-letter / privacy rules are enforced in a later
        # validation pass, which needs the token lexed first to report a
        # good error). Using Python's unicode-aware .isalpha()/.isalnum()
        # here would silently admit `café` or `π`; restrict to ASCII.
        if _ascii_alpha(ch) or ch == '_':
            j = i
            while j < n and (_ascii_alnum(src[j]) or src[j] == '_'):
                j += 1
            word = src[i:j]
            kind = TK_KW if word in KEYWORDS else TK_IDENT
            tokens.append(Token(kind, word, line, col))
            col += j - i
            i = j
            continue

        tokens.append(Token(TK_OP, ch, line, col))
        col += 1
        i += 1

    while len(indent_stack) > 1:
        indent_stack.pop()
        tokens.append(Token(TK_DEDENT, indent_stack[-1], line, col))
    tokens.append(Token(TK_EOF, None, line, col))
    return tokens
