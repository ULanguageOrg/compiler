"""
u2c.codegen.ctypes_map — ModType -> C type string.

The mapping table implements the modifier algebra directly:

    -R (default)  stack value             `T`            (plain struct/scalar)
    +R            heap, ARC-managed       `T*`           (u_alloc'd, refcounted)
    -M (default)  immutable               `const` prefix on the pointee
    +M            mutable                 no `const`
    +N            nullable                allowed to be NULL; -N (default)
                  is enforced by the linter before codegen ever sees a
                  dereference, so no runtime null-check is emitted for
                  -N values — the same "we never emit code we don't need"
                  argument the language reference makes for -R/-M.
    [T]           list                   `UList_<T>*`  (monomorphized —
                                           see structs.py:emit_list_types)
    {K:V} / {T}   map / set               `UMap*` / `USet*` (opaque handle;
                                           see runtime/u_runtime.h — backing
                                           implementation is a stub, see
                                           README "Known limitations")
    +A            pending/async value     `UFiber*` (opaque handle; the
                                           fiber runtime itself — malloc'd
                                           stack segments swapped via
                                           ucontext — is not implemented
                                           in this prototype; see README)
"""

from typing import Dict

from ..ast_nodes import ModType

PRIM_MAP: Dict[str, str] = {
    'I': 'int32_t', 'U': 'uint32_t',
    # Width variants -- "width specifiers suffix the letter". `I` IS I32 and
    # `R` IS R64; the bare letter is the common width. See sigs.WIDTH_TYPES.
    'I8': 'int8_t',   'I16': 'int16_t', 'I32': 'int32_t', 'I64': 'int64_t',
    'U8': 'uint8_t',  'U16': 'uint16_t','U32': 'uint32_t','U64': 'uint64_t',
    'R32': 'float',   'R64': 'double',
    'R': 'double',
    'S': 'char*',
    'L': 'bool',
    'B': 'uint8_t',
    'Q': 'UQ',  # deferred rational: { double num; double den; } — R64 floats as integers, exact below 2^53
    'none': 'void',
    'Tree': 'UTree*',   # generic any type — was 'R', now freed for real numbers
    'T': 'void*',      # unresolved generic — emitted only if inference failed
    'auto': 'void*',
    '?': 'void*',
    # The template types. u_language.html gives these their own TYPES so the
    # compiler can enforce injection safety ("S is auto-escaped in html`...`,
    # parameterized in sql`...`, rejected entirely in regex`...`") -- and that
    # safety is a LINTER property, so the C representation is just a string.
    #
    # Mapped HERE rather than declared in u_runtime.h. Turn 136/143 added
    # `typedef char* Sql; ... typedef char* Sh;` to the runtime header, which
    # is included by EVERY program -- so a user class named `Sh` (or Md, Sql,
    # Html, Css, Url) collided with it:
    #     d Sh  ->  error: conflicting types for 'Sh'
    # A compiler must not reserve ordinary class names for its own internals.
    # `Regex` was always mapped this way and never had the problem, which is
    # exactly the hint the other six needed.
    # Tree -- the format-agnostic intermediate __pack__ produces.
    # Mapped here, NOT typedef'd in the runtime header: a typedef would
    # RESERVE the name and a user's `d Tree` would collide (the same
    # mistake t136/t143 made with Sql/Html/Sh, fixed by moving them here).
    # ── Template types. The TAG IS THE CLASS, so these are the tag names.
    # u_language.html gives them their own TYPES so the compiler can enforce
    # injection safety ("S is auto-escaped in HTML``, parameterized in SQL``,
    # rejected entirely in Regex``") -- and that safety is a LINTER property,
    # so the C representation is just a string.
    #
    # Mapped here, NOT typedef'd into the runtime header: a typedef is
    # included by every program and RESERVES the identifier -- t136/t143 added
    # `typedef char* Sh;` and a user's `d Sh` collided with "conflicting types
    # for 'Sh'". Regex was always mapped and never had the problem.
    # SQL is NOT a string: it is a statement plus its parameters, kept apart
    # so a value can never be parsed as SQL. The other tags produce text.
    'HTML': 'char*', 'SQL': 'USqlStmt', 'CSS': 'char*', 'URL': 'char*',
    'SVG': 'char*', 'JSON': 'char*',
    'Regex': 'char*', 'Markdown': 'char*', 'Shell': 'char*',
    'Dataframe': 'char*', 'Protobuf': 'char*', 'Command': 'char*',
    'GraphQL': 'char*',
    # `Tree` IS {S: Tree.Value} -- one type, not two. Greg: "let's use Tree as
    # our general purpose way to interact with web, blockchain, signing, etc."
    # Retires JsonValue: "format-agnostic" and a format's name cannot both be
    # true, and JSON's float64 cannot carry protobuf's int64.
    'Tree': 'UTree*',
    'Tree.Value': 'UTree*',
    'Sh': 'char*',
    'str': 'char*',        # Python str → char*
    'int': 'int32_t',      # Python int → int32_t
    'float': 'double',     # Python float → double
    'bool': '_Bool',       # Python bool → _Bool
    'tuple': 'UTree*',     # Python tuple → UTree* (list node)
    'list': 'UTree*',      # Python list → UTree* (list node)
    'dict': 'UMapRc*',     # Python dict → UMapRc*
    'object': 'UTree*',    # Python object → UTree*
    'set': 'UTree*',       # Python set → UTree* (set node)
}

