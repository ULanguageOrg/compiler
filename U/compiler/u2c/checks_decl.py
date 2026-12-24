"""Declaration- and identifier-validation checks for the U linter.

Extracted from linter.py as a behavior-preserving refactor: these methods
form a cohesive cluster (validating class declarations, member uniqueness,
method-name shape, and identifier well-formedness) and depend only on
self.err and read-only symbol tables, so they compose cleanly as a mixin.
Linter inherits from DeclChecksMixin; every method still binds to the same
self, so behavior is identical to when they lived inline. Splitting them out
keeps linter.py focused and gives declaration checks their own home.
"""
from __future__ import annotations

from .ast_nodes import ClassDecl, VarDecl, FuncDecl


class DeclChecksMixin:
    def _check_hash_equals_consistency(self, node: ClassDecl):
        """
        u_language.html §08.5: __hash__ and __equals__ "must be
        consistent... Override both or neither." Classes defining
        neither get structural defaults (all fields compared/hashed) —
        not yet implemented at the codegen level (needs real map/set
        support, still stubbed — see u_runtime.h), but this specific
        rule is a pure signature-presence check, checkable now
        independent of whether maps themselves work yet. A class
        defining exactly one of the pair is a real, catchable mistake:
        it silently breaks the "consistent with" invariant the very
        first time such an object is used as a map key.
        """
        has_hash = any(m.kind == 'FuncDecl' and m.name == '__hash__' for m in node.members)
        has_equals = any(m.kind == 'FuncDecl' and m.name == '__equals__' for m in node.members)
        if has_hash and not has_equals:
            self.err(node, f"'{node.name}' defines __hash__ without __equals__ — "
                            f"u_language.html requires overriding both or neither, "
                            f"so __hash__()/__equals__() stay consistent for map-key use")
        elif has_equals and not has_hash:
            self.err(node, f"'{node.name}' defines __equals__ without __hash__ — "
                            f"u_language.html requires overriding both or neither, "
                            f"so __hash__()/__equals__() stay consistent for map-key use")

    # Keyword letters and the single allowed single-letter type
    # parameter, exempt from the multi-letter rule.
    _KEYWORD_LETTERS = frozenset('a c d e f o r t w z'.split())

    def _valid_identifier(self, name: str, is_property: bool = False):
        """Return None if `name` is a well-formed U identifier, else a
        human-readable reason string. Rules (u_language.html §03):
          - ASCII only: [A-Za-z_][A-Za-z0-9_]*.
          - A leading '_' marks a private member (must be followed by a letter).
          - Properties (class fields) may be single-letter — even keyword
            letters, because member position after `.` is unambiguous.
          - Everything else (variables, parameters, functions, classes)
            must be ≥2 characters. `T` is the lone exception (type param).
        """
        if name == 'T':
            return None  # the one blessed single-letter (type parameter)
        if not name:
            return "empty identifier"
        # A NAME MUST BE A STRING. It is not always: a malformed declaration
        # can put a literal where the parser expected an identifier, and the
        # name arrives as an int -- at which point re.fullmatch raised
        # TypeError and the COMPILER CRASHED, with a Python traceback, on the
        # user's source. Three standard-library modules did this.
        #
        # A crash is never an acceptable answer to bad input: the user gets no
        # line number, no message they can act on, and no reason to believe the
        # rest of their file is fine. Report it as what it is.
        if not isinstance(name, str):
            return (f"{name!r} is not an identifier — a name is expected here "
                    f"(a literal cannot be a declaration name)")
        # ASCII shape check.
        import re as _re
        if not _re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', name):
            if any(ord(c) > 127 for c in name):
                return (f"'{name}' contains non-ASCII characters — identifiers are "
                        f"ASCII letters/digits/underscore only (put Unicode text in "
                        f"string literals, not names)")
            if name[0].isdigit():
                return f"'{name}' starts with a digit — identifiers must start with a letter or '_'"
            return f"'{name}' contains an illegal character — identifiers are [A-Za-z_][A-Za-z0-9_]* only"
        if name.startswith('_'):
            if len(name) < 2:
                return "'_' alone is not a valid identifier — a private name needs a letter after '_'"
            if not name[1].isalpha():
                return (f"'{name}' — a private name must have a letter immediately after '_' "
                        f"(e.g. '_helper', not '_1')")
            return None
        # Single-letter rule (u_language.html §03): single-letter names are
        # NEVER valid for variables, parameters, functions, or classes — a name
        # must be at least two characters. Single letters ARE fine as properties
        # (class fields): member access after `.` is unambiguous, so point.x,
        # point.c, node.f are all valid fields. `T` (handled above) is the sole
        # exception, for the conventional type parameter.
        if len(name) == 1:
            if is_property:
                return None  # point.x, point.c, node.f — all valid fields
            return (f"'{name}' is a single letter — variables, parameters, "
                    f"functions, and classes must be at least two characters "
                    f"(single letters are valid only as properties, and 'T' as "
                    f"the type parameter)")
        return None

    def _check_identifier(self, name: str, node: Node, is_property: bool = False):
        reason = self._valid_identifier(name, is_property=is_property)
        if reason:
            self.err(node, f"Invalid identifier: {reason}")

    def _check_duplicate_members(self, node: ClassDecl):
        """A class may not declare two fields with the same name, nor two
        methods with the same name AND same arity. U supports overloading
        (same method name, DIFFERENT parameter count), so a duplicate
        method is specifically same-name-same-arity — otherwise which
        definition wins is undefined, a silent ambiguity almost always
        caused by a copy-paste or bad merge. Fields have no overloading,
        so any repeated field name is a duplicate. Only members declared
        directly on THIS class are checked (inheritance legitimately
        overrides a parent member)."""
        seen_fields = set()
        seen_methods = set()  # (name, arity) pairs
        for m in node.members:
            if m.kind == 'VarDecl':
                if m.name in seen_fields:
                    self.err(m, f"duplicate field '{m.name}' in '{node.name}' — a field name "
                                f"may appear only once (this is almost always a copy-paste or "
                                f"bad merge; the later declaration would silently shadow the "
                                f"earlier one)")
                seen_fields.add(m.name)
            elif m.kind == 'FuncDecl':
                key = (m.name, len(m.params))
                if key in seen_methods:
                    self.err(m, f"duplicate method '{m.name}' with {len(m.params)} parameter(s) "
                                f"in '{node.name}' — a method may be overloaded only by a "
                                f"DIFFERENT parameter count; two definitions with the same name "
                                f"and arity are ambiguous")
                seen_methods.add(key)

    def _check_method_names(self, node: ClassDecl):
        """Validate every method name. Single-letter names are rejected
        because they're reserved for the language's own built-in methods
        — `.c()` (copy), `.i()` (is-a type test), `.on()` (iterate) —
        recognized purely by their one-letter name in postfix position;
        allowing a user method named `i` or `c` would make `Type.i(x)` /
        `value.c()` ambiguous. Beyond that, method names follow the same
        general identifier rules as anything else (ASCII shape, private
        `_` prefix meaning), except `__dunder__` protocol methods, whose
        surrounding underscores are the protocol convention rather than a
        privacy marker."""
        for member in node.members:
            if member.kind != 'FuncDecl':
                continue
            mname = member.name
            if mname.startswith('__') and mname.endswith('__'):
                continue  # protocol dunder — exempt from shape rules
            if len(mname) == 1 and mname.isalpha():
                self.err(member, f"Method name '{mname}' is a single letter — "
                                 f"reserved for built-in methods (.c/.i/.on). "
                                 f"User-defined methods must be at least two characters.")
                continue
            self._check_identifier(mname, member)

    def _is_known_member(self, cname: str, attr: str) -> bool:
        """Whether `attr` is a legitimate member of class `cname`."""
        # Built-in methods available on all types
        if attr in ('c', 'i', 'on'):
            return True
        # List/collection methods
        _LIST_METHODS = {'length', 'push', 'pop', 'concat', 'slice', 'reverse',
                          'sort', 'sum', 'product', 'min', 'max', 'mean', 'median',
                          'dot', 'cross', 'norm', 'frequency', 'to_set', 'to_array',
                          'map', 'filter', 'reduce', 'flat', 'all', 'any', 'find',
                          'includes', 'index', 'join', 'count', 'off', 'handlers', 'merge', 'zip', 'and_stream', 'or_stream', 'take', 'skip', 'until', 'window', 'debounce', 'throttle', 'delay', 'scan', 'distinct', 'buffer', 'drop', 'latest', 'emit', 'first', 'last', 'string', 'dispatch'}
        if cname.startswith('[') and attr in _LIST_METHODS:
            return True
        # Set/Map methods
        if cname.startswith('{') and attr in {'has', 'add', 'remove', 'size',
                                               'keys', 'values', 'entries',
                                               'to_array', 'to_set'}:
            return True
        # +W stream/Rx methods available on all types
        _STREAM_METHODS = {'on', 'off', 'handlers', 'emit',
                           'map', 'filter', 'reduce',
                           'merge', 'zip', 'and_stream', 'or_stream',
                           'take', 'skip', 'until', 'window',
                           'debounce', 'throttle', 'delay',
                           'scan', 'distinct', 'buffer',
                           'drop', 'latest', 'first', 'last', 'string', 'dispatch'}
        if attr in _STREAM_METHODS:
            return True
        seen = set()
        cur = cname
        while cur and cur not in seen and cur in self.class_table:
            seen.add(cur)
            if (cur, attr) in self.class_methods:
                return True
            if attr in self.class_fields.get(cur, {}):
                return True
            parent = getattr(self.class_table[cur], 'parent', None)
            cur = parent
        return False