def _container_inner(base: str, opening: str, closing: str) -> str | None:
    """Match the former nonempty, non-newline container patterns exactly.

    Python's dollar anchor also matches before one final newline. Preserve
    that edge case; this helper does not reinterpret or balance nested types.
    """
    end = len(base)
    if end > 0 and base[end - 1] == '\n':
        end -= 1
    if end < 3 or base[0] != opening or base[end - 1] != closing:
        return None
    inner = base[1:end - 1]
    if '\n' in inner:
        return None
    return inner


def _c_identifier_chars(base: str) -> str:
    """Replace each non-ASCII identifier character, without a regex engine."""
    out = ''
    for index in range(len(base)):
        char = base[index]
        if char in 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_':
            out += char
        else:
            out += '_'
    return out


# Pointer element types need a paste-safe identifier fragment, because
# U_LIST_DECLARE(T) token-pastes T into `UList_##T`. `char*` would paste
# into `UList_char*`, which is not an identifier -- so `[S]` lists were
# unrepresentable and `.split()` had to be stubbed to NULL. The runtime
# provides matching typedefs (`typedef char* char_ptr;`), mirroring the
# `void_ptr` precedent already used for promise lists.
_PASTE_SAFE: Dict[str, str] = {
    'char*': 'char_ptr',
    'void*': 'void_ptr',
}


# C reserved macros that clash with stdio.h
_C_STDIO_MACROS = {'stdout': '_stdout_', 'stderr': '_stderr_', 'stdin': '_stdin_'}


def c_safe_name(base: str) -> str:
    """Turn an arbitrary ModType base string into a valid C identifier fragment.

    For pointer-to-UList types (e.g. 'UList_int32_t*'), uses '_ptr' suffix
    so that U_LIST_DECLARE token-pasting works: 'UList_int32_t*' becomes
    'UList_int32_t_ptr'. Without this, it would become 'UList_int32_t_'
    and there'd be no matching typedef.

    Other pointer types (e.g. 'Item*') keep the existing convention of
    replacing '*' with '_' (producing 'Item_'), which the rest of the
    codegen relies on.
    """
    if base in _C_STDIO_MACROS:
        return _C_STDIO_MACROS[base]
    if base in _PASTE_SAFE:
        return _PASTE_SAFE[base]
    # Nested list pointer types: UList_X* → UList_X_ptr
    if base.endswith('*') and base.startswith('UList_'):
        inner = _c_identifier_chars(base[:-1].rstrip())
        return inner + '_ptr'
    return _c_identifier_chars(base)


_C_KEYWORDS = frozenset({
    'auto', 'break', 'case', 'char', 'const', 'continue', 'default', 'do',
    'double', 'else', 'enum', 'extern', 'float', 'for', 'goto', 'if',
    'inline', 'int', 'long', 'register', 'restrict', 'return', 'short',
    'signed', 'sizeof', 'static', 'struct', 'switch', 'typedef', 'union',
    'unsigned', 'void', 'volatile', 'while', '_Bool', '_Complex', '_Imaginary',
    'bool', 'true', 'false', 'NULL',
})

# C stdlib, POSIX, and math.h identifiers that U variable names may shadow.
# Using these as variable names in generated C causes "conflicting types",
# "expected expression", or silent misbehaviour.
_C_SHADOW_NAMES = frozenset({
    # <stdlib.h> / <string.h> / <stdio.h>
    'abort', 'abs', 'atexit', 'atof', 'atoi', 'atol', 'calloc', 'clearerr',
    'div', 'exit', 'fclose', 'feof', 'ferror', 'fflush', 'fgetc', 'fgets',
    'fopen', 'fprintf', 'fputc', 'fputs', 'fread', 'free', 'freopen',
    'fscanf', 'fseek', 'ftell', 'fwrite', 'getchar', 'gets', 'getenv',
    'log', 'malloc', 'memchr', 'memcmp', 'memcpy', 'memmove', 'memset',
    'perror', 'printf', 'putchar', 'puts', 'qsort', 'rand', 'realloc',
    'remove', 'rename', 'rewind', 'scanf', 'setbuf', 'setvbuf', 'snprintf',
    'sprintf', 'srand', 'sscanf', 'strcat', 'strchr', 'strcmp', 'strcpy',
    'strerror', 'strlen', 'strncat', 'strncmp', 'strncpy', 'strrchr',
    'strstr', 'strtod', 'strtol', 'strtoul', 'system', 'tmpfile', 'tmpnam',
    'tolower', 'toupper', 'ungetc', 'valloc', 'vfprintf', 'vprintf',
    'vsprintf',
    # <math.h>
    'acos', 'asin', 'atan', 'atan2', 'cbrt', 'ceil', 'cos', 'cosh', 'cosl',
    'erf', 'erfc', 'exp', 'exp2', 'expm1', 'fabs', 'fdim', 'floor', 'fma',
    'fmax', 'fmin', 'fmod', 'frexp', 'hypot', 'ilogb', 'isinf', 'isnan',
    'ldexp', 'lgamma', 'llrint', 'llround', 'log2', 'log10', 'logb',
    'lrint', 'lround', 'modf', 'modfl', 'nan', 'nearbyint', 'pow',
    'remainder', 'remquo', 'rint', 'round', 'scalbn', 'sin', 'sinh',
    'sqrt', 'tan', 'tanh', 'tgamma', 'trunc',
    # <unistd.h> / POSIX
    'access', 'alarm', 'chdir', 'chown', 'close', 'dup', 'dup2', 'execl',
    'execle', 'execlp', 'execv', 'execve', 'execvp', 'fork', 'getcwd',
    'getgid', 'getpid', 'getppid', 'getuid', 'isatty', 'link', 'lseek',
    'mkdir', 'open', 'pause', 'pipe', 'read', 'rmdir', 'sleep', 'stat',
    'fstat', 'lstat', 'sysconf', 'tcgetpgrp', 'tcsetpgrp', 'ttyname',
    'uname', 'unlink', 'write',
    # <signal.h> / <time.h> / <dirent.h> / other types
    'signal', 'raise', 'time', 'clock', 'difftime', 'mktime', 'asctime',
    'ctime', 'gmtime', 'localtime', 'strftime', 'timer',
    'dirent', 'opendir', 'readdir', 'closedir',
    # POSIX types that can shadow
    'tm', 'off_t', 'stack_t', 'rlim_t', 'pid_t', 'uid_t', 'gid_t',
    'sigset_t', 'ssize_t',
    # <alloca.h>
    'alloca',
    # Common collision-prone short names from <string.h> etc.
    'bcmp', 'bcopy', 'bzero', 'ffs', 'index', 'rindex',
    # Identifiers that are macros on some platforms
    'assert', 'errno', 'setjmp', 'longjmp', 'va_start', 'va_end', 'va_arg',
    'va_copy', 'offsetof',
    'stdin', 'stdout', 'stderr',
    'BUFSIZ', 'EOF', 'FILENAME_MAX', 'FOPEN_MAX', 'RAND_MAX', 'SEEK_CUR',
    'SEEK_END', 'SEEK_SET',
    # OS identifier (Linux)
    'os',
    # Misc that cause issues
    'profil',
})

def c_var_name(name: str) -> str:
    """Make a U variable name safe for C.

    C keywords get a `u_` prefix.  C stdlib/POSIX names get a stable
    underscore prefix: ``stat`` → ``_stat``, ``_stat`` → ``__stat``, etc.
    This is reversible and avoids collisions with generated names.
    """
    if name in _C_KEYWORDS:
        return f'u_{name}'
    if name in _C_SHADOW_NAMES:
        return f'_{name}'
    # If the name already starts with underscores and the stripped version
    # would shadow, add one more underscore
    stripped = name.lstrip('_')
    if stripped and stripped in _C_SHADOW_NAMES:
        return f'_{name}'
    return name

def list_elem_type(base: str) -> str | None:
    return _container_inner(base, '[', ']')


def map_kv_types(base: str) -> tuple[str, str] | None:
    """Extract (key_type, value_type) from a map type like {S:ModType}.

    Splits on ':' at brace depth 0 to handle nested maps like {S:{S:ModType}}.
    """
    if not (base.startswith('{') and base.endswith('}') and ':' in base):
        return None
    inner = base[1:-1]  # strip outer braces
    # Find the ':' at depth 0
    depth = 0
    for i, ch in enumerate(inner):
        if ch in '{[(':
            depth += 1
        elif ch in '}])':
            depth -= 1
        elif ch == ':' and depth == 0:
            return inner[:i], inner[i+1:]
    return None


def set_elem_type(base: str) -> str | None:
    if map_kv_types(base) is not None:
        return None
    return _container_inner(base, '{', '}')


# Module-level alias map, set once per compilation by the generator via
# set_alias_map(). Lets every c_type() call resolve single-target type
# aliases to their concrete C type without threading an `aliases=`
# argument through all ~38 call sites. Reset per run.
_ALIAS_MAP: dict = {}


def set_alias_map(m: dict):
    global _ALIAS_MAP
    _ALIAS_MAP = m or {}


def list_elem_modtype(elem: str, known_classes: set=None):
    """The ModType a list stores for element type `elem`."""
    if known_classes is None:
        known_classes = _KNOWN_CLASSES
    et = ModType.parse(elem) if isinstance(elem, str) else elem
    if (known_classes and et.base in known_classes and not et.has('+R')):
        return ModType(et.base, list(et.mods) + ['+R'])
    return et


def list_elem_ctype(elem: str, known_classes: set=None) -> str:
    """The C type a list stores for element type `elem`."""
    if known_classes is None:
        known_classes = _KNOWN_CLASSES
    return c_type(list_elem_modtype(elem, known_classes),
                  known_classes=known_classes)


def c_decl(t: ModType, name: str, *, known_classes=None, aliases=None) -> str:
    """Render a C declaration `<type> <name>` — but correctly for function
    pointers. A +F type's C form is `Ret (*)(Args)`, and a variable/parameter
    declaration must place the name INSIDE the parentheses: `Ret (*name)(Args)`,
    not `Ret (*)(Args) name` (which is a syntax error). For every other type the
    result is the ordinary `<type> <name>`."""
    ct = c_type(t, known_classes=known_classes, aliases=aliases)
    safe = c_var_name(name)
    if '(*)(' in ct:
        return ct.replace('(*)(', f'(*{safe})(', 1)
    return f'{ct} {safe}'


# Module-level known_classes, set by CodeGenerator.__init__().
# This lets the transpiled c_type (which can't receive keyword args)
# access the class set through a module global instead.
_KNOWN_CLASSES: set = set()

def c_type(t: ModType, *, known_classes=None, aliases=None) -> str:
    """Map a ModType to its C type string. known_classes: set of user
    class names. aliases: optional {alias_name -> target} map (defaults
    to the module-level map set by the generator); a single-target alias
    resolves to its target's C type (a union alias has no single C
    representation and is left as-is for the caller to handle)."""
    import os
    bootstrap = os.environ.get('U_FORCE_CODEGEN') == '1'
    if known_classes is None:
        known_classes = _KNOWN_CLASSES
    base = t.base
    if base == 'PyRegexMatch':return 'UPyRegexMatch*'
    if base == 'PyRegexMatchIter':return 'UPyRegexMatchIter*'
    if base == 'PyRegexText':return 'UPyRegexText*'
    if base == 'PyRegexSplit':return 'UPyRegexSplit*'
    if base == 'PyTextIndex':return 'UPyTextIndex*'
    if aliases is None:
        aliases = _ALIAS_MAP

    # Union types with None: `Token|None`, `S|None`, `I|None` etc.
    # In C, nullable types are just pointers — the None arm is NULL.
    # Strip `|None` and map the remaining type.
    if isinstance(base, str) and '|' in base:
        parts = [p.strip() for p in base.split('|')]
        non_none = [p for p in parts if p.lower() != 'none']
        if non_none:
            # Use the first non-None type
            inner = c_type(ModType(non_none[0], list(t.mods)),
                           known_classes=known_classes, aliases=aliases)
            # Ensure it's a pointer type (nullable).
            # For scalar types (int, bool, float), use UTree* instead of
            # making them pointer-to-scalar (int32_t* etc.) which causes
            # assignment mismatches.
            _SCALAR_C = ('int32_t', 'int64_t', '_Bool', 'double', 'float',
                         'int', 'bool')
            if inner in _SCALAR_C and bootstrap:
                return 'UTree*'
            if not inner.endswith('*'):
                inner += '*'
            return inner
        return 'void*'

    # +F — the Function Domain modifier (u_language.html: "callable producing
    # the base type T"). A +F type is a C FUNCTION POINTER whose return type is
    # the base T and whose parameters come from the +F argument list:
    #   T +F        → bare: any callable producing T. Inputs unspecified, so we
    #                 emit a generic no-arg-signature pointer `Tret (*)()`.
    #   T +F()      → explicit nullary: `Tret (*)(void)`.
    #   T +F(S)     → typed: `Tret (*)(Sc)`.
    # +R adds no syntax here (the pointer already indirects); +N/+A are handled
    # at the call site by the oracle, not in the pointer's spelling. Without
    # this, a +F parameter emitted as its bare base type (e.g. `int32_t fn`),
    # so `fn(x)` failed to compile ("called object is not a function").
    _fmod = next((m for m in t.mods if m.startswith('+F')), None)
    if _fmod is not None:
        # The return type is the base T. A class base is always a heap pointer
        # in U's C model (constructors return `Config*`, a class-typed local is
        # `Config*`), so a function producing a class produces `Config*` — mark
        # it +R for the recursive c_type call so it renders as a pointer, not a
        # by-value struct the callee would mis-handle (`Config cfg = th()` then
        # `cfg->val` failed to compile). Scalar bases are unaffected.
        _ret_mods = [m for m in t.mods
                     if not m.startswith('+F') and m not in ('+R', '+N', '+A')]
        _base_is_class = (isinstance(base, str)
                          and c_type(ModType(base, []), known_classes=known_classes,
                                     aliases=aliases).rstrip('*') in
                          {c for c in (known_classes or set())})
        if _base_is_class:
            _ret_mods = _ret_mods + ['+R']
        ret_c = c_type(ModType(base, _ret_mods),
                       known_classes=known_classes, aliases=aliases)
        # Parse the +F argument list: '+F' → unspecified, '+F()' → void,
        # '+F(A)'/'+F(A,B)' → concrete arg types.
        inner = _fmod[2:]  # drop '+F'
        if inner == '':
            args_c = ''            # bare: unspecified signature
        elif inner == '()':
            args_c = 'void'
        else:
            arglist = inner[1:-1]  # strip parens
            parts = [p.strip() for p in arglist.split(',') if p.strip()]
            args_c = ', '.join(c_type(ModType.parse(p), known_classes=known_classes,
                                      aliases=aliases) for p in parts) or 'void'
        return f'{ret_c} (*)({args_c})'


    # Generic instantiation: `Box[I]` shares the C representation of `Box`
    # (the class compiles to one struct; the type argument is a checking-
    # time binding, not a distinct C type). Strip the argument list so the
    # emitted C names the real struct. Distinguished from an list `[I]`,
    # whose leading bracket is handled by the collection mappers below.
    if isinstance(base, str) and '[' in base and not base.startswith('['):
        stripped = base[:base.find('[')]
        if stripped in known_classes:
            base = stripped
            t = ModType(base, list(t.mods))

    # Resolve a single-target type alias to its underlying concrete type
    # so the emitted C uses the real struct name, not the alias (which
    # has no struct of its own). Union aliases ('A|B') are skipped here.
    if aliases:
        seen = set()
        while base in aliases and base not in seen and '|' not in aliases[base]:
            seen.add(base)
            base = aliases[base]
        t = ModType(base, list(t.mods))

    elem = list_elem_type(base)
    if base == 'PyJson':return 'UPyJson*'
    if base == 'PyBinaryFile':return 'UPyBinaryFile*'
    if base == 'PyBinaryData':return 'UPyBinaryData*'
    if base == 'PyTextFile':return 'UPyTextFile*'
    if elem is not None:
        # When the element is a Tree type (Tree, [Tree], R alias, etc.), the
        # list is itself a UTree node (kind=U_TREE_LIST) — not a UList struct.
        # Using UList_UTree_* breaks member access (.kind, .value, etc.) since
        # UList structs have only { header, _slab }. Check the inner C type:
        # it may be UTree* (no known_classes), Tree* (known_classes has Tree),
        # or UTree** (pointer to tree pointer). All of these mean "tree list".
        inner_c = list_elem_ctype(elem, known_classes)
        if bootstrap and (inner_c in ('UTree*', 'UTree**') or (inner_c.startswith('Tree') and inner_c.endswith('*'))):
            return 'UTree*'
        # A list of a CLASS stores POINTERS. `c_type('Item')` is the bare
        # struct, so `[Item]` used to build a UList holding `Item` BY VALUE --
        # which needs the complete struct at the point U_LIST_DECLARE expands,
        # above where classes are emitted. Result: `[Item] +R` never compiled,
        # in any version ("unknown type name 'Item'" / "incomplete type").
        #
        # Pointers are not a workaround, they are the consistent model:
        # a local class variable IS `Item*`, `Item__new` RETURNS `Item*`,
        # c_type('Item +R') IS `Item*`, and turn 123 established that an
        # element of a +R list is itself +R (it lives in that list's heap
        # allocation). So the element type here is `Item +R`. It also dissolves
        # the declaration cycle -- a class may hold a list FIELD, so classes
        # need list types and lists of classes need classes; storing pointers
        # means a forward typedef is enough for both.
        inner_c = list_elem_ctype(elem, known_classes)
        return f'UList_{c_safe_name(inner_c)}*'

    kv = map_kv_types(base)
    if kv is not None:
        return 'UMapRc*'

    se = set_elem_type(base)
    if se is not None:
        # Monomorphized like UList: `{K}` admits any key type, so one opaque
        # USet* cannot carry the key's storage, hash, or equality. The tag is
        # the key's C type, run through the same paste-safe mapping lists use
        # (so {S} becomes USet_char_ptr, not the un-pasteable USet_char*).
        inner_c = c_type(ModType.parse(se), known_classes=known_classes)
        return f'USet_{c_safe_name(inner_c)}*'

    if t.has('+A'):
        # A promise is an opaque fiber-frame pointer (see codegen's
        # expression-position fork in exprs.py). There is no distinct
        # UFiber struct — every concrete frame shares the UGenericFrame
        # prefix, and code that joins over promises (.all()) reads the
        # frame's result_value through its concrete type. `void_ptr` (a
        # typedef for void*) is the uniform storage type — a typedef,
        # not `void*` directly, so U_LIST_DECLARE can token-paste it
        # into a valid UList_void_ptr name.
        return 'void_ptr'

    if base in known_classes:
        cname = c_safe_name(base)  # "Color.Red" -> "Color_Red"
        # Current codegen policy: constructors u_alloc and return ClassName*.
        # All member access uses ->. Parameters and locals that hold class
        # instances are therefore pointers. A future optimization can
        # stack-allocate -R structs and use . access — but that requires
        # changes to constructors, member access, and assignment codegen.
        # For now: always pointer, matching __new() and -> access.
        needs_ptr = True
        ptr = f'{cname}*'
        if t.has('-M') and not t.has('+M'):
            return f'const {ptr}'
        return ptr

    # S(n) — string with max character length: S(31), S(255).
    # At the C level it's still char*; the length is checked at the boundary
    # (__unpack__), not in the type representation.
    import re as _re
    if isinstance(base, str) and _re.match(r'^S\(\d+\)$', base):
        base = 'S'
        t = ModType(base, list(t.mods))

    cty = PRIM_MAP.get(base, base)  # unknown base: assume it's already a valid C type name

    if t.has('+R') and base in PRIM_MAP and base not in ('S', 'none'):
        # Scalar +R: in UTree runtime, heap-allocated scalars are UTree*
        _SCALAR_C_TYPES = ('bool', '_Bool', 'int32_t', 'int64_t', 'double',
                           'float', 'int', 'uint32_t', 'uint64_t')
        if bootstrap and cty in _SCALAR_C_TYPES:
            cty = 'UTree*'
        else:
            cty = f'{cty}*'

    if t.has('+N') and not cty.endswith('*'):
        # Scalar nullable: bool+N, int+N etc. In the UTree runtime, nullable
        # scalars are boxed tree nodes (UTree*), not C pointer-to-scalar.
        _SCALAR_C_TYPES = ('bool', '_Bool', 'int32_t', 'int64_t', 'double',
                           'float', 'int', 'uint32_t', 'uint64_t')
        if bootstrap and cty in _SCALAR_C_TYPES:
            cty = 'UTree*'
        else:
            cty = f'{cty}*'

    return cty


def c_zero_value(t: ModType, *, known_classes=None) -> str:
    """A default/zero literal for a type, used for stub field init."""
    if known_classes is None:
        known_classes = set()
    if t.has('+N'):
        return 'NULL'
    if t.base in ('I',):
        return '0'
    if t.base == 'R':
        return '0.0'
    if t.base == 'L':
        return 'false'
    if t.base == 'S':
        return '""'
    if t.base in known_classes:
        return 'NULL' if t.has('+R') else '{0}'
    return 'NULL'


def is_boxed_scalar(t: ModType, known_classes: set=None) -> bool:
    """
    True if `t` is a scalar/primitive that only becomes pointer-shaped in C
    because of +N (e.g. `I +N` -> `int32_t*`) — such values need a `*deref`
    to read the underlying value. False for types that are pointer-shaped
    regardless of +N (S, +R class instances, lists, maps, sets) — those
    never need an extra deref, +N just permits the same pointer to be NULL.
    """
    if known_classes is None:
        known_classes = set()
    if not t.has('+N'):
        return False
    if t.base == 'S':
        return False
    if t.base in known_classes and t.has('+R'):
        return False
    if list_elem_type(t.base) or map_kv_types(t.base) or set_elem_type(t.base):
        return False
    return True
